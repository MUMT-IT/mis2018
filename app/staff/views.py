# -*- coding:utf-8 -*-
from io import BytesIO
from functools import wraps
from difflib import SequenceMatcher
import json
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Cm, Pt
from docx.oxml.ns import qn
from docx.oxml import OxmlElement

import arrow
import pandas as pd
from dateutil import parser
from flask_login import login_required, current_user
from app.linebot_compat import LineBotApiError
from pandas import read_excel, isna, DataFrame

from app.eduqa.models import EduQAInstructor
from . import staffbp as staff
from app.main import get_weekdays, mail, app, csrf
from app.models import Holidays, Org
from flask import (abort, jsonify, render_template, render_template_string, request,
                   redirect, url_for, flash, session, send_from_directory,
                   make_response, current_app, send_file)
from datetime import date, timedelta, datetime, time
from dateutil.relativedelta import relativedelta
from collections import defaultdict, namedtuple
import pytz
from sqlalchemy import and_, desc, cast, Date, or_, extract, func
from sqlalchemy.orm import aliased
from werkzeug.utils import secure_filename
from app.auth.views import line_bot_api
from app.linebot_compat import TextSendMessage, FlexSendMessage, BubbleContainer, BoxComponent, TextComponent
from pydrive.auth import ServiceAccountCredentials, GoogleAuth
from pydrive.drive import GoogleDrive
import requests
import random
import gviz_api
import os
from docx import Document
from flask_mail import Message
from flask_admin import BaseView, expose
from itsdangerous.url_safe import URLSafeTimedSerializer as TimedJSONWebSignatureSerializer
import qrcode
from app.staff.forms import (
    StaffSeminarForm,
    create_seminar_attend_form,
    StaffGroupDetailForm,
    HeadPositionForm,
    StaffLuckyDrawRoundForm,
    StaffLuckyDrawPrizeForm,
    StaffLuckyDrawStatusForm,
    StaffLuckyDrawSettingsForm,
    StaffLuckyDrawInstructionForm,
)
from app.roles import (admin_permission, hr_permission, secretary_permission, manager_permission,
                       event_staff_permission, head_permission)
from app.staff.models import *
from app.url_utils import external_url
from app.org_directory import (
    academic_rank_from_name,
    email_local_part,
    organization_ids_with_ancestors,
    organizations_in_hierarchy,
    parse_saved_page,
)
from app.auth.views import _normalize_staff_email
from app.google_credential_utils import load_google_credentials_json

from app.comhealth.views import allowed_file
from app.procurement.models import ProcurementPlan, ProcurementPlanCommitteeMember

lucky_draw_admin_permission = admin_permission.union(hr_permission)

ALLOWED_EXTENSIONS = {'txt', 'pdf', 'png', 'jpg', 'jpeg', 'docx', 'doc'}

EXTERNAL_STAFF_ALLOWED_ENDPOINTS = {
    'staff.geo_checkin',
    'staff.show_qrcode',
    'staff.create_qrcode',
    'staff.show_time_report',
    'staff.show_time_report_records',
    'staff.send_time_report_data',
    'staff.send_time_report_records',
    'staff.send_time_report_quota',
    'staff.send_holidays_data',
    'staff.approved_for_clockin_clockout',
}

gauth = GoogleAuth()
keyfile_dict = load_google_credentials_json()
scopes = ['https://www.googleapis.com/auth/drive']
if keyfile_dict:
    gauth.credentials = ServiceAccountCredentials.from_json_keyfile_dict(keyfile_dict, scopes)
    drive = GoogleDrive(gauth)
else:
    drive = None

tz = pytz.timezone('Asia/Bangkok')
TYPHOON_API_URL = 'https://api.opentyphoon.ai/v1/chat/completions'
TYPHOON_MODEL = os.getenv('SCB_TYPHOON_MODEL', 'typhoon-v2.5-30b-a3b-instruct')

# TODO: remove hardcoded annual quota soon
LEAVE_ANNUAL_QUOTA = 10

manager_or_secretary_permission = manager_permission.union(secretary_permission)
login_summary_permission = manager_or_secretary_permission.union(head_permission)


def _has_login_summary_access(account_id):
    return (
        login_summary_permission.can()
        or _has_work_approval_access(account_id)
    )


def _has_work_approval_access(account_id):
    return StaffWorkFromHomeApprover.query.filter_by(
        approver_account_id=account_id,
        is_active=True,
    ).first() is not None


def _require_login_summary_access():
    if not _has_login_summary_access(current_user.id):
        abort(403)


def _is_external_account():
    if not current_user.is_authenticated:
        return False
    personal_info = getattr(current_user, 'personal_info', None)
    org = getattr(personal_info, 'org', None)
    return bool(org and org.is_external)


@staff.before_request
def block_external_staff_routes():
    if not _is_external_account():
        return
    endpoint = request.endpoint or ''
    if endpoint in EXTERNAL_STAFF_ALLOWED_ENDPOINTS:
        return
    abort(403)


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def generate_file_url(file_url):
    url = s3.generate_presigned_url('get_object',
                                    Params={'Bucket': S3_BUCKET_NAME, 'Key': file_url},
                                    ExpiresIn=3600)
    return url


def _create_work_login_record(staff_account, now, lat, lon, *, qrcode_exp_datetime=None, note=None):
    date_id = StaffWorkLogin.generate_date_id(now.astimezone(tz))
    num_scans = StaffWorkLogin.query.filter_by(date_id=date_id, staff=staff_account).count() + 1
    record = StaffWorkLogin(
        date_id=date_id,
        staff=staff_account,
        lat=float(lat),
        long=float(lon),
        start_datetime=now,
        record_source='scan',
        num_scans=num_scans,
        note=note,
    )
    if qrcode_exp_datetime:
        record.qrcode_in_exp_datetime = qrcode_exp_datetime.astimezone(pytz.utc)
    db.session.add(record)
    db.session.commit()
    activity = 'checked in' if num_scans == 1 else 'checked out'
    return record, activity, num_scans


def _get_early_checkout_info(staff_account, now):
    if not getattr(StaffWorkLogin, 'query', None):
        return None
    date_id = StaffWorkLogin.generate_date_id(now.astimezone(tz))
    records_query = StaffWorkLogin.query.filter_by(date_id=date_id, staff=staff_account)
    if records_query.count() == 0:
        return None
    first_record = records_query.order_by(StaffWorkLogin.start_datetime.asc()).first()
    if not first_record or not first_record.start_datetime:
        return None
    first_scan = _to_bangkok(first_record.start_datetime)
    local_now = now.astimezone(tz)
    work_start = first_scan
    ot_records = getattr(staff_account, 'ot_record_staff', [])
    if hasattr(ot_records, 'all'):
        ot_records = ot_records.all()
    office_start = datetime.strptime('09:00', '%H:%M').time()
    morning_ot_cutoff = datetime.strptime('08:00', '%H:%M').time()
    for ot_record in ot_records:
        if getattr(ot_record, 'canceled_at', None) or not getattr(ot_record, 'shift', None):
            continue
        ot_range = getattr(ot_record.shift, 'datetime', None)
        if not ot_range or not ot_range.lower or not ot_range.upper:
            continue
        ot_start = ot_range.lower
        ot_end = ot_range.upper
        if ot_start.tzinfo is None:
            ot_start = tz.localize(ot_start)
        else:
            ot_start = ot_start.astimezone(tz)
        if ot_end.tzinfo is None:
            ot_end = tz.localize(ot_end)
        else:
            ot_end = ot_end.astimezone(tz)
        if (
            ot_start.date() == local_now.date()
            and ot_end.date() == local_now.date()
            and ot_start.time() < office_start
            and ot_end.time() > morning_ot_cutoff
        ):
            work_start = max(work_start, ot_end)
    elapsed_hours = max((local_now - work_start).total_seconds() / 3600, 0)
    if elapsed_hours >= 8:
        return None
    return {
        'worked_hours': round(elapsed_hours, 1),
        'first_scan': first_scan,
        'work_start': work_start,
    }


def _to_bangkok(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=pytz.utc)
    return dt.astimezone(tz)


def _format_bangkok_datetime(dt):
    local_dt = _to_bangkok(dt)
    return local_dt.strftime('%d/%m/%Y %H:%M') if local_dt else ''


def _daily_work_login_rows(records):
    grouped = defaultdict(list)
    for rec in records:
        if not rec.start_datetime:
            continue
        grouped[(rec.staff_id, _to_bangkok(rec.start_datetime).date())].append(rec)

    rows = []
    fallback_dt = datetime.min.replace(tzinfo=pytz.utc)
    for (staff_id, local_day), day_records in grouped.items():
        day_records.sort(key=lambda rec: (_to_bangkok(rec.start_datetime) or fallback_dt, rec.id))
        first = day_records[0]
        last = day_records[-1]
        start_dt = _to_bangkok(first.start_datetime) if first.start_datetime else None
        end_dt = None
        if last.end_datetime:
            end_dt = _to_bangkok(last.end_datetime)
        elif len(day_records) > 1 and last.start_datetime:
            end_dt = _to_bangkok(last.start_datetime)

        start_expired = None
        if first.start_datetime and first.qrcode_in_exp_datetime:
            start_expired = _to_bangkok(first.start_datetime) > _to_bangkok(first.qrcode_in_exp_datetime)

        end_reference = last.end_datetime or (last.start_datetime if len(day_records) > 1 else None)
        end_expired = None
        end_qrcode_exp = last.qrcode_out_exp_datetime or last.qrcode_in_exp_datetime
        if end_reference and end_qrcode_exp:
            end_expired = _to_bangkok(end_reference) > _to_bangkok(end_qrcode_exp)

        approved_correction_types = sorted({
            rec.correction_type
            for rec in day_records
            if rec.record_source == 'approved_request' and rec.correction_type
        })

        lat = float(first.lat) if first.lat is not None else ''
        lon = float(first.long) if first.long is not None else ''
        rows.append({
            'staff_id': staff_id,
            'date': local_day,
            'staff_name': first.staff.fullname,
            'start': start_dt.isoformat() if start_dt else None,
            'end': end_dt.isoformat() if end_dt else None,
            'lat': lat,
            'lon': lon,
            'start_expired': start_expired,
            'end_expired': end_expired,
            'approved_checkin': 'checkin' in approved_correction_types,
            'approved_checkout': 'checkout' in approved_correction_types,
            'has_approved_correction': bool(approved_correction_types),
            'location': '<a href="https://maps.google.com/?q={},{}">Click</a>'.format(lat, lon)
            if lat != '' and lon != '' else '',
        })

    rows.sort(key=lambda row: (row['date'], row['staff_name']))
    return rows


def _parse_login_summary_date(value, *, default=None):
    if not value:
        return default
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    return datetime.strptime(value.strip(), '%d/%m/%Y').date()


def _current_login_quota_period(reference_date=None, staff_personal_info=None):
    reference_date = reference_date or datetime.now(tz).date()
    employment_title = (getattr(getattr(staff_personal_info, 'employment', None), 'title', '') or '').strip()
    quota_limit = 15 if employment_title == 'ข้าราชการ' else 30
    uses_semiannual_periods = (
        employment_title == 'ข้าราชการ' or employment_title.startswith('ลูกจ้าง')
    )
    if not uses_semiannual_periods:
        quota_start_year = reference_date.year if reference_date.month >= 7 else reference_date.year - 1
        quota_start = date(quota_start_year, 7, 1)
        quota_end = date(quota_start_year + 1, 6, 30)
    elif reference_date.month >= 7:
        quota_start = date(reference_date.year, 7, 1)
        quota_end = date(reference_date.year, 12, 31)
    else:
        quota_start = date(reference_date.year, 1, 1)
        quota_end = date(reference_date.year, 6, 30)
    # The initial rollout starts in September; later periods use the regular bounds.
    first_start = date(2026, 9, 1)
    first_end = date(2026, 12, 31) if uses_semiannual_periods else date(2027, 6, 30)
    if first_start <= reference_date <= first_end:
        quota_start = first_start
        quota_end = first_end
    employed_date = getattr(staff_personal_info, 'employed_date', None)
    if employed_date and employed_date > quota_start:
        quota_start = min(employed_date, quota_end + timedelta(days=1))
    return quota_start, quota_end, quota_limit


def _working_dates_between(start_date, end_date):
    weekdays = set()
    current_day = start_date
    while current_day <= end_date:
        if current_day.weekday() < 5:
            weekdays.add(current_day)
        current_day += timedelta(days=1)

    holiday_dates = {
        _to_bangkok(holiday.holiday_date).date()
        if isinstance(holiday.holiday_date, datetime)
        else holiday.holiday_date
        for holiday in Holidays.query.filter(
            cast(Holidays.holiday_date, Date).between(start_date, end_date)
        ).all()
        if holiday.holiday_date
    }
    return weekdays - holiday_dates


def _approved_half_day_leave_period(staff_account, target_date):
    for leave_request in getattr(staff_account, 'leave_requests', []):
        if leave_request.cancelled_at or not leave_request.get_approved:
            continue
        leave_start = leave_request.start_datetime
        leave_end = leave_request.end_datetime
        if leave_start and leave_start.tzinfo is None:
            leave_start = tz.localize(leave_start)
        else:
            leave_start = _to_bangkok(leave_start)
        if leave_end and leave_end.tzinfo is None:
            leave_end = tz.localize(leave_end)
        else:
            leave_end = _to_bangkok(leave_end)
        if not leave_start or not leave_end or not (leave_start.date() <= target_date <= leave_end.date()):
            continue
        if leave_start.date() == leave_end.date():
            if leave_end.time() <= datetime.strptime('12:00', '%H:%M').time():
                return 'morning'
            if leave_start.time() >= datetime.strptime('13:00', '%H:%M').time():
                return 'afternoon'
    return None


def _missing_checkout_consumes_quota(staff_account_id, attendance_date, today=None):
    """A missing checkout is chargeable after the three day request window."""
    today = today or datetime.now(tz).date()
    if today <= attendance_date + timedelta(days=3):
        return False
    deadline = tz.localize(datetime.combine(
        attendance_date + timedelta(days=4), datetime.min.time(),
    )).astimezone(pytz.utc)
    timely_request = StaffRequestWorkLogin.query.filter(
        StaffRequestWorkLogin.staff_account_id == staff_account_id,
        StaffRequestWorkLogin.date_id == StaffRequestWorkLogin.generate_date_id(attendance_date),
        StaffRequestWorkLogin.is_checkin.is_(False),
        StaffRequestWorkLogin.requested_at < deadline,
    ).first()
    return timely_request is None


def _unexcused_missing_work_dates(staff_account, start_date, end_date, today=None):
    """Return past working days without attendance or an approved absence reason."""
    if staff_account is None:
        return set()
    today = today or datetime.now(tz).date()
    end_date = min(end_date, today)
    if start_date > end_date:
        return set()

    working_dates = _working_dates_between(start_date, end_date)
    login_dates = {
        _to_bangkok(record.start_datetime or record.end_datetime).date()
        for record in StaffWorkLogin.query.filter(
            StaffWorkLogin.staff_id == staff_account.id,
            cast(func.timezone('Asia/Bangkok', func.coalesce(
                StaffWorkLogin.start_datetime, StaffWorkLogin.end_datetime,
            )), Date).between(start_date, end_date),
        ).all()
        if record.start_datetime or record.end_datetime
    }

    def covered_dates(start_datetime, end_datetime):
        if not start_datetime:
            return set()
        first_day = max(start_date, _to_bangkok(start_datetime).date())
        last_day = min(end_date, _to_bangkok(end_datetime or start_datetime).date())
        return {day for day in working_dates if first_day <= day <= last_day}

    excused_dates = set()
    for leave_request in staff_account.leave_requests:
        if not leave_request.cancelled_at and leave_request.get_approved:
            excused_dates.update(covered_dates(leave_request.start_datetime, leave_request.end_datetime))
    for wfh_request in staff_account.wfh_requests:
        if not wfh_request.cancelled_at and wfh_request.get_approved:
            excused_dates.update(covered_dates(wfh_request.start_datetime, wfh_request.end_datetime))
    excused_dates.update(
        day for day in (special_day.work_date for special_day in staff_account.special_wfh_days)
        if day in working_dates
    )
    for seminar_attendance in staff_account.seminar_attends:
        seminar = seminar_attendance.seminar
        if getattr(seminar, 'cancelled_at', None):
            continue
        excused_dates.update(covered_dates(
            getattr(seminar, 'start_datetime', None) or seminar_attendance.start_datetime,
            getattr(seminar, 'end_datetime', None) or seminar_attendance.end_datetime,
        ))
    return (working_dates - login_dates - excused_dates)


def _login_quota_row_flags(staff_account, row, today=None):
    start_dt = parser.isoparse(row['start']) if row.get('start') else None
    end_dt = parser.isoparse(row['end']) if row.get('end') else None
    worked_hours = _calculate_work_hours(start_dt, end_dt)
    half_day_period = _approved_half_day_leave_period(staff_account, row['date'])
    is_late = bool(
        start_dt
        and start_dt.time() > datetime.strptime('09:00', '%H:%M').time()
        and half_day_period != 'morning'
    )
    required_hours = 3.5 if half_day_period else 8.0
    is_short_hours = bool(start_dt and (
        (not end_dt and _missing_checkout_consumes_quota(
            staff_account.id, row['date'], today,
        ))
        or (worked_hours is not None and worked_hours < required_hours)
    ))
    return is_late, is_short_hours, worked_hours


def _login_quota_dates(staff_account, rows, start_date, end_date, today=None):
    working_dates = _working_dates_between(start_date, end_date)
    quota_dates = {
        row['date']
        for row in rows
        if row['date'] in working_dates
        and any(_login_quota_row_flags(staff_account, row, today)[:2])
    }
    quota_dates.update(_unexcused_missing_work_dates(
        staff_account, start_date, end_date, today,
    ))
    return quota_dates


def _get_attendance_medal_progress(
    staff_account, today, working_dates=None, snapshots=None, first_attendance_date=None
):
    end_date = today
    start_date = today - relativedelta(months=3)
    if working_dates is None:
        working_dates = _working_dates_between(start_date, end_date)
    if snapshots is None:
        snapshots = StaffDailyAttendance.query.filter(
            StaffDailyAttendance.staff_id == staff_account.id,
            StaffDailyAttendance.attendance_date.between(start_date, end_date),
        ).all()
    if first_attendance_date is None:
        first_attendance_date = db.session.query(
            func.min(StaffDailyAttendance.attendance_date)
        ).filter(StaffDailyAttendance.staff_id == staff_account.id).scalar()
    snapshots = {snapshot.attendance_date: snapshot for snapshot in snapshots}
    complete_days = 0
    clockwork_days = 0
    for work_date in working_dates:
        snapshot = snapshots.get(work_date)
        if not snapshot:
            continue
        checkin = _to_bangkok(snapshot.first_checkin_at)
        checkout = _to_bangkok(snapshot.last_checkout_at)
        complete = bool(
            snapshot.status == 'present'
            and checkin and checkout and checkout > checkin
            and checkin.date() == snapshot.attendance_date
        )
        if not complete:
            continue
        complete_days += 1
        worked_hours = _calculate_work_hours(checkin, checkout)
        if worked_hours is not None and worked_hours >= 8:
            clockwork_days += 1

    workday_count = len(working_dates)
    double_tap_target = int(workday_count * 0.8) + 1
    clockwork_target = int(workday_count * 0.8) + 1
    has_more_than_three_months_data = bool(
        first_attendance_date and first_attendance_date < start_date
    )
    return {
        'double-tap': {
            'earned': has_more_than_three_months_data and workday_count > 0 and complete_days >= double_tap_target,
            'qualifying_days': complete_days,
            'target_days': double_tap_target,
            'days_needed': max(0, double_tap_target - complete_days),
        },
        'clockwork': {
            'earned': has_more_than_three_months_data and workday_count > 0 and clockwork_days >= clockwork_target,
            'qualifying_days': clockwork_days,
            'target_days': clockwork_target,
            'days_needed': max(0, clockwork_target - clockwork_days),
        },
        'workday_count': workday_count,
        'period_start': start_date,
        'period_end': end_date,
        'has_more_than_three_months_data': has_more_than_three_months_data,
        'first_attendance_date': first_attendance_date,
    }


def get_home_attendance_badges(staff_account, today):
    progress = _get_attendance_medal_progress(staff_account, today)
    badges = []
    if progress['double-tap']['earned']:
        badges.append('double-tap')
    if progress['clockwork']['earned']:
        badges.append('clockwork')
    return badges


@staff.route('/attendance/medals')
@login_required
def attendance_medals():
    today = datetime.now(tz).date()
    progress = _get_attendance_medal_progress(current_user, today)
    return render_template('staff/attendance_medals.html', medal_progress=progress)


def _build_login_quota_summary(staff_personal_info):
    quota_start_date, quota_end_date, quota_limit = _current_login_quota_period(
        staff_personal_info=staff_personal_info
    )
    staff_account = getattr(staff_personal_info, 'staff_account', None)
    records = []
    if staff_account is not None:
        records = StaffWorkLogin.query.filter(
            cast(func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime), Date)
            .between(quota_start_date, quota_end_date),
            StaffWorkLogin.staff_id == staff_account.id,
        ).all()

    rows = _daily_work_login_rows(records)
    working_dates = _working_dates_between(quota_start_date, quota_end_date)
    quota_flagged_dates = _login_quota_dates(
        staff_account, rows, quota_start_date, quota_end_date,
    )

    quota_dates = sorted(day.isoformat() for day in quota_flagged_dates)
    recent_records_start = datetime.now(tz).date() - timedelta(days=6)
    checkin_records = []
    for row in rows:
        if row['date'] < recent_records_start:
            continue
        is_late_day, is_short_hours_day, worked_hours = _login_quota_row_flags(
            staff_account, row,
        )
        checkin_records.append({
            'date': row['date'].isoformat(),
            'checkin': row['start'],
            'checkout': row['end'],
            'worked_hours': round(worked_hours, 1) if worked_hours is not None else None,
            'is_late': is_late_day,
            'is_short_hours': is_short_hours_day,
            'counts_toward_quota': (
                row['date'] in working_dates
                and (is_late_day or is_short_hours_day)
            ),
        })

    return {
        'quota_start': quota_start_date.isoformat(),
        'quota_end': quota_end_date.isoformat(),
        'quota_limit': quota_limit,
        'quota_used': len(quota_dates),
        'quota_dates': quota_dates,
        'quota_remaining': max(quota_limit - len(quota_dates), 0),
        'checkin_records': checkin_records,
    }


def _build_login_history_snapshot(staff_personal_info):
    quota_start_date, quota_end_date, quota_limit = _current_login_quota_period(
        staff_personal_info=staff_personal_info
    )
    staff_account = getattr(staff_personal_info, 'staff_account', None)
    records = []
    requests_in_period = []
    if staff_account is not None:
        records = StaffWorkLogin.query.filter(
            cast(func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime), Date)
            .between(quota_start_date, quota_end_date),
            StaffWorkLogin.staff_id == staff_account.id,
        ).all()
        requests_in_period = [
            request_record
            for request_record in StaffRequestWorkLogin.query.filter_by(
                staff_account_id=staff_account.id,
            ).all()
            if request_record.work_datetime
            and quota_start_date <= request_record.work_datetime.date() <= quota_end_date
        ]

    rows = _daily_work_login_rows(records)
    office_start_time = datetime.strptime('09:00', '%H:%M').time()
    office_end_time = datetime.strptime('16:30', '%H:%M').time()
    thai_weekdays = ('จันทร์', 'อังคาร', 'พุธ', 'พฤหัสบดี', 'ศุกร์', 'เสาร์', 'อาทิตย์')
    late_days = []
    early_checkout_days = []
    incomplete_days = []
    for row in rows:
        start_dt = parser.isoparse(row['start']) if row['start'] else None
        end_dt = parser.isoparse(row['end']) if row['end'] else None
        half_day_period = _approved_half_day_leave_period(
            staff_personal_info.staff_account,
            row['date'],
        )
        if start_dt and start_dt.time() > office_start_time and half_day_period != 'morning':
            late_days.append({
                'date': row['date'].isoformat(),
                'weekday': thai_weekdays[row['date'].weekday()],
                'time': start_dt.strftime('%H:%M'),
            })
        if end_dt and end_dt.time() < office_end_time:
            early_checkout_days.append({
                'date': row['date'].isoformat(),
                'weekday': thai_weekdays[row['date'].weekday()],
                'time': end_dt.strftime('%H:%M'),
            })
        if start_dt and not end_dt:
            incomplete_days.append(row['date'].isoformat())

    def request_sort_key(item):
        requested_at = item.requested_at
        if requested_at is None:
            return datetime.min.replace(tzinfo=pytz.utc)
        if requested_at.tzinfo is None:
            return pytz.utc.localize(requested_at)
        return requested_at.astimezone(pytz.utc)

    request_records = []
    for request_record in sorted(
        requests_in_period,
        key=request_sort_key,
        reverse=True,
    ):
        if request_record.approved_at:
            status = 'อนุมัติแล้ว'
        elif request_record.cancelled_at:
            status = 'ไม่อนุมัติหรือยกเลิกแล้ว'
        else:
            status = 'รออนุมัติ'
        request_records.append({
            'date': request_record.work_datetime.strftime('%Y-%m-%d'),
            'time': request_record.work_datetime.strftime('%H:%M'),
            'type': 'เข้างาน' if request_record.is_checkin else 'ออกงาน',
            'status': status,
            'reason': request_record.reason or '',
        })

    quota_summary = _build_login_quota_summary(staff_personal_info)
    employment_type = (
        staff_personal_info.employment.title
        if staff_personal_info.employment else 'ไม่ระบุ'
    )
    return {
        'employee': staff_personal_info.fullname,
        'employment_type': employment_type,
        'period': {
            'start': quota_start_date.isoformat(),
            'end': quota_end_date.isoformat(),
            'quota_limit': quota_limit,
        },
        'attendance': {
            'late_checkin_count': len(late_days),
            'late_checkin_days': late_days,
            'early_checkout_count': len(early_checkout_days),
            'early_checkout_days': early_checkout_days,
            'incomplete_checkout_count': len(incomplete_days),
            'incomplete_checkout_days': incomplete_days,
        },
        'quota': {
            'used_days': quota_summary['quota_used'],
            'remaining_days': quota_summary['quota_remaining'],
        },
        'request_records': request_records,
    }


def _pending_clockin_requests_for(approver_id):
    return StaffRequestWorkLogin.query.filter_by(
        approver_id=approver_id,
        approved_at=None,
        cancelled_at=None,
    ).filter(
        StaffRequestWorkLogin.staff_account_id != approver_id,
    ).order_by(StaffRequestWorkLogin.requested_at.desc()).all()


def _build_typhoon_login_history_prompt(snapshot):
    ai_snapshot = dict(snapshot)
    ai_snapshot.pop('employee', None)
    ai_snapshot['request_records'] = [
        {
            key: value
            for key, value in request_record.items()
            if key != 'reason'
        }
        for request_record in snapshot.get('request_records', [])
    ]
    return [
        {
            'role': 'system',
            'content': (
                'คุณเป็นผู้ช่วยสรุปข้อมูลการลงเวลาสำหรับผู้บังคับบัญชาในระบบบุคลากร. '
                'เขียนสรุปภาษาไทยแบบกระชับและเป็นกลางจากข้อมูลที่ให้เท่านั้น. '
                'ให้เน้นรูปแบบที่เห็นซ้ำอย่างชัดเจน ไม่ใช่การเล่าภาพรวมแบบกว้าง ๆ: '
                'วันในสัปดาห์หรือวันที่เกิดซ้ำ, ช่วงเวลาที่เกิดซ้ำ, วันที่เกิดติดกันหรือกระจุกตัว, '
                'และแนวโน้มตามลำดับเวลา เช่น เพิ่มขึ้น ลดลง หรือคงที่. '
                'เชื่อมโยงรูปแบบเหล่านี้กับคำขอรับรองเวลาและสถานะของคำขอเมื่อมีหลักฐาน. '
                'ห้ามสร้างข้อมูลหรือข้อสรุปเกี่ยวกับเจตนาของบุคลากร. '
                'หากไม่พบรูปแบบซ้ำหรือแนวโน้มที่ชัดเจน ให้ระบุว่าไม่พบอย่างชัดเจน. '
                'ใช้โครงสร้าง: รูปแบบที่พบไม่เกิน 3 bullet points '
                'และข้อเสนอแนะสำหรับผู้บังคับบัญชา 1 ย่อหน้าสั้น ๆ. '
                'แต่ละ bullet ต้องอ้างอิงวัน เวลา หรือจำนวนครั้งที่เกี่ยวข้อง. '
                'ระบุให้ชัดเจนหากข้อมูลมีจำนวนน้อยหรือยังไม่มีคำขอ.'
            ),
        },
        {
            'role': 'user',
            'content': (
                'สรุปประวัติการลงเวลาของบุคลากรสำหรับผู้จัดการ:\n'
                f'{json.dumps(ai_snapshot, ensure_ascii=False, indent=2)}'
            ),
        },
    ]


def _call_typhoon_login_history_summary(snapshot):
    api_key = os.environ.get('SCB_TYPHOON_API_KEY')
    if not api_key:
        raise RuntimeError('SCB_TYPHOON_API_KEY is not configured.')

    response = requests.post(
        TYPHOON_API_URL,
        headers={
            'Authorization': f'Bearer {api_key}',
            'Content-Type': 'application/json',
        },
        json={
            'model': TYPHOON_MODEL,
            'temperature': 0.2,
            'max_tokens': 900,
            'messages': _build_typhoon_login_history_prompt(snapshot),
        },
        timeout=45,
    )
    response.raise_for_status()
    payload = response.json()
    content = payload['choices'][0]['message']['content']
    if not content or not content.strip():
        raise ValueError('Empty Typhoon login history summary response.')
    return content.strip()


def _build_fallback_login_history_summary(snapshot):
    attendance = snapshot['attendance']
    requests_count = len(snapshot['request_records'])
    return (
        'รูปแบบที่พบ:\n'
        f"- เข้างานสาย {attendance['late_checkin_count']} วัน\n"
        f"- ออกงานก่อนเวลา {attendance['early_checkout_count']} วัน\n"
        f"- มีคำขอรับรองเวลาในรอบปัจจุบัน {requests_count} รายการ "
        f"และใช้โควตาแล้ว {snapshot['quota']['used_days']} จาก {snapshot['period']['quota_limit']} วัน\n\n"
        'ข้อเสนอแนะสำหรับผู้บังคับบัญชา: ตรวจสอบวันที่มีความถี่สูงและพิจารณาคำขอรับรองเวลาตามหลักฐานที่มี.'
    )


def _login_location_frequencies(records, staff_ids, start_date, end_date):
    location_names = {
        'salaya': 'ศาลายา',
        'siriraj': 'คณะเทคนิคการแพทย์ (ศิริราช)',
        'opd': 'สถานเวชศาสตร์ชันสูตร (ศิริราช)',
        'gj': 'ศูนย์การแพทย์กาญจนาภิเษก',
    }
    counts = defaultdict(lambda: {'checkins': 0, 'checkouts': 0})
    for record in records:
        if record.staff_id not in staff_ids:
            continue
        source = getattr(record, 'record_source', None)
        if source in ('approved_request', 'hr_manual'):
            continue
        code = (getattr(record, 'note', None) or '').strip().lower()
        name = location_names.get(code, 'ไม่ระบุสถานที่')
        start = getattr(record, 'start_datetime', None)
        end = getattr(record, 'end_datetime', None)
        if start and start_date <= _to_bangkok(start).date() <= end_date:
            # New scans are individual rows; legacy rows may contain both times.
            kind = 'checkouts' if not end and (getattr(record, 'num_scans', 0) or 0) > 1 else 'checkins'
            counts[name][kind] += 1
        if end and start_date <= _to_bangkok(end).date() <= end_date:
            counts[name]['checkouts'] += 1
    return sorted([
        {'name': name, **values, 'total': values['checkins'] + values['checkouts']}
        for name, values in counts.items()
    ], key=lambda item: (-item['total'], item['name']))


def _build_login_summary_dashboard(start_date, end_date, dept_id):
    office_start_time = datetime.strptime('09:00', '%H:%M').time()
    office_end_time = datetime.strptime('16:30', '%H:%M').time()
    today = datetime.now(tz).date()
    selected_org = Org.query.get(dept_id)
    org_ids = get_org_and_children_ids(selected_org) if selected_org else [dept_id]

    # Keep the mini dashboard aligned with StaffAccount.is_active: retired or
    # resigned employees should not appear in the manager's staff list.
    employee_query = StaffPersonalInfo.query.filter(
        StaffPersonalInfo.org_id.in_(org_ids),
        or_(
            StaffPersonalInfo.retired.is_(False),
            StaffPersonalInfo.retired.is_(None),
        ),
        StaffPersonalInfo.resignation_date.is_(None),
    )
    employees = employee_query.all()
    employees_by_id = {
        employee.staff_account.id: employee
        for employee in employees
        if getattr(employee, 'staff_account', None) is not None
    }

    if not employees_by_id:
        return {
            'date_range': {
                'start': start_date.isoformat(),
                'end': end_date.isoformat(),
            },
            'totals': {
                'employees': 0,
                'employees_with_records': 0,
                'complete_days': 0,
                'late_checkins': 0,
                'early_checkouts': 0,
                'total_hours': 0.0,
                'average_hours_per_day': 0.0,
                'working_days': 0,
                'present_days': 0,
                'leave_days': 0,
                'wfh_days': 0,
                'seminar_days': 0,
                'missing_days': 0,
            },
            'employees': [],
            'location_frequencies': [],
        }

    start_datetime_column = getattr(StaffWorkLogin, 'start_datetime', None)
    staff_id_column = getattr(StaffWorkLogin, 'staff_id', None)
    staff_ids = list(employees_by_id)
    if start_datetime_column is not None:
        records_query = StaffWorkLogin.query.filter(
            cast(func.timezone('Asia/Bangkok', start_datetime_column), Date).between(start_date, end_date)
        )
        if staff_id_column is not None:
            records_query = records_query.filter(staff_id_column.in_(staff_ids))
        records = records_query.all()
    else:
        records = StaffWorkLogin.query.all()
    daily_rows = _daily_work_login_rows(records)

    quota_periods = {
        staff_id: _current_login_quota_period(staff_personal_info=employee)[:2]
        for staff_id, employee in employees_by_id.items()
    }
    quota_limits = {
        staff_id: _current_login_quota_period(staff_personal_info=employee)[2]
        for staff_id, employee in employees_by_id.items()
    }
    quota_start_date = min(period[0] for period in quota_periods.values())
    quota_end_date = max(period[1] for period in quota_periods.values())
    quota_records_query = StaffWorkLogin.query.filter(
        cast(func.timezone('Asia/Bangkok', start_datetime_column), Date)
        .between(quota_start_date, quota_end_date)
    )
    if staff_id_column is not None:
        quota_records_query = quota_records_query.filter(staff_id_column.in_(staff_ids))
    quota_daily_rows = _daily_work_login_rows(quota_records_query.all())

    rows_by_staff = defaultdict(list)
    for row in daily_rows:
        if row['staff_id'] in employees_by_id:
            rows_by_staff[row['staff_id']].append(row)
    quota_rows_by_staff = defaultdict(list)
    for row in quota_daily_rows:
        if row['staff_id'] in employees_by_id:
            quota_rows_by_staff[row['staff_id']].append(row)

    working_days = []
    current_day = start_date
    while current_day <= end_date:
        if current_day.weekday() < 5:
            working_days.append(current_day)
        current_day += timedelta(days=1)
    holiday_dates = {
        _to_bangkok(holiday.holiday_date).date()
        if isinstance(holiday.holiday_date, datetime)
        else holiday.holiday_date
        for holiday in Holidays.query.filter(
            cast(Holidays.holiday_date, Date).between(start_date, end_date)
        ).all()
        if holiday.holiday_date
    }
    working_days = [day for day in working_days if day not in holiday_dates]

    def covered_dates(start_datetime, end_datetime):
        if not start_datetime:
            return set()
        event_start = _to_bangkok(start_datetime).date()
        event_end = _to_bangkok(end_datetime or start_datetime).date()
        first_day = max(start_date, event_start)
        last_day = min(end_date, event_end)
        return {
            day for day in working_days
            if first_day <= day <= last_day
        }

    def employee_status_dates(employee):
        account = employee.staff_account
        login_dates = {
            row['date']
            for row in rows_by_staff.get(account.id, [])
            if row.get('start') or row.get('end')
        }
        leave_dates = set()
        for leave_request in account.leave_requests:
            if leave_request.cancelled_at or not leave_request.get_approved:
                continue
            leave_dates.update(covered_dates(leave_request.start_datetime, leave_request.end_datetime))
        wfh_dates = set()
        for wfh_request in account.wfh_requests:
            if wfh_request.cancelled_at or not wfh_request.get_approved:
                continue
            wfh_dates.update(covered_dates(wfh_request.start_datetime, wfh_request.end_datetime))
        for special_wfh_day in account.special_wfh_days:
            if special_wfh_day.work_date in working_days:
                wfh_dates.add(special_wfh_day.work_date)
        seminar_dates = set()
        for seminar_attendance in account.seminar_attends:
            seminar = seminar_attendance.seminar
            seminar_dates.update(covered_dates(
                getattr(seminar, 'start_datetime', None) or seminar_attendance.start_datetime,
                getattr(seminar, 'end_datetime', None) or seminar_attendance.end_datetime,
            ))

        present_dates = login_dates & set(working_days)
        leave_dates -= present_dates
        wfh_dates -= present_dates | leave_dates
        seminar_dates -= present_dates | leave_dates | wfh_dates
        accounted_dates = present_dates | leave_dates | wfh_dates | seminar_dates
        return {
            'present': present_dates,
            'leave': leave_dates,
            'wfh': wfh_dates,
            'seminar': seminar_dates,
            'missing': {
                day for day in set(working_days) - accounted_dates
                if day <= today
            },
        }

    total_complete_days = 0
    total_late_checkins = 0
    total_early_checkouts = 0
    total_hours = 0.0
    total_status_days = {'present': 0, 'leave': 0, 'wfh': 0, 'seminar': 0, 'missing': 0}
    employees_payload = []

    for staff_id, employee in employees_by_id.items():
        status_dates = employee_status_dates(employee)
        status_counts = {
            status: len(days) for status, days in status_dates.items()
        }
        for status, count in status_counts.items():
            total_status_days[status] += count
        employee_rows = sorted(rows_by_staff.get(staff_id, []), key=lambda row: (row['date'], row['staff_name']))
        complete_days = 0
        late_checkins = 0
        early_checkouts = 0
        flagged_records = 0
        worked_hours_total = 0.0

        for row in employee_rows:
            start_dt = parser.isoparse(row['start']) if row['start'] else None
            end_dt = parser.isoparse(row['end']) if row['end'] else None
            worked_hours = _calculate_work_hours(start_dt, end_dt)
            if worked_hours is not None:
                worked_hours_total += worked_hours
            if start_dt and end_dt:
                complete_days += 1
            half_day_period = _approved_half_day_leave_period(employee.staff_account, row['date'])
            if start_dt and start_dt.time() > office_start_time and half_day_period != 'morning':
                late_checkins += 1
            if end_dt and end_dt.time() < office_end_time:
                early_checkouts += 1
            flagged_records += int(row['approved_checkin']) + int(row['approved_checkout'])

        quota_start_date, quota_end_date = quota_periods[staff_id]
        quota_flagged_dates = _login_quota_dates(
            employee.staff_account,
            quota_rows_by_staff.get(staff_id, []),
            quota_start_date,
            quota_end_date,
            today,
        )

        average_hours_per_day = round(worked_hours_total / complete_days, 1) if complete_days else 0.0
        completion_rate = round((complete_days / len(employee_rows)) * 100, 1) if employee_rows else 0.0
        latest_row = employee_rows[-1] if employee_rows else None

        total_complete_days += complete_days
        total_late_checkins += late_checkins
        total_early_checkouts += early_checkouts
        total_hours += worked_hours_total

        employees_payload.append({
            'staff_id': staff_id,
            'name': employee.fullname,
            'image_url': employee.image_url or '',
            'org_name': employee.org.name if employee.org else '',
            'position': (
                employee.academic_positions[0].position.fullname_th
                if employee.academic_positions
                else (employee.job_position.th_title if employee.job_position else employee.position_level or '')
            ),
            'academic_staff': bool(employee.academic_staff),
            'complete_days': complete_days,
            'late_checkins': late_checkins,
            'early_checkouts': early_checkouts,
            'flagged_records': flagged_records,
            'quota_used': len(quota_flagged_dates),
            'quota_remaining': max(quota_limits[staff_id] - len(quota_flagged_dates), 0),
            'quota_dates': sorted(day.isoformat() for day in quota_flagged_dates),
            'quota_limit': quota_limits[staff_id],
            'quota_start': quota_start_date.isoformat(),
            'quota_end': quota_end_date.isoformat(),
            'average_hours_per_day': average_hours_per_day,
            'completion_rate': completion_rate,
            'days_with_records': len(employee_rows),
            'status_counts': status_counts,
        })

    employees_payload.sort(key=lambda item: (-item['complete_days'], item['name']))
    total_employees_with_records = sum(1 for item in employees_payload if item['days_with_records'])
    average_hours_per_day = round(total_hours / total_complete_days, 1) if total_complete_days else 0.0

    return {
        'date_range': {
            'start': start_date.isoformat(),
            'end': end_date.isoformat(),
        },
        'totals': {
            'employees': len(employees_payload),
            'employees_with_records': total_employees_with_records,
            'complete_days': total_complete_days,
            'late_checkins': total_late_checkins,
            'early_checkouts': total_early_checkouts,
            'total_hours': round(total_hours, 1),
            'average_hours_per_day': average_hours_per_day,
            'working_days': len(working_days),
            'present_days': total_status_days['present'],
            'leave_days': total_status_days['leave'],
            'wfh_days': total_status_days['wfh'],
            'seminar_days': total_status_days['seminar'],
            'missing_days': total_status_days['missing'],
        },
        'employees': employees_payload,
        'location_frequencies': _login_location_frequencies(records, employees_by_id, start_date, end_date),
    }


def _calculate_work_hours(start_dt, end_dt):
    if not start_dt or not end_dt:
        return None

    workday_start = start_dt.replace(hour=8, minute=0, second=0, microsecond=0)
    workday_end = start_dt.replace(hour=17, minute=0, second=0, microsecond=0)
    effective_start = max(start_dt, workday_start)
    effective_end = min(end_dt, workday_end)
    worked_seconds = max(0, (effective_end - effective_start).total_seconds())
    worked_hours = worked_seconds / 3600.0
    return min(8.0, worked_hours)


def _daily_attendance_alerts(snapshot, half_day_period):
    if snapshot.status != 'present':
        return False, False

    checkin = _to_bangkok(snapshot.first_checkin_at)
    checkout = _to_bangkok(snapshot.last_checkout_at)
    is_late = bool(checkin and checkin.time() > time(9) and half_day_period != 'morning')
    worked_hours = _calculate_work_hours(checkin, checkout)
    required_hours = 3.5 if half_day_period else 8.0
    is_short_hours = worked_hours is not None and worked_hours < required_hours
    if checkin and not checkout:
        is_short_hours = _missing_checkout_consumes_quota(
            snapshot.staff_id, snapshot.attendance_date,
        )
    return is_late, is_short_hours


def _work_hours_display_and_status(worked_hours):
    if worked_hours is None:
        return None, False
    displayed_hours = float(f'{worked_hours:.1f}')
    return f'{displayed_hours:.1f} hrs.', worked_hours < 8.0


def _work_login_event_style(is_late, hours_is_negative, has_checkout):
    class_names = []
    if is_late:
        class_names.append('is-late-login')
        return '#8b1e1e', '#f8caca', '#e59b9b', class_names
    if hours_is_negative:
        class_names.append('is-short-hours')
        return '#10264c', '#fff3bf', '#e6cf73', class_names
    if has_checkout:
        class_names.append('is-complete-hours')
        return '#245b38', '#e4f3e9', '#b8ddc4', class_names
    return '#ffffff', '#7d9df0', '#f56956', class_names


def get_fiscal_date(date):
    if date.month >= 10:
        start_fiscal_date = datetime(date.year, 10, 1)
        end_fiscal_date = datetime(date.year + 1, 9, 30, 23, 59, 59, 0)
    else:
        start_fiscal_date = datetime(date.year - 1, 10, 1)
        end_fiscal_date = datetime(date.year, 9, 30, 23, 59, 59, 0)
    return start_fiscal_date, end_fiscal_date


def convert_to_fiscal_year(date):
    if date.month in [10, 11, 12]:
        return date.year + 1
    else:
        return date.year


def get_start_end_date_for_fiscal_year(fiscal_year):
    '''Find start and end date from a given fiscal year.

    :param fiscal_year:  fiscal year
    :return: date
    '''
    start_date = date(fiscal_year - 1, 10, 1)
    end_date = date(fiscal_year, 9, 30)
    return start_date, end_date


def send_mail(recp, title, message):
    message = Message(subject=title, body=message, recipients=recp)
    mail.send(message)


def calculate_leave_quota_limit(staff_id, quota_id, date_time):
    staff_account = StaffAccount.query.get(staff_id)
    quota = StaffLeaveQuota.query.get(quota_id)
    max_cum_quota = current_user.personal_info.get_max_cum_quota_per_year(quota)
    delta = current_user.personal_info.get_employ_period()
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(date_time)
    this_year_quota = StaffLeaveUsedQuota.query.filter_by(staff=staff_account, fiscal_year=END_FISCAL_DATE.year,
                                                          leave_type_id=quota.leave_type_id).first()
    last_year_quota = StaffLeaveUsedQuota.query.filter_by(staff=staff_account,
                                                          fiscal_year=END_FISCAL_DATE.year - 1,
                                                          leave_type_id=quota.leave_type_id).first()
    if delta.years > 0:
        if max_cum_quota:
            if this_year_quota:
                _, current_end_fiscal_date = get_fiscal_date(datetime.today())
                if END_FISCAL_DATE.date() > current_end_fiscal_date.date():
                    print(date_time.date(), END_FISCAL_DATE.date(), current_end_fiscal_date.date())
                    if last_year_quota:
                        last_year_quota = last_year_quota.quota_days - last_year_quota.used_days
                    else:
                        last_year_quota = max_cum_quota
                    before_cut_max_quota = last_year_quota + LEAVE_ANNUAL_QUOTA
                    quota_limit = max_cum_quota if max_cum_quota < before_cut_max_quota else before_cut_max_quota
                else:
                    quota_limit = this_year_quota.quota_days
            else:
                if last_year_quota:
                    last_year_quota = last_year_quota.quota_days - last_year_quota.used_days
                else:
                    last_year_quota = max_cum_quota
                before_cut_max_quota = last_year_quota + LEAVE_ANNUAL_QUOTA
                quota_limit = max_cum_quota if max_cum_quota < before_cut_max_quota else before_cut_max_quota
        else:
            quota_limit = quota.max_per_year
    else:
        if delta.months > 5:
            if date_time.month in [10, 11, 12]:
                if max_cum_quota:
                    if this_year_quota:
                        quota_limit = this_year_quota.quota_days
                    else:
                        if last_year_quota:
                            last_year_quota = last_year_quota.quota_days - last_year_quota.used_days
                        else:
                            last_year_quota = max_cum_quota
                        before_cut_max_quota = last_year_quota + LEAVE_ANNUAL_QUOTA
                        quota_limit = max_cum_quota if max_cum_quota < before_cut_max_quota else before_cut_max_quota
                else:
                    quota_limit = quota.max_per_year
            else:
                quota_limit = quota.first_year
        else:
            quota_limit = quota.first_year if not quota.min_employed_months else 0
    return quota_limit

def get_seminar_yearly_budget(staff_account_id, start_datetime, commit=True):
    START_FISCAL_DATE, _ = get_fiscal_date(start_datetime)
    NEXT_FISCAL_DATE = datetime(START_FISCAL_DATE.year + 1, 10, 1)
    yearly_budget = SeminarYearlyBudget.query.filter_by(staff_account_id=staff_account_id,
                                                        year=START_FISCAL_DATE.year).first()
    staff_account = StaffAccount.query.get(staff_account_id)
    total_budget = 15000 if staff_account.personal_info.academic_staff else 10000
    fiscal_start = tz.localize(START_FISCAL_DATE)
    next_fiscal_start = tz.localize(NEXT_FISCAL_DATE)
    budget_attends = StaffSeminarAttend.query.outerjoin(
        StaffSeminar, StaffSeminarAttend.seminar_id == StaffSeminar.id
    ).filter(
        StaffSeminarAttend.staff_account_id == staff_account_id,
        func.coalesce(StaffSeminar.start_datetime, StaffSeminarAttend.start_datetime) >= fiscal_start,
        func.coalesce(StaffSeminar.start_datetime, StaffSeminarAttend.start_datetime) < next_fiscal_start
    ).all()
    total_used = sum(attend.budget or 0 for attend in budget_attends)

    if yearly_budget is None:
        yearly_budget = SeminarYearlyBudget(staff=staff_account, year=START_FISCAL_DATE.year)
        db.session.add(yearly_budget)
    yearly_budget.budget = total_budget
    yearly_budget.total_used = total_used
    yearly_budget.remaining = total_budget - total_used
    if commit:
        db.session.commit()
    return yearly_budget

def get_org_and_children_ids(org):
    ids = [org.id]
    for child in org.children:
        ids.extend(get_org_and_children_ids(child))
    return ids

@staff.route('/aws-s3/download/<key>', methods=['GET'])
def download_file(key):
    download_filename = request.args.get('download_filename')
    s3_client = boto3.client(
        's3',
        region_name=os.getenv('BUCKETEER_AWS_REGION'),
        aws_access_key_id=os.getenv('BUCKETEER_AWS_ACCESS_KEY_ID'),
        aws_secret_access_key=os.getenv('BUCKETEER_AWS_SECRET_ACCESS_KEY')
    )
    outfile = BytesIO()
    s3_client.download_fileobj(os.getenv('BUCKETEER_BUCKET_NAME'), key, outfile)
    outfile.seek(0)
    return send_file(outfile, download_name=download_filename, as_attachment=True)


@staff.route('/')
@login_required
def index():
    new_leave_requests = 0
    new_wfh_requests = 0
    for requester in current_user.leave_approvers:
        if requester.is_active:
            for req in StaffLeaveRequest.query.filter_by(staff=requester.requester):
                if len(req.get_approved_by(current_user)) == 0 and req.cancelled_at is None:
                    if (datetime.today().date() - req.created_at.date()).days < 60:
                        new_leave_requests += 1
    for approver in current_user.wfh_approvers:
        if approver.is_active:
            for req in StaffWorkFromHomeRequest.query.filter_by(staff=approver.requester):
                if len(req.get_approved_by(current_user)) == 0 and req.cancelled_at is None:
                    if (datetime.today().date() - req.created_at.date()).days < 60:
                        new_wfh_requests += 1
    return render_template('staff/index.html',
                           new_leave_requests=new_leave_requests,
                           new_wfh_requests=new_wfh_requests,
                           secretary_permission=secretary_permission,
                           manager_permission=manager_permission,
                           event_staff_permission=event_staff_permission,
                           has_login_summary_access=_has_login_summary_access(current_user.id),
                           has_work_approval_access=_has_work_approval_access(current_user.id),
                           )


@staff.route('/lucky-draw')
@login_required
def lucky_draw():
    now_local = datetime.now(tz).replace(tzinfo=None)
    eligible_rounds = (
        StaffLuckyDrawRound.query
        .join(StaffLuckyDrawEligibility, StaffLuckyDrawEligibility.round_id == StaffLuckyDrawRound.id)
        .filter(
            StaffLuckyDrawRound.status == 'open',
            StaffLuckyDrawRound.start_at.isnot(None),
            StaffLuckyDrawRound.end_at.isnot(None),
            StaffLuckyDrawRound.start_at <= now_local,
            StaffLuckyDrawRound.end_at >= now_local,
            StaffLuckyDrawEligibility.user_id == current_user.id,
            StaffLuckyDrawEligibility.is_eligible.is_(True),
            StaffLuckyDrawEligibility.user.has(
                StaffAccount.personal_info.has(and_(*_active_staff_filters()))
            ),
        )
        .order_by(StaffLuckyDrawRound.start_at.asc().nullslast(), StaffLuckyDrawRound.id.desc())
        .all()
    )
    user_draws = {}
    for entry in StaffLuckyDrawEntry.query.filter_by(user_id=current_user.id).all():
        user_draws.setdefault(entry.round_id, []).append(entry)
    user_draw_counts = {round_id: len(entries) for round_id, entries in user_draws.items()}
    draw_counts = {
        (round_id, prize_id): count
        for round_id, prize_id, count in db.session.query(
            StaffLuckyDrawEntry.round_id,
            StaffLuckyDrawEntry.prize_id,
            func.count(StaffLuckyDrawEntry.id),
        ).group_by(StaffLuckyDrawEntry.round_id, StaffLuckyDrawEntry.prize_id).all()
    }
    rounds_with_available_prizes = {
        draw_round.id: user_draw_counts.get(draw_round.id, 0) < draw_round.max_prizes_per_person and any(
            prize.quantity > draw_counts.get((draw_round.id, prize.id), 0)
            for prize in draw_round.prizes
        )
        for draw_round in eligible_rounds
    }
    return render_template(
        'staff/lucky_draw.html',
        can_manage_lucky_draw=lucky_draw_admin_permission.can(),
        eligible_rounds=eligible_rounds,
        user_draws=user_draws,
        user_draw_counts=user_draw_counts,
        rounds_with_available_prizes=rounds_with_available_prizes,
    )


def _lucky_draw_staff_remaining_quota_query(draw_round):
    draw_counts = (
        db.session.query(
            StaffLuckyDrawEntry.user_id.label('user_id'),
            func.count(StaffLuckyDrawEntry.id).label('draw_count'),
        )
        .filter_by(round_id=draw_round.id)
        .group_by(StaffLuckyDrawEntry.user_id)
        .subquery()
    )
    draw_count = func.coalesce(draw_counts.c.draw_count, 0)
    query = (
        db.session.query(
            StaffAccount,
            draw_count.label('draw_count'),
            (draw_round.max_prizes_per_person - draw_count).label('remaining_quota'),
        )
        .join(StaffLuckyDrawEligibility, StaffLuckyDrawEligibility.user_id == StaffAccount.id)
        .join(StaffPersonalInfo, StaffPersonalInfo.id == StaffAccount.personal_id)
        .outerjoin(draw_counts, draw_counts.c.user_id == StaffAccount.id)
        .filter(
            StaffLuckyDrawEligibility.round_id == draw_round.id,
            StaffLuckyDrawEligibility.is_eligible.is_(True),
            draw_count < draw_round.max_prizes_per_person,
            *_active_staff_filters(),
        )
        .order_by(StaffPersonalInfo.th_firstname, StaffPersonalInfo.en_firstname)
    )
    return [
        {'account': account, 'draw_count': used_count, 'remaining_quota': remaining_quota}
        for account, used_count, remaining_quota in query.all()
    ]


@staff.route('/lucky-draw/admin/<int:round_id>/winners')
@login_required
@lucky_draw_admin_permission.require()
def lucky_draw_admin_winners(round_id):
    draw_round = StaffLuckyDrawRound.query.get_or_404(round_id)
    eligible_people_count = StaffLuckyDrawEligibility.query.filter_by(
        round_id=draw_round.id,
        is_eligible=True,
    ).count()
    drawn_people_count = (
        db.session.query(func.count(func.distinct(StaffLuckyDrawEntry.user_id)))
        .filter_by(round_id=draw_round.id)
        .scalar()
        or 0
    )
    drawn_people_percentage = round(
        drawn_people_count / eligible_people_count * 100,
        1,
    ) if eligible_people_count else 0
    winners = (
        StaffLuckyDrawEntry.query
        .filter_by(round_id=draw_round.id)
        .order_by(StaffLuckyDrawEntry.drawn_at.asc(), StaffLuckyDrawEntry.id.asc())
        .all()
    )
    employees_remaining_quota = _lucky_draw_staff_remaining_quota_query(draw_round)
    drawn_counts = dict(
        db.session.query(StaffLuckyDrawEntry.prize_id, func.count(StaffLuckyDrawEntry.id))
        .filter_by(round_id=draw_round.id)
        .group_by(StaffLuckyDrawEntry.prize_id)
        .all()
    )
    prizes_remaining = sum(
        max(prize.quantity - drawn_counts.get(prize.id, 0), 0)
        for prize in draw_round.prizes
    )
    return render_template(
        'staff/lucky_draw_admin_winners.html',
        draw_round=draw_round,
        winners=winners,
        drawn_people_count=drawn_people_count,
        eligible_people_count=eligible_people_count,
        drawn_people_percentage=drawn_people_percentage,
        employees_remaining_quota=employees_remaining_quota,
        prizes_remaining=prizes_remaining,
        remaining_quota_slots=sum(row['remaining_quota'] for row in employees_remaining_quota),
        can_draw_remaining=bool(employees_remaining_quota) and prizes_remaining > 0,
        batch_draw_count=min(
            sum(row['remaining_quota'] for row in employees_remaining_quota),
            prizes_remaining,
        ),
    )


@staff.route('/lucky-draw/admin/<int:round_id>/winners/<int:entry_id>/delete', methods=['POST'])
@login_required
@lucky_draw_admin_permission.require()
def lucky_draw_admin_winner_delete(round_id, entry_id):
    draw_entry = StaffLuckyDrawEntry.query.filter_by(
        id=entry_id,
        round_id=round_id,
    ).first_or_404()
    db.session.delete(draw_entry)
    db.session.commit()
    flash('ลบผลการจับรางวัลเรียบร้อยแล้ว', 'success')
    return redirect(url_for('staff.lucky_draw_admin_winners', round_id=round_id))


@staff.route('/lucky-draw/admin/<int:round_id>/winners/draw-next', methods=['POST'])
@login_required
@lucky_draw_admin_permission.require()
def lucky_draw_admin_draw_next(round_id):
    draw_round = StaffLuckyDrawRound.query.filter_by(id=round_id).with_for_update().first_or_404()

    def draw_next_response():
        if request.headers.get('HX-Request') == 'true':
            response = make_response('', 200)
            response.headers['HX-Refresh'] = 'true'
            return response
        return redirect(url_for('staff.lucky_draw_admin_winners', round_id=draw_round.id))

    employees_remaining_quota = _lucky_draw_staff_remaining_quota_query(draw_round)
    quota_slots = [
        row['account']
        for row in employees_remaining_quota
        for _ in range(row['remaining_quota'])
    ]
    if not quota_slots:
        flash('บุคลากรที่มีสิทธิ์ใช้โควตาครบแล้ว', 'warning')
        return draw_next_response()

    drawn_counts = dict(
        db.session.query(StaffLuckyDrawEntry.prize_id, func.count(StaffLuckyDrawEntry.id))
        .filter_by(round_id=draw_round.id)
        .group_by(StaffLuckyDrawEntry.prize_id)
        .all()
    )
    available_prizes = [
        (prize, prize.quantity - drawn_counts.get(prize.id, 0))
        for prize in draw_round.prizes
        if prize.quantity - drawn_counts.get(prize.id, 0) > 0
    ]
    prizes_remaining = sum(remaining for _prize, remaining in available_prizes)
    if prizes_remaining == 0:
        flash('รางวัลในรอบนี้ถูกจับครบแล้ว', 'warning')
        return draw_next_response()

    now_local = datetime.now(tz)
    draw_entries = []
    draw_count = min(len(quota_slots), prizes_remaining)
    for winner in random.sample(quota_slots, draw_count):
        prize = _choose_lucky_draw_prize(draw_round, available_prizes, winner, now_local.date())
        draw_entries.append(StaffLuckyDrawEntry(
            round_id=draw_round.id,
            prize_id=prize.id,
            user_id=winner.id,
        ))
        for index, (available_prize, remaining) in enumerate(available_prizes):
            if available_prize.id == prize.id:
                if remaining == 1:
                    available_prizes.pop(index)
                else:
                    available_prizes[index] = (available_prize, remaining - 1)
                break
    db.session.add_all(draw_entries)
    db.session.commit()

    notification_failures = 0
    if draw_round.notify_participants_by_line:
        notification_failures = sum(
            _notify_lucky_draw_winner(draw_round, draw_entry) is not None
            for draw_entry in draw_entries
        )
    if notification_failures:
        flash(f'ส่ง LINE แจ้งผู้ได้รับรางวัลไม่สำเร็จ {notification_failures} คน', 'warning')
    skipped_count = len(quota_slots) - len(draw_entries)
    winner_count = len({draw_entry.user_id for draw_entry in draw_entries})
    success_message = f'สุ่มจับรางวัล {len(draw_entries)} รางวัล ให้บุคลากร {winner_count} คนเรียบร้อยแล้ว'
    if skipped_count:
        success_message += f' เหลือโควตาจับรางวัล {skipped_count} ครั้งที่ไม่ได้ใช้ เนื่องจากรางวัลไม่เพียงพอ'
    flash(success_message, 'success')
    return draw_next_response()


@staff.route('/lucky-draw/admin/<int:round_id>/preview')
@login_required
@lucky_draw_admin_permission.require()
def lucky_draw_admin_preview(round_id):
    draw_round = StaffLuckyDrawRound.query.get_or_404(round_id)
    drawn_counts = dict(
        db.session.query(StaffLuckyDrawEntry.prize_id, func.count(StaffLuckyDrawEntry.id))
        .filter_by(round_id=draw_round.id)
        .group_by(StaffLuckyDrawEntry.prize_id)
        .all()
    )
    available_prizes = [
        (prize, prize.quantity - drawn_counts.get(prize.id, 0))
        for prize in draw_round.prizes
        if prize.quantity - drawn_counts.get(prize.id, 0) > 0
    ]
    available_prizes.sort(key=lambda item: (item[0].value is not None, item[0].value or 0), reverse=True)
    return render_template(
        'staff/lucky_draw_preview.html',
        draw_round=draw_round,
        available_prizes=available_prizes,
        user_draw_count=0,
        admin_preview=True,
        remaining_seconds=(
            max(int((draw_round.end_at - datetime.now(tz).replace(tzinfo=None)).total_seconds()), 0)
            if draw_round.end_at else None
        ),
    )


@staff.route('/lucky-draw/<int:round_id>/draw/preview')
@login_required
def lucky_draw_preview(round_id):
    draw_round = StaffLuckyDrawRound.query.get_or_404(round_id)
    eligibility = StaffLuckyDrawEligibility.query.filter_by(
        round_id=draw_round.id,
        user_id=current_user.id,
        is_eligible=True,
    ).first()
    is_active_staff = StaffAccount.query.filter(
        StaffAccount.id == current_user.id,
        StaffAccount.personal_info.has(and_(*_active_staff_filters())),
    ).first() is not None
    now_local = datetime.now(tz).replace(tzinfo=None)
    if (
        eligibility is None
        or not is_active_staff
        or draw_round.status != 'open'
        or draw_round.start_at is None
        or draw_round.end_at is None
        or not (draw_round.start_at <= now_local <= draw_round.end_at)
    ):
        abort(403)

    user_draw_count = StaffLuckyDrawEntry.query.filter_by(
        round_id=draw_round.id, user_id=current_user.id,
    ).count()
    if user_draw_count >= draw_round.max_prizes_per_person:
        flash('คุณจับรางวัลครบจำนวนที่กำหนดแล้ว', 'warning')
        return redirect(url_for('staff.lucky_draw'))

    drawn_counts = dict(
        db.session.query(StaffLuckyDrawEntry.prize_id, func.count(StaffLuckyDrawEntry.id))
        .filter_by(round_id=draw_round.id)
        .group_by(StaffLuckyDrawEntry.prize_id)
        .all()
    )
    available_prizes = [
        (prize, prize.quantity - drawn_counts.get(prize.id, 0))
        for prize in draw_round.prizes
        if prize.quantity - drawn_counts.get(prize.id, 0) > 0
    ]
    available_prizes.sort(key=lambda item: (item[0].value is not None, item[0].value or 0), reverse=True)
    if not available_prizes:
        flash('รางวัลในรอบนี้ถูกจับครบแล้ว', 'warning')
        return redirect(url_for('staff.lucky_draw'))
    return render_template(
        'staff/lucky_draw_preview.html',
        draw_round=draw_round,
        available_prizes=available_prizes,
        user_draw_count=user_draw_count,
        admin_preview=False,
        remaining_seconds=max(int((draw_round.end_at - now_local).total_seconds()), 0),
    )


@staff.route('/lucky-draw/<int:round_id>/draw/start')
@login_required
def lucky_draw_draw_start(round_id):
    draw_round = StaffLuckyDrawRound.query.get_or_404(round_id)
    eligibility = StaffLuckyDrawEligibility.query.filter_by(
        round_id=draw_round.id,
        user_id=current_user.id,
        is_eligible=True,
    ).first()
    is_active_staff = StaffAccount.query.filter(
        StaffAccount.id == current_user.id,
        StaffAccount.personal_info.has(and_(*_active_staff_filters())),
    ).first() is not None
    now_local = datetime.now(tz).replace(tzinfo=None)
    if (
        eligibility is None
        or not is_active_staff
        or draw_round.status != 'open'
        or draw_round.start_at is None
        or draw_round.end_at is None
        or not (draw_round.start_at <= now_local <= draw_round.end_at)
    ):
        abort(403)

    user_draw_count = StaffLuckyDrawEntry.query.filter_by(
        round_id=draw_round.id, user_id=current_user.id,
    ).count()
    if user_draw_count >= draw_round.max_prizes_per_person:
        flash('คุณจับรางวัลครบจำนวนที่กำหนดแล้ว', 'warning')
        return redirect(url_for('staff.lucky_draw'))
    drawn_counts = dict(
        db.session.query(StaffLuckyDrawEntry.prize_id, func.count(StaffLuckyDrawEntry.id))
        .filter_by(round_id=draw_round.id)
        .group_by(StaffLuckyDrawEntry.prize_id)
        .all()
    )
    available_prizes = [
        (prize, prize.quantity - drawn_counts.get(prize.id, 0))
        for prize in draw_round.prizes
        if prize.quantity - drawn_counts.get(prize.id, 0) > 0
    ]
    available_prizes.sort(key=lambda item: (item[0].value is not None, item[0].value or 0), reverse=True)
    if not available_prizes:
        flash('รางวัลในรอบนี้ถูกจับครบแล้ว', 'warning')
        return redirect(url_for('staff.lucky_draw'))
    return render_template(
        'staff/lucky_draw_draw.html',
        draw_round=draw_round,
        available_prizes=available_prizes,
        available_prize_names=[prize.name for prize, _remaining in available_prizes],
        user_draw_count=user_draw_count,
    )


@staff.route('/lucky-draw/<int:round_id>/draw', methods=['POST'])
@login_required
def lucky_draw_draw(round_id):
    draw_round = StaffLuckyDrawRound.query.filter_by(id=round_id).with_for_update().first_or_404()
    ajax_draw = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    def draw_error(message, status_code):
        if ajax_draw:
            return jsonify(success=False, message=message), status_code
        flash(message, 'danger' if status_code == 403 else 'warning')
        return redirect(url_for('staff.lucky_draw'))

    now_local = datetime.now(tz).replace(tzinfo=None)
    eligibility = StaffLuckyDrawEligibility.query.filter_by(
        round_id=draw_round.id,
        user_id=current_user.id,
        is_eligible=True,
    ).first()
    is_active_staff = StaffAccount.query.filter(
        StaffAccount.id == current_user.id,
        StaffAccount.personal_info.has(and_(*_active_staff_filters())),
    ).first() is not None
    if (
        draw_round.status != 'open'
        or draw_round.start_at is None
        or draw_round.end_at is None
        or not (draw_round.start_at <= now_local <= draw_round.end_at)
        or eligibility is None
        or not is_active_staff
    ):
        return draw_error('คุณไม่มีสิทธิ์จับรางวัลในรอบนี้ หรือรอบไม่ได้เปิดอยู่ในขณะนี้', 403)

    user_draw_count = StaffLuckyDrawEntry.query.filter_by(
        round_id=draw_round.id, user_id=current_user.id,
    ).count()
    if user_draw_count >= draw_round.max_prizes_per_person:
        return draw_error('คุณจับรางวัลครบจำนวนที่กำหนดแล้ว', 409)

    drawn_counts = dict(
        db.session.query(StaffLuckyDrawEntry.prize_id, func.count(StaffLuckyDrawEntry.id))
        .filter_by(round_id=draw_round.id)
        .group_by(StaffLuckyDrawEntry.prize_id)
        .all()
    )
    available_prizes = [
        (prize, prize.quantity - drawn_counts.get(prize.id, 0))
        for prize in draw_round.prizes
        if prize.quantity - drawn_counts.get(prize.id, 0) > 0
    ]
    if not available_prizes:
        return draw_error('รางวัลในรอบนี้ถูกจับครบแล้ว', 409)

    prize = _choose_lucky_draw_prize(draw_round, available_prizes, current_user, now_local.date())
    draw_entry = StaffLuckyDrawEntry(
        round_id=draw_round.id,
        prize_id=prize.id,
        user_id=current_user.id,
    )
    db.session.add(draw_entry)
    db.session.commit()
    if ajax_draw:
        viewed_result_ids = session.get('lucky_draw_viewed_result_ids', [])
        session['lucky_draw_viewed_result_ids'] = (viewed_result_ids + [draw_entry.id])[-100:]
    notification_warning = (
        _notify_lucky_draw_winner(draw_round, draw_entry)
        if draw_round.notify_participants_by_line else None
    )
    if ajax_draw:
        return jsonify(
            success=True,
            prize_id=prize.id,
            prize_name=prize.name,
            prize_value=(f'{prize.value:,.2f}' if prize.value is not None else None),
            user_draw_count=user_draw_count + 1,
            can_draw_again=(
                user_draw_count + 1 < draw_round.max_prizes_per_person
                and sum(remaining for _available_prize, remaining in available_prizes) > 1
            ),
            result_url=url_for(
                'staff.lucky_draw_result',
                round_id=draw_round.id,
                entry_id=draw_entry.id,
            ),
            notification_warning=notification_warning,
        )
    if notification_warning:
        flash(notification_warning, 'warning')
    return redirect(url_for(
        'staff.lucky_draw_result',
        round_id=draw_round.id,
        entry_id=draw_entry.id,
    ))


@staff.route('/lucky-draw/<int:round_id>/result/<int:entry_id>')
@login_required
def lucky_draw_result(round_id, entry_id):
    draw_entry = StaffLuckyDrawEntry.query.filter_by(
        id=entry_id,
        round_id=round_id,
        user_id=current_user.id,
    ).first_or_404()
    draw_round = draw_entry.round
    now_local = datetime.now(tz).replace(tzinfo=None)
    user_draw_count = StaffLuckyDrawEntry.query.filter_by(
        round_id=draw_round.id,
        user_id=current_user.id,
    ).count()
    eligibility = StaffLuckyDrawEligibility.query.filter_by(
        round_id=draw_round.id,
        user_id=current_user.id,
        is_eligible=True,
    ).first()
    is_active_staff = StaffAccount.query.filter(
        StaffAccount.id == current_user.id,
        StaffAccount.personal_info.has(and_(*_active_staff_filters())),
    ).first() is not None
    drawn_counts = dict(
        db.session.query(StaffLuckyDrawEntry.prize_id, func.count(StaffLuckyDrawEntry.id))
        .filter_by(round_id=draw_round.id)
        .group_by(StaffLuckyDrawEntry.prize_id)
        .all()
    )
    prizes_remaining = sum(
        max(prize.quantity - drawn_counts.get(prize.id, 0), 0)
        for prize in draw_round.prizes
    )
    can_draw_again = (
        user_draw_count < draw_round.max_prizes_per_person
        and prizes_remaining > 0
        and eligibility is not None
        and is_active_staff
        and draw_round.status == 'open'
        and draw_round.start_at is not None
        and draw_round.end_at is not None
        and draw_round.start_at <= now_local <= draw_round.end_at
    )
    viewed_result_ids = session.get('lucky_draw_viewed_result_ids', [])
    replay_animation = draw_entry.id not in viewed_result_ids
    if replay_animation:
        session['lucky_draw_viewed_result_ids'] = (viewed_result_ids + [draw_entry.id])[-100:]
    return render_template(
        'staff/lucky_draw_result.html',
        draw_round=draw_round,
        draw_entry=draw_entry,
        prize_names=[prize.name for prize in draw_round.prizes],
        user_draw_count=user_draw_count,
        replay_animation=replay_animation,
        can_draw_again=can_draw_again,
    )


def _notify_lucky_draw_winner(draw_round, draw_entry):
    winner_account = draw_entry.user
    winner_line_id = winner_account.line_id if winner_account else None
    if not winner_line_id:
        return None

    if current_app.debug:
        current_app.logger.info(
            'Lucky Draw winner LINE notification suppressed in debug mode for round %s, entry %s',
            draw_round.id, draw_entry.id,
        )
        return None

    winner_name = (
        winner_account.personal_info.fullname
        if winner_account.personal_info else 'บุคลากร'
    )
    message_text = draw_round.line_message_template
    for placeholder, value in {
        '{round_name}': draw_round.name,
        '{winner}': winner_name,
        '{prize_name}': draw_entry.prize.name,
    }.items():
        message_text = message_text.replace(placeholder, value)
    message = TextSendMessage(
        text=message_text
    )
    try:
        line_bot_api.push_message(to=winner_line_id, messages=message)
    except Exception:
        current_app.logger.exception(
            'Lucky Draw winner LINE notification failed for round %s, entry %s',
            draw_round.id, draw_entry.id,
        )
        return 'ส่ง LINE แจ้งผู้ได้รับรางวัลไม่สำเร็จ'
    return None


def _choose_lucky_draw_prize(draw_round, available_prizes, staff_account, draw_date):
    prize_weights = [remaining for _prize, remaining in available_prizes]
    if draw_round.draw_mechanism == 'medal_weighted':
        medal_count = len(get_home_attendance_badges(staff_account, draw_date))
        available_values = sorted({
            (prize.value is not None, prize.value or 0)
            for prize, _remaining in available_prizes
        })
        value_rank = {value: rank for rank, value in enumerate(available_values)}
        prize_weights = [
            remaining * (1 + medal_count * value_rank[(prize.value is not None, prize.value or 0)])
            for prize, remaining in available_prizes
        ]
    prize, _remaining_quantity = random.choices(
        available_prizes,
        weights=prize_weights,
        k=1,
    )[0]
    return prize


@staff.route('/lucky-draw/admin', methods=['GET', 'POST'])
@login_required
@lucky_draw_admin_permission.require()
def lucky_draw_admin():
    form = StaffLuckyDrawRoundForm()
    editing_round = None
    if request.method == 'POST' and request.form.get('action') in ('create_round', 'edit_round'):
        action = request.form.get('action')
        if action == 'edit_round':
            editing_round = StaffLuckyDrawRound.query.get_or_404(request.form.get('round_id', type=int))
        if form.validate_on_submit():
            try:
                start_at, end_at = _parse_lucky_draw_window(form.start_at.data, form.end_at.data)
            except ValueError as exc:
                flash(str(exc), 'danger')
                start_at = end_at = None
            else:
                if action == 'edit_round':
                    editing_round.name = form.name.data.strip()
                    editing_round.start_at = start_at
                    editing_round.end_at = end_at
                    db.session.commit()
                    flash('บันทึกการแก้ไขรอบ Lucky Draw เรียบร้อยแล้ว', 'success')
                    return redirect(url_for('staff.lucky_draw_admin'))
                draw_round = StaffLuckyDrawRound(
                    name=form.name.data.strip(),
                    start_at=start_at,
                    end_at=end_at,
                    created_by_id=current_user.id,
                )
                db.session.add(draw_round)
                db.session.commit()
                flash('สร้างรอบ Lucky Draw เรียบร้อยแล้ว', 'success')
                return redirect(url_for('staff.lucky_draw_admin_round', round_id=draw_round.id))
        else:
            if action == 'create_round':
                flash('กรุณาตรวจสอบชื่อรอบและวันเวลาอีกครั้ง', 'danger')
            else:
                flash('กรุณาตรวจสอบข้อมูลรอบอีกครั้ง', 'danger')

    elif request.method == 'POST' and request.form.get('action') not in (None, 'create_round', 'edit_round'):
        abort(400)

    edit_round_id = request.args.get('edit_round', type=int)
    if editing_round is None and edit_round_id is not None:
        editing_round = StaffLuckyDrawRound.query.get_or_404(edit_round_id)

    rounds = StaffLuckyDrawRound.query.order_by(StaffLuckyDrawRound.created_at.desc()).all()
    return render_template('staff/lucky_draw_admin.html', form=form, rounds=rounds, editing_round=editing_round)


def _parse_lucky_draw_window(start_value, end_value):
    start_value = (start_value or '').strip()
    end_value = (end_value or '').strip()
    if bool(start_value) != bool(end_value):
        raise ValueError('กรุณาระบุวันและเวลาเริ่มต้นและสิ้นสุดให้ครบทั้งคู่')
    if not start_value:
        return None, None
    try:
        start_at = datetime.strptime(start_value, '%Y-%m-%dT%H:%M')
        end_at = datetime.strptime(end_value, '%Y-%m-%dT%H:%M')
    except ValueError:
        raise ValueError('รูปแบบวันและเวลาไม่ถูกต้อง')
    if end_at <= start_at:
        raise ValueError('วันและเวลาสิ้นสุดต้องอยู่หลังวันและเวลาเริ่มต้น')
    return start_at, end_at


@staff.route('/lucky-draw/admin/<int:round_id>', methods=['GET', 'POST'])
@login_required
@lucky_draw_admin_permission.require()
def lucky_draw_admin_round(round_id):
    draw_round = StaffLuckyDrawRound.query.get_or_404(round_id)
    edit_prize_id = request.args.get('edit_prize', type=int)
    editing_prize = None
    if edit_prize_id is not None:
        editing_prize = StaffLuckyDrawPrize.query.filter_by(
            id=edit_prize_id, round_id=draw_round.id,
        ).first_or_404()
    prize_form = StaffLuckyDrawPrizeForm(obj=editing_prize)
    status_form = StaffLuckyDrawStatusForm(status=draw_round.status)
    settings_form = StaffLuckyDrawSettingsForm(
        max_prizes_per_person=draw_round.max_prizes_per_person,
        draw_mechanism=draw_round.draw_mechanism,
        notify_participants_by_line=draw_round.notify_participants_by_line,
        line_message_template=draw_round.line_message_template,
    )
    instruction_form = StaffLuckyDrawInstructionForm(
        participant_instruction=draw_round.participant_instruction,
    )

    active_accounts = (
        StaffAccount.query.join(StaffPersonalInfo)
        .filter(*_active_staff_filters())
        .order_by(StaffPersonalInfo.th_firstname, StaffPersonalInfo.en_firstname)
        .all()
    )
    eligibility_by_user = {row.user_id: row for row in draw_round.eligibility}
    draw_user_ids = {entry.user_id for entry in draw_round.draws}
    for account in active_accounts:
        if account.id not in eligibility_by_user:
            row = StaffLuckyDrawEligibility(round_id=draw_round.id, user_id=account.id, is_eligible=True)
            db.session.add(row)
            eligibility_by_user[account.id] = row
    if db.session.new:
        db.session.commit()

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'set_eligibility':
            selected_ids = {int(value) for value in request.form.getlist('eligible_user_ids') if value.isdigit()}
            active_account_ids = {account.id for account in active_accounts}
            for account in active_accounts:
                row = eligibility_by_user[account.id]
                row.is_eligible = account.id in selected_ids or account.id in draw_user_ids
            inactive_rows = [
                row for row in draw_round.eligibility
                if row.user_id not in active_account_ids
            ]
            for row in inactive_rows:
                row.is_eligible = False
            db.session.commit()
            flash('อัปเดตรายชื่อผู้มีสิทธิ์เรียบร้อยแล้ว', 'success')
            return redirect(url_for('staff.lucky_draw_admin_round', round_id=draw_round.id))
        if action == 'set_instruction':
            if instruction_form.validate_on_submit():
                draw_round.participant_instruction = instruction_form.participant_instruction.data or ''
                db.session.commit()
                flash('บันทึกคำแนะนำสำหรับผู้เข้าร่วมเรียบร้อยแล้ว', 'success')
                return redirect(url_for('staff.lucky_draw_admin_round', round_id=draw_round.id))
            flash('กรุณาตรวจสอบคำแนะนำสำหรับผู้เข้าร่วม', 'danger')
        elif action == 'set_settings':
            settings_form.max_prizes_per_person.data = request.form.get('max_prizes_per_person', type=int)
            settings_form.draw_mechanism.data = request.form.get('draw_mechanism', 'random')
            settings_form.notify_participants_by_line.data = request.form.get('notify_participants_by_line') == 'y'
            settings_form.line_message_template.data = request.form.get('line_message_template', '').strip()
            if settings_form.validate_on_submit():
                draw_round.max_prizes_per_person = settings_form.max_prizes_per_person.data
                draw_round.draw_mechanism = settings_form.draw_mechanism.data
                draw_round.notify_participants_by_line = settings_form.notify_participants_by_line.data
                draw_round.line_message_template = settings_form.line_message_template.data
                db.session.commit()
                flash('บันทึกการตั้งค่า Lucky Draw เรียบร้อยแล้ว', 'success')
                return redirect(url_for('staff.lucky_draw_admin_round', round_id=draw_round.id))
            flash('กรุณาตรวจสอบการตั้งค่าการจับรางวัลและข้อความ LINE', 'danger')
        elif action in ('add_prize', 'edit_prize'):
            if action == 'edit_prize':
                prize_id = request.form.get('prize_id', type=int)
                prize = StaffLuckyDrawPrize.query.filter_by(
                    id=prize_id, round_id=draw_round.id,
                ).first_or_404()
                editing_prize = prize
            else:
                prize = StaffLuckyDrawPrize(round_id=draw_round.id)
            if prize_form.validate_on_submit():
                prize.name = prize_form.name.data.strip()
                prize.value = prize_form.value.data
                prize.image_url = prize_form.image_url.data.strip() or None
                prize.quantity = prize_form.quantity.data
                if action == 'add_prize':
                    db.session.add(prize)
                db.session.commit()
                flash('บันทึกรางวัลเรียบร้อยแล้ว' if action == 'edit_prize' else 'เพิ่มรางวัลเรียบร้อยแล้ว', 'success')
                return redirect(url_for('staff.lucky_draw_admin_round', round_id=draw_round.id))
        if action == 'set_status' and status_form.validate_on_submit():
            if status_form.status.data == 'open' and not draw_round.prizes:
                flash('เพิ่มรางวัลอย่างน้อยหนึ่งรายการก่อนเปิดรอบ', 'danger')
            else:
                draw_round.status = status_form.status.data
                db.session.commit()
                flash('อัปเดตสถานะรอบเรียบร้อยแล้ว', 'success')
                return redirect(url_for('staff.lucky_draw_admin_round', round_id=draw_round.id))
        elif action not in ('add_prize', 'edit_prize', 'set_status', 'set_settings', 'set_instruction'):
            abort(400)

    return render_template(
        'staff/lucky_draw_admin_round.html',
        draw_round=draw_round,
        prize_form=prize_form,
        status_form=status_form,
        settings_form=settings_form,
        instruction_form=instruction_form,
        active_accounts=active_accounts,
        eligibility_by_user=eligibility_by_user,
        draw_user_ids=draw_user_ids,
        editing_prize=editing_prize,
    )


def _staff_related_procurement_plan_filter(staff_id):
    return or_(
        ProcurementPlan.budget_proposer_id == staff_id,
        ProcurementPlan.operator_staff_id == staff_id,
        ProcurementPlan.committee_members.any(
            ProcurementPlanCommitteeMember.staff_id == staff_id
        ),
    )


@staff.route('/procurement-budget-tracking')
@login_required
def procurement_budget_tracking():
    current_fiscal_year = convert_to_fiscal_year(datetime.today()) + 543
    fiscal_year = request.args.get('fiscal_year', type=int) or current_fiscal_year
    related_plan_filter = _staff_related_procurement_plan_filter(current_user.id)
    available_years = [
        year for year, in ProcurementPlan.query.with_entities(ProcurementPlan.fiscal_year)
        .filter(related_plan_filter)
        .distinct()
        .order_by(ProcurementPlan.fiscal_year.desc())
        .all()
    ]
    if fiscal_year not in available_years:
        available_years.append(fiscal_year)
        available_years.sort(reverse=True)
    plans = ProcurementPlan.query.filter(
        ProcurementPlan.fiscal_year == fiscal_year,
        related_plan_filter,
    ).order_by(ProcurementPlan.id.asc()).all()
    committee_roles = {
        member.plan_id: member.role_label
        for member in ProcurementPlanCommitteeMember.query.filter(
            ProcurementPlanCommitteeMember.staff_id == current_user.id,
            ProcurementPlanCommitteeMember.plan_id.in_([plan.id for plan in plans]),
        ).all()
    } if plans else {}
    total_amount = sum((plan.amount or 0 for plan in plans), 0)
    return render_template(
        'staff/procurement_budget_tracking.html',
        fiscal_year=fiscal_year,
        available_years=available_years,
        plans=plans,
        total_amount=total_amount,
        committee_roles=committee_roles,
    )


@staff.route('/procurement-budget-tracking/plans/<int:plan_id>')
@login_required
def procurement_budget_plan_detail(plan_id):
    plan = ProcurementPlan.query.filter(
        ProcurementPlan.id == plan_id,
        _staff_related_procurement_plan_filter(current_user.id),
    ).first_or_404()
    fiscal_year = request.args.get('fiscal_year', type=int) or plan.fiscal_year
    from app.procurement.views import _procurement_plan_gantt_data
    is_committee_chairman = ProcurementPlanCommitteeMember.query.filter_by(
        plan_id=plan.id,
        staff_id=current_user.id,
        role='chairman',
    ).first() is not None
    return render_template(
        'staff/procurement_budget_plan_detail.html',
        plan=plan,
        active_page='plans',
        gantt_data=_procurement_plan_gantt_data(plan),
        can_create_plan_poll=is_committee_chairman,
        back_url=url_for('staff.procurement_budget_tracking', fiscal_year=fiscal_year),
    )


@staff.route('/employee-search')
@login_required
def employee_search():
    search_term = (request.args.get('q') or '').strip()
    selected_org_id = request.args.get('org_id', type=int)
    all_orgs = Org.query.order_by(Org.id.asc()).all()
    children_by_parent = {}
    for org in all_orgs:
        if org.parent_id is not None:
            children_by_parent.setdefault(org.parent_id, []).append(org.id)

    def organization_tree_ids(root_id):
        org_ids = []
        pending_org_ids = [root_id]
        while pending_org_ids:
            org_id = pending_org_ids.pop()
            if org_id in org_ids:
                continue
            org_ids.append(org_id)
            pending_org_ids.extend(children_by_parent.get(org_id, []))
        return org_ids

    active_org_ids = {
        org_id for (org_id,) in StaffPersonalInfo.query.with_entities(StaffPersonalInfo.org_id)
        .filter(*_active_staff_filters())
        .distinct()
        .all()
        if org_id is not None
    }
    def build_organization_node(org_id):
        children = [
            child for child_id in children_by_parent.get(org_id, [])
            if (child := build_organization_node(child_id)) is not None
        ]
        if org_id not in active_org_ids and not children:
            return None
        return {'org': next(org for org in all_orgs if org.id == org_id), 'children': children}

    organization_menu = [
        node for org in all_orgs if org.parent_id is None
        if (node := build_organization_node(org.id)) is not None
    ]

    def flatten_organization_menu(nodes):
        result = []
        for node in nodes:
            result.append(node['org'])
            result.extend(flatten_organization_menu(node['children']))
        return result

    organizations = flatten_organization_menu(organization_menu)
    selected_org = next((org for org in organizations if org.id == selected_org_id), None)
    selected_org_ancestor_ids = set()
    if selected_org:
        parent_by_id = {org.id: org.parent_id for org in all_orgs}
        parent_id = selected_org.parent_id
        while parent_id is not None:
            selected_org_ancestor_ids.add(parent_id)
            parent_id = parent_by_id.get(parent_id)
    employees = []

    if selected_org:
        org_ids = organization_tree_ids(selected_org.id)
    else:
        org_ids = []

    if search_term or selected_org:
        filters = [*_active_staff_filters()]
        if org_ids:
            filters.append(StaffPersonalInfo.org_id.in_(org_ids))
        if search_term:
            pattern = f'%{search_term}%'
            matching_org_ids = set()
            for org in all_orgs:
                if (
                    (org.name and search_term.casefold() in org.name.casefold())
                    or (org.en_name and search_term.casefold() in org.en_name.casefold())
                ):
                    matching_org_ids.update(organization_tree_ids(org.id))

            search_conditions = [
                StaffPersonalInfo.th_firstname.ilike(pattern),
                StaffPersonalInfo.th_lastname.ilike(pattern),
                StaffPersonalInfo.en_firstname.ilike(pattern),
                StaffPersonalInfo.en_lastname.ilike(pattern),
                Org.name.ilike(pattern),
                Org.en_name.ilike(pattern),
            ]
            if matching_org_ids:
                search_conditions.append(StaffPersonalInfo.org_id.in_(matching_org_ids))
            filters.append(or_(*search_conditions))
        employee_query = (
            StaffPersonalInfo.query
            .outerjoin(StaffAccount, StaffPersonalInfo.id == StaffAccount.personal_id)
            .outerjoin(Org, StaffPersonalInfo.org_id == Org.id)
            .filter(*filters)
            .order_by(
                StaffPersonalInfo.th_firstname.asc(),
                StaffPersonalInfo.en_firstname.asc(),
            )
        )
        if not selected_org:
            employee_query = employee_query.limit(60)
        employees = employee_query.all()

    template = 'staff/employee_search_results.html' if request.headers.get('HX-Request') else 'staff/employee_search.html'
    return render_template(
        template,
        employees=employees,
        search_term=search_term,
        organization_menu=organization_menu,
        selected_org=selected_org,
        selected_org_ancestor_ids=selected_org_ancestor_ids,
    )


@staff.route('/person/<int:account_id>')
@login_required
def show_person_info(account_id=None):
    if account_id:
        account = StaffAccount.query.get(account_id)
        return render_template('staff/info.html', person=account)


@staff.route('/api/list/')
@staff.route('/api/list/<int:account_id>')
def get_staff(account_id=None):
    data = []
    if not account_id:
        accounts = StaffAccount.query.all()
        for account in accounts:
            data.append({
                'email': account.email,
                'firstname': account.personal_info.en_firstname,
                'lastname': account.personal_info.en_lastname,
            })
    else:
        account = StaffAccount.query.get(account_id)
        if account:
            data = [{
                'email': account.email,
                'firstname': account.personal_info.en_firstname,
                'lastname': account.personal_info.en_lastname,
            }]
        else:
            return jsonify(data), 401
    return jsonify(data), 200


@staff.route('/set_password', methods=['GET', 'POST'])
def set_password():
    if request.method == 'POST':
        email = request.form.get('email', None)
        return email
    return render_template('staff/set_password.html')


@staff.route('/leave/info')
@login_required
def show_leave_info():
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    Quota = namedtuple('quota', ['id', 'limit', 'can_request'])
    cum_days = defaultdict(float)
    quota_days = defaultdict(float)
    pending_days = defaultdict(float)
    for quota in current_user.personal_info.employment.quota:
        this_year_quota = StaffLeaveUsedQuota.query.filter_by(staff=current_user, fiscal_year=END_FISCAL_DATE.year,
                                                              leave_type_id=quota.leave_type_id).first()
        if this_year_quota:
            quota_limit = this_year_quota.quota_days
            used_quota = this_year_quota.used_days
            pending_day = this_year_quota.pending_days
        else:
            quota_limit = calculate_leave_quota_limit(current_user.id, quota.id, datetime.today())
            used_quota = current_user.personal_info.get_total_leaves(quota.id,
                                                                     tz.localize(START_FISCAL_DATE),
                                                                     tz.localize(END_FISCAL_DATE))
            pending_day = current_user.personal_info.get_total_pending_leaves_request \
                (quota.id, tz.localize(START_FISCAL_DATE), tz.localize(END_FISCAL_DATE))
        can_request = quota.leave_type.requester_self_added
        quota_days[quota.leave_type.type_] = Quota(quota.id, quota_limit, can_request)

        leave_type = str(quota.leave_type)
        cum_days[leave_type] = used_quota
        pending_days[leave_type] = pending_day

    is_approver = StaffLeaveApprover.query.filter_by(approver_account_id=current_user.id).first()
    approvers = StaffLeaveApprover.query.filter_by(requester=current_user, is_active=True).all()
    return render_template('staff/leave_info.html',
                           line_profile=session.get('line_profile'),
                           cum_days=cum_days,
                           pending_days=pending_days,
                           quota_days=quota_days,
                           is_approver=is_approver, approvers=approvers)


@staff.route('/leave/request/quota/<int:quota_id>', methods=['GET', 'POST'])
@login_required
def request_for_leave(quota_id=None):
    if request.method == 'POST':
        form = request.form
        if quota_id:
            quota = StaffLeaveQuota.query.get(quota_id)
            if quota:
                start_t = "08:30"
                end_t = "16:30"
                start_d, end_d = form.get('dates').split(' - ')
                start_dt = '{} {}'.format(start_d, start_t)
                end_dt = '{} {}'.format(end_d, end_t)
                start_datetime = datetime.strptime(start_dt, '%d/%m/%Y %H:%M')
                end_datetime = datetime.strptime(end_dt, '%d/%m/%Y %H:%M')
                START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(start_datetime)
                if StaffLeaveRequest.query.filter(and_(StaffLeaveRequest.staff_account_id == current_user.id,
                                                       StaffLeaveRequest.start_datetime == start_datetime,
                                                       StaffLeaveRequest.quota == quota,
                                                       StaffLeaveRequest.cancelled_at == None)).first():
                    flash('ท่านได้มีการขอลาในวันดังกล่าวแล้ว')
                    resp = make_response()
                    resp.headers['HX-Redirect'] = request.referrer
                    return resp
                else:
                    req = StaffLeaveRequest(
                        start_datetime=tz.localize(start_datetime),
                        end_datetime=tz.localize(end_datetime),
                        created_at=tz.localize(datetime.today())
                    )
                    if form.get('traveldates'):
                        start_travel_dt, end_travel_dt = form.get('traveldates').split(' - ')
                        start_travel_datetime = datetime.strptime(start_travel_dt, '%d/%m/%Y')
                        end_travel_datetime = datetime.strptime(end_travel_dt, '%d/%m/%Y')
                        req.start_travel_datetime = tz.localize(start_travel_datetime)
                        req.end_travel_datetime = tz.localize(end_travel_datetime)
                    upload_file = request.files.get('document')
                    after_hour = True if form.getlist("after_hour") else False
                    if upload_file:
                        upload_file_name = secure_filename(upload_file.filename)
                        upload_file.save(upload_file_name)
                        file_drive = drive.CreateFile({'title': upload_file_name})
                        file_drive.SetContentFile(upload_file_name)
                        file_drive.Upload()
                        permission = file_drive.InsertPermission(
                            {'type': 'anyone', 'value': 'anyone', 'role': 'reader'})
                        upload_file_id = file_drive['id']
                    else:
                        upload_file_id = None
                    if start_datetime.date() <= END_FISCAL_DATE.date() < end_datetime.date():
                        flash('ไม่สามารถลาข้ามปีงบประมาณได้ กรุณาส่งคำร้องแยกกัน 2 ครั้ง โดยแยกตามปีงบประมาณ')
                        resp = make_response()
                        resp.headers['HX-Redirect'] = request.referrer
                        return resp
                    delta = start_datetime.date() - tz.localize(datetime.today()).date()
                    if delta.days > 0 and not quota.leave_type.request_in_advance:
                        flash('ไม่สามารถลาล่วงหน้าได้ กรุณาลองใหม่')
                        resp = make_response()
                        resp.headers['HX-Redirect'] = request.referrer
                        return resp
                        # retrieve cum periods
                    if delta.days <= 0 and quota.leave_type.request_in_advance:
                        flash('ไม่สามารถลาพักผ่อน/ลากิจย้อนหลังได้')
                        resp = make_response()
                        resp.headers['HX-Redirect'] = request.referrer
                        return resp
                    used_quota = current_user.personal_info \
                        .get_total_leaves(quota.id,
                                          tz.localize(START_FISCAL_DATE),
                                          tz.localize(END_FISCAL_DATE))
                    pending_days = current_user.personal_info \
                        .get_total_pending_leaves_request(quota.id,
                                                          tz.localize(START_FISCAL_DATE),
                                                          tz.localize(END_FISCAL_DATE))
                    req_duration = get_weekdays(req)
                    holidays = Holidays.query.filter(and_(Holidays.holiday_date >= start_datetime.date(),
                                                          Holidays.holiday_date <= end_datetime.date())).all()
                    req_duration = req_duration - len(holidays)
                    delta = current_user.personal_info.get_employ_period()
                    if req_duration == 0:
                        flash('วันลาตรงกับวันหยุด')
                        resp = make_response()
                        resp.headers['HX-Redirect'] = request.referrer
                        return resp
                    if quota.max_per_leave:
                        if req_duration > quota.max_per_leave and upload_file_id is None:
                            flash('ไม่สามารถลาป่วยเกินสามวันได้โดยไม่มีใบรับรองแพทย์ประกอบ', 'danger')
                            resp = make_response()
                            resp.headers['HX-Redirect'] = request.referrer
                            return resp
                        else:
                            if delta.years > 0:
                                quota_limit = quota.max_per_year
                                print('quota from max')
                            else:
                                quota_limit = quota.first_year
                                print('quota from first year')
                    else:
                        quota_limit = calculate_leave_quota_limit(current_user.id, quota.id, start_datetime)
                        print('quota from limit', quota.leave_type)
                    req.quota = quota
                    req.staff = current_user
                    req.reason = form.get('reason')
                    req.country = form.get('country')
                    req.contact_address = form.get('contact_addr')
                    req.contact_phone = form.get('contact_phone')
                    req.total_leave_days = req_duration
                    req.upload_file_url = upload_file_id
                    req.after_hour = after_hour
                    print(used_quota, pending_days, req_duration, quota_limit)
                    if used_quota + pending_days + req_duration <= quota_limit:
                        if form.getlist('notified_by_line'):
                            req.notify_to_line = True
                        db.session.add(req)
                        db.session.commit()
                        mails = []
                        start_datetime = tz.localize(start_datetime)
                        end_datetime = tz.localize(end_datetime)
                        req_title = u'แจ้งการขออนุมัติ' + req.quota.leave_type.type_
                        req_msg = u'{} ขออนุมัติ{} ระหว่างวันที่ {} ถึงวันที่ {}\nคลิกที่ Link เพื่อดูรายละเอียดเพิ่มเติม {} ' \
                                  u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'. \
                            format(current_user.personal_info.fullname, req.quota.leave_type.type_,
                                   start_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                                   end_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                                   url_for("staff.pending_leave_approval", req_id=req.id
                                           , _external=True, _scheme='https'))
                        for approver in StaffLeaveApprover.query.filter_by(staff_account_id=current_user.id):
                            if approver.is_active:
                                if approver.notified_by_line and approver.account.line_id:
                                    if not current_app.debug:
                                        try:
                                            line_bot_api.push_message(to=approver.account.line_id,
                                                                      messages=TextSendMessage(text=req_msg))
                                        except LineBotApiError:
                                            flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
                                    else:
                                        print(req_msg, approver.account.id)
                                mails.append(approver.account.email + "@mahidol.ac.th")
                        if not current_app.debug:
                            send_mail(mails, req_title, req_msg)
                        is_used_quota = StaffLeaveUsedQuota.query.filter_by(leave_type_id=req.quota.leave_type_id,
                                                                            staff_account_id=req.staff_account_id,
                                                                            fiscal_year=END_FISCAL_DATE.year).first()
                        if is_used_quota:
                            is_used_quota.used_days += req_duration
                            is_used_quota.pending_days += req_duration
                            db.session.add(is_used_quota)
                            db.session.commit()
                            if not quota.max_per_leave:
                                next_used_quota = StaffLeaveUsedQuota.query.filter_by(
                                    leave_type_id=req.quota.leave_type_id,
                                    staff_account_id=req.staff_account_id,
                                    fiscal_year=END_FISCAL_DATE.year + 1).first()
                                if next_used_quota:
                                    next_quota_limit = calculate_leave_quota_limit(
                                        current_user.id, quota.id, END_FISCAL_DATE + timedelta(days=2))
                                    next_used_quota.quota_days = next_quota_limit
                                    db.session.add(next_used_quota)
                                    db.session.commit()
                        else:
                            new_used_quota = StaffLeaveUsedQuota(
                                leave_type_id=req.quota.leave_type_id,
                                staff_account_id=current_user.id,
                                fiscal_year=END_FISCAL_DATE.year,
                                used_days=used_quota + pending_days + req_duration,
                                pending_days=pending_days + req_duration,
                                quota_days=quota_limit
                            )
                            db.session.add(new_used_quota)
                            db.session.commit()
                        flash('ส่งคำขอของท่านเรียบร้อยแล้ว (The request has been sent.)', 'success')
                        resp = make_response()
                        resp.headers['HX-Redirect'] = url_for('staff.request_for_leave_info', quota_id=quota_id)
                        return resp
                    else:
                        flash('วันลาที่ต้องการลา เกินจำนวนวันลาคงเหลือ (The quota is exceeded.)', 'danger')
                        resp = make_response()
                        resp.headers['HX-Redirect'] = request.referrer
                        return resp
            else:
                flash('ไม่พบข้อมูลในระบบฐานข้อมูล (Leave quota not found)', 'danger')
                resp = make_response()
                resp.headers['HX-Redirect'] = request.referrer
                return resp
    else:
        quota = StaffLeaveQuota.query.get(quota_id)
        holidays = [h.tojson()['date'] for h in Holidays.query.all()]
        START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
        this_year_quota = StaffLeaveUsedQuota.query.filter_by(staff=current_user, fiscal_year=END_FISCAL_DATE.year,
                                                              leave_type_id=quota.leave_type_id).first()

        if this_year_quota:
            quota_limit = this_year_quota.quota_days
        else:
            quota_limit = calculate_leave_quota_limit(current_user.id, quota.id, datetime.today())

        used_quota = current_user.personal_info.get_total_leaves(quota.id, tz.localize(START_FISCAL_DATE),
                                                                 tz.localize(
                                                                     END_FISCAL_DATE)) if not this_year_quota else this_year_quota.used_days
        return render_template('staff/leave_request.html',
                               errors={},
                               quota=quota,
                               holidays=holidays,
                               used_quota=used_quota,
                               quota_limit=quota_limit, END_FISCAL_DATE=END_FISCAL_DATE.year)


@staff.route('/leave/request/quota/period/<int:quota_id>', methods=["POST", "GET"])
@login_required
def request_for_leave_period(quota_id=None):
    if request.method == 'POST':
        form = request.form
        if quota_id:
            quota = StaffLeaveQuota.query.get(quota_id)
            if quota:
                # retrieve cum periods
                start_t, end_t = form.get('times').split(' - ')
                start_d, end_d = form.get('dates').split(' - ')
                start_dt = '{} {}'.format(start_d, start_t)
                end_dt = '{} {}'.format(end_d, end_t)
                start_datetime = datetime.strptime(start_dt, '%d/%m/%Y %H:%M')
                end_datetime = datetime.strptime(end_dt, '%d/%m/%Y %H:%M')
                delta = start_datetime.date() - tz.localize(datetime.today()).date()
                if delta.days > 0 and not quota.leave_type.request_in_advance:
                    flash('ไม่สามารถลาล่วงหน้าได้ กรุณาลองใหม่')
                    return redirect(request.referrer)
                if delta.days <= 0 and quota.leave_type.request_in_advance:
                    flash('ไม่สามารถลาพักผ่อน/ลากิจย้อนหลังได้')
                    return redirect(request.referrer)
                START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(start_datetime)
                used_quota = current_user.personal_info.get_total_leaves(quota.id, tz.localize(START_FISCAL_DATE),
                                                                         tz.localize(END_FISCAL_DATE))
                pending_days = current_user.personal_info.get_total_pending_leaves_request \
                    (quota.id, tz.localize(START_FISCAL_DATE), tz.localize(END_FISCAL_DATE))
                if StaffLeaveRequest.query. \
                        filter_by(staff_account_id=current_user.id, start_datetime=start_datetime).first():
                    flash('ท่านได้มีการขอลาในวันดังกล่าวแล้ว')
                    return redirect(url_for('staff.request_for_leave_info', quota_id=quota_id))
                else:
                    req = StaffLeaveRequest(
                        start_datetime=tz.localize(start_datetime),
                        end_datetime=tz.localize(end_datetime),
                        created_at=tz.localize(datetime.today())
                    )
                    req_duration = get_weekdays(req)
                    if req_duration == 0:
                        flash('วันลาตรงกับเสาร์-อาทิตย์')
                        return redirect(request.referrer)
                    holidays = Holidays.query.filter(Holidays.holiday_date == start_datetime.date()).all()
                    req_duration = req_duration - len(holidays)
                    if req_duration <= 0:
                        flash('วันลาตรงกับวันหยุด')
                        return redirect(request.referrer)

                    quota_limit = calculate_leave_quota_limit(current_user.id, quota.id, start_datetime)
                    req.quota = quota
                    req.staff = current_user
                    req.reason = form.get('reason')
                    req.contact_address = form.get('contact_addr')
                    req.contact_phone = form.get('contact_phone')
                    req.total_leave_days = req_duration
                    if used_quota + pending_days + req_duration <= quota_limit:
                        if form.getlist('notified_by_line'):
                            req.notify_to_line = True
                        db.session.add(req)
                        db.session.commit()
                        mails = []
                        start_datetime = tz.localize(start_datetime)
                        end_datetime = tz.localize(end_datetime)
                        req_title = u'แจ้งการขออนุมัติ' + req.quota.leave_type.type_
                        req_msg = u'{} ขออนุมัติ{} ระหว่างวันที่ {} ถึงวันที่ {}\nคลิกที่ Link เพื่อดูรายละเอียดเพิ่มเติม {} ' \
                                  u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'. \
                            format(current_user.personal_info.fullname, req.quota.leave_type.type_,
                                   start_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                                   end_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                                   url_for("staff.pending_leave_approval", req_id=req.id
                                           , _external=True, _scheme='https'))
                        for approver in StaffLeaveApprover.query.filter_by(staff_account_id=current_user.id):
                            if approver.is_active:
                                if approver.notified_by_line and approver.account.line_id:
                                    if not current_app.debug:
                                        try:
                                            line_bot_api.push_message(to=approver.account.line_id,
                                                                      messages=TextSendMessage(text=req_msg))
                                        except LineBotApiError:
                                            flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
                                    else:
                                        print(req_msg, approver.account.id)
                                mails.append(approver.account.email + "@mahidol.ac.th")
                        if not current_app.debug:
                            send_mail(mails, req_title, req_msg)

                        _, END_FISCAL_DATE = get_fiscal_date(req.start_datetime)
                        is_used_quota = StaffLeaveUsedQuota.query.filter_by(leave_type_id=req.quota.leave_type_id,
                                                                            staff_account_id=req.staff_account_id,
                                                                            fiscal_year=END_FISCAL_DATE.year).first()
                        if is_used_quota:
                            is_used_quota.used_days += req_duration
                            is_used_quota.pending_days += req_duration
                            db.session.add(is_used_quota)
                            db.session.commit()
                            if not quota.max_per_leave:
                                next_used_quota = StaffLeaveUsedQuota.query.filter_by(
                                    leave_type_id=req.quota.leave_type_id,
                                    staff_account_id=req.staff_account_id,
                                    fiscal_year=END_FISCAL_DATE.year + 1).first()
                                if next_used_quota:
                                    next_quota_limit = calculate_leave_quota_limit(
                                        current_user.id, quota.id, END_FISCAL_DATE + timedelta(days=2))
                                    next_used_quota.quota_days = next_quota_limit
                                    db.session.add(next_used_quota)
                                    db.session.commit()
                        else:
                            new_used_quota = StaffLeaveUsedQuota(
                                leave_type_id=req.quota.leave_type_id,
                                staff_account_id=current_user.id,
                                fiscal_year=END_FISCAL_DATE.year,
                                used_days=used_quota + pending_days + req_duration,
                                pending_days=pending_days + req_duration,
                                quota_days=quota_limit
                            )
                            db.session.add(new_used_quota)
                            db.session.commit()
                        flash('ส่งคำขอของท่านเรียบร้อยแล้ว', 'success')
                        return redirect(url_for('staff.request_for_leave_info', quota_id=quota_id))
                    else:
                        flash('วันลาที่ต้องการลา เกินจำนวนวันลาคงเหลือ')
                        return redirect(request.referrer)
            else:
                return 'Error happened'
    else:
        quota = StaffLeaveQuota.query.get(quota_id)
        holidays = [h.tojson()['date'] for h in Holidays.query.all()]
        START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())

        this_year_quota = StaffLeaveUsedQuota.query.filter_by(staff=current_user, leave_type_id=quota.leave_type_id,
                                                              fiscal_year=END_FISCAL_DATE.year).first()
        if this_year_quota:
            quota_limit = this_year_quota.quota_days
        else:
            quota_limit = calculate_leave_quota_limit(current_user.id, quota.id, datetime.today())
        used_quota = current_user.personal_info.get_total_leaves(quota.id, tz.localize(START_FISCAL_DATE),
                                                                 tz.localize(
                                                                     END_FISCAL_DATE)) if not this_year_quota else this_year_quota.used_days
        return render_template('staff/leave_request_period.html', errors={}, quota=quota, holidays=holidays,
                               used_quota=used_quota, quota_limit=quota_limit)


@staff.route('/leave/request/info/<int:quota_id>')
@login_required
def request_for_leave_info(quota_id=None):
    quota = StaffLeaveQuota.query.get(quota_id)
    leaves = []
    fiscal_years = set()
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    for leave in current_user.leave_requests:
        if leave.start_datetime >= tz.localize(START_FISCAL_DATE) and leave.end_datetime <= tz.localize(
                END_FISCAL_DATE):
            if leave.quota.leave_type == quota.leave_type:
                leaves.append(leave)
        if leave.start_datetime.month in [10, 11, 12]:
            fiscal_years.add(leave.start_datetime.year + 1)
        else:
            fiscal_years.add(leave.start_datetime.year)
    approved_days = current_user.personal_info.get_total_leaves(quota.id, tz.localize(START_FISCAL_DATE),
                                                                tz.localize(END_FISCAL_DATE))
    quota_info = StaffLeaveUsedQuota.query.filter_by(
        leave_type_id=quota.leave_type_id,
        fiscal_year=END_FISCAL_DATE.year,
        staff=current_user).first()
    return render_template('staff/request_info.html', leaves=leaves, quota=quota, approved_days=approved_days,
                           fiscal_years=fiscal_years, quota_info=quota_info)


@staff.route('/leave/request/info/<int:quota_id>/deleted')
@login_required
def leave_info_deleted_records(quota_id=None):
    quota = StaffLeaveQuota.query.get(quota_id)
    leaves = []
    fiscal_years = set()
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    for leave in current_user.leave_requests:
        if leave.start_datetime >= tz.localize(START_FISCAL_DATE) and leave.end_datetime <= tz.localize(
                END_FISCAL_DATE) and leave.cancelled_at:
            if leave.quota == quota:
                leaves.append(leave)
        if leave.start_datetime.month in [10, 11, 12]:
            fiscal_years.add(leave.start_datetime.year + 1)
        else:
            fiscal_years.add(leave.start_datetime.year)
    return render_template('staff/leave_request_deleted_records.html', leaves=leaves, quota=quota,
                           fiscal_years=fiscal_years)


@staff.route('/leave/request/info/<int:quota_id>/others_year/<int:fiscal_year>')
@login_required
def request_for_leave_info_others_fiscal(quota_id=None, fiscal_year=None):
    quota = StaffLeaveQuota.query.get(quota_id)
    leaves = []
    for leave in current_user.leave_requests:
        if leave.start_datetime.month in [10, 11, 12]:
            fiscal_years = leave.start_datetime.year + 1
        else:
            fiscal_years = leave.start_datetime.year

        if fiscal_year == fiscal_years:
            if leave.quota == quota:
                leaves.append(leave)
                fiscal_year = fiscal_year

    requester = StaffLeaveApprover.query.filter_by(staff_account_id=current_user.id)

    return render_template('staff/leave_info_others_fiscal_year.html', leaves=leaves, reqester=requester, quota=quota,
                           fiscal_year=fiscal_year)


@staff.route('/leave/request/edit/<int:req_id>', methods=['GET', 'POST'])
@login_required
def edit_leave_request(req_id=None):
    req = StaffLeaveRequest.query.get(req_id)
    if req.total_leave_days == 0.5:
        return redirect(url_for("staff.edit_leave_request_period", req_id=req_id))
    if request.method == 'POST':
        previous_total_leave_days = req.total_leave_days
        quota = req.quota
        if quota:
            start_t = "08:30"
            end_t = "16:30"
            start_d, end_d = request.form.get('dates').split(' - ')
            start_dt = '{} {}'.format(start_d, start_t)
            end_dt = '{} {}'.format(end_d, end_t)
            start_datetime = datetime.strptime(start_dt, '%d/%m/%Y %H:%M')
            end_datetime = datetime.strptime(end_dt, '%d/%m/%Y %H:%M')
            req.start_datetime = tz.localize(start_datetime)
            req.end_datetime = tz.localize(end_datetime)
            START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(req.start_datetime)
            if start_datetime <= END_FISCAL_DATE and end_datetime > END_FISCAL_DATE:
                flash('ไม่สามารถลาข้ามปีงบประมาณได้ กรุณาส่งคำร้องแยกกัน 2 ครั้ง โดยแยกตามปีงบประมาณ')
                return redirect(request.referrer)
            if request.form.get('traveldates'):
                start_travel_dt, end_travel_dt = request.form.get('traveldates').split(' - ')
                start_travel_datetime = datetime.strptime(start_travel_dt, '%d/%m/%Y')
                end_travel_datetime = datetime.strptime(end_travel_dt, '%d/%m/%Y')
                if not (start_travel_datetime.date() <= start_datetime.date() and end_travel_datetime.date() >= end_datetime.date()):
                    flash('ช่วงเวลาเดินทาง ไม่ครอบคลุมวันที่ต้องการขอลา กรุณาตรวจสอบอีกครั้ง', "danger")
                    return redirect(request.referrer)
                else:
                    req.start_travel_datetime = tz.localize(start_travel_datetime)
                    req.end_travel_datetime = tz.localize(end_travel_datetime)
            else:
                req.start_travel_datetime = None
                req.end_travel_datetime = None
            upload_file = request.files.get('document')
            after_hour = True if request.form.getlist("after_hour") else False
            if upload_file:
                upload_file_name = secure_filename(upload_file.filename)
                upload_file.save(upload_file_name)
                file_drive = drive.CreateFile({'title': upload_file_name})
                file_drive.SetContentFile(upload_file_name)
                file_drive.Upload()
                permission = file_drive.InsertPermission({'type': 'anyone', 'value': 'anyone', 'role': 'reader'})
                upload_file_id = file_drive['id']
            else:
                if req.upload_file_url:
                    upload_file_id = req.upload_file_url
                else:
                    upload_file_id = None
            delta = start_datetime.date() - datetime.today().date()
            if delta.days > 0 and not quota.leave_type.request_in_advance:
                flash('ไม่สามารถลาล่วงหน้าได้ กรุณาลองใหม่')
                return redirect(request.referrer)
                # retrieve cum periods
            if delta.days <= 0 and quota.leave_type.request_in_advance:
                flash('ไม่สามารถลาพักผ่อน/ลากิจย้อนหลังได้')
                return redirect(request.referrer)
            used_quota = current_user.personal_info.get_total_leaves(quota.id, tz.localize(START_FISCAL_DATE),
                                                                     tz.localize(END_FISCAL_DATE))
            pending_days = current_user.personal_info.get_total_pending_leaves_request \
                (quota.id, tz.localize(START_FISCAL_DATE), tz.localize(END_FISCAL_DATE))
            req_duration = get_weekdays(req)
            holidays = Holidays.query.filter(and_(Holidays.holiday_date >= start_datetime,
                                                  Holidays.holiday_date <= end_datetime)).all()
            req_duration = req_duration - len(holidays)
            delta = current_user.personal_info.get_employ_period()
            if req_duration == 0:
                flash('วันลาตรงกับวันหยุด')
                return redirect(request.referrer)
            if quota.max_per_leave:
                if req_duration > quota.max_per_leave and upload_file_id is None:
                    flash('ไม่สามารถลาป่วยเกินสามวันได้โดยไม่มีใบรับรองแพทย์ประกอบ')
                    return redirect(request.referrer)
                else:
                    if delta.years > 0:
                        quota_limit = quota.max_per_year
                    else:
                        quota_limit = quota.first_year
            else:
                quota_limit = calculate_leave_quota_limit(current_user.id, quota.id, req.start_datetime)
            req.reason = request.form.get('reason')
            req.country = request.form.get('country')
            req.contact_address = request.form.get('contact_addr'),
            req.contact_phone = request.form.get('contact_phone'),
            req.total_leave_days = req_duration
            req.upload_file_url = upload_file_id
            req.after_hour = after_hour
            if (used_quota + pending_days + req_duration) - previous_total_leave_days <= quota_limit:
                req.notify_to_line = True if request.form.getlist("notified_by_line") else False
                db.session.add(req)
                db.session.commit()

                _, END_FISCAL_DATE = get_fiscal_date(req.start_datetime)
                is_used_quota = StaffLeaveUsedQuota.query.filter_by(leave_type_id=req.quota.leave_type_id,
                                                                    staff_account_id=req.staff_account_id,
                                                                    fiscal_year=END_FISCAL_DATE.year).first()
                if is_used_quota:
                    new_used = (is_used_quota.used_days - previous_total_leave_days) + req.total_leave_days
                    is_used_quota.used_days = new_used
                    is_used_quota.pending_days = (is_used_quota.pending_days - previous_total_leave_days) + req_duration
                    db.session.add(is_used_quota)
                    db.session.commit()
                    if not quota.max_per_leave:
                        next_used_quota = StaffLeaveUsedQuota.query.filter_by(
                            leave_type_id=req.quota.leave_type_id,
                            staff_account_id=req.staff_account_id,
                            fiscal_year=END_FISCAL_DATE.year + 1).first()
                        if next_used_quota:
                            next_quota_limit = calculate_leave_quota_limit(
                                current_user.id, quota.id, END_FISCAL_DATE + timedelta(days=2))
                            next_used_quota.quota_days = next_quota_limit
                            db.session.add(next_used_quota)
                            db.session.commit()
                else:
                    new_used_quota = StaffLeaveUsedQuota(
                        leave_type_id=req.quota.leave_type_id,
                        staff_account_id=current_user.id,
                        fiscal_year=END_FISCAL_DATE.year,
                        used_days=(used_quota + pending_days + req_duration) - previous_total_leave_days,
                        pending_days=(pending_days - previous_total_leave_days) + req_duration,
                        quota_days=quota_limit
                    )
                    db.session.add(new_used_quota)
                    db.session.commit()
                flash('แก้ไขคำขอของท่านเรียบร้อยแล้ว', 'success')
                return redirect(url_for('staff.request_for_leave_info', quota_id=req.leave_quota_id))
            else:
                flash('วันลาที่ต้องการลา เกินจำนวนวันลาคงเหลือ', 'warning')
                return redirect(request.referrer)
        else:
            return 'Error happened'
    selected_dates = [req.start_datetime, req.end_datetime]
    travel_dates = [req.start_travel_datetime, req.end_travel_datetime]
    holidays = [h.tojson()['date'] for h in Holidays.query.all()]
    if req.upload_file_url:
        upload_file = drive.CreateFile({'id': req.upload_file_url})
        upload_file.FetchMetadata()
        upload_file_url = upload_file.get('embedLink')
    else:
        upload_file_url = None
    return render_template('staff/edit_leave_request.html', selected_dates=selected_dates, req=req, errors={},
                           travel_dates=travel_dates, holidays=holidays, upload_file_url=upload_file_url)


@staff.route('/leave/request/edit/period/<int:req_id>',
             methods=['GET', 'POST'])
@login_required
def edit_leave_request_period(req_id=None):
    req = StaffLeaveRequest.query.get(req_id)
    if request.method == 'POST':
        quota = req.quota
        if quota:
            start_t, end_t = request.form.get('times').split(' - ')
            start_d, end_d = request.form.get('dates').split(' - ')
            start_dt = '{} {}'.format(start_d, start_t)
            end_dt = '{} {}'.format(end_d, end_t)
            start_datetime = datetime.strptime(start_dt, '%d/%m/%Y %H:%M')
            end_datetime = datetime.strptime(end_dt, '%d/%m/%Y %H:%M')
            delta = start_datetime - datetime.today()
            if delta.days > 0 and not quota.leave_type.request_in_advance:
                flash('ไม่สามารถลาล่วงหน้าได้ กรุณาลองใหม่')
                return redirect(request.referrer)
            if delta.days <= 0 and quota.leave_type.request_in_advance:
                flash('ไม่สามารถลาพักผ่อน/ลากิจย้อนหลังได้')
                return redirect(request.referrer)
            START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(start_datetime)
            used_quota = current_user.personal_info.get_total_leaves(quota.id, tz.localize(START_FISCAL_DATE),
                                                                     tz.localize(END_FISCAL_DATE))
            pending_days = current_user.personal_info.get_total_pending_leaves_request \
                (quota.id, tz.localize(START_FISCAL_DATE), tz.localize(END_FISCAL_DATE))

            holidays = Holidays.query.filter(Holidays.holiday_date == start_datetime.date()).all()
            if len(holidays) > 0:
                flash('วันลาตรงกับวันหยุด')
                return redirect(request.referrer)
            req.start_datetime = tz.localize(start_datetime)
            req.end_datetime = tz.localize(end_datetime)
            req_duration = get_weekdays(req)
            if req_duration == 0:
                flash('วันลาตรงกับเสาร์-อาทิตย์')
                return redirect(request.referrer)
            # if duration not exceeds quota
            quota_limit = calculate_leave_quota_limit(current_user.id, quota.id, start_datetime)

            req.reason = request.form.get('reason')
            req.contact_address = request.form.get('contact_addr')
            req.contact_phone = request.form.get('contact_phone')
            req.total_leave_days = req_duration
            if used_quota + pending_days + req_duration <= quota_limit:
                if request.form.getlist('notified_by_line'):
                    req.notify_to_line = True
                db.session.add(req)
                db.session.commit()
                _, END_FISCAL_DATE = get_fiscal_date(req.start_datetime)
                is_used_quota = StaffLeaveUsedQuota.query.filter_by(leave_type_id=req.quota.leave_type_id,
                                                                    staff_account_id=req.staff_account_id,
                                                                    fiscal_year=END_FISCAL_DATE.year).first()
                if not is_used_quota:
                    new_used_quota = StaffLeaveUsedQuota(
                        leave_type_id=req.quota.leave_type_id,
                        staff_account_id=current_user.id,
                        fiscal_year=END_FISCAL_DATE.year,
                        used_days=used_quota + pending_days + req_duration,
                        pending_days=pending_days + req_duration,
                        quota_days=quota_limit
                    )
                    db.session.add(new_used_quota)
                    db.session.commit()
                flash('แก้ไขคำขอของท่านเรียบร้อยแล้ว', 'success')
                return redirect(url_for('staff.request_for_leave_info', quota_id=req.leave_quota_id))
            else:
                flash('วันลาที่ต้องการลา เกินจำนวนวันลาคงเหลือ')
                return redirect(request.referrer)
        else:
            return 'Error happened'

    selected_dates = req.start_datetime

    return render_template('staff/edit_leave_request_period.html', req=req, selected_dates=selected_dates, errors={})


@staff.route('/leave/requests/approval/info')
@login_required
def show_leave_approval_info():
    leave_types = StaffLeaveType.query.all()
    requesters = StaffLeaveApprover.query.filter_by(approver_account_id=current_user.id, is_active=True).all()
    requester_cum_periods = {}
    _, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    fiscal_year = END_FISCAL_DATE.year
    for requester in requesters:
        cum_periods = defaultdict(float)
        for used_quota in StaffLeaveUsedQuota.query.filter_by(staff=requester.requester, fiscal_year=fiscal_year).all():
            cum_periods[used_quota.leave_type] = used_quota.used_days
        requester_cum_periods[requester] = cum_periods
    approver = StaffLeaveApprover.query.filter_by(approver_account_id=current_user.id).first()
    if approver:
        line_notified = approver.notified_by_line
    else:
        return redirect(url_for('staff.show_leave_info'))
    today = datetime.today().date()
    return render_template('staff/leave_request_approval_info.html',
                           requesters=requesters,
                           approver=approver,
                           requester_cum_periods=requester_cum_periods,
                           leave_types=leave_types, line_notified=line_notified, today=today, fiscal_year=fiscal_year)


@staff.route('/leave/requests/approval/info/download')
@login_required
def show_leave_approval_info_download():
    requesters = StaffLeaveApprover.query.filter_by(approver_account_id=current_user.id, is_active=True).all()
    requester_cum_periods = {}
    records = []
    _, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    fiscal_year = END_FISCAL_DATE.year
    for requester in requesters:
        for used_quota in StaffLeaveUsedQuota.query.filter_by(staff=requester.requester, fiscal_year=fiscal_year) \
                .order_by(desc(StaffLeaveUsedQuota.staff_account_id), desc(StaffLeaveUsedQuota.leave_type_id)).all():
            records.append({
                'name': requester.requester.personal_info.fullname,
                'leave_type': u"{} {}".format(used_quota.leave_type, used_quota.used_days)
            })
    df = DataFrame(records)
    df.to_excel('leave_summary.xlsx')
    flash('ดาวน์โหลดไฟล์เรียบร้อยแล้ว ชื่อไฟล์ leave_summary.xlsx', 'success')
    return send_from_directory(os.getcwd(), 'leave_summary.xlsx')


@staff.route('/api/leave/requests/linenotified')
@login_required
def update_line_notification():
    notified = request.args.get("notified")
    if notified:
        is_notified = True if notified == "true" else False
        for approver in StaffLeaveApprover.query.filter_by(approver_account_id=current_user.id):
            approver.notified_by_line = is_notified
            db.session.add(approver)
        db.session.commit()
        return jsonify({"status": "success"})
    return jsonify({"status": "failed"})


@staff.route('/leave/requests/approval/pending/<int:req_id>')
@login_required
def pending_leave_approval(req_id):
    req = StaffLeaveRequest.query.get(req_id)
    approver = StaffLeaveApprover.query.filter_by(account=current_user, requester=req.staff).first()
    approve = StaffLeaveApproval.query.filter_by(approver=approver, request=req).first()
    approvers = StaffLeaveApproval.query.filter_by(request_id=req_id)
    if approve:
        return render_template('staff/leave_approve_status.html', approve=approve, req=req)
    if req.upload_file_url:
        upload_file = drive.CreateFile({'id': req.upload_file_url})
        upload_file.FetchMetadata()
        upload_file_url = upload_file.get('embedLink')
    else:
        upload_file_url = None
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(req.start_datetime)
    quota = StaffLeaveUsedQuota.query.filter_by(leave_type_id=req.quota.leave_type_id,
                                                staff=req.staff, fiscal_year=END_FISCAL_DATE.year).first()
    used_quota = 0
    if quota:
        used_quota = quota.used_days - quota.pending_days
    last_req = None
    for last_req in StaffLeaveRequest.query.filter_by(staff_account_id=req.staff_account_id, cancelled_at=None). \
            order_by(desc(StaffLeaveRequest.start_datetime)):
        if last_req.get_approved:
            break

    return render_template('staff/leave_request_pending_approval.html', req=req, approver=approver, approvers=approvers,
                           upload_file_url=upload_file_url, used_quota=used_quota, last_req=last_req)


@staff.route('/leave/requests/approve/<int:req_id>/<int:approver_id>', methods=['GET', 'POST'])
@login_required
def leave_approve(req_id, approver_id):
    approved = request.args.get("approved")
    if request.method == 'POST':
        if StaffLeaveApproval.query.filter_by(request_id=req_id, approver_id=approver_id).first():
            flash('อนุมัติการลาให้บุคลากรในสังกัดเรียบร้อย หากเปิดบน Line สามารถปิดหน้าต่างนี้ได้ทันที')
        else:
            comment = request.form.get('approval_comment')
            already_approved = StaffLeaveApproval.query.filter_by(request_id=req_id).first()
            approval = StaffLeaveApproval(
                request_id=req_id,
                approver_id=approver_id,
                is_approved=True if approved == 'yes' else False,
                updated_at=tz.localize(datetime.today()),
                approval_comment=comment if comment != "" else None
            )
            db.session.add(approval)
            db.session.commit()

            req = StaffLeaveRequest.query.filter_by(id=req_id).first()
            START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(req.start_datetime)
            is_used_quota = StaffLeaveUsedQuota.query.filter_by(leave_type_id=req.quota.leave_type_id,
                                                                staff_account_id=req.staff_account_id,
                                                                fiscal_year=END_FISCAL_DATE.year).first()
            if is_used_quota:
                if not already_approved:
                    is_used_quota.pending_days = is_used_quota.pending_days - req.total_leave_days
                    if not approval.is_approved:
                        if not req.cancelled_at:
                            is_used_quota.used_days = is_used_quota.used_days - req.total_leave_days
                            req.cancelled_at = arrow.now('Asia/Bangkok').datetime
                            req.cancelled_by = current_user
                            db.session.add(req)
                            db.session.commit()
                    db.session.add(is_used_quota)
                    db.session.commit()
            else:
                used_quota = req.staff.personal_info.get_total_leaves(req.quota.id, tz.localize(START_FISCAL_DATE),
                                                                      tz.localize(END_FISCAL_DATE))
                pending_days = req.staff.personal_info.get_total_pending_leaves_request(req.quota.id, tz.localize(
                    START_FISCAL_DATE), tz.localize(END_FISCAL_DATE))
                quota_limit = calculate_leave_quota_limit(req.staff.id, req.quota.id, req.start_datetime)
                new_used_quota = StaffLeaveUsedQuota(
                    leave_type_id=req.quota.leave_type_id,
                    staff_account_id=req.staff_account_id,
                    fiscal_year=END_FISCAL_DATE.year,
                    pending_days=pending_days,
                    quota_days=quota_limit
                )
                if not approval.is_approved:
                    new_used_quota.used_days = used_quota + pending_days
                else:
                    new_used_quota.used_days = used_quota + pending_days + req.total_leave_days
                db.session.add(new_used_quota)
                db.session.commit()

            flash('อนุมัติการลาให้บุคลากรในสังกัดเรียบร้อย หากเปิดบน Line สามารถปิดหน้าต่างนี้ได้ทันที')
            if approval.is_approved is True:
                approve_msg = u'การขออนุมัติ{} ระหว่างวันที่ {} ถึงวันที่ {} ได้รับการอนุมัติโดย {} เรียบร้อยแล้ว รายละเอียดเพิ่มเติม {}' \
                              u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'.format(
                    req.quota.leave_type.type_,
                    req.start_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                    req.end_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                    current_user.personal_info.fullname,
                    url_for("staff.show_leave_approval", req_id=req_id, _external=True, _scheme='https'))
            else:
                if already_approved:
                    approve_msg = u'การขออนุมัติ{} ระหว่างวันที่ {} ถึงวันที่ {} ไม่ได้รับการอนุมัติโดย {} ' \
                                  u' รายละเอียดเพิ่มเติม {}' \
                                  u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'.format(
                        req.quota.leave_type.type_,
                        req.start_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                        req.end_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                        current_user.personal_info.fullname,
                        url_for("staff.show_leave_approval", req_id=req_id, _external=True, _scheme='https'))
                else:
                    approve_msg = u'การขออนุมัติ{} ระหว่างวันที่ {} ถึงวันที่ {} ไม่ได้รับการอนุมัติโดย {} และ***ถูกยกเลิกการลาโดยอัตโนมัติ***' \
                                  u' รายละเอียดเพิ่มเติม {}' \
                                  u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'.format(
                        req.quota.leave_type.type_,
                        req.start_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                        req.end_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                        current_user.personal_info.fullname,
                        url_for("staff.show_leave_approval", req_id=req_id, _external=True, _scheme='https'))
            if req.notify_to_line and req.staff.line_id:
                if not current_app.debug:
                    try:
                        line_bot_api.push_message(to=req.staff.line_id, messages=TextSendMessage(text=approve_msg))
                    except LineBotApiError:
                        flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
                else:
                    print(approve_msg, req.staff.id)
            approve_title = u'แจ้งสถานะการอนุมัติ' + req.quota.leave_type.type_
            if not current_app.debug:
                send_mail([req.staff.email + "@mahidol.ac.th"], approve_title, approve_msg)
        return redirect(url_for('staff.show_leave_approval_info'))
    if approved is not None:
        return render_template('staff/leave_request_approval_comment.html')
    else:
        return redirect(url_for('staff.pending_leave_approval', req_id=req_id))


@staff.route('/leave/requests/<int:req_id>/approvals')
@login_required
def show_leave_approval(req_id):
    req = StaffLeaveRequest.query.get(req_id)
    approvers = StaffLeaveApprover.query.filter_by(staff_account_id=current_user.id)
    return render_template('staff/leave_approval_status.html', req=req, approvers=approvers)


@staff.route('/leave/requests/<int:req_id>/cancel-approved')
@login_required
def request_cancel_leave_request(req_id):
    req = StaffLeaveRequest.query.get(req_id)
    if req.get_last_cancel_request_from_now > 3 or not req.last_cancel_requested_at:
        req.last_cancel_requested_at = datetime.now(tz)
        db.session.add(req)
        db.session.commit()
        for approval in StaffLeaveApproval.query.filter_by(request_id=req_id):
            serializer = TimedJSONWebSignatureSerializer(app.config.get('SECRET_KEY'))
            token = serializer.dumps({'approver_id': approval.approver_id, 'req_id': req.id})
            req_to_cancel_msg = u'{} ยื่นคำขอยกเลิก {} วันที่ {} ถึง {}\nคลิกที่ Link {} เพื่อยกเลิกการลา' \
                                u'\n\n\n หน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'. \
                format(current_user.personal_info.fullname, req.quota.leave_type.type_,
                       req.start_datetime, req.end_datetime, url_for("staff.info_request_cancel_leave_request",
                                                                     token=token, _external=True, _scheme='https'))
            if approval.approver.notified_by_line and approval.approver.account.line_id:
                if not current_app.debug:
                    try:
                        line_bot_api.push_message(to=approval.approver.account.line_id,
                                                  messages=TextSendMessage(text=req_to_cancel_msg))
                    except LineBotApiError:
                        flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
                else:
                    print(req_to_cancel_msg, approval.approver.account.id)

            req_title = u'แจ้งการขอยกเลิก' + req.quota.leave_type.type_
            if not current_app.debug:
                send_mail([approval.approver.account.email + "@mahidol.ac.th"], req_title, req_to_cancel_msg)
            else:
                print(req_to_cancel_msg)
        flash('ส่งคำขอยกเลิกการลาของท่านเรียบร้อยแล้ว', 'success')
        return redirect(url_for('staff.request_for_leave_info', quota_id=req.leave_quota_id))
    else:
        flash('ไม่สามารถส่งคำขอซ้ำภายใน 3 วันได้', 'warning')
    return redirect(url_for('staff.show_leave_info'))


@staff.route('/leave/requests/cancel-approved/info')
@login_required
def info_request_cancel_leave_request():
    token = request.args.get('token')
    serializer = TimedJSONWebSignatureSerializer(app.config.get('SECRET_KEY'))
    try:
        token_data = serializer.loads(token, max_age=259200)
    except:
        return u'Bad JSON Web token. You need a valid token to cancelled leave request. รหัสสำหรับยกเลิกการลา หมดอายุหรือไม่ถูกต้อง'
    req_id = token_data.get("req_id")
    approver_id = token_data.get("approver_id")
    req = StaffLeaveRequest.query.get(req_id)
    approval = StaffLeaveApproval.query.filter_by(approver_id=approver_id).first()
    approvers = StaffLeaveApproval.query.filter_by(request_id=req_id)
    return render_template('staff/leave_request_cancel_request.html', req=req, approval=approval, approvers=approvers)


@staff.route('/leave/requests/<int:req_id>/cancel/by/<int:cancelled_account_id>')
@login_required
def approver_cancel_leave_request(req_id, cancelled_account_id):
    req = StaffLeaveRequest.query.get(req_id)
    if req.cancelled_at:
        flash('รายการถูกยกเลิกเรียบร้อยแล้ว', 'warning')
        return redirect(request.referrer)
    req.cancelled_at = tz.localize(datetime.today())
    req.cancelled_account_id = cancelled_account_id
    db.session.add(req)
    db.session.commit()

    _, END_FISCAL_DATE = get_fiscal_date(req.start_datetime)
    is_used_quota = StaffLeaveUsedQuota.query.filter_by(leave_type_id=req.quota.leave_type_id,
                                                        staff_account_id=req.staff_account_id,
                                                        fiscal_year=END_FISCAL_DATE.year).first()
    quota = req.quota
    used_quota = req.staff.personal_info.get_total_leaves(quota.id, tz.localize(START_FISCAL_DATE),
                                                          tz.localize(END_FISCAL_DATE))
    pending_days = req.staff.personal_info.get_total_pending_leaves_request \
        (quota.id, tz.localize(START_FISCAL_DATE), tz.localize(END_FISCAL_DATE))
    quota_limit = calculate_leave_quota_limit(req.staff.id, quota.id, req.start_datetime)
    if is_used_quota:
        new_used = is_used_quota.used_days - req.total_leave_days
        is_used_quota.used_days = new_used
        db.session.add(is_used_quota)
        db.session.commit()
        if not quota.max_per_leave:
            next_used_quota = StaffLeaveUsedQuota.query.filter_by(
                leave_type_id=req.quota.leave_type_id,
                staff_account_id=req.staff_account_id,
                fiscal_year=END_FISCAL_DATE.year + 1).first()
            if next_used_quota:
                next_quota_limit = calculate_leave_quota_limit(
                    req.staff.id, quota.id, END_FISCAL_DATE + timedelta(days=2))
                next_used_quota.quota_days = next_quota_limit
                db.session.add(next_used_quota)
                db.session.commit()
    else:
        new_used_quota = StaffLeaveUsedQuota(
            leave_type_id=req.quota.leave_type_id,
            staff_account_id=req.staff_account_id,
            fiscal_year=END_FISCAL_DATE.year,
            used_days=used_quota + pending_days,
            pending_days=pending_days,
            quota_days=quota_limit
        )
        db.session.add(new_used_quota)
        db.session.commit()

    cancelled_msg = u'คำขออนุมัติ{} วันที่ {} ถึง {} ถูกยกเลิกโดย {} เรียบร้อยแล้ว' \
                    u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'.format(
        req.quota.leave_type.type_,
        req.start_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
        req.end_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
        req.cancelled_by.personal_info
        , _external=True, _scheme='https')
    if req.notify_to_line and req.staff.line_id:
        if not current_app.debug:
            try:
                line_bot_api.push_message(to=req.staff.line_id, messages=TextSendMessage(text=cancelled_msg))
            except LineBotApiError:
                flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
        else:
            print(cancelled_msg, req.staff.id)
    cancelled_title = u'แจ้งยกเลิกการขอ' + req.quota.leave_type.type_ + u'โดยผู้บังคับบัญชา'
    if not current_app.debug:
        send_mail([req.staff.email + "@mahidol.ac.th"], cancelled_title, cancelled_msg)
    return redirect(request.referrer)


@staff.route('/leave/requests/<int:req_id>/cancel/<int:cancelled_account_id>')
@login_required
def cancel_leave_request(req_id, cancelled_account_id):
    req = StaffLeaveRequest.query.get(req_id)
    if req.cancelled_at:
        flash('รายการถูกยกเลิกเรียบร้อยแล้ว', 'warning')
        return redirect(request.referrer)
    req.cancelled_at = tz.localize(datetime.today())
    req.cancelled_account_id = cancelled_account_id
    db.session.add(req)
    db.session.commit()

    _, END_FISCAL_DATE = get_fiscal_date(req.start_datetime)
    quota = req.quota
    is_used_quota = StaffLeaveUsedQuota.query.filter_by(leave_type_id=req.quota.leave_type_id,
                                                        staff_account_id=req.staff_account_id,
                                                        fiscal_year=END_FISCAL_DATE.year).first()
    if is_used_quota:
        new_used = is_used_quota.used_days - req.total_leave_days
        is_used_quota.used_days = new_used
        if not StaffLeaveApproval.query.filter_by(request_id=req.id).first():
            is_used_quota.pending_days = is_used_quota.pending_days - req.total_leave_days
        db.session.add(is_used_quota)
        db.session.commit()
        if not quota.max_per_leave:
            next_used_quota = StaffLeaveUsedQuota.query.filter_by(
                leave_type_id=req.quota.leave_type_id,
                staff_account_id=req.staff_account_id,
                fiscal_year=END_FISCAL_DATE.year + 1).first()
            if next_used_quota:
                next_quota_limit = calculate_leave_quota_limit(
                    req.staff.id, quota.id, END_FISCAL_DATE + timedelta(days=2))
                next_used_quota.quota_days = next_quota_limit
                db.session.add(next_used_quota)
                db.session.commit()
    else:
        used_quota = current_user.personal_info.get_total_leaves(quota.id, tz.localize(START_FISCAL_DATE),
                                                                 tz.localize(END_FISCAL_DATE))
        pending_days = current_user.personal_info.get_total_pending_leaves_request \
            (quota.id, tz.localize(START_FISCAL_DATE), tz.localize(END_FISCAL_DATE))
        quota_limit = calculate_leave_quota_limit(req.staff.id, quota.id, req.start_datetime)
        new_used_quota = StaffLeaveUsedQuota(
            leave_type_id=req.quota.leave_type_id,
            staff_account_id=current_user.id,
            fiscal_year=END_FISCAL_DATE.year,
            used_days=used_quota,
            pending_days=pending_days,
            quota_days=quota_limit
        )
        db.session.add(new_used_quota)
        db.session.commit()

    cancelled_msg = u'การขออนุมัติ{} วันที่ {} ถึง {} ถูกยกเลิกโดย {} เรียบร้อยแล้ว' \
                    u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'.format(
        req.quota.leave_type.type_,
        req.start_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
        req.end_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
        current_user.personal_info.fullname
        , _external=True, _scheme='https')
    if req.notify_to_line and req.staff.line_id:
        if not current_app.debug:
            try:
                line_bot_api.push_message(to=req.staff.line_id, messages=TextSendMessage(text=cancelled_msg))
            except LineBotApiError:
                flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
        else:
            print(cancelled_msg, req.staff.id)
    cancelled_title = u'แจ้งยกเลิกการขอ' + req.quota.leave_type.type_
    if not current_app.debug:
        send_mail([req.staff.email + "@mahidol.ac.th"], cancelled_title, cancelled_msg)
    return redirect(request.referrer)


@staff.route('/leave/requests/approved/info/<int:requester_id>')
@login_required
def show_leave_approval_info_each_person(requester_id):
    requester = StaffLeaveRequest.query.filter_by(staff_account_id=requester_id)
    quota = StaffLeaveUsedQuota.query.filter_by(staff_account_id=requester_id).all()
    account = StaffAccount.query.filter_by(id=requester_id).first()
    return render_template('staff/leave_request_approved_each_person.html', requester=requester, quota=quota,
                           START_FISCAL_DATE=START_FISCAL_DATE, account=account)


@staff.route('leave/<int:request_id>/record/info')
@login_required
def record_each_request_leave_request(request_id):
    req = StaffLeaveRequest.query.get(request_id)
    approvers = StaffLeaveApproval.query.filter_by(request_id=request_id)
    if req.upload_file_url:
        upload_file = drive.CreateFile({'id': req.upload_file_url})
        upload_file.FetchMetadata()
        upload_file_url = upload_file.get('embedLink')
    else:
        upload_file_url = None
    all_hr = StaffSpecialGroup.query.filter_by(group_code='hr').first()
    for hr in all_hr.staffs:
        is_hr = True if hr.id == current_user.id else False
    if req.staff.personal_info.org.parent:
        org_name = req.staff.personal_info.org.parent.name
    else:
        org_name = req.staff.personal_info.org.name
    lower_approver = ''
    lower_approver_position = ''
    middle_approver = ''
    middle_approver_position = ''

    lower_approver_obj = StaffLeaveApprover.query.filter_by(staff_account_id=req.staff_account_id,
                                                            is_active=True, is_lower_level=True).first()
    if lower_approver_obj:
        lower_approver = lower_approver_obj.account.personal_info.fullname_with_full_position
        lower_head_position = StaffHeadPosition.query.filter_by(
                                                        staff_account_id=lower_approver_obj.approver_account_id).first()
        lower_approver_position = lower_head_position.position if lower_head_position else ''

    middle_approver_obj = StaffLeaveApprover.query.filter_by(staff_account_id=req.staff_account_id,
                                                             is_active=True, is_middle_level=True).first()
    if middle_approver_obj:
        middle_approver = middle_approver_obj.account.personal_info.fullname_with_full_position
        middle_head_position = StaffHeadPosition.query.filter_by(
                                                    staff_account_id=middle_approver_obj.approver_account_id).first()
        middle_approver_position = middle_head_position.position if middle_head_position else ''

    return render_template('staff/leave_record_info.html', req=req, approvers=approvers,
                           org_name=org_name,
                           upload_file_url=upload_file_url, is_hr=is_hr, lower_approver=lower_approver,
                           lower_approver_position=lower_approver_position, middle_approver=middle_approver,
                           middle_approver_position=middle_approver_position)


@staff.route('/leave/<int:record_id>/record/info/download-docx')
@login_required
def download_leave_request_docx(record_id):
    req = StaffLeaveRequest.query.get_or_404(record_id)
    logo_path = os.path.join(current_app.root_path, 'static', 'img', 'logo-MU_blackwhite.png')
    if not os.path.isfile(logo_path):
        flash('ไม่พบไฟล์ตรามหาวิทยาลัยสำหรับเอกสาร Word กรุณาติดต่อผู้ดูแลระบบ', 'warning')
        return redirect(url_for('staff.record_each_request_leave_request', request_id=record_id))

    def thai_date(value):
        if not value:
            return ''
        value = tz.localize(value) if value.tzinfo is None else value.astimezone(tz)
        months = ['มกราคม', 'กุมภาพันธ์', 'มีนาคม', 'เมษายน', 'พฤษภาคม', 'มิถุนายน',
                  'กรกฎาคม', 'สิงหาคม', 'กันยายน', 'ตุลาคม', 'พฤศจิกายน', 'ธันวาคม']
        return f'{value.day} {months[value.month - 1]} {value.year + 543}'

    def approver_details(level):
        approver = StaffLeaveApprover.query.filter_by(
            staff_account_id=req.staff_account_id, is_active=True, **{level: True}
        ).first()
        if not approver or not approver.account:
            return '', ''
        position = StaffHeadPosition.query.filter_by(staff_account_id=approver.approver_account_id).first()
        return approver.account.personal_info.fullname_with_full_position, position.position if position else ''

    lower_approver, lower_position = approver_details('is_lower_level')
    middle_approver, middle_position = approver_details('is_middle_level')
    person = req.staff.personal_info
    org = person.org
    org_name = org.parent.name if org and org.parent else (org.name if org else 'คณะเทคนิคการแพทย์')
    position = (person.job_position.th_title if person.job_position else person.position) or ''
    signature_position = person.job_position.th_title if person.job_position else ''
    travel_start = thai_date(req.start_travel_datetime or req.start_datetime)
    travel_end = thai_date(req.end_travel_datetime or req.end_datetime)

    document = Document()
    section = document.sections[0]
    section.page_width = Cm(21)
    section.page_height = Cm(29.7)
    section.left_margin = Pt(70)
    section.right_margin = Pt(57)
    section.top_margin = Pt(28)
    section.bottom_margin = Pt(28)

    def set_font(run, size=17):
        run.font.name = 'TH SarabunPSK'
        run.font.size = Pt(size)
        properties = run._r.get_or_add_rPr()
        fonts = properties.get_or_add_rFonts()
        for script in ('ascii', 'hAnsi', 'eastAsia', 'cs'):
            fonts.set(qn(f'w:{script}'), 'TH SarabunPSK')
        complex_size = OxmlElement('w:szCs')
        complex_size.set(qn('w:val'), str(size * 2))
        properties.append(complex_size)

    def write_paragraph(text, alignment=WD_ALIGN_PARAGRAPH.LEFT, indent=0, before=0, after=0):
        paragraph = document.add_paragraph()
        paragraph.alignment = alignment
        formatting = paragraph.paragraph_format
        formatting.left_indent = Pt(indent)
        formatting.space_before = Pt(before)
        formatting.space_after = Pt(after)
        formatting.line_spacing = 1
        set_font(paragraph.add_run(text))
        return paragraph

    # Match the PDF header's blank space, centered seal and right aligned organization.
    header = document.add_table(rows=1, cols=3)
    header.autofit = False
    header.alignment = WD_TABLE_ALIGNMENT.LEFT
    table_indent = OxmlElement('w:tblInd')
    table_indent.set(qn('w:w'), '-260')
    table_indent.set(qn('w:type'), 'dxa')
    header._tbl.tblPr.append(table_indent)
    for column, width in zip(header.columns, (188, 73, 207)):
        column.width = Pt(width)
        for cell in column.cells:
            cell.width = Pt(width)
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            cell.paragraphs[0].paragraph_format.space_after = Pt(0)
    cell_margins = OxmlElement('w:tblCellMar')
    for edge in ('top', 'bottom', 'left', 'right'):
        margin = OxmlElement(f'w:{edge}')
        margin.set(qn('w:w'), '0')
        margin.set(qn('w:type'), 'dxa')
        cell_margins.append(margin)
    header._tbl.tblPr.append(cell_margins)
    logo_paragraph = header.cell(0, 1).paragraphs[0]
    logo_paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    logo_paragraph.add_run().add_picture(logo_path, width=Pt(73))
    org_paragraph = header.cell(0, 2).paragraphs[0]
    org_paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    org_paragraph.paragraph_format.line_spacing = 1
    set_font(org_paragraph.add_run(f'\n\n{org_name} คณะเทคนิคการแพทย์\nโทร. 02-441-4371'))

    write_paragraph('ที่    -')
    write_paragraph('วันที่')
    write_paragraph(f'เรื่อง   ขออนุมัติเดินทางไปต่างประเทศ โดยใช้วัน{req.quota.leave_type.type_}')
    write_paragraph('เรียน   ' + (middle_position or ''), before=12, after=12)
    body = (f'ด้วยข้าพเจ้า {person.fullname} ตำแหน่ง {position} สังกัด {org_name}'
            f' มีความประสงค์ขออนุมัติเดินทางไปประเทศ {req.country or ""}'
            f' ระหว่างวันที่ {travel_start} - {travel_end}'
            f' โดยใช้วันลาพักผ่อน (จำนวน {req.total_leave_days} วันทำการ)'
            f' ทั้งนี้มีกำหนดเดินทางกลับถึงประเทศไทย ในวันที่ {travel_end}')
    body_paragraph = write_paragraph(body, WD_ALIGN_PARAGRAPH.JUSTIFY, after=12)
    body_paragraph.paragraph_format.first_line_indent = Pt(30)
    write_paragraph('จึงเรียนมาเพื่อโปรดพิจารณาอนุมัติ จักเป็นพระคุณยิ่ง', indent=30)
    write_paragraph(f'( {person.fullname} )\n{signature_position or ""}',
                    WD_ALIGN_PARAGRAPH.CENTER, indent=250, before=24)
    if lower_approver:
        write_paragraph(f'( {lower_approver} )\n{lower_position}',
                        WD_ALIGN_PARAGRAPH.CENTER, indent=250, before=24)

    write_paragraph('ที่', before=18)
    write_paragraph('วันที่')
    write_paragraph('เรียน   คณบดีคณะเทคนิคการแพทย์')
    write_paragraph('เพื่อโปรดพิจารณาอนุมัติ จักเป็นพระคุณยิ่ง', indent=30, before=12)
    write_paragraph(f'( {middle_approver} )', WD_ALIGN_PARAGRAPH.CENTER, before=24)
    write_paragraph(middle_position, WD_ALIGN_PARAGRAPH.CENTER)

    output = BytesIO()
    document.save(output)
    output.seek(0)
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        as_attachment=True,
        download_name=f'leave-request-{record_id}.docx',
    )


@staff.route('/leave/requests/search')
@login_required
def search_leave_request_info():
    reqs = StaffLeaveRequest.query.filter(StaffLeaveRequest.cancelled_at == None).all()
    record_schema = StaffLeaveRequestSchema(many=True)
    return jsonify(record_schema.dump(reqs).data)


@staff.route('/leave/requests')
@login_required
def leave_request_info():
    return render_template('staff/leave_request_info.html')


@staff.route('/wfh/requests/search')
@login_required
def search_wfh_request_info():
    reqs = StaffWorkFromHomeRequest.query.all()
    record_schema = StaffWorkFromHomeRequestSchema(many=True)
    return jsonify(record_schema.dump(reqs).data)


@staff.route('/wfh/requests')
@login_required
def wfh_request_info():
    wfh_requests = StaffWorkFromHomeRequest.query.all()
    rounds = set()
    for req in wfh_requests:
        if req.start_datetime.month in [10, 11, 12]:
            rounds.add(req.start_datetime.year + 1)
        else:
            rounds.add(req.start_datetime.year)
    org_id = request.args.get('deptid', type=int)
    round_year = request.args.get('fiscalyear', type=int)
    departments = Org.query.order_by(Org.id.asc()).all()
    if org_id is None:
        if round_year:
            wfh = []
            requests = []
            start_fiscal_date, end_fiscal_date = get_start_end_date_for_fiscal_year(round_year)
            all_wfh = StaffWorkFromHomeRequest.query.all()
            for req in all_wfh:
                if req.start_datetime.date() >= start_fiscal_date and req.start_datetime.date() <= end_fiscal_date:
                    wfh.append(req)
                    requests = wfh
        else:
            requests = StaffWorkFromHomeRequest.query.all()
    else:
        query = StaffWorkFromHomeRequest.query
        selected_org = Org.query.get(org_id)
        org_ids = get_org_and_children_ids(selected_org) if selected_org else [org_id]
        all_wfh = query.join(StaffWorkFromHomeRequest.staff).join(StaffAccount.personal_info) \
            .join(StaffPersonalInfo.org).filter(StaffPersonalInfo.org_id.in_(org_ids))
        if round_year:
            wfh = []
            requests = []
            start_fiscal_date, end_fiscal_date = get_start_end_date_for_fiscal_year(round_year)
            for req in all_wfh:
                if req.start_datetime.date() >= start_fiscal_date and req.start_datetime.date() <= end_fiscal_date:
                    wfh.append(req)
                    requests = wfh
        else:
            requests = all_wfh
    return render_template('staff/wfh_list.html', requests=requests, sel_dep=org_id,
                           departments=[{'id': d.id, 'name': d.name} for d in departments],
                           rounds=[{'value': r} for r in rounds],
                           round=round_year)


@staff.route('/leave/requests/result-by-date',
             methods=['GET', 'POST'])
@login_required
def leave_request_result_by_date():
    if request.method == 'POST':
        form = request.form
        start_dt, end_dt = form.get('dates').split(' - ')
        start_date = datetime.strptime(start_dt, '%d/%m/%Y')
        end_date = datetime.strptime(end_dt, '%d/%m/%Y')
        end_date = end_date.replace(hour=23, minute=59, second=59)
        leaves = StaffLeaveRequest.query.filter(and_(StaffLeaveRequest.start_datetime <= end_date,
                                                     StaffLeaveRequest.end_datetime >= start_date))
        return render_template('staff/leave_request_result_by_date.html', leaves=leaves,
                               start_date=start_date.date(), end_date=end_date.date())
    else:
        return render_template('staff/leave_request_info_by_date.html')


@staff.route('/leave/requests/result-by-person',
             methods=['GET', 'POST'])
@login_required
def leave_request_result_by_person():
    org_id = request.args.get('deptid', type=int)
    _, current_end_fiscal_date = get_fiscal_date(datetime.today())
    current_fiscal_year = current_end_fiscal_date.year
    fiscal_year = request.args.get('fiscal_year', type=int) or current_fiscal_year
    years = {row[0] for row in db.session.query(StaffLeaveUsedQuota.fiscal_year).distinct().all()
             if row[0] is not None}
    years.add(current_fiscal_year)
    leaves_list = []
    departments = Org.query.order_by(Org.id.asc()).all()
    leave_types = [t.type_ for t in StaffLeaveType.query.all()]
    leave_types_r = [t.type_ + u'คงเหลือ' for t in StaffLeaveType.query.all()]
    account_query = StaffAccount.query.join(StaffAccount.personal_info).filter(
        StaffPersonalInfo.retirement_date.is_(None),
        StaffPersonalInfo.resignation_date.is_(None),
        or_(StaffPersonalInfo.retired.is_(False), StaffPersonalInfo.retired.is_(None)),
    )
    if org_id is not None:
        selected_org = Org.query.get(org_id)
        org_ids = get_org_and_children_ids(selected_org) if selected_org else [org_id]
        account_query = account_query.filter(StaffPersonalInfo.org_id.in_(org_ids))
    for account in account_query:
        record = {}
        record["staffid"] = account.id
        record["fullname"] = account.personal_info.fullname
        used_quotas = StaffLeaveUsedQuota.query.filter_by(staff=account, fiscal_year=fiscal_year).all()
        used_by_type = {quota.leave_type_id: quota for quota in used_quotas}
        record["total"] = sum(quota.used_days or 0 for quota in used_quotas)
        record["pending"] = sum(quota.pending_days or 0 for quota in used_quotas)
        if account.personal_info.org:
            record["org"] = account.personal_info.org.name
        else:
            record["org"] = ""
        for leave_type in leave_types:
            record[leave_type] = 0
        for leave_remain in leave_types_r:
            record[leave_remain] = 0
        quotas = StaffLeaveQuota.query.filter_by(employment_id=account.personal_info.employment_id).all()
        for quota in quotas:
            leave_type = quota.leave_type.type_
            leave_remain = leave_type + u'คงเหลือ'
            used_quota = used_by_type.get(quota.leave_type_id)
            if used_quota:
                used_days = used_quota.used_days or 0
                record[leave_type] = used_days
                record[leave_remain] = (used_quota.quota_days or 0) - used_days
        leaves_list.append(record)
    years = sorted(years)
    return render_template('staff/leave_request_by_person.html', leave_types=leave_types, leave_types_r=leave_types_r,
                           sel_dept=org_id, year=fiscal_year,
                           leaves_list=leaves_list, departments=[{'id': d.id, 'name': d.name}
                                                                 for d in departments], years=years)


@staff.route('leave/requests/result-by-person/<int:requester_id>')
@login_required
def leave_request_by_person_detail(requester_id):
    requester = StaffLeaveRequest.query.filter_by(staff_account_id=requester_id)
    quota = StaffLeaveUsedQuota.query.filter_by(staff_account_id=requester_id).all()
    account = StaffAccount.query.filter_by(id=requester_id).first()
    return render_template('staff/leave_request_by_person_detail.html', requester=requester, quota=quota,
                           START_FISCAL_DATE=START_FISCAL_DATE, END_FISCAL_DATE=END_FISCAL_DATE, account=account)


@staff.route('/wfh')
@login_required
def show_work_from_home():
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    category = request.args.get('category', 'pending')
    wfh_list = []
    if category == 'pending':
        for wfh in current_user.wfh_requests:
            if wfh.start_datetime >= tz.localize(START_FISCAL_DATE) and wfh.end_datetime <= tz.localize(END_FISCAL_DATE) \
                    and not wfh.cancelled_at:
                if not wfh.get_approved:
                    if not wfh.get_unapproved:
                        wfh_list.append(wfh)
    elif category == 'approved':
        for wfh in current_user.wfh_requests:
            if wfh.get_approved:
                if not wfh.cancelled_at:
                    wfh_list.append(wfh)
    elif category == 'rejected':
        for wfh in current_user.wfh_requests:
            if wfh.get_unapproved:
                if not wfh.cancelled_at:
                    wfh_list.append(wfh)
    is_approver = StaffWorkFromHomeApprover.query.filter_by(approver_account_id=current_user.id).first()
    approvers = StaffWorkFromHomeApprover.query.filter_by(requester=current_user, is_active=True).all()
    special_wfh_days = current_user.special_wfh_days.order_by(
        StaffSpecialWorkFromHomeDay.work_date.desc()
    ).all()
    return render_template('staff/wfh_info.html', category=category, wfh_list=wfh_list, is_approver=is_approver,
                           approvers=approvers, special_wfh_days=special_wfh_days)


@staff.route('/wfh/others-records')
@login_required
def show_work_from_home_others_records():
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    wfh_history = []
    for wfh in current_user.wfh_requests:
        if wfh.start_datetime >= tz.localize(START_FISCAL_DATE) and wfh.end_datetime < tz.localize(
                END_FISCAL_DATE) and wfh.cancelled_at is None:
            wfh_history.append(wfh)

    wfh_cancelled_list = []
    for wfh in current_user.wfh_requests:
        if wfh.cancelled_at:
            wfh_cancelled_list.append(wfh)
    return render_template('staff/wfh_info_others_records.html', wfh_history=wfh_history,
                           wfh_cancelled_list=wfh_cancelled_list)


@staff.route('/wfh/request', methods=['GET', 'POST'])
@login_required
def request_work_from_home():
    if request.method == 'POST':
        form = request.form
        start_t = "08:30"
        end_t = "16:30"
        start_d, end_d = form.get('dates').split(' - ')
        start_dt = '{} {}'.format(start_d, start_t)
        end_dt = '{} {}'.format(end_d, end_t)
        start_datetime = datetime.strptime(start_dt, '%d/%m/%Y %H:%M')
        end_datetime = datetime.strptime(end_dt, '%d/%m/%Y %H:%M')
        req = StaffWorkFromHomeRequest(
            staff=current_user,
            start_datetime=tz.localize(start_datetime),
            end_datetime=tz.localize(end_datetime),
            detail=form.get('detail'),
            contact_phone=form.get('contact_phone')
        )
        if form.getlist('notified_by_line'):
            req.notify_to_line = True

        org_head = StaffAccount.query.filter_by(email=current_user.personal_info.org.head).first()
        if len(current_user.wfh_requesters) == 0:
            print('no wfh approver')
            if not org_head or org_head == current_user:
                org = Org.query.filter_by(id=current_user.personal_info.org_id).first()
                org_parent = Org.query.filter_by(id=org.parent_id).first()
                if not org_parent:
                    flash('ไม่พบผู้อนุมัติคำขอของท่าน กรุณาติดต่อ IT เพื่อเพิ่มทีมบริหารเป็นผู้อนุมัติ', 'danger')
                    return redirect(url_for('staff.show_work_from_home'))
                org_head = StaffAccount.query.filter_by(email=org_parent.head).first()
                if not org_head:
                    flash('ไม่พบผู้อนุมัติคำขอของท่าน กรุณาติดต่อ IT', 'danger')
                    return redirect(url_for('staff.show_work_from_home'))
            print('org_head', org_head.email)
            approver = StaffWorkFromHomeApprover(requester=current_user, account=org_head)
            db.session.add(approver)
            db.session.add(req)
            db.session.commit()

        has_approver = StaffWorkFromHomeApprover.query.filter_by(staff_account_id=current_user.id,
                                                                 is_active=True).first()
        if not has_approver:
            org_head = StaffAccount.query.filter_by(email=current_user.personal_info.org.head).first()
            if not org_head or org_head == current_user:
                org = Org.query.filter_by(id=current_user.personal_info.org_id).first()
                org_parent = Org.query.filter_by(id=org.parent_id).first()
                if not org_parent:
                    flash('ไม่พบผู้อนุมัติคำขอของท่าน กรุณาติดต่อ IT เพื่อเพิ่มทีมบริหารเป็นผู้อนุมัติ', 'danger')
                    return redirect(url_for('staff.show_work_from_home'))
                org_head = StaffAccount.query.filter_by(email=org_parent.head).first()
                if not org_head:
                    flash('ไม่พบผู้อนุมัติคำขอของท่าน กรุณาติดต่อ IT', 'danger')
                    return redirect(url_for('staff.show_work_from_home'))
            print('org_head', org_head.email)
            approver = StaffWorkFromHomeApprover(requester=current_user, account=org_head)
            db.session.add(approver)
        db.session.add(req)
        db.session.commit()

        mails = []
        req_title = u'แจ้งการขออนุมัติ WFH'
        req_msg = u'{} ขออนุมัติ WFH เรื่อง {} ระหว่างวันที่ {} ถึงวันที่ {}\nคลิกที่ Link เพื่อดูรายละเอียดเพิ่มเติม {} ' \
                  u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'. \
            format(current_user.personal_info.fullname, req.detail,
                   start_datetime, end_datetime,
                   url_for("staff.pending_wfh_request_for_approval", req_id=req.id, _external=True, _scheme='https'))

        for approver in current_user.wfh_requesters:
            if approver.is_active:
                if approver.notified_by_line and approver.account.line_id:
                    if not current_app.debug:
                        try:
                            line_bot_api.push_message(to=approver.account.line_id,
                                                      messages=TextSendMessage(text=req_msg))
                        except LineBotApiError:
                            flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
                    else:
                        print(req_msg, approver.account.email)
                mails.append(approver.account.email + "@mahidol.ac.th")
        if not current_app.debug:
            send_mail(mails, req_title, req_msg)
        else:
            print(approver.account.email, req_title, req_msg)

        flash('ส่งคำขอของท่านเรียบร้อยแล้ว (The request has been sent.)', 'success')
        return redirect(url_for('staff.show_work_from_home'))
    else:
        approvers = StaffWorkFromHomeApprover.query.filter_by(
            requester=current_user, is_active=True
        ).all()
        return render_template('staff/wfh_request.html', approvers=approvers)


@staff.route('/wfh/request/<int:request_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_request_work_from_home(request_id):
    req = StaffWorkFromHomeRequest.query.get(request_id)
    if request.method == 'POST':
        start_t = "08:30"
        end_t = "16:30"
        start_d, end_d = request.form.get('dates').split(' - ')
        start_dt = '{} {}'.format(start_d, start_t)
        end_dt = '{} {}'.format(end_d, end_t)
        start_datetime = datetime.strptime(start_dt, '%d/%m/%Y %H:%M')
        end_datetime = datetime.strptime(end_dt, '%d/%m/%Y %H:%M')
        req.start_datetime = tz.localize(start_datetime),
        req.end_datetime = tz.localize(end_datetime),
        req.detail = request.form.get('detail'),
        req.contact_phone = request.form.get('contact_phone')
        db.session.add(req)
        db.session.commit()
        return redirect(url_for('staff.show_work_from_home'))

    selected_dates = [req.start_datetime, req.end_datetime]
    return render_template('staff/edit_wfh_request.html', req=req, selected_dates=selected_dates)


@staff.route('/wfh/request/<int:request_id>/cancel')
@login_required
def cancel_wfh_request(request_id):
    req = StaffWorkFromHomeRequest.query.get(request_id)
    req.cancelled_at = tz.localize(datetime.today())
    db.session.add(req)
    db.session.commit()
    return redirect(request.referrer)


@staff.route('/wfh/<int:request_id>/info',
             methods=['GET', 'POST'])
@login_required
def wfh_show_request_info(request_id):
    if request.method == 'POST':
        form = request.form
        req = StaffWorkFromHomeJobDetail(
            wfh_id=request_id,
            activity=form.get('activity')
        )
        db.session.add(req)
        db.session.commit()
        wfhreq = StaffWorkFromHomeRequest.query.get(request_id)
        detail = StaffWorkFromHomeJobDetail.query.filter_by(wfh_id=request_id)
        return render_template('staff/wfh_request_job_details.html', wfhreq=wfhreq, detail=detail)
    else:
        check = StaffWorkFromHomeCheckedJob.query.filter_by(request_id=request_id).first()
        if check:
            return redirect(url_for("staff.record_each_request_wfh_request", request_id=request_id))
        else:
            wfhreq = StaffWorkFromHomeRequest.query.get(request_id)
            detail = StaffWorkFromHomeJobDetail.query.filter_by(wfh_id=request_id)
            return render_template('staff/wfh_request_job_details.html', wfhreq=wfhreq, detail=detail)


@staff.route('/wfh/requests/approval')
@login_required
def show_wfh_requests_for_approval():
    approvers = StaffWorkFromHomeApprover.query.filter_by(approver_account_id=current_user.id, is_active=True).all()
    last_two_month = arrow.now('Asia/Bangkok').datetime - timedelta(60)
    checkjob = StaffWorkFromHomeCheckedJob.query.all()
    return render_template('staff/wfh_requests_approval_info.html', approvers=approvers,
                           checkjob=checkjob, last_two_month=last_two_month)


def _send_special_wfh_line_message(staff_accounts, message):
    line_ids = list({staff_account.line_id for staff_account in staff_accounts
                     if staff_account.line_id})
    failed_count = sum(1 for staff_account in staff_accounts if not staff_account.line_id)
    if current_app.debug:
        print(message, line_ids)
        return failed_count
    for batch_start in range(0, len(line_ids), 500):
        batch = line_ids[batch_start:batch_start + 500]
        try:
            line_bot_api.multicast(
                to=batch,
                messages=TextSendMessage(text=message),
            )
        except LineBotApiError:
            failed_count += len(batch)
    return failed_count


def _notify_special_wfh_grant(staff_accounts, special_days, granted_by):
    day_lines = '\n'.join(
        '- {} - {}'.format(special_day.work_date.strftime('%d/%m/%Y'), special_day.name)
        for special_day in sorted(special_days, key=lambda item: item.work_date)
    )
    message = (
        'แจ้งอนุมัติ Work From Home วันพิเศษ\n'
        'ท่านได้รับอนุมัติ Work From Home (WFH) สำหรับวันพิเศษดังต่อไปนี้\n\n'
        '{}\n\n'
        'อนุมัติโดย {}'
    ).format(day_lines, granted_by.personal_info.fullname)
    return _send_special_wfh_line_message(staff_accounts, message)


def _notify_special_wfh_removal(staff_accounts, special_day, removed_by):
    message = (
        'แจ้งยกเลิกอนุมัติ Work From Home วันพิเศษ\n'
        'สิทธิ์ Work From Home (WFH) สำหรับวันพิเศษของท่านถูกยกเลิก\n\n'
        '- {} - {}\n\n'
        'ยกเลิกโดย {}'
    ).format(
        special_day.work_date.strftime('%d/%m/%Y'),
        special_day.name,
        removed_by.personal_info.fullname,
    )
    return _send_special_wfh_line_message(staff_accounts, message)


def _special_wfh_staff_in_scope(special_days, allowed_staff):
    allowed_staff_ids = {staff.id for staff in allowed_staff}
    return {
        special_day.id: [staff for staff in special_day.staff
                         if staff.id in allowed_staff_ids]
        for special_day in special_days
    }


def _get_special_wfh_allowed_staff(account):
    approvers = StaffWorkFromHomeApprover.query.filter_by(
        approver_account_id=account.id, is_active=True
    ).all()
    allowed_staff = {
        approver.requester for approver in approvers
        if approver.requester and approver.requester.is_active
    }

    headed_orgs = Org.query.filter_by(head=account.email).all()
    active_approver_staff_ids = {
        staff_id for staff_id, in StaffWorkFromHomeApprover.query.with_entities(
            StaffWorkFromHomeApprover.staff_account_id
        ).filter_by(is_active=True).all()
    }
    for org in headed_orgs:
        allowed_staff.update(
            staff_account for staff_account in org.active_staff_accounts
            if staff_account.id not in active_approver_staff_ids
        )

    return allowed_staff, approvers, headed_orgs


def _ensure_active_wfh_approver(staff_accounts, approver_account):
    staff_ids = {staff_account.id for staff_account in staff_accounts}
    active_approver_staff_ids = {
        staff_id for staff_id, in StaffWorkFromHomeApprover.query.with_entities(
            StaffWorkFromHomeApprover.staff_account_id
        ).filter(
            StaffWorkFromHomeApprover.staff_account_id.in_(staff_ids),
            StaffWorkFromHomeApprover.is_active.is_(True),
        ).all()
    }
    for staff_account in staff_accounts:
        if staff_account.id in active_approver_staff_ids:
            continue
        approver = StaffWorkFromHomeApprover.query.filter_by(
            staff_account_id=staff_account.id,
            approver_account_id=approver_account.id,
        ).first()
        if approver:
            approver.is_active = True
        else:
            db.session.add(StaffWorkFromHomeApprover(
                requester=staff_account,
                account=approver_account,
                is_active=True,
            ))


@staff.route('/wfh/requests/approval/special-day', methods=['GET', 'POST'])
@login_required
def assign_special_wfh_day_staff():
    allowed_staff, approvers, headed_orgs = _get_special_wfh_allowed_staff(current_user)
    if not approvers and not headed_orgs:
        abort(403)

    today = arrow.now('Asia/Bangkok').date()
    special_days = StaffSpecialWorkFromHomeDay.query.filter(
        StaffSpecialWorkFromHomeDay.work_date >= today
    ).order_by(
        StaffSpecialWorkFromHomeDay.work_date.asc()
    ).all()
    if request.method == 'POST':
        try:
            special_day_ids = {int(value) for value in request.form.getlist('special_day_ids')}
            staff_ids = {int(value) for value in request.form.getlist('staff_ids')}
        except (TypeError, ValueError):
            flash('ข้อมูลที่เลือกไม่ถูกต้อง', 'danger')
            return redirect(url_for('staff.assign_special_wfh_day_staff'))

        selected_days = [special_day for special_day in special_days
                         if special_day.id in special_day_ids]
        if not selected_days:
            flash('กรุณาเลือกวัน WFH พิเศษอย่างน้อยหนึ่งวัน', 'danger')
            return redirect(url_for('staff.assign_special_wfh_day_staff'))
        selected_staff = [staff for staff in allowed_staff if staff.id in staff_ids]
        if not selected_staff:
            flash('กรุณาเลือกบุคลากรอย่างน้อยหนึ่งคน', 'danger')
            return redirect(url_for('staff.assign_special_wfh_day_staff'))
        _ensure_active_wfh_approver(selected_staff, current_user)
        for special_day in selected_days:
            special_day.staff = list({staff.id: staff for staff in special_day.staff + selected_staff}.values())
            db.session.add(special_day)
        db.session.commit()
        for special_day in selected_days:
            refresh_daily_attendance(special_day.work_date,
                                     staff_ids=[staff.id for staff in special_day.staff])
        db.session.commit()
        line_notification_failures = _notify_special_wfh_grant(
            selected_staff, selected_days, current_user
        )
        if line_notification_failures:
            flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ให้บุคลากรบางรายได้', 'warning')
        flash('เพิ่มรายชื่อผู้มีสิทธิ์ WFH สำหรับวันพิเศษเรียบร้อยแล้ว', 'success')
        return redirect(url_for('staff.assign_special_wfh_day_staff'))

    return render_template(
        'staff/wfh_special_day_staff.html',
        special_days=special_days,
        allowed_staff=sorted(allowed_staff, key=lambda staff: staff.fullname),
        assigned_staff_by_day=_special_wfh_staff_in_scope(special_days, allowed_staff),
        editing_day=None,
    )


@staff.route('/wfh/requests/approval/special-day/<int:special_day_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_special_wfh_day_staff(special_day_id):
    allowed_staff, approvers, headed_orgs = _get_special_wfh_allowed_staff(current_user)
    if not approvers and not headed_orgs:
        abort(403)
    special_day = StaffSpecialWorkFromHomeDay.query.get_or_404(special_day_id)
    if request.method == 'POST':
        try:
            staff_ids = {int(value) for value in request.form.getlist('staff_ids')}
        except (TypeError, ValueError):
            flash('ข้อมูลรายชื่อไม่ถูกต้อง', 'danger')
            return redirect(url_for('staff.edit_special_wfh_day_staff', special_day_id=special_day.id))
        selected_staff = [staff for staff in allowed_staff if staff.id in staff_ids]
        if not selected_staff:
            flash('กรุณาเลือกบุคลากรอย่างน้อยหนึ่งคน', 'danger')
            return redirect(url_for('staff.edit_special_wfh_day_staff', special_day_id=special_day.id))
        _ensure_active_wfh_approver(selected_staff, current_user)
        allowed_staff_ids = {staff.id for staff in allowed_staff}
        existing_scoped_staff = [staff for staff in special_day.staff
                                 if staff.id in allowed_staff_ids]
        existing_staff_ids = {staff.id for staff in existing_scoped_staff}
        selected_staff_ids = {staff.id for staff in selected_staff}
        added_staff = [staff for staff in selected_staff
                       if staff.id not in existing_staff_ids]
        removed_staff = [staff for staff in existing_scoped_staff
                         if staff.id not in selected_staff_ids]
        staff_outside_scope = [staff for staff in special_day.staff
                               if staff.id not in allowed_staff_ids]
        special_day.staff = staff_outside_scope + selected_staff
        db.session.add(special_day)
        db.session.commit()
        refresh_daily_attendance(special_day.work_date,
                                 staff_ids=[staff.id for staff in selected_staff + removed_staff])
        db.session.commit()
        line_notification_failures = 0
        if added_staff:
            line_notification_failures += _notify_special_wfh_grant(
                added_staff, [special_day], current_user
            )
        if removed_staff:
            line_notification_failures += _notify_special_wfh_removal(
                removed_staff, special_day, current_user
            )
        if line_notification_failures:
            flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ให้บุคลากรบางรายได้', 'warning')
        flash('แก้ไขรายชื่อผู้มีสิทธิ์ WFH เรียบร้อยแล้ว', 'success')
        return redirect(url_for('staff.assign_special_wfh_day_staff'))

    special_days = StaffSpecialWorkFromHomeDay.query.filter(
        StaffSpecialWorkFromHomeDay.work_date >= arrow.now('Asia/Bangkok').date()
    ).order_by(
        StaffSpecialWorkFromHomeDay.work_date.asc()
    ).all()
    return render_template(
        'staff/wfh_special_day_staff.html',
        special_days=special_days,
        allowed_staff=sorted(allowed_staff, key=lambda staff: staff.fullname),
        assigned_staff_by_day=_special_wfh_staff_in_scope(special_days, allowed_staff),
        editing_day=special_day,
    )


@staff.route('/wfh/requests/approval/pending/<int:req_id>')
@login_required
def pending_wfh_request_for_approval(req_id):
    req = StaffWorkFromHomeRequest.query.get(req_id)
    approver = StaffWorkFromHomeApprover.query.filter_by(account=current_user, requester=req.staff).first()
    approve = StaffWorkFromHomeApproval.query.filter_by(approver=approver, request=req).first()
    if approve:
        return render_template('staff/wfh_record_info_each_request.html', req=req, approver=approver)
    return render_template('staff/wfh_request_pending_approval.html', req=req, approver=approver)


@staff.route('/wfh/requests/approve/<int:req_id>/<int:approver_id>', methods=['GET', 'POST'])
@login_required
def wfh_approve(req_id, approver_id):
    approved = request.args.get("approved")
    if request.method == 'POST':
        comment = request.form.get('approval_comment')
        approval = StaffWorkFromHomeApproval(
            request_id=req_id,
            approver_id=approver_id,
            updated_at=tz.localize(datetime.today()),
            is_approved=True if approved == 'yes' else False,
            approval_comment=comment if comment != "" else None
        )
        db.session.add(approval)
        db.session.commit()
        flash('อนุมัติ WFH ให้บุคลากรในสังกัดเรียบร้อย หากเปิดบน Line สามารถปิดหน้าต่างนี้ได้ทันที', 'success')

        req = StaffWorkFromHomeRequest.query.get(req_id)
        if approval.is_approved is True:
            approve_msg = u'การขออนุมัติWFHเรื่อง {} ได้รับการอนุมัติโดย {} เรียบร้อยแล้ว รายละเอียดเพิ่มเติม {}' \
                .format(req.detail, current_user.personal_info.fullname,
                        url_for("staff.show_wfh_approval", request_id=req_id, _external=True, _scheme='https'))
        else:
            approve_msg = u'การขออนุมัติ WFH เรื่อง {} ไม่ได้รับการอนุมัติโดย {} รายละเอียดเพิ่มเติม {}' \
                .format(req.detail, current_user.personal_info.fullname,
                        url_for("staff.show_wfh_approval", request_id=req_id, _external=True, _scheme='https'))
        if req.notify_to_line and req.staff.line_id:
            if not current_app.debug:
                try:
                    line_bot_api.push_message(to=req.staff.line_id, messages=TextSendMessage(text=approve_msg))
                except LineBotApiError:
                    flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
            else:
                print(approve_msg, req.staff.id)
        approve_title = u'แจ้งสถานะการอนุมัติ WFH'
        if not current_app.debug:
            send_mail([req.staff.email + "@mahidol.ac.th"], approve_title, approve_msg)
        else:
            print([req.staff.email + "@mahidol.ac.th"], approve_title, approve_msg)
        return redirect(url_for('staff.show_wfh_requests_for_approval'))
    if approved is not None:
        return render_template('staff/wfh_request_pending_approval_comment.html')
    else:
        return redirect(url_for('staff.pending_wfh_request_for_approval', req_id=req_id))


@staff.route('/wfh/requests/approved/list/<int:requester_id>')
@login_required
def show_wfh_approved_list_each_person(requester_id):
    requester = StaffWorkFromHomeRequest.query.filter_by(staff_account_id=requester_id)
    requester_staff = StaffAccount.query.get_or_404(requester_id)
    special_wfh_days = StaffSpecialWorkFromHomeDay.query.filter(
        StaffSpecialWorkFromHomeDay.staff.any(id=requester_id)
    ).order_by(StaffSpecialWorkFromHomeDay.work_date.asc()).all()

    return render_template('staff/wfh_all_approved_list_each_person.html',
                           requester=requester, requester_staff=requester_staff,
                           special_wfh_days=special_wfh_days)


@staff.route('/wfh/requests/<int:request_id>/approvals')
@login_required
def show_wfh_approval(request_id):
    req = StaffWorkFromHomeRequest.query.get(request_id)
    return render_template('staff/wfh_approval_status.html', req=req)


# Deleted
# @staff.route('/wfh/<int:request_id>/info/edit-detail/<detail_id>',methods=['GET', 'POST'])
# @login_required
# def edit_wfh_job_detail(request_id, detail_id):
#     detail = StaffWorkFromHomeJobDetail.query.get(detail_id)
#     if request.method == 'POST':
#         detail.activity = request.form.get('activity')
#         db.session.add(detail)
#         db.session.commit()
#         return redirect(url_for('staff.wfh_show_request_info', request_id=request_id))
#     detail = StaffWorkFromHomeJobDetail.query.get(detail_id)
#     return render_template('staff/edit_wfh_job_detail.html', detail=detail, request_id=request_id)
#
#
# @staff.route('/wfh/<int:request_id>/info/finish-job-detail/<detail_id>')
# @login_required
# def finish_wfh_job_detail(request_id, detail_id):
#     detail = StaffWorkFromHomeJobDetail.query.get(detail_id)
#     if detail:
#         detail.status = True
#         db.session.add(detail)
#         db.session.commit()
#         return redirect(url_for('staff.wfh_show_request_info', request_id=request_id))
#
#
# @staff.route('/wfh/info/cancel-job-detail/<detail_id>')
# @login_required
# def cancel_wfh_job_detail(detail_id):
#     detail = StaffWorkFromHomeJobDetail.query.get(detail_id)
#     if detail:
#         db.session.delete(detail)
#         db.session.commit()
#         return redirect(url_for('staff.wfh_show_request_info', request_id=detail.wfh_id))
#
#
# @staff.route('/wfh/<int:request_id>/info/unfinish-job-detail/<detail_id>')
# @login_required
# def unfinish_wfh_job_detail(request_id, detail_id):
#     detail = StaffWorkFromHomeJobDetail.query.get(detail_id)
#     if detail:
#         detail.status = False
#         db.session.add(detail)
#         db.session.commit()
#         return redirect(url_for('staff.wfh_show_request_info', request_id=request_id))


# @staff.route('/wfh/<int:request_id>/info/add-overall-result',
#              methods=['GET', 'POST'])
# @login_required
# def add_overall_result_work_from_home(request_id):
#     if request.method == 'POST':
#         form = request.form
#         result = StaffWorkFromHomeCheckedJob(
#             overall_result=form.get('overall_result'),
#             finished_at=tz.localize(datetime.today()),
#             request_id=request_id
#         )
#         db.session.add(result)
#         db.session.commit()
#         wfhreq = StaffWorkFromHomeRequest.query.get(request_id)
#         detail = StaffWorkFromHomeJobDetail.query.filter_by(wfh_id=request_id)
#         check = StaffWorkFromHomeCheckedJob.query.filter_by(request_id=request_id)
#         return render_template('staff/wfh_record_info_each_request_subordinate.html',
#                                req=wfhreq, job_detail=detail, checkjob=check)
#
#     else:
#         wfhreq = StaffWorkFromHomeRequest.query.get(request_id)
#         detail = StaffWorkFromHomeJobDetail.query.filter_by(wfh_id=request_id)
#         return render_template('staff/wfh_add_overall_result.html', wfhreq=wfhreq, detail=detail)


# @staff.route('wfh/<int:request_id>/check/<int:check_id>',
#              methods=['GET', 'POST'])
# @login_required
# def comment_wfh_request(request_id, check_id):
#     checkjob = StaffWorkFromHomeCheckedJob.query.get(check_id)
#     approval = StaffWorkFromHomeApproval.query.filter(and_(StaffWorkFromHomeApproval.request_id == request_id,
#                                                            StaffWorkFromHomeApproval.approver.has(
#                                                                account=current_user))).first()
#     if request.method == 'POST':
#         checkjob.id = check_id,
#         if not approval.approval_comment:
#             approval.approval_comment = request.form.get('approval_comment')
#         else:
#             approval.approval_comment += "," + request.form.get('approval_comment')
#         approval.checked_at = tz.localize(datetime.today())
#         db.session.add(checkjob)
#         db.session.commit()
#         return redirect(url_for('staff.show_wfh_requests_for_approval'))
#
#     else:
#         req = StaffWorkFromHomeRequest.query.get(request_id)
#         job_detail = StaffWorkFromHomeJobDetail.query.filter_by(wfh_id=request_id)
#         check = StaffWorkFromHomeCheckedJob.query.filter_by(id=check_id)
#         return render_template('staff/wfh_approval_comment.html', req=req, job_detail=job_detail,
#                                checkjob=check)


@staff.route('wfh/<int:request_id>/record/info',
             methods=['GET', 'POST'])
@login_required
def record_each_request_wfh_request(request_id):
    req = StaffWorkFromHomeRequest.query.get(request_id)
    job_detail = StaffWorkFromHomeJobDetail.query.filter_by(wfh_id=request_id)
    check = StaffWorkFromHomeCheckedJob.query.filter_by(request_id=request_id)
    return render_template('staff/wfh_record_info_each_request.html', req=req, job_detail=job_detail,
                           checkjob=check)


@staff.route('/wfh/requests/list', methods=['GET', 'POST'])
@login_required
def wfh_requests_list():
    if request.method == 'POST':
        form = request.form
        start_dt, end_dt = form.get('dates').split(' - ')
        start_date = datetime.strptime(start_dt, '%d/%m/%Y')
        end_date = datetime.strptime(end_dt, '%d/%m/%Y')

        wfh_request = StaffWorkFromHomeRequest.query.filter(and_(StaffWorkFromHomeRequest.start_datetime >= start_date,
                                                                 StaffWorkFromHomeRequest.end_datetime <= end_date))
        return render_template('staff/wfh_request_result_by_date.html', request=wfh_request,
                               start_date=start_date.date(), end_date=end_date.date())
    else:
        can_manage_special_days = hr_permission.can()
        special_wfh_days = StaffSpecialWorkFromHomeDay.query.order_by(
            StaffSpecialWorkFromHomeDay.work_date.desc()
        ).limit(20).all() if can_manage_special_days else []
        return render_template(
            'staff/wfh_request_info_by_date.html',
            can_manage_special_days=can_manage_special_days,
            special_wfh_days=special_wfh_days,
        )


@staff.route('/wfh/special-days', methods=['POST'])
@login_required
def create_special_wfh_day():
    if not hr_permission.can():
        abort(403)

    work_date_raw = (request.form.get('work_date') or '').strip()
    name = (request.form.get('name') or '').strip()
    if not work_date_raw or not name:
        flash('กรุณาระบุวันที่และชื่อวัน', 'danger')
        return redirect(url_for('staff.wfh_requests_list'))

    try:
        work_date = datetime.strptime(work_date_raw, '%Y-%m-%d').date()
    except ValueError:
        flash('รูปแบบวันที่ไม่ถูกต้อง', 'danger')
        return redirect(url_for('staff.wfh_requests_list'))

    if StaffSpecialWorkFromHomeDay.query.filter_by(work_date=work_date).first():
        flash('มีวัน WFH พิเศษสำหรับวันที่นี้แล้ว', 'danger')
        return redirect(url_for('staff.wfh_requests_list'))

    special_day = StaffSpecialWorkFromHomeDay(
        work_date=work_date,
        name=name,
        created_by=current_user,
    )
    db.session.add(special_day)
    db.session.commit()
    flash('บันทึกวัน WFH พิเศษเรียบร้อยแล้ว', 'success')
    return redirect(url_for('staff.wfh_requests_list'))


@staff.route('/for-hr/wfh/approvers',
             methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def show_wfh_approvers():
    org_id = request.args.get('deptid', type=int)
    departments = Org.query.order_by(Org.id.asc()).all()
    department_options = organizations_in_hierarchy(departments)
    if org_id is None:
        account_query = StaffAccount.query.filter(StaffAccount.personal_info.has(retired=False))
    else:
        selected_org = Org.query.get(org_id)
        org_ids = get_org_and_children_ids(selected_org) if selected_org else [org_id]
        account_query = StaffAccount.query.filter(StaffAccount.personal_info.has(StaffPersonalInfo.org_id.in_(org_ids))) \
            .filter(or_(StaffAccount.personal_info.has(retired=False),
                        StaffAccount.personal_info.has(retired=None)))

    return render_template('staff/wfh_show_approver.html',
                           sel_dept=org_id, account_list=account_query,
                           departments=[
                               {'id': department.id, 'name': department.name, 'depth': depth}
                               for department, depth in department_options
                           ])


@staff.route('/for-hr/wfh/approvers/requester/<int:requester_id>',
             methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def wfh_manage_requester(requester_id):
    if request.method == 'POST':
        approver_account = StaffAccount.query.filter_by(personal_id=int(request.form.get('staffname'))).first()
        if approver_account:
            find_approver = StaffWorkFromHomeApprover.query.filter_by \
                (approver_account_id=approver_account.id, staff_account_id=requester_id).first()
            if find_approver:
                flash('ไม่สามารถเพิ่มผู้อนุมัติได้เนื่องจากมีผู้อนุมัตินี้อยู่แล้ว', 'warning')
            else:
                createapprover = StaffWorkFromHomeApprover(
                    approver_account_id=approver_account.id,
                    staff_account_id=requester_id
                )
                db.session.add(createapprover)
                db.session.commit()
                flash('เพิ่มผู้อนุมัติเรียบร้อยแล้ว', 'success')
        else:
            flash('ไม่พบชื่อผู้อนุมัติ', 'danger')

    requester = StaffWorkFromHomeApprover.query.filter_by(staff_account_id=requester_id)
    requester_name = StaffWorkFromHomeApprover.query.filter_by(staff_account_id=requester_id).first()
    name = StaffAccount.query.filter_by(id=requester_id).first()
    return render_template('staff/wfh_manage_requester.html', approvers=requester,
                           requester_name=requester_name, name=name)


@staff.route('/for-hr/wfh/approvers/edit/<int:approver_id>/<int:requester_id>/change-active-status')
@hr_permission.require()
@login_required
def wfh_change_active_status(approver_id, requester_id):
    approver = StaffWorkFromHomeApprover.query.filter_by(approver_account_id=approver_id,
                                                         staff_account_id=requester_id).first()
    approver.is_active = True if not approver.is_active else False
    db.session.add(approver)
    db.session.commit()
    flash('แก้ไขสถานะการอนุมัติเรียบร้อยแล้ว', 'success')
    return redirect(request.referrer)


@staff.route('/for-hr/wfh/approvers/add/<int:approver_id>',
             methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def wfh_manage_approver(approver_id):
    if request.method == 'POST':
        staff_account = StaffAccount.query.filter_by(personal_id=int(request.form.get('staffname'))).first()
        if staff_account:
            find_requester = StaffWorkFromHomeApprover.query.filter_by \
                (approver_account_id=approver_id, staff_account_id=staff_account.id).first()
            if find_requester:
                flash('ไม่สามารถเพิ่มบุคลากรท่านนี้ได้ เนื่องจากมีข้อมูลบุคลากรท่านนี้อยู่แล้ว', 'warning')
            else:
                createrequester = StaffWorkFromHomeApprover(
                    staff_account_id=staff_account.id,
                    approver_account_id=approver_id
                )
                db.session.add(createrequester)
                db.session.commit()
                flash('เพิ่มบุคลากรเรียบร้อยแล้ว', 'success')
        else:
            flash('ไม่พบชื่อบุคลากร', 'success')
    approvers = StaffWorkFromHomeApprover.query.filter_by(approver_account_id=approver_id)
    return render_template('staff/wfh_manage_approver.html', approvers=approvers)


@staff.route('/for-hr')
@hr_permission.require()
@login_required
def for_hr():
    return render_template('staff/HR/index.html')


@staff.route('/api/for-hr/login-report')
@hr_permission.require()
@login_required
def get_hr_login_summary_report_data():
    description = {'date': ("date", "Day"), 'heads': ("number", "heads")}
    data = defaultdict(int)
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    for rec in StaffWorkLogin.query.filter(StaffWorkLogin.start_datetime.between(START_FISCAL_DATE, END_FISCAL_DATE)):
        data[rec.start_datetime.date()] += 1

    count_data = []
    for date, heads in data.items():
        count_data.append({
            'date': date,
            'heads': heads
        })

    data_table = gviz_api.DataTable(description)
    data_table.LoadData(count_data)
    return data_table.ToJSon(columns_order=('date', 'heads'))


def _parse_hr_login_report_datetime(value, default):
    if not value:
        return default
    parsed = parser.isoparse(value)
    if parsed.tzinfo is None:
        return tz.localize(parsed)
    return parsed.astimezone(tz)


@staff.route('/api/for-hr/login-report/summary')
@hr_permission.require()
@login_required
def get_hr_login_summary_report_summary():
    now = datetime.now(tz)
    default_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start_datetime = _parse_hr_login_report_datetime(request.args.get('start'), default_start)
    end_datetime = _parse_hr_login_report_datetime(request.args.get('end'), now)
    if start_datetime > end_datetime:
        start_datetime, end_datetime = end_datetime, start_datetime

    employees = StaffPersonalInfo.query.filter(*_active_staff_filters()).all()
    employees_by_id = {
        employee.staff_account.id: employee
        for employee in employees
        if employee.staff_account is not None
    }
    staff_ids = list(employees_by_id)

    records = []
    if staff_ids:
        records = StaffWorkLogin.query.filter(
            StaffWorkLogin.staff_id.in_(staff_ids),
            or_(
                StaffWorkLogin.start_datetime.between(start_datetime, end_datetime),
                StaffWorkLogin.end_datetime.between(start_datetime, end_datetime),
            )
        ).all()

    checkin_staff_ids = {
        record.staff_id for record in records
        if record.start_datetime is not None
    }

    academic_total = sum(1 for employee in employees_by_id.values() if employee.academic_staff)
    non_academic_total = len(employees_by_id) - academic_total
    academic_missed = sum(
        1 for staff_id, employee in employees_by_id.items()
        if employee.academic_staff and staff_id not in checkin_staff_ids
    )
    non_academic_missed = sum(
        1 for staff_id, employee in employees_by_id.items()
        if not employee.academic_staff and staff_id not in checkin_staff_ids
    )

    daily_rows = _daily_work_login_rows(records)
    incomplete_checkouts = sum(1 for row in daily_rows if row['start'] and not row['end'])
    incomplete_checkins = sum(1 for record in records if record.start_datetime is None)
    manual_records = sum(1 for record in records if record.creator_id is not None)

    def percentage(value, total):
        return round((value / total) * 100, 1) if total else 0.0

    return jsonify({
        'date_range': {
            'start': start_datetime.isoformat(),
            'end': end_datetime.isoformat(),
        },
        'employees': {
            'total': len(employees_by_id),
            'academic': {
                'total': academic_total,
                'missed_checkin': academic_missed,
                'missed_percentage': percentage(academic_missed, academic_total),
            },
            'non_academic': {
                'total': non_academic_total,
                'missed_checkin': non_academic_missed,
                'missed_percentage': percentage(non_academic_missed, non_academic_total),
            },
        },
        'incomplete_checkins': incomplete_checkins,
        'incomplete_checkouts': incomplete_checkouts,
        'manual_records': manual_records,
    })


@staff.route('/api/for-hr/daily-absences')
@hr_permission.require()
@login_required
def get_hr_daily_absences():
    requested_date = request.args.get('date')
    staff_type = request.args.get('staff_type', 'all')
    if staff_type not in {'all', 'academic', 'non_academic'}:
        return jsonify({'error': 'Invalid staff_type.'}), 400
    if requested_date:
        attendance_date = datetime.strptime(requested_date, '%Y-%m-%d').date()
    else:
        attendance_date = datetime.now(tz).date() - timedelta(days=1)

    snapshots_query = StaffDailyAttendance.query.filter_by(
        attendance_date=attendance_date,
        status='absent',
    ).join(StaffAccount, StaffDailyAttendance.staff_id == StaffAccount.id).join(
        StaffPersonalInfo,
        StaffAccount.personal_id == StaffPersonalInfo.id,
    ).filter(
        StaffPersonalInfo.retirement_date.is_(None),
        StaffPersonalInfo.resignation_date.is_(None),
        or_(
            StaffPersonalInfo.retired.is_(False),
            StaffPersonalInfo.retired.is_(None),
        ),
    )
    if staff_type == 'academic':
        snapshots_query = snapshots_query.filter(StaffPersonalInfo.academic_staff.is_(True))
    elif staff_type == 'non_academic':
        snapshots_query = snapshots_query.filter(or_(
            StaffPersonalInfo.academic_staff.is_(False),
            StaffPersonalInfo.academic_staff.is_(None),
        ))
    snapshots = snapshots_query.all()
    snapshots.sort(key=lambda snapshot: snapshot.staff.fullname)
    return jsonify({
        'date': attendance_date.isoformat(),
        'staff_type': staff_type,
        'count': len(snapshots),
        'absences': [
            {
                'staff_id': snapshot.staff_id,
                'name': snapshot.staff.fullname,
                'email': snapshot.staff.email,
                'department': getattr(getattr(snapshot.staff.personal_info, 'org', None), 'name', None),
                'status': snapshot.status,
                'calculated_at': snapshot.calculated_at.isoformat() if snapshot.calculated_at else None,
            }
            for snapshot in snapshots
        ],
    })


@staff.route('/api/for-hr/wfh-report')
@hr_permission.require()
@login_required
def get_hr_wfh_summary_report_data():
    description = {'date': ("date", "Day"), 'heads': ("number", "heads")}
    data = defaultdict(int)
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    for rec in StaffWorkFromHomeRequest.query \
            .filter(StaffWorkFromHomeRequest.start_datetime.between(START_FISCAL_DATE, END_FISCAL_DATE)):
        if not rec.cancelled_at and rec.get_unapproved:
            data[rec.start_datetime.date()] += 1

    count_data = []
    for date, heads in data.items():
        count_data.append({
            'date': date,
            'heads': heads
        })

    data_table = gviz_api.DataTable(description)
    data_table.LoadData(count_data)
    return data_table.ToJSon(columns_order=('date', 'heads'))


@staff.route('/api/for-hr/leave-report')
@hr_permission.require()
@login_required
def get_hr_leave_summary_report_data():
    description = {'date': ("date", "Day"), 'heads': ("number", "heads")}
    data = defaultdict(int)
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    for rec in StaffLeaveRequest.query \
            .filter(StaffLeaveRequest.start_datetime.between(START_FISCAL_DATE, END_FISCAL_DATE)):
        if not rec.cancelled_at and not rec.get_unapproved:
            data[rec.start_datetime.date()] += 1

    count_data = []
    for date, heads in data.items():
        count_data.append({
            'date': date,
            'heads': heads
        })

    data_table = gviz_api.DataTable(description)
    data_table.LoadData(count_data)
    return data_table.ToJSon(columns_order=('date', 'heads'))


@staff.route('/api/for-hr/login-time')
@hr_permission.require()
@login_required
def get_hr_login_time_data():
    description = {'timeofday': ("timeofday", "Time"), 'heads': ("number", "heads")}
    local_start = func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime)
    grouped_rows = (
        db.session.query(
            extract('hour', local_start).label('hour'),
            extract('minute', local_start).label('minute'),
            func.count(StaffWorkLogin.id).label('heads'),
        )
        .filter(StaffWorkLogin.start_datetime.isnot(None))
        .group_by(
            extract('hour', local_start),
            extract('minute', local_start),
        )
        .order_by(
            extract('hour', local_start),
            extract('minute', local_start),
        )
        .all()
    )
    count_data = [
        {
            'timeofday': [int(row.hour), int(row.minute), 0],
            'heads': int(row.heads),
        }
        for row in grouped_rows
    ]

    data_table = gviz_api.DataTable(description)
    data_table.LoadData(count_data)
    return data_table.ToJSon()


@staff.route('/for-hr/login-report')
@hr_permission.require()
@login_required
def hr_login_summary_report():
    now = datetime.now(tz)
    report_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    active_staff = StaffPersonalInfo.query.filter(
        StaffPersonalInfo.retirement_date == None,
        StaffPersonalInfo.resignation_date == None,
        or_(StaffPersonalInfo.retired == False, StaffPersonalInfo.retired.is_(None)),
    ).order_by(StaffPersonalInfo.th_firstname, StaffPersonalInfo.en_firstname).all()
    return render_template(
        'staff/hr_login_summary_report.html',
        report_start=report_start,
        report_end=now,
        quota_staff=active_staff,
    )


@staff.route('/for-hr/daily-attendance-report')
@hr_permission.require()
@login_required
def hr_daily_attendance_report():
    today = datetime.now(tz).date()
    default_start = today.replace(day=1)
    staff_type = request.args.get('staff_type', 'all')
    if staff_type not in {'all', 'academic', 'non_academic'}:
        staff_type = 'all'
    selected_org_id = request.args.get('org_id', type=int)
    all_organizations = request.args.get('org_id') == 'all'

    def parse_date(value, default):
        if not value:
            return default
        try:
            return datetime.strptime(value, '%Y-%m-%d').date()
        except ValueError:
            return default

    start_date = parse_date(request.args.get('start'), default_start)
    end_date = parse_date(request.args.get('end'), today)
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    email_preview_requested = request.args.get('email_preview') == '1'
    if email_preview_requested:
        staff_type = 'non_academic'
        end_date = today.replace(day=1) - timedelta(days=1)
        start_date = end_date.replace(day=1)

    active_org_ids = {
        org_id for (org_id,) in db.session.query(StaffPersonalInfo.org_id)
        .join(StaffAccount, StaffPersonalInfo.id == StaffAccount.personal_id)
        .filter(*_active_staff_filters())
        .filter(StaffPersonalInfo.org_id.isnot(None))
        .distinct()
        .all()
        if org_id is not None
    }
    all_orgs = Org.query.all()
    parent_by_id = {org.id: org.parent_id for org in all_orgs}
    selectable_org_ids = organization_ids_with_ancestors(active_org_ids, parent_by_id)
    organizations = (
        sorted(
            (org for org in all_orgs if org.id in selectable_org_ids),
            key=lambda org: (org.name or '').casefold(),
        )
        if selectable_org_ids else []
    )

    selected_org = next((org for org in organizations if org.id == selected_org_id), None)
    report_requested = all_organizations or selected_org is not None
    template_name = 'staff/hr_daily_attendance_report.html'
    filters = {
        'start_date': start_date,
        'end_date': end_date,
        'staff_type': staff_type,
        'organizations': organizations,
        'selected_org': selected_org,
        'all_organizations': all_organizations,
        'report_requested': report_requested,
    }
    if not report_requested:
        return render_template(template_name, **filters)

    staff_type_filter = None
    if staff_type == 'academic':
        staff_type_filter = StaffPersonalInfo.academic_staff.is_(True)
    elif staff_type == 'non_academic':
        staff_type_filter = or_(
            StaffPersonalInfo.academic_staff.is_(False),
            StaffPersonalInfo.academic_staff.is_(None),
        )
    staff_filters = list(_active_staff_filters())
    if selected_org is not None:
        children_by_parent = defaultdict(list)
        for org in all_orgs:
            if org.parent_id is not None:
                children_by_parent[org.parent_id].append(org.id)
        organization_scope_ids = {selected_org_id}
        pending_org_ids = [selected_org_id]
        while pending_org_ids:
            parent_org_id = pending_org_ids.pop()
            for child_org_id in children_by_parent.get(parent_org_id, []):
                if child_org_id not in organization_scope_ids:
                    organization_scope_ids.add(child_org_id)
                    pending_org_ids.append(child_org_id)
        staff_filters.append(StaffPersonalInfo.org_id.in_(organization_scope_ids))
    if staff_type_filter is not None:
        staff_filters.append(staff_type_filter)
    snapshot_filters = [
        StaffDailyAttendance.attendance_date.between(start_date, end_date),
        *staff_filters,
    ]

    grouped_rows = (
        db.session.query(
            StaffDailyAttendance.attendance_date,
            StaffDailyAttendance.status,
            func.count(StaffDailyAttendance.id),
        )
        .join(StaffAccount, StaffDailyAttendance.staff_id == StaffAccount.id)
        .join(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
        .filter(*snapshot_filters)
        .group_by(StaffDailyAttendance.attendance_date, StaffDailyAttendance.status)
        .order_by(StaffDailyAttendance.attendance_date.asc())
        .all()
    )

    status_order = ('present', 'absent', 'leave', 'work_from_home', 'holiday', 'weekend')
    status_labels = {
        'present': 'ลงเวลาปกติ',
        'absent': 'ไม่พบการลงเวลา',
        'leave': 'ลา',
        'work_from_home': 'ทำงานที่บ้าน',
        'holiday': 'วันหยุด',
        'weekend': 'เสาร์-อาทิตย์',
    }
    counts_by_date = defaultdict(lambda: defaultdict(int))
    totals = defaultdict(int)
    for attendance_date, status, count in grouped_rows:
        counts_by_date[attendance_date][status] = int(count)
        totals[status] += int(count)

    source_rows = (
        db.session.query(
            StaffDailyAttendance.source,
            func.count(StaffDailyAttendance.id),
        )
        .join(StaffAccount, StaffDailyAttendance.staff_id == StaffAccount.id)
        .join(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
        .filter(*snapshot_filters)
        .group_by(StaffDailyAttendance.source)
        .all()
    )
    source_counts = defaultdict(int)
    for source, count in source_rows:
        source_counts[source or 'unknown'] = int(count)

    staff_snapshot_rows = (
        db.session.query(StaffDailyAttendance, StaffPersonalInfo)
        .join(StaffAccount, StaffDailyAttendance.staff_id == StaffAccount.id)
        .join(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
        .filter(*snapshot_filters)
        .order_by(StaffPersonalInfo.th_firstname.asc(), StaffPersonalInfo.en_firstname.asc())
        .all()
    )
    staff_rows_by_id = {}
    active_staff_rows = (
        db.session.query(StaffPersonalInfo, StaffAccount)
        .join(StaffAccount, StaffAccount.personal_id == StaffPersonalInfo.id)
        .filter(*staff_filters)
        .order_by(StaffPersonalInfo.th_firstname.asc(), StaffPersonalInfo.en_firstname.asc())
        .all()
    )
    for personal_info, staff_account in active_staff_rows:
        staff_rows_by_id[staff_account.id] = {
            'staff_id': staff_account.id,
            'name': personal_info.fullname,
            'quota_limit': _current_login_quota_period(end_date, personal_info)[2],
            'normal_checkin': 0,
            'approved_request': 0,
            'hr_manual': 0,
            'other_present': 0,
            'seminar': 0,
            'late_checkins': 0,
            'short_hours_days': 0,
            'absent': 0,
            'leave': 0,
            'work_from_home': 0,
            'holiday': 0,
            'weekend': 0,
            'total': 0,
            'work_days': 0,
        }
    for snapshot, personal_info in staff_snapshot_rows:
        row = staff_rows_by_id.setdefault(snapshot.staff_id, {
            'staff_id': snapshot.staff_id,
            'name': personal_info.fullname,
            'quota_limit': _current_login_quota_period(end_date, personal_info)[2],
            'normal_checkin': 0,
            'approved_request': 0,
            'hr_manual': 0,
            'other_present': 0,
            'seminar': 0,
            'late_checkins': 0,
            'short_hours_days': 0,
            'absent': 0,
            'leave': 0,
            'work_from_home': 0,
            'holiday': 0,
            'weekend': 0,
            'total': 0,
            'work_days': 0,
        })
        row['total'] += 1
        if snapshot.status not in ('holiday', 'weekend'):
            row['work_days'] += 1
        half_day_period = _approved_half_day_leave_period(
            personal_info.staff_account, snapshot.attendance_date
        )
        # Leave can coexist with a check-in; count its duration independently
        # of the snapshot's primary attendance status.
        if half_day_period and snapshot.status not in ('holiday', 'weekend'):
            row['leave'] += 0.5
        if snapshot.status == 'present':
            is_late, is_short_hours = _daily_attendance_alerts(snapshot, half_day_period)
            if is_late:
                row['late_checkins'] += 1
            if is_short_hours:
                row['short_hours_days'] += 1
            if snapshot.source == 'approved_request':
                row['approved_request'] += 1
            elif snapshot.source == 'hr_manual':
                row['hr_manual'] += 1
            elif snapshot.source in (None, 'scan'):
                row['normal_checkin'] += 1
            else:
                row['other_present'] += 1
        elif snapshot.status == 'leave':
            if not half_day_period:
                row['leave'] += 1
        elif snapshot.status in row:
            row[snapshot.status] += 1

    staff_rows = sorted(staff_rows_by_id.values(), key=lambda row: row['name'])
    range_start = tz.localize(datetime.combine(start_date, datetime.min.time()))
    range_end = tz.localize(datetime.combine(end_date, datetime.max.time()))
    location_records = (
        db.session.query(
            StaffWorkLogin.staff_id,
            StaffWorkLogin.record_source,
            StaffWorkLogin.note,
            StaffWorkLogin.start_datetime,
            StaffWorkLogin.end_datetime,
            StaffWorkLogin.num_scans,
        )
        .join(StaffAccount, StaffWorkLogin.staff_id == StaffAccount.id)
        .join(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
        .filter(StaffWorkLogin.start_datetime.between(range_start, range_end), *staff_filters)
        .all()
    )
    location_checkins = sorted(
        (
            location for location in _login_location_frequencies(
                location_records, {record.staff_id for record in location_records}, start_date, end_date
            )
            if location['checkins']
        ),
        key=lambda location: (-location['checkins'], location['name']),
    )
    daily_rows = []
    current_date = start_date
    while current_date <= end_date:
        date_counts = counts_by_date[current_date]
        daily_rows.append({
            'date': current_date,
            'counts': {status: date_counts.get(status, 0) for status in status_order},
            'total': sum(date_counts.values()),
        })
        current_date += timedelta(days=1)

    snapshot_rows = sum(totals.values())
    snapshot_updated_at = (
        db.session.query(func.max(StaffDailyAttendance.calculated_at))
        .join(StaffAccount, StaffDailyAttendance.staff_id == StaffAccount.id)
        .join(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
        .filter(*snapshot_filters)
        .scalar()
    )
    staff_count = (
        db.session.query(func.count(func.distinct(StaffDailyAttendance.staff_id)))
        .join(StaffAccount, StaffDailyAttendance.staff_id == StaffAccount.id)
        .join(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
        .filter(*snapshot_filters)
        .scalar()
    ) or 0
    total_worked_minutes = int(
        db.session.query(func.coalesce(func.sum(StaffDailyAttendance.worked_minutes), 0))
        .join(StaffAccount, StaffDailyAttendance.staff_id == StaffAccount.id)
        .join(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
        .filter(*snapshot_filters)
        .scalar()
        or 0
    )

    report_context = {
        **filters,
        'status_order': status_order,
        'status_labels': status_labels,
        'totals': totals,
        'source_counts': source_counts,
        'snapshot_rows': snapshot_rows,
        'snapshot_updated_at': snapshot_updated_at,
        'staff_count': staff_count,
        'total_worked_minutes': total_worked_minutes,
        'staff_rows': staff_rows,
        'daily_rows': daily_rows,
        'location_checkins': location_checkins,
    }
    if email_preview_requested and selected_org is not None:
        quota_dashboard = _build_login_summary_dashboard(start_date, end_date, selected_org.id)
        quota_dashboard['employees'] = [
            employee for employee in quota_dashboard['employees']
            if not employee.get('academic_staff')
        ]
        quota_groups = {'low': 0, 'medium': 0, 'high': 0}
        for employee in quota_dashboard['employees']:
            usage_percent = (
                100 * employee['quota_used'] / employee['quota_limit']
                if employee['quota_limit'] else 0
            )
            employee['quota_percent'] = min(100, usage_percent)
            if usage_percent > 80:
                quota_groups['high'] += 1
            elif usage_percent > 50:
                quota_groups['medium'] += 1
            else:
                quota_groups['low'] += 1
        return render_template(
            'staff/hr_daily_attendance_email_preview.html',
            **report_context,
            total_work_days=len(_working_dates_between(start_date, end_date)) * len(staff_rows),
            quota_dashboard=quota_dashboard,
            quota_groups=quota_groups,
            report_url=url_for(
                'staff.hr_daily_attendance_report',
                start=start_date.isoformat(), end=end_date.isoformat(),
                org_id=selected_org.id, staff_type=staff_type,
            ),
        )
    return render_template(template_name, **report_context)


def _organization_descendant_ids(root_org_id, organizations=None):
    organizations = organizations if organizations is not None else Org.query.all()
    children_by_parent = defaultdict(list)
    for organization in organizations:
        if organization.parent_id is not None:
            children_by_parent[organization.parent_id].append(organization.id)
    result = {root_org_id}
    pending = [root_org_id]
    while pending:
        parent_id = pending.pop()
        for child_id in children_by_parent.get(parent_id, []):
            if child_id not in result:
                result.add(child_id)
                pending.append(child_id)
    return result


def _build_monthly_attendance_email_context(organization, start_date, end_date):
    organizations = Org.query.all()
    organization_ids = _organization_descendant_ids(organization.id, organizations)
    non_academic_filter = or_(
        StaffPersonalInfo.academic_staff.is_(False),
        StaffPersonalInfo.academic_staff.is_(None),
    )
    active_staff = (
        db.session.query(StaffPersonalInfo, StaffAccount)
        .join(StaffAccount, StaffAccount.personal_id == StaffPersonalInfo.id)
        .filter(
            StaffPersonalInfo.org_id.in_(organization_ids),
            *_active_staff_filters(),
            non_academic_filter,
        )
        .order_by(StaffPersonalInfo.th_firstname.asc(), StaffPersonalInfo.en_firstname.asc())
        .all()
    )
    staff_ids = [account.id for _, account in active_staff]
    personal_info_by_staff_id = {account.id: personal_info for personal_info, account in active_staff}
    snapshots = (
        StaffDailyAttendance.query.filter(
            StaffDailyAttendance.staff_id.in_(staff_ids),
            StaffDailyAttendance.attendance_date.between(start_date, end_date),
        ).order_by(StaffDailyAttendance.attendance_date.asc()).all()
        if staff_ids else []
    )
    totals = defaultdict(int)
    late_days = 0
    underworked_days = 0
    for snapshot in snapshots:
        totals[snapshot.status] += 1
        if snapshot.status == 'present':
            personal_info = personal_info_by_staff_id.get(snapshot.staff_id)
            half_day_period = _approved_half_day_leave_period(
                personal_info.staff_account, snapshot.attendance_date,
            ) if personal_info else None
            is_late, is_underworked = _daily_attendance_alerts(snapshot, half_day_period)
            late_days += int(is_late)
            underworked_days += int(is_underworked)

    quota_dashboard = _build_login_summary_dashboard(start_date, end_date, organization.id)
    quota_employees = [
        employee for employee in quota_dashboard['employees']
        if not employee.get('academic_staff')
    ]
    quota_groups = {'low': 0, 'medium': 0, 'high': 0}
    for employee in quota_employees:
        usage_percent = (
            100 * employee['quota_used'] / employee['quota_limit']
            if employee['quota_limit'] else 0
        )
        employee['quota_percent'] = min(100, usage_percent)
        if usage_percent > 80:
            quota_groups['high'] += 1
        elif usage_percent > 50:
            quota_groups['medium'] += 1
        else:
            quota_groups['low'] += 1

    attendance_metrics = [
        ('วันทำงานรวม', len(_working_dates_between(start_date, end_date)) * len(active_staff)),
        ('วันลงเวลาเข้างาน', totals['present']),
        ('วันทำงานไม่ครบเวลา', underworked_days),
        ('วันเข้างานสาย', late_days),
        ('วันไม่พบการลงเวลา', totals['absent']),
        ('วันลา', totals['leave']),
    ]
    report_url = url_for(
        'staff.hr_daily_attendance_report',
        start=start_date.isoformat(), end=end_date.isoformat(),
        org_id=organization.id, staff_type='non_academic',
        _external=True, _scheme='https',
    )
    login_summary_url = url_for('staff.login_summary', _external=True, _scheme='https')
    return {
        'organization': organization,
        'start_date': start_date,
        'end_date': end_date,
        'staff_count': len(active_staff),
        'attendance_metrics': attendance_metrics,
        'attendance_max': max((value for _, value in attendance_metrics), default=0),
        'quota_groups': quota_groups,
        'quota_employees': quota_employees,
        'login_summary_url': login_summary_url,
        'report_url': report_url,
    }


@csrf.exempt
@staff.route('/admin/email-monthly-attendance-summary', methods=['POST'])
def email_monthly_attendance_summary():
    if not (os.environ.get('JOB_TOKEN') and _is_valid_checkin_scheduler_request()):
        if not current_user.is_authenticated:
            abort(401)
        if not admin_permission.can():
            abort(403)

    now = datetime.now(tz)
    end_date = now.date().replace(day=1) - timedelta(days=1)
    start_date = end_date.replace(day=1)
    organizations = Org.query.filter(Org.head.isnot(None)).order_by(Org.name.asc()).all()
    sent_count = 0
    skipped_count = 0
    failed_count = 0
    delivery_results = []
    for organization in organizations:
        head_value = (organization.head or '').strip()
        head_account = StaffAccount.get_account_by_email(head_value)
        email_address = (head_account.email if head_account else head_value) or ''
        email_address = email_address.strip()
        if email_address and '@' not in email_address:
            email_address += '@mahidol.ac.th'
        if not email_address:
            skipped_count += 1
            delivery_results.append({'organization': organization.name, 'status': 'skipped_missing_email'})
            continue
        try:
            email_context = _build_monthly_attendance_email_context(
                organization, start_date, end_date,
            )
            html = render_template('staff/emails/monthly_attendance_summary.html', **email_context)
            month_label = start_date.strftime('%B %Y')
            mail.send(Message(
                subject=f"สรุปโควตาและการลงเวลาบุคลากร {organization.display_name} ประจำเดือน {month_label}",
                recipients=[email_address],
                html=html,
                body=(
                    f"สรุปโควตาและการลงเวลาบุคลากร {organization.display_name} "
                    f"ประจำเดือน {month_label} (เฉพาะบุคลากรสายสนับสนุน)"
                ),
            ))
            sent_count += 1
            delivery_results.append({'organization': organization.name, 'status': 'sent'})
        except Exception:
            failed_count += 1
            current_app.logger.exception(
                'Failed to send monthly attendance summary for organization %s',
                organization.id,
            )
            delivery_results.append({'organization': organization.name, 'status': 'failed'})

    return jsonify({
        'message': 'success',
        'period': {'start': start_date.isoformat(), 'end': end_date.isoformat()},
        'organization_count': len(organizations),
        'sent_count': sent_count,
        'skipped_count': skipped_count,
        'failed_count': failed_count,
        'organizations': delivery_results,
    })


@staff.route('/for-hr/daily-attendance-report/staff/<int:staff_id>')
@hr_permission.require()
@login_required
def hr_daily_attendance_staff_detail(staff_id):
    today = datetime.now(tz).date()
    default_start = today.replace(day=1)

    def parse_date(value, default):
        if not value:
            return default
        try:
            return datetime.strptime(value, '%Y-%m-%d').date()
        except ValueError:
            return default

    start_date = parse_date(request.args.get('start'), default_start)
    end_date = parse_date(request.args.get('end'), today)
    if start_date > end_date:
        start_date, end_date = end_date, start_date

    staff_account = (
        StaffAccount.query
        .join(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
        .filter(StaffAccount.id == staff_id, *_active_staff_filters())
        .first_or_404()
    )
    load_mode = request.args.get('load')
    detail_context = {
        'staff_account': staff_account,
        'staff_id': staff_id,
        'start_date': start_date,
        'end_date': end_date,
    }
    if load_mode not in ('table', 'full'):
        return render_template(
            'staff/hr_daily_attendance_staff_detail.html',
            attendance_badges=get_home_attendance_badges(staff_account, today),
            **detail_context,
        )

    current_date = start_date
    while current_date <= end_date:
        refresh_daily_attendance(current_date, staff_ids=[staff_id])
        current_date += timedelta(days=1)
    db.session.commit()
    records = (
        StaffDailyAttendance.query
        .filter(
            StaffDailyAttendance.staff_id == staff_id,
            StaffDailyAttendance.attendance_date.between(start_date, end_date),
        )
        .order_by(StaffDailyAttendance.attendance_date.desc())
        .all()
    )
    rows = []
    for record in records:
        leave_period = _approved_half_day_leave_period(staff_account, record.attendance_date)
        is_late, is_short_hours = _daily_attendance_alerts(record, leave_period)
        rows.append({
            'record': record,
            'leave_period': leave_period,
            'is_late': is_late,
            'is_short_hours': is_short_hours,
        })
    if load_mode == 'table':
        return (
            render_template('staff/_hr_daily_attendance_staff_table.html', rows=rows),
            200,
            {'X-Attendance-Table': '1'},
        )
    return render_template(
        'staff/hr_daily_attendance_staff_detail.html',
        rows=rows,
        attendance_badges=get_home_attendance_badges(staff_account, today),
        **detail_context,
    )


@staff.route('/for-hr/login-report/checkin-requests')
@hr_permission.require()
@login_required
def hr_checkin_requests():
    return render_template('staff/hr_checkin_requests.html')


def _notify_checkin_request_revoked(clock_request):
    """Notify both parties after the attendance correction has committed."""
    title = 'แจ้งเพิกถอนการอนุมัติคำขอรับรองเวลาทำงานโดย HR'
    message = (
        f'HR ได้เพิกถอนการอนุมัติคำขอรับรองเวลาทำงาน ตามคำร้องขอของพนักงานผู้ยื่นคำขอ\n'
        f'รหัสคำขอ: {clock_request.id}\n'
        f'ผู้ยื่นคำขอ: {clock_request.staff.fullname}\n'
        f'ประเภท: {"เข้างาน" if clock_request.is_checkin else "ออกงาน"}\n'
        f'วันที่และเวลาที่ขอรับรอง: {_format_bangkok_datetime(clock_request.work_datetime)}\n'
        f'ผู้อนุมัติเดิม: {clock_request.approver.fullname if clock_request.approver else "ไม่ระบุ"}\n'
        f'ผู้ดำเนินการ HR: {current_user.fullname}\n'
        f'เหตุผลที่เพิกถอน: {clock_request.revocation_reason}\n\n'
        'รายการรับรองเวลานี้ถูกนำออกจากข้อมูลการลงเวลาแล้ว '
        'หากต้องการแก้ไข กรุณาส่งคำขอรับรองเวลาใหม่\n\n'
        'หากพนักงานไม่ได้ร้องขอให้เพิกถอน หรือข้อมูลนี้ไม่ถูกต้อง '
        'กรุณาติดต่อหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่ (HR) ทันที'
    )
    if current_app.debug:
        current_app.logger.info('Skipping revocation notifications in debug mode for request %s', clock_request.id)
        return []
    failures = []
    sent_emails, sent_line_ids = set(), set()
    for recipient in (clock_request.staff, clock_request.approver):
        if recipient is None:
            continue
        email = (recipient.email or '').strip()
        if email:
            if '@' not in email:
                email += '@mahidol.ac.th'
            if email.lower() not in sent_emails:
                sent_emails.add(email.lower())
                try:
                    send_mail([email], title, message)
                except Exception:
                    current_app.logger.exception('Revocation email failed for request %s, account %s', clock_request.id, recipient.id)
                    failures.append('email')
        else:
            failures.append('email')
        if recipient.line_id and recipient.line_id not in sent_line_ids:
            sent_line_ids.add(recipient.line_id)
            try:
                line_bot_api.push_message(to=recipient.line_id, messages=TextSendMessage(text=message))
            except Exception:
                current_app.logger.exception('Revocation LINE notification failed for request %s, account %s', clock_request.id, recipient.id)
                failures.append('LINE')
        elif not recipient.line_id:
            failures.append('LINE')
    return failures


@staff.route('/for-hr/login-report/checkin-requests/<int:request_id>/revoke', methods=['POST'])
@hr_permission.require()
@login_required
def hr_revoke_checkin_request(request_id):
    reason = (request.form.get('reason') or '').strip()
    if not reason:
        abort(400, description='กรุณาระบุเหตุผลที่เพิกถอน')
    clock_request = (
        StaffRequestWorkLogin.query.filter_by(id=request_id)
        .populate_existing().with_for_update().first_or_404()
    )
    if not clock_request.approved_at or clock_request.cancelled_at:
        abort(409, description='คำขอนี้ไม่ได้อยู่ในสถานะอนุมัติ')
    clock_request.revoked_approved_at = clock_request.approved_at
    clock_request.approved_at = None
    clock_request.cancelled_at = datetime.now(pytz.utc)
    clock_request.revoked_by_id = current_user.id
    clock_request.revocation_reason = reason
    affected_dates = {_to_bangkok(clock_request.work_datetime).date()}
    for record in StaffWorkLogin.query.filter_by(request_id=request_id).all():
        for value in (record.start_datetime, record.end_datetime):
            if value:
                affected_dates.add(_to_bangkok(value).date())
        db.session.delete(record)
    # Flush deletions before rebuilding snapshots; commit the correction atomically.
    db.session.flush()
    for target_date in affected_dates:
        refresh_daily_attendance(target_date, staff_ids=[clock_request.staff_account_id])
    db.session.commit()
    notification_failures = _notify_checkin_request_revoked(clock_request)
    flash('เพิกถอนการอนุมัติและปรับปรุงข้อมูลการลงเวลาเรียบร้อยแล้ว', 'success')
    if notification_failures:
        flash('แจ้งเตือนได้ไม่ครบทุกช่องทาง กรุณาตรวจสอบอีเมล/การเชื่อมต่อ LINE และแจ้งผู้ขอและผู้อนุมัติโดยตรง', 'warning')
    return redirect(url_for('staff.hr_checkin_requests'))


@staff.route('/api/for-hr/login-report/checkin-requests')
@hr_permission.require()
@login_required
def get_hr_checkin_requests():
    staff_account = aliased(StaffAccount)
    approver_account = aliased(StaffAccount)
    staff_info = aliased(StaffPersonalInfo)
    approver_info = aliased(StaffPersonalInfo)

    query = (
        db.session.query(StaffRequestWorkLogin, staff_account, approver_account)
        .outerjoin(staff_account, StaffRequestWorkLogin.staff_account_id == staff_account.id)
        .outerjoin(staff_info, staff_account.personal_id == staff_info.id)
        .outerjoin(approver_account, StaffRequestWorkLogin.approver_id == approver_account.id)
        .outerjoin(approver_info, approver_account.personal_id == approver_info.id)
    )
    records_total = query.count()

    search_value = (request.args.get('search[value]') or '').strip()
    if search_value:
        search_pattern = f'%{search_value}%'
        query = query.filter(or_(
            staff_info.th_firstname.ilike(search_pattern),
            staff_info.th_lastname.ilike(search_pattern),
            staff_info.en_firstname.ilike(search_pattern),
            staff_info.en_lastname.ilike(search_pattern),
            staff_account.email.ilike(search_pattern),
            approver_info.th_firstname.ilike(search_pattern),
            approver_info.th_lastname.ilike(search_pattern),
            approver_info.en_firstname.ilike(search_pattern),
            approver_info.en_lastname.ilike(search_pattern),
            approver_account.email.ilike(search_pattern),
            StaffRequestWorkLogin.reason.ilike(search_pattern),
        ))

    records_filtered = query.count()
    order_columns = {
        0: StaffRequestWorkLogin.id,
        1: StaffRequestWorkLogin.work_datetime,
        2: StaffRequestWorkLogin.requested_at,
        3: StaffRequestWorkLogin.approved_at,
        4: StaffRequestWorkLogin.approver_id,
    }
    order_index = request.args.get('order[0][column]', 2, type=int)
    order_column = order_columns.get(order_index, StaffRequestWorkLogin.requested_at)
    order_direction = request.args.get('order[0][dir]', 'desc')
    if order_direction == 'asc':
        query = query.order_by(order_column.asc(), StaffRequestWorkLogin.id.asc())
    else:
        query = query.order_by(order_column.desc(), StaffRequestWorkLogin.id.desc())

    start = max(request.args.get('start', 0, type=int), 0)
    length = request.args.get('length', 25, type=int)
    length = min(max(length, 1), 100)
    rows = query.offset(start).limit(length).all()

    def status_for(record):
        if record.revoked_approved_at:
            return {'key': 'revoked', 'label': 'เพิกถอนโดย HR'}
        if record.approved_at:
            return {'key': 'approved', 'label': 'อนุมัติ'}
        if record.cancelled_at:
            return {'key': 'rejected', 'label': 'ไม่อนุมัติ'}
        return {'key': 'pending', 'label': 'รออนุมัติ'}

    data = []
    for record, requester, approver in rows:
        status = status_for(record)
        data.append({
            'id': record.id,
            'staff_name': requester.fullname if requester else 'ไม่ระบุ',
            'request_type': 'เข้างาน' if record.is_checkin else 'ออกงาน',
            'work_datetime': _to_bangkok(record.work_datetime).isoformat() if record.work_datetime else None,
            'requested_at': _to_bangkok(record.requested_at).isoformat() if record.requested_at else None,
            'reason': record.reason or '',
            'status': status,
            'approver_name': approver.fullname if approver else 'ไม่ระบุ',
            'revocation_reason': record.revocation_reason or '',
            'revoked_by_name': record.revoked_by.fullname if record.revoked_by else '',
            'revoked_at': _to_bangkok(record.cancelled_at).isoformat() if record.revoked_approved_at else None,
            'original_approved_at': _to_bangkok(record.revoked_approved_at).isoformat() if record.revoked_approved_at else None,
            'revoke_url': url_for('staff.hr_revoke_checkin_request', request_id=record.id) if record.approved_at and not record.cancelled_at else None,
        })

    return jsonify({
        'draw': request.args.get('draw', 0, type=int),
        'recordsTotal': records_total,
        'recordsFiltered': records_filtered,
        'data': data,
    })


@staff.route('/for-hr/login-report/records')
@hr_permission.require()
@login_required
def hr_login_records():
    staff_id = request.args.get('staff_id', type=int)
    if not staff_id:
        abort(400, description='A staff_id is required.')
    selected_staff = StaffPersonalInfo.query.get_or_404(staff_id)
    if (
        selected_staff.retired
        or selected_staff.retirement_date
        or selected_staff.resignation_date
        or selected_staff.staff_account is None
    ):
        abort(404)
    return render_template(
        'staff/hr_login_records.html',
        selected_staff=selected_staff,
    )


@staff.route('/for-hr/login-report/calendar')
@hr_permission.require()
@login_required
def hr_login_calendar():
    staff_id = request.args.get('staff_id', type=int)
    if not staff_id:
        abort(400, description='A staff_id is required.')
    selected_staff = StaffPersonalInfo.query.get_or_404(staff_id)
    if (
        selected_staff.retired
        or selected_staff.retirement_date
        or selected_staff.resignation_date
        or selected_staff.staff_account is None
    ):
        abort(404)
    return render_template('staff/hr_login_calendar.html', selected_staff=selected_staff)


@staff.route('/api/for-hr/login-report/records')
@hr_permission.require()
@login_required
def get_hr_login_records():
    staff_id = request.args.get('staff_id', type=int)
    if not staff_id:
        return jsonify({'error': 'staff_id is required'}), 400
    selected_staff = StaffPersonalInfo.query.get_or_404(staff_id)
    if (
        selected_staff.retired
        or selected_staff.retirement_date
        or selected_staff.resignation_date
        or selected_staff.staff_account is None
    ):
        abort(404)
    staff_account_id = selected_staff.staff_account.id

    draw = request.args.get('draw', 0, type=int)
    start = max(request.args.get('start', 0, type=int), 0)
    length = request.args.get('length', 10, type=int)
    length = min(max(length, 1), 100)

    query = (
        StaffWorkLogin.query
        .filter(StaffWorkLogin.staff_id == staff_account_id)
        .outerjoin(StaffAccount, StaffWorkLogin.staff_id == StaffAccount.id)
        .outerjoin(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
    )
    records_total = query.count()

    search_value = (request.args.get('search[value]') or '').strip()
    if search_value:
        search_pattern = f'%{search_value}%'
        query = query.filter(or_(
            StaffPersonalInfo.th_firstname.ilike(search_pattern),
            StaffPersonalInfo.th_lastname.ilike(search_pattern),
            StaffPersonalInfo.en_firstname.ilike(search_pattern),
            StaffPersonalInfo.en_lastname.ilike(search_pattern),
            StaffAccount.email.ilike(search_pattern),
            StaffWorkLogin.record_source.ilike(search_pattern),
            StaffWorkLogin.note.ilike(search_pattern),
        ))

    records_filtered = query.count()
    order_columns = {
        0: StaffWorkLogin.id,
        1: StaffPersonalInfo.th_firstname,
        2: StaffWorkLogin.start_datetime,
        3: StaffWorkLogin.end_datetime,
        4: StaffWorkLogin.record_source,
    }
    order_index = request.args.get('order[0][column]', 2, type=int)
    order_column = order_columns.get(order_index, StaffWorkLogin.start_datetime)
    order_direction = request.args.get('order[0][dir]', 'desc')
    if order_direction == 'asc':
        query = query.order_by(order_column.asc(), StaffWorkLogin.id.asc())
    else:
        query = query.order_by(order_column.desc(), StaffWorkLogin.id.desc())

    records = query.offset(start).limit(length).all()

    def isoformat(value):
        return _to_bangkok(value).isoformat() if value else None

    data = []
    for record in records:
        # Regular scans and approved checkout requests are stored as a new
        # record with their event time in start_datetime, rather than as an
        # end_datetime on the preceding check-in record.
        checkout_datetime = record.end_datetime
        if checkout_datetime is None and (
            record.correction_type == 'checkout'
            or (record.record_source == 'scan' and (record.num_scans or 0) > 1)
        ):
            checkout_datetime = record.start_datetime

        data.append({
            'id': record.id,
            'staff_name': (
                record.staff.fullname
                if record.staff and record.staff.personal_info else 'ไม่ระบุ'
            ),
            'checkin': isoformat(record.start_datetime),
            'checkout': isoformat(checkout_datetime),
            'record_source': record.record_source or '',
            'note': record.note or '',
        })

    return jsonify({
        'draw': draw,
        'recordsTotal': records_total,
        'recordsFiltered': records_filtered,
        'data': data,
    })


@staff.route('/api/for-hr/login-report/manual-check-in/calendar')
@hr_permission.require()
@login_required
def hr_manual_checkin_calendar_data():
    staff_id = request.args.get('staff_id', type=int)
    month_value = (request.args.get('month') or '').strip()
    if not staff_id or not month_value:
        return jsonify({'events': [], 'count': 0, 'staff_name': '', 'month': month_value})

    staff_person = StaffPersonalInfo.query.get(staff_id)
    if not staff_person or not getattr(staff_person, 'staff_account', None):
        return jsonify({'events': [], 'count': 0, 'staff_name': '', 'month': month_value})

    try:
        month_start = tz.localize(datetime.strptime(month_value + '-01', '%Y-%m-%d'))
    except ValueError:
        month_start = tz.localize(datetime.now(tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0))
        month_value = month_start.strftime('%Y-%m')
    if month_start.month == 12:
        next_month_start = month_start.replace(year=month_start.year + 1, month=1)
    else:
        next_month_start = month_start.replace(month=month_start.month + 1)

    records = (
        StaffWorkLogin.query.filter_by(staff=staff_person.staff_account)
        .filter(func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime) >= month_start)
        .filter(func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime) < next_month_start)
        .order_by(StaffWorkLogin.start_datetime.asc(), StaffWorkLogin.id.asc())
        .all()
    )
    daily_rows = _daily_work_login_rows(records)
    events = []
    office_start_time = datetime.strptime('09:00', '%H:%M').time()
    for row in daily_rows:
        start_dt = parser.isoparse(row['start']) if row['start'] else None
        end_dt = parser.isoparse(row['end']) if row['end'] else None
        if not start_dt:
            continue
        worked_hours = _calculate_work_hours(start_dt, end_dt)
        half_day_period = _approved_half_day_leave_period(staff_person.staff_account, row['date'])
        required_hours = 3.5 if half_day_period else 8.0
        worked_hours_display = f'{worked_hours:.1f} hrs.' if worked_hours is not None else None
        hours_is_negative = worked_hours is not None and worked_hours < required_hours
        is_late = bool(start_dt.time() > office_start_time and half_day_period != 'morning')
        text_color, background_color, border_color, class_names = _work_login_event_style(
            is_late, hours_is_negative, bool(end_dt)
        )
        checkin_display = start_dt.strftime('%H:%M') if start_dt else ''
        checkout_display = end_dt.strftime('%H:%M') if end_dt else ''
        if checkin_display and checkout_display:
            note = f'{checkin_display} • {checkout_display}'
        elif checkin_display:
            note = checkin_display
        else:
            note = ''
        staff_first_name = (
            getattr(staff_person, 'th_firstname', None)
            or getattr(staff_person, 'en_firstname', None)
            or (row['staff_name'] or '').split()[0]
        )
        events.append({
            'id': f"{row['staff_id']}-{row['date'].isoformat()}",
            'start': row['start'],
            'end': row['end'],
            'status': 'Done' if end_dt else 'Not done',
            'title': staff_first_name,
            'first_name': staff_first_name,
            'note': note,
            'worked_hours_display': worked_hours_display,
            'worked_hours': worked_hours,
            'required_hours': required_hours,
            'is_late': is_late,
            'approved_checkin': row['approved_checkin'],
            'approved_checkout': row['approved_checkout'],
            'has_approved_correction': row['has_approved_correction'],
            'backgroundColor': background_color,
            'borderColor': border_color,
            'textColor': text_color,
            'hours_is_negative': hours_is_negative,
            'className': class_names,
            'type': 'login'
        })

    seminar_attendances = StaffSeminarAttend.query.filter_by(
        staff_account_id=staff_person.staff_account.id
    ).all()
    attend_ids = [attendance.id for attendance in seminar_attendances]
    final_approved_attend_ids = set()
    if attend_ids:
        final_approved_attend_ids = {
            attend_id for (attend_id,) in db.session.query(
                StaffSeminarApproval.seminar_attend_id
            ).filter(
                StaffSeminarApproval.seminar_attend_id.in_(attend_ids),
                StaffSeminarApproval.is_final_approved.is_(True),
            ).distinct().all()
        }
    for attendance in seminar_attendances:
        seminar = attendance.seminar
        seminar_start = _to_bangkok(
            attendance.start_datetime
            or (getattr(seminar, 'start_datetime', None) if seminar else None)
        )
        seminar_end = _to_bangkok(
            attendance.end_datetime
            or (getattr(seminar, 'end_datetime', None) if seminar else None)
        )
        if not seminar_start:
            continue
        event_end = seminar_end or seminar_start
        if event_end < month_start or seminar_start >= next_month_start:
            continue
        is_final_approved = attendance.id in final_approved_attend_ids
        events.append({
            'id': f'seminar-{attendance.id}',
            'start': seminar_start.isoformat(),
            'end': seminar_end.isoformat() if seminar_end else None,
            'title': '{} {}'.format(
                staff_person.th_firstname or staff_person.en_firstname or '',
                seminar.topic if seminar else 'สัมมนา',
            ).strip(),
            'type': 'smr',
            'backgroundColor': '#FF33A5' if is_final_approved else '#FFBDE1',
            'borderColor': '#ffffff' if is_final_approved else '#109AD3',
            'textColor': '#ffffff',
        })

    holidays = Holidays.query.filter(
        cast(Holidays.holiday_date, Date).between(
            month_start.date(),
            (next_month_start - timedelta(days=1)).date(),
        )
    ).all()
    for holiday in holidays:
        holiday_day = _to_bangkok(holiday.holiday_date).date() if holiday.holiday_date else None
        if not holiday_day:
            continue
        events.append({
            'id': f'holiday-{holiday.id}',
            'start': holiday_day.isoformat(),
            'end': (holiday_day + timedelta(days=1)).isoformat(),
            'title': holiday.holiday_name or 'วันหยุด',
            'type': 'holiday',
            'allDay': True,
            'backgroundColor': '#ff9f1a',
            'borderColor': '#ffffff',
            'textColor': '#ffffff',
            'className': ['holiday-event'],
        })

    return jsonify({
        'events': events,
        'count': len(events),
        'staff_name': staff_person.fullname,
        'month': month_value,
    })


@staff.route('/for-hr/login-report/manual-check-in', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def hr_manual_checkin():
    edit_record_id = request.args.get('edit_record_id', type=int)

    def _render_page(*, selected_staff=None, checkin_value=None, note_value='', selected_month=None):
        selected_staff_id = selected_staff.id if selected_staff else ''
        selected_staff_name = selected_staff.fullname if selected_staff else ''
        checkin_value = checkin_value or datetime.now(tz).strftime('%Y-%m-%dT%H:%M')
        selected_month = selected_month or checkin_value[:7]
        month_start = tz.localize(datetime.strptime(selected_month + '-01', '%Y-%m-%d'))
        next_month_start = (
            month_start.replace(year=month_start.year + 1, month=1)
            if month_start.month == 12
            else month_start.replace(month=month_start.month + 1)
        )
        owned_records = (
            StaffWorkLogin.query
            .filter_by(creator_id=current_user.id, record_source='hr_manual')
            .filter(func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime) >= month_start)
            .filter(func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime) < next_month_start)
            .order_by(StaffWorkLogin.start_datetime.desc(), StaffWorkLogin.id.desc())
            .limit(100)
            .all()
        )
        editing_record = (
            _owned_hr_manual_record_or_404(edit_record_id)
            if edit_record_id else None
        )
        return render_template(
            'staff/hr_manual_checkin.html',
            selected_staff=selected_staff,
            selected_staff_id=selected_staff_id,
            selected_staff_name=selected_staff_name,
            default_checkin_datetime=checkin_value,
            selected_month=selected_month,
            note_value=note_value,
            owned_records=owned_records,
            editing_record=editing_record,
        )

    staff_id = request.args.get('staff_id', type=int)
    checkin_arg = (request.args.get('checkin_datetime') or '').strip()
    month_arg = (request.args.get('month') or '').strip()
    note_arg = ''
    selected_staff = StaffPersonalInfo.query.get(staff_id) if staff_id else None
    if edit_record_id:
        editing_record = _owned_hr_manual_record_or_404(edit_record_id)
        selected_staff = editing_record.staff.personal_info
        if not checkin_arg and editing_record.start_datetime:
            checkin_arg = _to_bangkok(editing_record.start_datetime).strftime('%Y-%m-%dT%H:%M')
        note_arg = editing_record.note or ''
    if checkin_arg and not month_arg and len(checkin_arg) >= 7:
        month_arg = checkin_arg[:7]

    if request.method == 'POST':
        form = request.form
        staff_id = form.get('staffname', type=int)
        staff_person = StaffPersonalInfo.query.get(staff_id) if staff_id else None
        checkin_raw = (form.get('checkin_datetime') or '').strip()
        note = (form.get('note') or '').strip()

        if not staff_person:
            flash('ไม่พบข้อมูลบุคลากรที่เลือก', 'warning')
            return _render_page(checkin_value=checkin_raw, note_value=note, selected_month=month_arg)

        if not checkin_raw:
            flash('กรุณาระบุวันและเวลาที่ต้องการบันทึก', 'warning')
            return _render_page(selected_staff=staff_person, note_value=note, selected_month=month_arg or None)

        try:
            checkin_dt = tz.localize(datetime.strptime(checkin_raw, '%Y-%m-%dT%H:%M'))
        except ValueError:
            flash('รูปแบบวันและเวลาไม่ถูกต้อง', 'warning')
            return _render_page(
                selected_staff=staff_person,
                checkin_value=checkin_raw,
                note_value=note,
                selected_month=month_arg or None,
            )

        staff_account = staff_person.staff_account
        if not staff_account:
            flash('บุคลากรที่เลือกยังไม่มีบัญชีผู้ใช้งาน', 'warning')
            return _render_page(
                selected_staff=staff_person,
                checkin_value=checkin_raw,
                note_value=note,
                selected_month=month_arg or None,
            )

        date_id = StaffWorkLogin.generate_date_id(checkin_dt)
        num_scans = StaffWorkLogin.query.filter_by(date_id=date_id, staff=staff_account).count() + 1
        record = StaffWorkLogin(
            date_id=date_id,
            staff=staff_account,
            start_datetime=checkin_dt,
            record_source='hr_manual',
            lat=0.0,
            long=0.0,
            num_scans=num_scans,
            note=note or 'บันทึกโดย HR',
            creator_id=current_user.id,
        )
        db.session.add(record)
        db.session.commit()
        _refresh_daily_attendance_after_record(record)
        flash('บันทึกการเข้างานเรียบร้อยแล้ว', 'success')
        return redirect(url_for(
            'staff.hr_manual_checkin',
            staff_id=staff_person.id,
            checkin_datetime=checkin_dt.strftime('%Y-%m-%dT%H:%M'),
            month=checkin_dt.strftime('%Y-%m'),
        ))

    if not month_arg:
        month_arg = checkin_arg[:7] if checkin_arg else datetime.now(tz).strftime('%Y-%m')
    return _render_page(
        selected_staff=selected_staff,
        checkin_value=checkin_arg or None,
        note_value=note_arg,
        selected_month=month_arg,
    )


@staff.route('/for-hr/login-report/manual-check-in/owned-records')
@hr_permission.require()
@login_required
def hr_manual_checkin_owned_records():
    month_value = (request.args.get('month') or '').strip()
    try:
        month_start = tz.localize(datetime.strptime(month_value + '-01', '%Y-%m-%d'))
    except ValueError:
        month_start = tz.localize(datetime.now(tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0))
    next_month_start = (
        month_start.replace(year=month_start.year + 1, month=1)
        if month_start.month == 12
        else month_start.replace(month=month_start.month + 1)
    )
    owned_records = (
        StaffWorkLogin.query
        .filter_by(creator_id=current_user.id, record_source='hr_manual')
        .filter(func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime) >= month_start)
        .filter(func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime) < next_month_start)
        .order_by(StaffWorkLogin.start_datetime.desc(), StaffWorkLogin.id.desc())
        .limit(100)
        .all()
    )
    return render_template(
        'staff/partials/hr_manual_checkin_owned_records.html',
        owned_records=owned_records,
    )


def _owned_hr_manual_record_or_404(record_id):
    return StaffWorkLogin.query.filter_by(
        id=record_id,
        creator_id=current_user.id,
        record_source='hr_manual',
    ).first_or_404()


@staff.route('/for-hr/login-report/manual-check-in/<int:record_id>/edit', methods=['POST'])
@hr_permission.require()
@login_required
def hr_manual_checkin_edit(record_id):
    record = _owned_hr_manual_record_or_404(record_id)
    checkin_raw = (request.form.get('checkin_datetime') or '').strip()
    note = (request.form.get('note') or '').strip()
    try:
        checkin_dt = tz.localize(datetime.strptime(checkin_raw, '%Y-%m-%dT%H:%M'))
    except (TypeError, ValueError):
        flash('รูปแบบวันและเวลาไม่ถูกต้อง', 'warning')
        return redirect(url_for('staff.hr_manual_checkin', staff_id=record.staff.personal_info.id))

    old_date = _to_bangkok(record.start_datetime).date() if record.start_datetime else None
    record.start_datetime = checkin_dt
    record.date_id = StaffWorkLogin.generate_date_id(checkin_dt)
    record.note = note or 'บันทึกโดย HR'
    db.session.commit()
    if old_date and old_date != checkin_dt.date():
        refresh_daily_attendance(old_date, staff_ids=[record.staff_id])
    refresh_daily_attendance(checkin_dt.date(), staff_ids=[record.staff_id])
    db.session.commit()
    flash('แก้ไขรายการเข้างานเรียบร้อยแล้ว', 'success')
    return redirect(url_for(
        'staff.hr_manual_checkin',
        staff_id=record.staff.personal_info.id,
        checkin_datetime=checkin_dt.strftime('%Y-%m-%dT%H:%M'),
        month=checkin_dt.strftime('%Y-%m'),
    ))


@staff.route('/for-hr/login-report/manual-check-in/<int:record_id>/delete', methods=['POST'])
@hr_permission.require()
@login_required
def hr_manual_checkin_delete(record_id):
    record = _owned_hr_manual_record_or_404(record_id)
    staff_id = record.staff_id
    staff_person_id = record.staff.personal_info.id
    record_date = _to_bangkok(record.start_datetime).date() if record.start_datetime else None
    db.session.delete(record)
    db.session.commit()
    if record_date:
        refresh_daily_attendance(record_date, staff_ids=[staff_id])
        db.session.commit()
    flash('ลบรายการเข้างานเรียบร้อยแล้ว', 'success')
    return redirect(url_for('staff.hr_manual_checkin', staff_id=staff_person_id))


def _handle_login_scan_request(template_name, *, note):
    DATETIME_FORMAT = '%d/%m/%Y %H:%M:%S'

    if request.method == 'POST':
        req_data = request.get_json()
        scan_data = req_data['data']
        lat = req_data['data'].get('lat', '0.0')
        long = req_data['data'].get('long', '0.0')
        th_name = req_data['data'].get('thName')
        en_name = req_data['data'].get('enName')
        qrcode_exp_datetime = datetime.strptime(req_data['data'].get('qrCodeExpDateTime'), DATETIME_FORMAT)
        qrcode_exp_datetime = qrcode_exp_datetime.replace(tzinfo=tz)
        if th_name:
            name = th_name.split(' ')
            # some lastnames contain spaces
            fname, lname = name[0], ' '.join(name[1:])
            lname = lname.lstrip()
            person = StaffPersonalInfo.query \
                .filter_by(th_firstname=fname, th_lastname=lname).first()
        elif en_name:
            fname, lname = en_name.split(' ')
            lname = lname.lstrip()
            person = StaffPersonalInfo.query \
                .filter_by(en_firstname=fname, en_lastname=lname).first()
        else:
            return jsonify({'message': 'The QR Code is not valid.'}), 400

        if person:
            now = datetime.now(pytz.utc)
            early_checkout = _get_early_checkout_info(person.staff_account, now)
            if early_checkout and not scan_data.get('confirm_checkout'):
                return jsonify({
                    'message': 'checkout_confirmation_required',
                    'workedHours': early_checkout['worked_hours'],
                }), 409
            record, activity, num_scans = _create_work_login_record(
                person.staff_account,
                now,
                lat,
                long,
                qrcode_exp_datetime=qrcode_exp_datetime,
                note=note,
            )
            try:
                local_now = _to_bangkok(now)
                if activity == 'checked in':
                    msg = f'ท่านได้ทำสแกนเข้างานล่าสุดเมื่อ {local_now.strftime("%d/%m/%Y %H:%M:%S")}'
                else:
                    msg = f'ท่านได้ทำสแกนออกงานล่าสุดเมื่อ {local_now.strftime("%d/%m/%Y %H:%M:%S")}'
                line_bot_api.push_message(to=person.staff_account.line_id, messages=TextSendMessage(text=msg))
            except LineBotApiError:
                pass
            return jsonify(
                {'message': 'success', 'activity': activity, 'name': person.fullname, 'time': now.isoformat(),
                 'numScans': num_scans})
        else:
            return jsonify({'message': u'The staff with the name {} not found.'.format(fname + ' ' + lname)}), 404

    return render_template(template_name)


@staff.route('/login-scan', methods=['GET', 'POST'])
@csrf.exempt
@admin_permission.require()
@login_required
def login_scan():
    return _handle_login_scan_request('staff/login_scan.html', note='qrcode')


def _has_existing_checkin(staff_id, date_id):
    records = StaffWorkLogin.query.filter_by(staff_id=staff_id, date_id=date_id).all()
    return any(
        record.start_datetime is not None
        and record.correction_type != 'checkout'
        for record in records
    )


def _is_earlier_checkin_correction(staff_id, date_id, work_datetime):
    existing_checkins = [
        _to_bangkok(record.start_datetime)
        for record in StaffWorkLogin.query.filter_by(staff_id=staff_id, date_id=date_id).all()
        if record.start_datetime is not None and record.correction_type != 'checkout'
    ]
    target_datetime = _to_bangkok(work_datetime)
    return bool(existing_checkins) and all(target_datetime < existing for existing in existing_checkins)


def _clock_request_deadline_passed(work_datetime, now=None):
    """Allow clock correction requests through the third calendar day."""
    now = now or datetime.now(tz)
    work_date = _to_bangkok(work_datetime).date()
    return now.date() > work_date + timedelta(days=3)


@staff.route('/clockin-clockout/request/', methods=['GET', 'POST'])
@login_required
def request_for_clockin_clockout():
    # post from /staff/users/geo-checkin function
    if request.method == 'POST':
        # TODO: check server time
        today = datetime.now(tz)
        reason = request.form.get('reason')
        work_datetime = datetime.strptime(request.form.get('workdatetime'), '%d/%m/%Y %H:%M')
        work_datetime = tz.localize(work_datetime)
        date_id = StaffRequestWorkLogin.generate_date_id(work_datetime)
        work_datetime_display = work_datetime.strftime('%d/%m/%Y %H:%M')
        is_checkin_request = request.form.get('clock') == 'checkin'
        if _clock_request_deadline_passed(work_datetime, today):
            request_type = 'เข้างาน' if is_checkin_request else 'ออกงาน'
            flash(f'ไม่สามารถส่งคำขอรับรองเวลา{request_type}หลังจากพ้น 3 วันนับจากวันที่ปฏิบัติงานได้', 'danger')
            return redirect(url_for('staff.show_time_report'))
        if (request.form.get('clock') == 'checkin'
                and _has_existing_checkin(current_user.id, date_id)
                and not _is_earlier_checkin_correction(current_user.id, date_id, work_datetime)):
            flash('มีข้อมูลเข้างานในวันที่เลือกแล้ว ไม่สามารถขอรับรองเวลาเข้างานซ้ำได้', 'warning')
            return redirect(url_for('staff.show_time_report'))
        # TODO: check duplicate request
        # checkin_request = StaffRequestWorkLogin.query.filter_by(date_id=date_id, staff=current_user).first()
        if work_datetime < today:
            checkin_request = StaffRequestWorkLogin(
                date_id=date_id,
                staff=current_user,
                reason=reason,
                requested_at=datetime.now(pytz.utc),
                work_datetime=work_datetime,
                is_checkin=is_checkin_request
            )

            wfh_approvers = StaffWorkFromHomeApprover.query.filter_by(
                staff_account_id=current_user.id,
                is_active=True,
            ).order_by(StaffWorkFromHomeApprover.id.asc()).all()
            wfh_approver = wfh_approvers[0] if wfh_approvers else None
            if wfh_approver is None:
                print('no approver found, assign head of the organization')
                org_head = StaffAccount.query.filter_by(email=current_user.personal_info.org.head).first()
                if org_head is None:
                    flash('ไม่พบผู้อนุมัติคำขอรับรองเวลา', 'danger')
                    return redirect(url_for('staff.show_time_report'))
                wfh_approver = StaffWorkFromHomeApprover(
                    requester=current_user,
                    account=org_head,
                    is_active=True,
                )
                db.session.add(wfh_approver)
                db.session.flush()
                wfh_approvers = [wfh_approver]
            checkin_request.approver_id = wfh_approver.approver_account_id
            db.session.add(checkin_request)
            db.session.commit()

            login_summary_url = (
                external_url('staff.approved_for_clockin_clockout', request_id=checkin_request.id)
                if current_app.config.get('PUBLIC_BASE_URL')
                else url_for('staff.approved_for_clockin_clockout', request_id=checkin_request.id,
                             _external=True, _scheme='https')
            )

            if request.form.get('clock') == 'checkin':
                req_title = u'ทดสอบแจ้งการขอรับรองเวลาเข้างาน'
                req_msg = u'{} ขออนุมัติรับรองการเข้างาน วันที่ {} เนื่องจาก {}\n' \
                          u'\n\nกรุณาตรวจสอบคำขอที่:\n{}\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'. \
                    format(current_user.personal_info.fullname, work_datetime_display,
                           checkin_request.reason,
                           login_summary_url)
            else:
                req_title = u'ทดสอบแจ้งการขอรับรองเวลากลับ'
                req_msg = u'{} ขออนุมัติรับรองการทำงาน ในเวลากลับ วันที่ {} เนื่องจาก {}\n' \
                          u'\n\nกรุณาตรวจสอบคำขอที่:\n{}\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'. \
                    format(current_user.personal_info.fullname, work_datetime_display,
                           checkin_request.reason,
                           login_summary_url)

            if wfh_approver:
                if wfh_approver.is_active:
                    if not current_app.debug:
                        approver_emails = list(dict.fromkeys(
                            approver.account.email + "@mahidol.ac.th"
                            for approver in wfh_approvers
                        ))
                        for approver_email in approver_emails:
                            send_mail([approver_email], req_title, req_msg)
                        if wfh_approver.notified_by_line and wfh_approver.account.line_id:
                            try:
                                line_bot_api.push_message(to=wfh_approver.account.line_id,
                                                          messages=TextSendMessage(text=req_msg))
                            except LineBotApiError:
                                flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
                        else:
                            print(req_msg, wfh_approver.account.id)
                    else:
                        print(wfh_approver.account.email, req_title, req_msg)
                flash('ส่งคำขอเรียบร้อยแล้ว', 'success')
            else:
                flash('ไม่สามารถส่งคำขอได้ เนื่องจากไม่พบผู้บังคับบัญชาชั้นต้น', 'danger')
            return redirect(url_for('staff.show_time_report'))
            # return render_template('staff/geo_checkin.html')
        else:
            flash('ไม่สามารถส่งคำขอก่อนเวลาปัจจุบันได้', 'warning')
            return render_template('staff/checkin_request.html')
    return render_template('staff/checkin_request.html')


@staff.route('/clockin-clockout/request/<int:request_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_clockin_clockout_request(request_id):
    clock_request = StaffRequestWorkLogin.query.filter_by(
        id=request_id,
        staff_account_id=current_user.id,
        approved_at=None,
        cancelled_at=None,
    ).first_or_404()

    if request.method == 'POST':
        work_datetime = tz.localize(datetime.strptime(request.form.get('workdatetime'), '%d/%m/%Y %H:%M'))
        is_checkin_request = request.form.get('clock') == 'checkin'
        if _clock_request_deadline_passed(work_datetime):
            request_type = 'เข้างาน' if is_checkin_request else 'ออกงาน'
            flash(f'ไม่สามารถส่งคำขอรับรองเวลา{request_type}หลังจากพ้น 3 วันนับจากวันที่ปฏิบัติงานได้', 'danger')
            return render_template('staff/checkin_request.html', request_record=clock_request)
        if work_datetime >= datetime.now(tz):
            flash('ไม่สามารถส่งคำขอก่อนเวลาปัจจุบันได้', 'warning')
            return render_template('staff/checkin_request.html', request_record=clock_request)

        clock_request.work_datetime = work_datetime
        clock_request.date_id = StaffRequestWorkLogin.generate_date_id(work_datetime)
        clock_request.reason = request.form.get('reason')
        clock_request.is_checkin = is_checkin_request
        clock_request.requested_at = datetime.now(pytz.utc)
        db.session.commit()
        flash('แก้ไขคำขอเรียบร้อยแล้ว', 'success')
        return redirect(url_for('staff.show_time_report'))

    return render_template('staff/checkin_request.html', request_record=clock_request)


@staff.route('/clockin-clockout/request/<int:request_id>/cancel', methods=['POST'])
@login_required
def cancel_clockin_clockout_request(request_id):
    clock_request = StaffRequestWorkLogin.query.filter_by(
        id=request_id,
        staff_account_id=current_user.id,
        approved_at=None,
        cancelled_at=None,
    ).first_or_404()
    clock_request.cancelled_at = datetime.now(pytz.utc)
    db.session.commit()
    flash('ยกเลิกคำขอเรียบร้อยแล้ว', 'success')
    return redirect(url_for('staff.show_time_report'))


@staff.route('/clockin-clockout/request-list')
@login_required
def list_for_clockin_clockout():
    all_requests = StaffRequestWorkLogin.query.filter_by(
        approver_id=current_user.id,
    ).filter(
        StaffRequestWorkLogin.staff_account_id != current_user.id,
    ).all()
    return render_template('staff/checkin_all_requests.html', all_requests=all_requests)


@staff.route('/clockin-clockout/approved/<int:request_id>', methods=['GET', 'POST'])
@login_required
def approved_for_clockin_clockout(request_id):
    clock_request = StaffRequestWorkLogin.query.get_or_404(request_id)
    can_approve = (
        clock_request.staff_account_id != current_user.id
        and (
            clock_request.approver_id == current_user.id
            or StaffWorkFromHomeApprover.query.filter_by(
                staff_account_id=clock_request.staff_account_id,
                approver_account_id=current_user.id,
                is_active=True,
            ).first() is not None
        )
    )
    is_requester = clock_request.staff_account_id == current_user.id
    if not can_approve and not is_requester:
        abort(404)

    approved = request.form.get('approved') if request.method == 'POST' else request.args.get('approved')
    if approved:
        if not can_approve:
            abort(403)
        # Serialize decisions so two approvers cannot create duplicate attendance records.
        clock_request = (
            StaffRequestWorkLogin.query.filter_by(id=request_id)
            .populate_existing().with_for_update().one()
        )
        if (
            clock_request.approved_at
            or clock_request.cancelled_at
            or StaffWorkLogin.query.filter_by(request_id=request_id).first() is not None
        ):
            flash('คำขอนี้ได้รับการดำเนินการแล้ว', 'warning')
            return redirect(url_for('staff.approved_for_clockin_clockout', request_id=request_id))
        clock_request.approver = current_user
        if approved == 'yes':
            if (clock_request.is_checkin
                    and _has_existing_checkin(clock_request.staff_account_id, clock_request.date_id)
                    and not _is_earlier_checkin_correction(
                        clock_request.staff_account_id,
                        clock_request.date_id,
                        clock_request.work_datetime,
                    )):
                flash('มีข้อมูลเข้างานในวันที่เลือกแล้ว ไม่สามารถอนุมัติรับรองเวลาเข้างานซ้ำได้', 'warning')
                return redirect(url_for('staff.approved_for_clockin_clockout', request_id=request_id))
            clock_request.approved_at = datetime.now(pytz.utc)

            approval = StaffWorkLogin(
                date_id=clock_request.date_id,
                staff=clock_request.staff,
                start_datetime=clock_request.work_datetime,
                record_source='approved_request',
                correction_type='checkin' if clock_request.is_checkin else 'checkout',
                request_id=clock_request.id,
                approved_by_id=current_user.id,
            )
            db.session.add(approval)
            db.session.commit()
        else:
            clock_request.cancelled_at = datetime.now(pytz.utc)
        db.session.add(clock_request)
        db.session.commit()
        if approved == 'yes':
            _refresh_daily_attendance_after_record(approval)
        flash_message = (
            'อนุมัติคำขอรับรองการทำงานเรียบร้อยแล้ว'
            if approved == 'yes'
            else 'ไม่อนุมัติคำขอรับรองการทำงานเรียบร้อยแล้ว'
        )
        flash(flash_message, 'success' if approved == 'yes' else 'warning')

        title = u'เข้างาน' if clock_request.is_checkin else u'กลับบ้าน'
        work_datetime_display = _format_bangkok_datetime(clock_request.work_datetime)
        if clock_request.approved_at:
            approve_msg = u'การขอรับรอง{} ในวันที่ {} ได้รับการรับรองโดย {} เรียบร้อยแล้ว รายละเอียดเพิ่มเติม {}' \
                          u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'.format(
                title, work_datetime_display, clock_request.approver.fullname,
                url_for("staff.approved_for_clockin_clockout", request_id=clock_request.id,
                        _external=True, _scheme='https'))
        else:
            approve_msg = u'การขอรับรอง{} ในวันที่ {} ไม่ถูกอนุมัติโดย {} รายละเอียดเพิ่มเติม {}' \
                          u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'.format(
                title, work_datetime_display, clock_request.approver.fullname,
                url_for("staff.approved_for_clockin_clockout", request_id=clock_request.id,
                        _external=True, _scheme='https'))
        if clock_request.staff.line_id:
            if not current_app.debug:
                try:
                    line_bot_api.push_message(to=clock_request.staff.line_id,
                                              messages=TextSendMessage(text=approve_msg))
                except LineBotApiError:
                    flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
            else:
                print(approve_msg, clock_request.staff.id)
        approve_title = u'แจ้งสถานะรับรองการทำงาน'
        if not current_app.debug:
            send_mail([clock_request.staff.email + "@mahidol.ac.th"], approve_title, approve_msg)
        if request.method == 'POST' and request.headers.get('HX-Request') == 'true':
            response = make_response('', 204)
            response.headers['HX-Refresh'] = 'true'
            return response

        return redirect(url_for('staff.list_for_clockin_clockout'))
    return render_template(
        'staff/checkin_approval.html',
        clock_request=clock_request,
        can_approve=can_approve,
    )


@staff.route('/login-scan/gj', methods=['GET', 'POST'])
@csrf.exempt
@admin_permission.require()
@login_required
def login_scan_gj():
    return _handle_login_scan_request('staff/login_scan_gj.html', note='gj')


@staff.route('/api/login-records')
@login_required
def get_login_records():
    date = request.args.get('date')
    dept_id = request.args.get('dept_id', type=int) or current_user.personal_info.org_id
    if not date:
        date = datetime.today()
    else:
        date = datetime.strptime(date, '%d/%m/%Y')
    rows = _daily_work_login_rows(
        StaffWorkLogin.query.filter(
            cast(func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime), Date) == date
        ).all()
    )
    events = []
    staff_cache = {}
    for row in rows:
        staff_id = row['staff_id']
        if staff_id not in staff_cache:
            staff = StaffAccount.query.get(staff_id)
            if not staff or not staff.personal_info or staff.personal_info.org_id != dept_id:
                staff_cache[staff_id] = None
                continue
            staff_cache[staff_id] = staff.fullname
        if staff_cache[staff_id] is None:
            continue
        events.append({
            'staff_name': staff_cache[staff_id],
            'start': row['start'],
            'end': row['end'],
            'lat': row['lat'],
            'lon': row['lon'],
            'start_expired': row['start_expired'],
            'end_expired': row['end_expired'],
            'location': row['location'],
        })
    return jsonify({'data': events})


def _parse_checkin_reminder_date(date_value):
    return datetime.now(tz).date() if not date_value else datetime.strptime(date_value, '%d/%m/%Y').date()


def _checkin_reminder_excused_staff_ids(target_date):
    excused = set()
    for model in (StaffLeaveRequest, StaffWorkFromHomeRequest):
        requests_for_day = model.query.filter(
            cast(func.timezone('Asia/Bangkok', model.start_datetime), Date) <= target_date,
            cast(func.timezone('Asia/Bangkok', model.end_datetime), Date) >= target_date,
            model.cancelled_at.is_(None),
        ).all()
        excused.update(item.staff_account_id for item in requests_for_day if item.get_approved)
    return excused


def _build_missing_checkin_recipients(target_date, records=None, staff_email=None,
                                     reminder_mode='system', now=None):
    from .reminder_delivery import reminder_due
    if target_date.weekday() >= 5:
        return []
    excused_staff_ids = _checkin_reminder_excused_staff_ids(target_date)
    target_date_id = target_date.strftime('%Y%m%d')
    if records is None:
        records = StaffWorkLogin.query.filter_by(date_id=target_date_id).all()
    eligible_records = [
        rec for rec in records
        if rec.staff_id and getattr(rec, 'date_id', None) == target_date_id
    ]
    checked_in_staff_ids = {rec.staff_id for rec in eligible_records}
    special_wfh_day = StaffSpecialWorkFromHomeDay.query.filter_by(work_date=target_date).first()
    special_wfh_staff_ids = {
        staff.id for staff in special_wfh_day.staff
    } if special_wfh_day else set()

    # Load preferences once; accounts without settings retain the system default.
    settings_by_staff = {
        setting.staff_id: setting
        for setting in StaffCheckinReminderSetting.query.all()
    }
    recipients = []
    for staff_account in StaffAccount.get_active_accounts():
        if not getattr(staff_account, 'line_id', None):
            continue
        setting = settings_by_staff.get(staff_account.id)
        if (getattr(staff_account.personal_info, 'academic_staff', None) is True
                and setting is None):
            # Academic staff receive reminders only after saving an opt-in.
            continue
        if staff_email and (staff_account.email or '').strip().lower() != staff_email:
            continue
        if staff_account.id in checked_in_staff_ids:
            continue
        if staff_account.id in special_wfh_staff_ids or staff_account.id in excused_staff_ids:
            continue
        if not reminder_due(setting, target_date, reminder_mode, now):
            continue
        recipients.append(staff_account)
    return recipients


def _build_missing_checkout_recipients(target_date, round_time, records=None):
    """Assign staff to their first scheduled round with eight work hours."""
    if round_time not in {'16:30', '16:40', '16:50', '17:00'}:
        raise ValueError('Invalid checkout reminder round')
    if records is None:
        records = StaffWorkLogin.query.filter_by(date_id=target_date.strftime('%Y%m%d')).all()
    grouped = defaultdict(list)
    for record in records:
        start = _to_bangkok(record.start_datetime)
        if record.staff_id and start and start.date() == target_date:
            grouped[record.staff_id].append(record)

    cutoff = tz.localize(datetime.combine(target_date, datetime.strptime(round_time, '%H:%M').time()))
    previous_cutoff = cutoff - timedelta(minutes=10) if round_time != '16:30' else None
    recipients = []
    for account in StaffAccount.get_active_accounts():
        day_records = grouped.get(account.id, [])
        if not account.line_id or not day_records:
            continue
        # Additional scans represent checkout in the existing scan workflow.
        if len(day_records) > 1 or any(
            record.end_datetime or getattr(record, 'correction_type', None) == 'checkout'
            for record in day_records
        ):
            continue
        start = _to_bangkok(day_records[0].start_datetime)
        if (_calculate_work_hours(start, cutoff) >= 8.0
                and (previous_cutoff is None or _calculate_work_hours(start, previous_cutoff) < 8.0)):
            recipients.append(account)
    return recipients


def _build_next_day_missing_checkout_recipients(target_date, records=None,
                                                checkout_requests=None):
    """Find staff with a check-in but no checkout or active checkout request."""
    date_id = StaffWorkLogin.generate_date_id(target_date)
    if records is None:
        records = StaffWorkLogin.query.filter_by(date_id=date_id).all()
    if checkout_requests is None:
        checkout_requests = StaffRequestWorkLogin.query.filter_by(
            date_id=date_id, is_checkin=False,
        ).filter(StaffRequestWorkLogin.cancelled_at.is_(None)).all()

    requested_staff_ids = {item.staff_account_id for item in checkout_requests}
    grouped = defaultdict(list)
    for record in records:
        start = _to_bangkok(record.start_datetime)
        if record.staff_id and start and start.date() == target_date:
            grouped[record.staff_id].append(record)

    recipients = []
    for account in StaffAccount.get_active_accounts():
        day_records = grouped.get(account.id, [])
        if not account.line_id or not day_records or account.id in requested_staff_ids:
            continue
        if len(day_records) > 1 or any(
            record.end_datetime or getattr(record, 'correction_type', None) == 'checkout'
            for record in day_records
        ):
            continue
        recipients.append(account)
    return recipients


@csrf.exempt
@staff.route('/admin/line-remind-next-day-missing-checkout', methods=['GET', 'POST'])
def line_remind_next_day_missing_checkout():
    if not (os.environ.get('JOB_TOKEN') and _is_valid_checkin_scheduler_request()):
        if not current_user.is_authenticated:
            abort(401)
        if not admin_permission.can():
            abort(403)

    now = datetime.now(tz)
    target_date = now.date() - timedelta(days=1)
    recipients = _build_next_day_missing_checkout_recipients(target_date)
    payload = {
        'date': target_date.isoformat(),
        'recipient_count': len(recipients),
        'recipients': [{'staff_id': account.id, 'staff_name': account.fullname}
                       for account in recipients],
        'sent_count': 0,
        'failed_count': 0,
        'message': 'preview' if request.method == 'GET' else 'success',
    }
    if request.method == 'GET':
        return jsonify(payload)

    request_url = url_for('staff.request_for_clockin_clockout', _external=True, _scheme='https')
    for account in recipients:
        try:
            line_bot_api.push_message(
                to=account.line_id,
                messages=TextSendMessage(text=(
                    f'แจ้งเตือน: ไม่พบเวลาออกงานของท่านประจำวันที่ {target_date:%d/%m/%Y}\n'
                    'กรุณาส่งคำขอรับรองเวลาออกงานภายใน 3 วันนับจากวันที่ปฏิบัติงาน '
                    f'ได้ที่ {request_url}'
                )),
            )
            payload['sent_count'] += 1
        except LineBotApiError:
            payload['failed_count'] += 1
    return jsonify(payload)


@csrf.exempt
@staff.route('/admin/line-remind-missing-checkout', methods=['GET', 'POST'])
def line_remind_missing_checkout():
    # A missing scheduler token must not make this sending endpoint public.
    if not (os.environ.get('JOB_TOKEN') and _is_valid_checkin_scheduler_request()):
        if not current_user.is_authenticated:
            abort(401)
        if not admin_permission.can():
            abort(403)
    round_time = request.values.get('round')
    if round_time not in {'16:30', '16:40', '16:50', '17:00'}:
        abort(400)
    now = datetime.now(tz)
    target_date = now.date()
    recipients = []
    if target_date.weekday() < 5 and not _get_holiday_for_date(target_date):
        recipients = _build_missing_checkout_recipients(target_date, round_time)
    payload = {
        'date': target_date.isoformat(), 'round': round_time,
        'recipient_count': len(recipients),
        'recipients': [{'staff_id': account.id, 'staff_name': account.fullname}
                       for account in recipients],
        'sent_count': 0, 'failed_count': 0,
        'message': 'preview' if request.method == 'GET' else 'success',
    }
    if request.method == 'GET':
        return jsonify(payload)
    # Reject early requests, expired rounds and delivery outside the window.
    local_time = now.strftime('%H:%M')
    next_round = (datetime.combine(target_date, datetime.strptime(round_time, '%H:%M').time())
                  + timedelta(minutes=10)).strftime('%H:%M')
    if local_time < round_time or local_time >= next_round or local_time > '17:00':
        abort(400)
    for account in recipients:
        try:
            line_bot_api.push_message(
                to=account.line_id,
                messages=TextSendMessage(text=(
                    f'แจ้งเตือนลงเวลาออกงานประจำวันที่ {target_date:%d/%m/%Y}\n'
                    'วันนี้ท่านลงเวลาเข้างานแล้ว แต่ยังไม่พบการลงเวลาออกงาน '
                    'หากสิ้นสุดการปฏิบัติงานแล้ว กรุณาลงเวลาออกงานใน MUMT Connect'
                )),
            )
            payload['sent_count'] += 1
        except LineBotApiError:
            payload['failed_count'] += 1
    return jsonify(payload)


def _build_missing_checkin_reminder_message(staff_account, target_date):
    reminder_date = target_date.strftime('%d/%m/%Y')
    return (
        f'สวัสดี {staff_account.fullname} วันนี้ยังไม่พบการสแกนเข้างาน '
        f'({reminder_date}) ถ้าเริ่มปฏิบัติงานแล้ว รบกวนสแกนเข้างานในระบบด้วยนะครับ'
    )


def _build_missing_checkin_reminder_flex(cutoff_dt):
    cutoff_date = cutoff_dt.astimezone(tz).strftime('%d/%m/%Y')
    return FlexSendMessage(
        alt_text='Check In Reminder',
        contents=BubbleContainer(
            body=BoxComponent(
                layout='vertical',
                contents=[
                    TextComponent(
                        text='Check In Reminder',
                        weight='bold',
                        size='xl',
                    ),
                    BoxComponent(
                        layout='vertical',
                        margin='lg',
                        spacing='sm',
                        contents=[
                            BoxComponent(
                                layout='baseline',
                                spacing='sm',
                                contents=[
                                    TextComponent(
                                        text='ท่านยังไม่ได้ลงชื่อเข้างานในวันนี้ กรุณาเช็คอินเข้างานหากท่านมาถึงคณะแล้ว',
                                        wrap=True,
                                        color='#666666',
                                        size='sm',
                                        flex=5,
                                    )
                                ],
                            ),
                            BoxComponent(
                                layout='baseline',
                                spacing='sm',
                                contents=[
                                    TextComponent(
                                        text=cutoff_date,
                                        color='#aaaaaa',
                                        size='sm',
                                        flex=1,
                                    ),
                                ],
                            ),
                        ],
                    ),
                ],
            ),
        ),
    )


def _get_holiday_for_date(target_date):
    local_holiday = func.timezone('Asia/Bangkok', Holidays.holiday_date)
    return Holidays.query.filter(cast(local_holiday, Date) == target_date).first()


def refresh_daily_attendance(target_date, staff_ids=None):
    """Rebuild the derived attendance status for one local calendar date."""
    if isinstance(target_date, datetime):
        target_date = _to_bangkok(target_date).date()
    active_accounts = StaffAccount.get_active_accounts()
    if staff_ids is not None:
        staff_ids = set(staff_ids)
        active_accounts = [account for account in active_accounts if account.id in staff_ids]

    if not active_accounts:
        return {'date': target_date.isoformat(), 'processed_count': 0, 'absent_count': 0}

    account_ids = {account.id for account in active_accounts}
    day_start = tz.localize(datetime.combine(target_date, datetime.min.time()))
    day_end = day_start + timedelta(days=1)
    # A paired checkout belongs to the day its check-in started.
    record_time = func.coalesce(StaffWorkLogin.start_datetime, StaffWorkLogin.end_datetime)
    records = StaffWorkLogin.query.filter(
        record_time >= day_start,
        record_time < day_end,
        StaffWorkLogin.staff_id.in_(account_ids),
    ).all()
    records_by_staff = defaultdict(list)
    for record in records:
        records_by_staff[record.staff_id].append(record)

    # Compare local calendar dates after converting timestamps to Bangkok.
    # This avoids relying on the production PostgreSQL/session timezone when
    # matching approved leave and work-from-home requests.
    leave_staff_ids = {
        leave_request.staff_account_id
        for leave_request in StaffLeaveRequest.query.filter(
            cast(func.timezone('Asia/Bangkok', StaffLeaveRequest.start_datetime), Date) <= target_date,
            cast(func.timezone('Asia/Bangkok', StaffLeaveRequest.end_datetime), Date) >= target_date,
            StaffLeaveRequest.cancelled_at.is_(None),
        ).all()
        if leave_request.staff_account_id in account_ids and leave_request.get_approved
    }
    wfh_staff_ids = {
        wfh_request.staff_account_id
        for wfh_request in StaffWorkFromHomeRequest.query.filter(
            cast(func.timezone('Asia/Bangkok', StaffWorkFromHomeRequest.start_datetime), Date) <= target_date,
            cast(func.timezone('Asia/Bangkok', StaffWorkFromHomeRequest.end_datetime), Date) >= target_date,
            StaffWorkFromHomeRequest.cancelled_at.is_(None),
        ).all()
        if wfh_request.staff_account_id in account_ids and wfh_request.get_approved
    }
    special_wfh_staff_ids = set()
    special_wfh_day = StaffSpecialWorkFromHomeDay.query.filter_by(work_date=target_date).first()
    if special_wfh_day:
        special_wfh_staff_ids = {
            staff.id for staff in special_wfh_day.staff
            if staff.id in account_ids
        }
    seminar_staff_ids = {
        attendance.staff_account_id
        for attendance in StaffSeminarAttend.query
        .outerjoin(StaffSeminar, StaffSeminarAttend.seminar_id == StaffSeminar.id)
        .filter(
            StaffSeminarAttend.staff_account_id.in_(account_ids),
            cast(func.timezone(
                'Asia/Bangkok',
                func.coalesce(StaffSeminarAttend.start_datetime, StaffSeminar.start_datetime),
            ), Date) <= target_date,
            cast(func.timezone(
                'Asia/Bangkok',
                func.coalesce(StaffSeminarAttend.end_datetime, StaffSeminar.end_datetime,
                              StaffSeminarAttend.start_datetime, StaffSeminar.start_datetime),
            ), Date) >= target_date,
            or_(StaffSeminar.id.is_(None), StaffSeminar.cancelled_at.is_(None)),
        ).all()
    }
    holiday = _get_holiday_for_date(target_date)
    is_weekend = target_date.weekday() >= 5
    calculated_at = datetime.now(pytz.utc)
    absent_count = 0

    for staff_account in active_accounts:
        staff_records = sorted(
            records_by_staff.get(staff_account.id, []),
            key=lambda record: record.start_datetime or record.end_datetime,
        )
        checkin_records = [
            record for record in staff_records
            if record.start_datetime is not None and record.correction_type != 'checkout'
        ] if not holiday and not is_weekend else []
        first_record = checkin_records[0] if checkin_records else None
        checkout_datetimes = [
            record.end_datetime
            for record in staff_records
            if record.end_datetime is not None
        ] if not holiday and not is_weekend else []
        if not holiday and not is_weekend:
            checkout_datetimes.extend(
                record.start_datetime
                for record in staff_records
                if record.start_datetime is not None and (
                    record.correction_type == 'checkout'
                    or (record is staff_records[-1] and len(staff_records) > 1)
                )
            )
        last_checkout = max(
            checkout_datetimes,
            default=None,
        )
        worked_hours = (
            _calculate_work_hours(_to_bangkok(first_record.start_datetime), _to_bangkok(last_checkout))
            if first_record and last_checkout else None
        )
        worked_minutes = round(worked_hours * 60) if worked_hours is not None else None
        if first_record:
            status = 'present'
            source = first_record.record_source or 'scan'
            note = first_record.note
            source_record_id = first_record.id
            created_by_id = first_record.creator_id
            approved_by_id = first_record.approved_by_id
        elif holiday:
            status = 'holiday'
            source = 'holiday'
            note = holiday.holiday_name
            source_record_id = None
            created_by_id = None
            approved_by_id = None
        elif is_weekend:
            status = 'weekend'
            source = 'weekend'
            note = 'Weekend'
            source_record_id = None
            created_by_id = None
            approved_by_id = None
        elif staff_account.id in leave_staff_ids:
            status = 'leave'
            source = 'leave_request'
            note = 'Approved leave'
            source_record_id = None
            created_by_id = None
            approved_by_id = None
        elif staff_account.id in wfh_staff_ids:
            status = 'work_from_home'
            source = 'wfh_request'
            note = 'Approved work from home'
            source_record_id = None
            created_by_id = None
            approved_by_id = None
        elif staff_account.id in special_wfh_staff_ids:
            status = 'work_from_home'
            source = 'special_wfh_day'
            note = special_wfh_day.name
            source_record_id = special_wfh_day.id
            created_by_id = special_wfh_day.created_by_id
            approved_by_id = special_wfh_day.created_by_id
        elif staff_account.id in seminar_staff_ids:
            status = 'seminar'
            source = 'seminar_attendance'
            note = 'Seminar attendance'
            source_record_id = None
            created_by_id = None
            approved_by_id = None
        else:
            status = 'absent'
            source = 'attendance_reconciliation'
            note = 'No check-in record found'
            source_record_id = None
            created_by_id = None
            approved_by_id = None
            absent_count += 1

        snapshot = StaffDailyAttendance.query.filter_by(
            staff_id=staff_account.id,
            attendance_date=target_date,
        ).first()
        if snapshot is None:
            snapshot = StaffDailyAttendance(
                staff_id=staff_account.id,
                attendance_date=target_date,
            )
        snapshot.status = status
        snapshot.first_checkin_at = first_record.start_datetime if first_record else None
        snapshot.last_checkout_at = last_checkout
        snapshot.worked_minutes = worked_minutes
        snapshot.source = source
        snapshot.source_record_id = source_record_id
        snapshot.created_by_id = created_by_id
        snapshot.approved_by_id = approved_by_id
        snapshot.calculated_at = calculated_at
        snapshot.note = note
        db.session.add(snapshot)

    db.session.flush()
    return {
        'date': target_date.isoformat(),
        'processed_count': len(active_accounts),
        'absent_count': absent_count,
    }


def _refresh_daily_attendance_after_record(record):
    attendance_datetime = _to_bangkok(record.start_datetime or record.end_datetime)
    if attendance_datetime is None:
        return
    refresh_daily_attendance(attendance_datetime.date(), staff_ids=[record.staff_id])
    db.session.commit()


def _is_valid_checkin_scheduler_request():
    configured_token = os.environ.get('JOB_TOKEN')
    if not configured_token:
        return True
    request_token = request.values.get('job_token')
    return bool(request_token and request_token == configured_token)


def _deliver_checkin_reminder(account, target_date, mode, scheduled_time, message):
    from .reminder_delivery import deliver_once
    return deliver_once(account, target_date, mode, scheduled_time, message,
                        line_bot_api.push_message)


def _personalized_checkin_reminder_message(setting):
    average = setting.average_checkin_time
    if average < time(8):
        usual = 'ก่อนช่วงนี้'
    elif average > time(9):
        usual = 'ประมาณ ' + average.strftime('%H:%M') + ' น.'
    else:
        usual = 'ประมาณช่วงนี้'
    return TextSendMessage(text=(
        'สวัสดีค่ะ 😊 ปกติคุณจะลงเวลาเข้างาน' + usual +
        ' วันนี้อาจยุ่งจนลืมลงเวลา หากเริ่มปฏิบัติงานแล้ว อย่าลืมเช็คอินนะคะ\n\n'
        'ลงเวลาเข้างาน: ' + external_url('staff.geo_checkin')
    ))


def send_personalized_checkin_reminders(now=None, dry_run=False):
    now = _to_bangkok(now or datetime.now(tz))
    target_date = now.date()
    summary = dict(date=target_date.isoformat(), recipient_count=0,
                   sent_count=0, failed_count=0, skipped_count=0, recipients=[])
    if (target_date.weekday() >= 5 or not time(8) <= now.time().replace(second=0, microsecond=0) <= time(9)
            or _get_holiday_for_date(target_date)):
        return summary
    recipients = _build_missing_checkin_recipients(
        target_date, reminder_mode='average', now=now)
    settings = {setting.staff_id: setting for setting in StaffCheckinReminderSetting.query.all()}
    for account in recipients:
        setting = settings[account.id]
        summary['recipients'].append(dict(staff_id=account.id, time=setting.reminder_time.isoformat()))
        summary['recipient_count'] += 1
        if dry_run:
            continue
        # Recheck attendance immediately before claiming/sending.
        if StaffWorkLogin.query.filter_by(staff_id=account.id, date_id=target_date.strftime('%Y%m%d')).first():
            summary['skipped_count'] += 1
            continue
        outcome = _deliver_checkin_reminder(
            account, target_date, 'average', setting.reminder_time,
            _personalized_checkin_reminder_message(setting))
        summary[outcome + '_count'] += 1
    return summary


def send_missing_checkin_reminders(target_date, staff_email=None, recipients=None):
    holiday = _get_holiday_for_date(target_date)
    if holiday:
        return {
            'date': target_date.isoformat(),
            'holiday_name': holiday.holiday_name,
            'recipient_count': 0,
            'sent_count': 0,
            'failed_count': 0,
        }

    if recipients is None:
        recipients = _build_missing_checkin_recipients(target_date, staff_email=staff_email)
    sent_count = 0
    failed_count = 0
    for staff_account in recipients:
        if StaffWorkLogin.query.filter_by(staff_id=staff_account.id, date_id=target_date.strftime('%Y%m%d')).first():
            continue
        outcome = _deliver_checkin_reminder(
            staff_account, target_date, 'system', time(8, 29),
            _build_missing_checkin_reminder_flex(tz.localize(datetime.combine(target_date, time.min))))
        if outcome == 'sent':
            sent_count += 1
        elif outcome == 'failed':
            failed_count += 1
    return {
        'date': target_date.isoformat(),
        'recipient_count': len(recipients),
        'sent_count': sent_count,
        'failed_count': failed_count,
    }


def _line_remind_missing_checkin_impl():
    scheduler_request = _is_valid_checkin_scheduler_request()
    if not scheduler_request:
        if not current_user.is_authenticated:
            return redirect(url_for('auth.login', next=request.url))
        if not admin_permission.can():
            abort(403)

    staff_email = (_normalize_staff_email(request.values.get('email')) or '').lower()
    target_date = _parse_checkin_reminder_date(request.values.get('date'))
    holiday = _get_holiday_for_date(target_date)
    if holiday:
        payload = {
            'date': target_date.isoformat(),
            'holiday_name': holiday.holiday_name,
            'message': 'preview' if request.method == 'GET' else 'success',
            'recipient_count': 0,
            'recipients': [],
            'sent_count': 0,
            'failed_count': 0,
        }
        return jsonify(payload)

    recipients = _build_missing_checkin_recipients(target_date, staff_email=staff_email or None)
    preview = [
        {'staff_id': staff_account.id, 'staff_name': staff_account.fullname}
        for staff_account in recipients
    ]

    if request.method == 'GET':
        return jsonify({
            'message': 'preview',
            'date': target_date.isoformat(),
            'recipient_count': len(preview),
            'recipients': preview,
            'staff_email': staff_email or None,
        })

    summary = send_missing_checkin_reminders(target_date, staff_email=staff_email or None, recipients=recipients)
    summary['message'] = 'success'
    if staff_email:
        summary['staff_email'] = staff_email
    return jsonify(summary)


@csrf.exempt
@staff.route('/admin/line-remind-missing-checkin', methods=['GET', 'POST'])
@wraps(_line_remind_missing_checkin_impl)
def line_remind_missing_checkin():
    return _line_remind_missing_checkin_impl()


def _overdue_checkin_requests(cutoff=None):
    if cutoff is None:
        cutoff = datetime.now(pytz.utc) - timedelta(days=3)
    return StaffRequestWorkLogin.query.filter(
        StaffRequestWorkLogin.requested_at < cutoff,
        StaffRequestWorkLogin.approved_at.is_(None),
        StaffRequestWorkLogin.cancelled_at.is_(None),
    ).order_by(StaffRequestWorkLogin.requested_at.asc()).all()


def send_overdue_checkin_request_reminders(cutoff=None):
    """Send one LINE digest to each approver with requests older than three days."""
    requests_by_approver = defaultdict(list)
    for checkin_request in _overdue_checkin_requests(cutoff=cutoff):
        if (
            checkin_request.approver_id
            and checkin_request.approver
            and checkin_request.staff_account_id != checkin_request.approver_id
        ):
            requests_by_approver[checkin_request.approver_id].append(checkin_request)

    sent_count = 0
    failed_count = 0
    skipped_count = 0
    for checkin_requests in requests_by_approver.values():
        approver = checkin_requests[0].approver
        if not approver.line_id:
            skipped_count += 1
            continue

        request_lines = []
        login_summary_url = url_for(
            'staff.login_summary',
            _external=True,
            _scheme='https',
        )
        for checkin_request in checkin_requests:
            work_datetime = checkin_request.work_datetime
            if work_datetime.tzinfo is None:
                work_datetime = pytz.utc.localize(work_datetime)
            request_lines.append(
                '- {}: {} ({})'.format(
                    checkin_request.staff.fullname,
                    'เข้างาน' if checkin_request.is_checkin else 'กลับบ้าน',
                    work_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                )
            )
        message = (
            'มีคำขอรับรองการลงชื่อเข้าปฏิบัติงานที่ยังไม่ได้อนุมัติจำนวน {} รายการ\n\n{}\n\n'
            'กรุณาตรวจสอบและดำเนินการที่:\n{}\n\n'
            'หน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'
        ).format(len(checkin_requests), '\n'.join(request_lines), login_summary_url)
        try:
            line_bot_api.push_message(
                to=approver.line_id,
                messages=TextSendMessage(text=message),
            )
            sent_count += 1
        except LineBotApiError:
            failed_count += 1

    return {
        'request_count': sum(len(items) for items in requests_by_approver.values()),
        'approver_count': len(requests_by_approver),
        'sent_count': sent_count,
        'failed_count': failed_count,
        'skipped_count': skipped_count,
    }


def _line_remind_overdue_checkin_requests_impl():
    scheduler_request = _is_valid_checkin_scheduler_request()
    if not scheduler_request:
        if not current_user.is_authenticated:
            return redirect(url_for('auth.login', next=request.url))
        if not admin_permission.can():
            abort(403)

    cutoff = datetime.now(pytz.utc) - timedelta(days=3)
    overdue_requests = _overdue_checkin_requests(cutoff=cutoff)
    if request.method == 'GET':
        return jsonify({
            'message': 'preview',
            'request_count': len(overdue_requests),
            'requests': [
                {
                    'request_id': item.id,
                    'staff_name': item.staff.fullname,
                    'approver_name': item.approver.fullname if item.approver else None,
                }
                for item in overdue_requests
            ],
        })

    summary = send_overdue_checkin_request_reminders(cutoff=cutoff)
    summary['message'] = 'success'
    return jsonify(summary)


@csrf.exempt
@staff.route('/admin/line-remind-overdue-checkin-requests', methods=['GET', 'POST'])
@wraps(_line_remind_overdue_checkin_requests_impl)
def line_remind_overdue_checkin_requests():
    return _line_remind_overdue_checkin_requests_impl()


@csrf.exempt
@staff.route('/admin/reconcile-daily-attendance', methods=['GET', 'POST'])
def reconcile_daily_attendance():
    if not _is_valid_checkin_scheduler_request():
        if not current_user.is_authenticated:
            return redirect(url_for('auth.login', next=request.url))
        if not admin_permission.can():
            abort(403)

    requested_date = request.values.get('date')
    if requested_date:
        target_date = datetime.strptime(requested_date, '%Y-%m-%d').date()
    else:
        target_date = datetime.now(tz).date() - timedelta(days=1)
    days = max(1, min(request.values.get('days', 14, type=int), 31))

    summaries = []
    for offset in range(days):
        summaries.append(refresh_daily_attendance(target_date - timedelta(days=offset)))
    db.session.commit()
    return jsonify({'message': 'success', 'summaries': summaries})


@staff.route('/login-activity-scan/<int:seminar_id>', methods=['GET', 'POST'])
@csrf.exempt
@hr_permission.union(secretary_permission).union(event_staff_permission).require()
@login_required
def checkin_activity(seminar_id):
    seminar = StaffSeminar.query.get(seminar_id)
    if request.method == 'POST':
        req_data = request.get_json()
        th_name = req_data['data'].get('thName')
        en_name = req_data['data'].get('enName')
        if th_name:
            name = th_name.split(' ')
            # some lastnames contain spaces
            fname, lname = name[0], ' '.join(name[1:])
            lname = lname.lstrip()
            personal_info = StaffPersonalInfo.query.filter_by(th_firstname=fname, th_lastname=lname).first()
        elif en_name:
            fname, lname = en_name.split(' ')
            lname = lname.lstrip()
            personal_info = StaffPersonalInfo.query.filter_by(en_firstname=fname, en_lastname=lname).first()
        else:
            return jsonify({'message': 'The QR Code is not valid.'}), 400

        if personal_info:
            now = datetime.now(pytz.utc)
            record = personal_info.staff_account.seminar_attends.filter_by(seminar_id=seminar_id).first()
            if not record:
                record = StaffSeminarAttend(
                    seminar_id=seminar_id,
                    start_datetime=now,
                    role='ผู้เข้าร่วม'
                )
                personal_info.staff_account.seminar_attends.append(record)
                req_title = u'ผลการลงทะเบียนเข้าร่วม' + seminar.topic_type
                req_msg = u'การลงทะเบียน {} ของท่านสมบูรณ์แล้ว  วันที่จัด {} - {} \n\nขอขอบคุณที่ลงทะเบียนเข้าร่วม{}ในครั้งนี้' \
                          u'\n\n\nคณะเทคนิคการแพทย์'. \
                    format(seminar.topic, seminar.start_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                           seminar.end_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'), seminar.topic_type)
                requester_email = personal_info.staff_account.email
                line_id = personal_info.staff_account.line_id
                if not current_app.debug:
                    send_mail([requester_email + "@mahidol.ac.th"], req_title, req_msg)
                    if line_id:
                        try:
                            line_bot_api.push_message(to=line_id, messages=TextSendMessage(text=req_msg))
                        except LineBotApiError:
                            flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
                else:
                    print(req_msg, requester_email)
            else:
                record.end_datetime = now
            db.session.add(record)
            db.session.commit()
            seminar_preregistration = False
            if seminar.closed_at:
                seminar_preregistration = True
                pre_registered = StaffSeminarPreRegister.query.filter_by(seminar_id=seminar_id,
                                                                         staff_account_id=personal_info.staff_account.id).first()
                is_pre_registered = True if pre_registered else False
            else:
                is_pre_registered = True
            return jsonify({'message': 'success', 'name': personal_info.fullname, 'time': now.isoformat(),
                            'seminar_preregistration': seminar_preregistration, 'preregister': is_pre_registered})
        else:
            return jsonify({'message': u'The staff with the name {} not found.'.format(fname + ' ' + lname)}), 404
    return render_template('staff/checkin_activity.html', seminar=seminar)


class LoginDataUploadView(BaseView):
    @expose('/')
    def index(self):
        return self.render('staff/login_datetime_upload.html')

    def calculate(self, row):
        DATETIME_FORMAT = '%d/%m/%Y %H:%M'
        office_starttime = '09:00'
        office_endtime = '16:30'

        if not isna(row.Time):
            account = StaffPersonalInfo.query.filter_by(finger_scan_id=row.ID).first()
            if not account:
                return

            start, end = row.Time.split()[0], row.Time.split()[-1]

            if start != end:
                start_dt = datetime.strptime(u'{} {}'.format(row.Date, start), DATETIME_FORMAT)
                end_dt = datetime.strptime(u'{} {}'.format(row.Date, end), DATETIME_FORMAT)
            else:
                start_dt = datetime.strptime(u'{} {}'.format(row.Date, start), DATETIME_FORMAT)
                end_dt = None
            office_startdt = datetime.strptime(u'{} {}'.format(row.Date, office_starttime), DATETIME_FORMAT)
            office_enddt = datetime.strptime(u'{} {}'.format(row.Date, office_endtime), DATETIME_FORMAT)

            if start_dt:
                if office_startdt > start_dt:
                    morning = office_startdt - start_dt
                    morning = (morning.seconds / 60.0) * -1
                else:
                    morning = start_dt - office_startdt
                    morning = morning.seconds / 60.0
                # status = "Late" if morning > 0 else "On time"
            if end_dt:
                if office_enddt < end_dt:
                    evening = end_dt - office_enddt
                    evening = evening.seconds / 60.0
                else:
                    evening = office_enddt - end_dt
                    evening = (evening.seconds / 60.0) * -1
                # status = "Off early" if evening < 0 else "On time"
            if start_dt and end_dt:
                record = StaffWorkLogin(
                    staff=account.staff_account,
                    start_datetime=tz.localize(start_dt),
                    end_datetime=tz.localize(end_dt),
                    record_source='hr_manual',
                    checkin_mins=morning,
                    checkout_mins=evening
                )
            else:
                record = StaffWorkLogin(
                    staff=account.staff_account,
                    start_datetime=tz.localize(start_dt),
                    record_source='hr_manual',
                    checkin_mins=morning,
                )
            db.session.add(record)
            db.session.commit()

    @expose('/upload', methods=['GET', 'POST'])
    def upload(self):
        if request.method == 'POST':
            if 'file' not in request.files:
                flash('No file alert')
                return redirect(request.url)
            file = request.files['file']
            if file.filename == '':
                flash('No file selected')
                return redirect(request.url)
            if file and allowed_file(file.filename):
                df = read_excel(file, dtype=object)
                df.apply(self.calculate, axis=1)
        return 'Done'


@staff.route('/for-hr/<int:seminar_id>/attend/download', methods=['GET'])
@login_required
def attend_download(seminar_id):
    records = []
    attends = StaffSeminarAttend.query.filter_by(seminar_id=seminar_id).all()
    for attend in attends:
        records.append({
            u'เรื่อง': u"{}".format(attend.seminar.topic),
            u'ชื่อ-นามสกุล': u"{}".format(attend.staff.personal_info.fullname),
            u'ประเภท': u"สายวิชาการ" if attend.staff.personal_info.academic_staff is True else u"สายสนับสนุน",
            u'หน่วยงาน/ภาควิชา': u"{}".format(attend.staff.personal_info.org.name),
            u'ประเภทที่ไป': u"{}".format(attend.role),
            u'เวลาที่เข้าร่วม': u"{}".format(attend.created_at.astimezone(tz).strftime('%d/%m/%Y %H:%M')),
            u'วันที่เริ่มต้น': u"{}".format(attend.start_datetime.date()),
            u'วันที่สิ้นสุด': u"{}".format(attend.end_datetime.date()
                                           if attend.end_datetime else attend.start_datetime.date()),
        })
    df = DataFrame(records)
    df.to_excel('attend_summary.xlsx')
    return send_from_directory(os.getcwd(), 'attend_summary.xlsx')


@staff.route('/api/summary')
@login_required
def send_summary_data():
    cal_start = request.args.get('start')
    cal_end = request.args.get('end')
    curr_dept_id = request.args.get('curr_dept_id', type=int)
    tab = request.args.get('tab')
    approved_only = request.args.get('approved_only', type=int) == 1
    if cal_start:
        cal_start = _to_bangkok(parser.isoparse(cal_start))
    if cal_end:
        cal_end = _to_bangkok(parser.isoparse(cal_end))
    selected_org = Org.query.get(curr_dept_id) if curr_dept_id else None
    org_ids = get_org_and_children_ids(selected_org) if selected_org else [curr_dept_id]
    employees = StaffPersonalInfo.query.filter(StaffPersonalInfo.org_id.in_(org_ids))
    staff_id = request.args.get('staff_id', type=int)
    if staff_id:
        employees = employees.filter(StaffPersonalInfo.staff_account.has(StaffAccount.id == staff_id))
    leaves = []
    wfhs = []
    seminars = []
    logins = []
    office_start_time = datetime.strptime('09:00', '%H:%M').time()
    calendar_start_date = cal_start.date() if cal_start else datetime.now(tz).date()
    calendar_end_date = cal_end.date() if cal_end else calendar_start_date
    for emp in employees:
        if tab in ['login', 'all']:
            for row in _daily_work_login_rows(
                StaffWorkLogin.query.filter_by(staff=emp.staff_account)
                .filter(func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime).between(cal_start, cal_end))
                .all()
            ):
                end = row['end']
                start_dt = parser.isoparse(row['start']) if row['start'] else None
                end_dt = parser.isoparse(end) if end else None
                worked_hours = _calculate_work_hours(start_dt, end_dt)
                half_day_period = _approved_half_day_leave_period(emp.staff_account, row['date'])
                required_hours = 3.5 if half_day_period else 8.0
                worked_hours_display = (
                    f'{worked_hours:.1f} hrs.' if worked_hours is not None else None
                )
                hours_is_negative = bool(
                    start_dt and end_dt and worked_hours is not None and worked_hours < required_hours
                )
                is_late = bool(
                    start_dt
                    and start_dt.time() > office_start_time
                    and half_day_period != 'morning'
                )
                text_color, bg_color, border_color, class_names = _work_login_event_style(
                    is_late, hours_is_negative, bool(end)
                )
                '''
                if (rec.checkin_mins < 0) and (rec.checkout_mins > 0):
                    bg_color = '#4da6ff'
                    status = u'ปกติ'
                elif rec.checkin_mins > 0 and rec.checkout_mins < 0:
                    status = u'สายและออกก่อน'
                    bg_color = '#ff5c33'
                elif rec.checkin_mins > 0:
                    status = u'เข้าสาย'
                    text_color = '#000000'
                    bg_color = '#ffff66'
                elif rec.checkout_mins < 0:
                    status = u'ออกก่อน'
                    text_color = '#000000'
                    bg_color = '#ffff66'
                '''
                logins.append({
                    'id': f"{row['staff_id']}-{row['date'].isoformat()}",
                    'start': row['start'],
                    'end': end,
                    'status': 'Done' if end else 'Not done',
                    'title': u'{}'.format(emp.th_firstname),
                    'backgroundColor': bg_color,
                    'borderColor': border_color,
                    'textColor': text_color,
                    'hours_is_negative': hours_is_negative,
                    'worked_hours_display': worked_hours_display,
                    'worked_hours': worked_hours,
                    'required_hours': required_hours,
                    'is_late': is_late,
                    'approved_checkin': row['approved_checkin'],
                    'approved_checkout': row['approved_checkout'],
                    'has_approved_correction': row['has_approved_correction'],
                    'className': class_names,
                    'type': 'login'
                })

        if tab in ['leave', 'all']:
            for leave_req in StaffLeaveRequest.query.filter_by(staff=emp.staff_account) \
                    .filter(func.timezone('Asia/Bangkok', StaffLeaveRequest.start_datetime)
                                    .between(cal_start, cal_end)):
                if not leave_req.cancelled_at and (not approved_only or leave_req.get_approved):
                    if leave_req.get_approved:
                        text_color = '#ffffff'
                        bg_color = '#2b8c36'
                        border_color = '#ffffff'
                        leave_status = 'Approved'
                    else:
                        text_color = '#989898'
                        bg_color = '#d1e0e0'
                        border_color = '#ffffff'
                        leave_status = 'Pending'
                    leave_type = getattr(getattr(leave_req.quota, 'leave_type', None), 'type_', 'Leave')
                    leaves.append({
                        'id': 'leave-{}'.format(leave_req.id),
                        'start': _to_bangkok(leave_req.start_datetime).isoformat() \
                            if leave_req.start_datetime else None,
                        'end': _to_bangkok(leave_req.end_datetime).isoformat() \
                            if leave_req.end_datetime else None,
                        'title': u'{} {}'.format(emp.th_firstname, leave_type),
                        'backgroundColor': bg_color,
                        'borderColor': border_color,
                        'textColor': text_color,
                        'status': leave_status,
                        'type': 'leave'
                    })

        if tab in ['wfh', 'all']:
            for wfh_req in StaffWorkFromHomeRequest.query \
                    .filter_by(staff=emp.staff_account) \
                    .filter(func.timezone('Asia/Bangkok', StaffWorkFromHomeRequest.start_datetime)
                                    .between(cal_start, cal_end)):
                if not wfh_req.cancelled_at and not wfh_req.get_unapproved \
                        and (not approved_only or wfh_req.get_approved):
                    if wfh_req.get_approved:
                        text_color = '#989898'
                        bg_color = '#C5ECFB'
                        border_color = '#109AD3'
                        wfh_status = 'Approved'
                    else:
                        text_color = '#989898'
                        bg_color = '#C5ECFB'
                        border_color = '#ffffff'
                        wfh_status = 'Pending'
                    wfhs.append({
                        'id': 'wfh-{}'.format(wfh_req.id),
                        'start': _to_bangkok(wfh_req.start_datetime).isoformat() \
                            if wfh_req.start_datetime else None,
                        'end': _to_bangkok(wfh_req.end_datetime).isoformat() \
                            if wfh_req.end_datetime else None,
                        'title': emp.th_firstname + " WFH",
                        'backgroundColor': bg_color,
                        'borderColor': border_color,
                        'textColor': text_color,
                        'status': wfh_status,
                        'type': 'wfh'
                    })
            for special_day in emp.staff_account.special_wfh_days:
                if not calendar_start_date <= special_day.work_date <= calendar_end_date:
                    continue
                event_end = special_day.work_date + timedelta(days=1)
                wfhs.append({
                    'id': 'special-wfh-{}'.format(special_day.id),
                    'start': special_day.work_date.isoformat(),
                    'end': event_end.isoformat(),
                    'allDay': True,
                    'title': emp.th_firstname + ' WFH (วันพิเศษ)',
                    'backgroundColor': '#C5ECFB',
                    'borderColor': '#109AD3',
                    'textColor': '#285D9B',
                    'status': 'Approved',
                    'type': 'wfh'
                })
        if tab in ['smr', 'all']:
            approved_seminar_attendances = emp.staff_account.seminar_attends.all()
            attend_ids = [smr.id for smr in approved_seminar_attendances]
            final_approved_attend_ids = set()
            if attend_ids:
                final_approved_attend_ids = {
                    attend_id for (attend_id,) in db.session.query(
                        StaffSeminarApproval.seminar_attend_id
                    ).filter(
                        StaffSeminarApproval.seminar_attend_id.in_(attend_ids),
                        StaffSeminarApproval.is_final_approved.is_(True)
                    ).distinct().all()
                }
            for smr in approved_seminar_attendances:
                if smr.id in final_approved_attend_ids:
                    text_color = '#ffffff'
                    bg_color = '#FF33A5'
                    border_color = '#ffffff'
                else:
                    text_color = '#ffffff'
                    bg_color = '#FFBDE1'
                    border_color = '#109AD3'
                # Attendance records can reflect the actual time each staff member
                # attended. Prefer those times and use the shared seminar schedule
                # only when an attendance date is missing.
                seminar_start = smr.start_datetime or getattr(smr.seminar, 'start_datetime', None)
                seminar_end = smr.end_datetime or getattr(smr.seminar, 'end_datetime', None)
                seminar_start = _to_bangkok(seminar_start) if seminar_start else None
                seminar_end = _to_bangkok(seminar_end) if seminar_end else None
                if not seminar_start:
                    continue
                event_end = seminar_end or seminar_start
                if event_end < cal_start or seminar_start > cal_end:
                    continue
                seminar_all_day = bool(
                    seminar_start and seminar_start.time() == datetime.min.time() and
                    (seminar_end is None or seminar_end.time() == datetime.min.time())
                )
                if seminar_all_day and seminar_end:
                    # FullCalendar treats an all-day end as exclusive, while the
                    # seminar end date is stored as an inclusive date.
                    seminar_end = seminar_end + timedelta(days=1)
                seminars.append({
                    'id': 'seminar-{}'.format(smr.id),
                    'start': seminar_start.isoformat() if seminar_start else None,
                    'end': seminar_end.isoformat() if seminar_end else None,
                    'allDay': seminar_all_day,
                    'title': '{} {}'.format(emp.th_firstname, smr.seminar.topic if smr.seminar else 'สัมมนา'),
                    'staff_id': emp.staff_account.id,
                    'backgroundColor': bg_color,
                    'borderColor': border_color,
                    'textColor': text_color,
                    'type': 'smr'
                })

    all = wfhs + leaves + logins + seminars

    return jsonify(all)


@staff.route('/summary')
@login_required
def summary_index():
    depts = Org.query.filter_by(head=current_user.email).all()
    if len(depts) == 0:
        # return redirect(request.referrer)
        return redirect(url_for("staff.summary_org"))

    tab = request.args.get('tab', 'all')
    curr_dept_id = request.args.get('curr_dept_id', default=depts[0].id, type=int)
    return render_template('staff/summary_index.html', depts=depts, curr_dept_id=curr_dept_id, tab=tab)


@staff.route('/summary/logins')
@login_required
def login_summary():
    _require_login_summary_access()
    today = datetime.today().date()
    start_date = date(today.year, today.month, 1)
    end_date = today
    pending_clockin_requests = _pending_clockin_requests_for(current_user.id)
    return render_template('staff/login_summary.html',
                           tab='login',
                           curr_dept_id=current_user.personal_info.org.id,
                           summary_start_date=start_date.strftime('%d/%m/%Y'),
                           summary_end_date=end_date.strftime('%d/%m/%Y'),
                           show_login_dashboard=(
                               head_permission.can() or secretary_permission.can()
                           ),
                           pending_clockin_requests=pending_clockin_requests)


@staff.route('/api/login-summary/request/<int:request_id>/history')
@login_required
def get_login_request_history(request_id):
    _require_login_summary_access()
    clock_request = StaffRequestWorkLogin.query.get_or_404(request_id)
    if clock_request.approver_id != current_user.id:
        abort(403)

    staff_personal_info = clock_request.staff.personal_info
    snapshot = _build_login_history_snapshot(staff_personal_info)
    try:
        summary = _call_typhoon_login_history_summary(snapshot)
        summary_source = 'typhoon'
    except Exception:
        current_app.logger.exception(
            'Failed to generate Typhoon login history summary for request %s.',
            request_id,
        )
        summary = _build_fallback_login_history_summary(snapshot)
        summary_source = 'fallback'

    return jsonify({
        'summary': summary,
        'summary_source': summary_source,
        'request_id': request_id,
        'snapshot': snapshot,
    })


@staff.route('/api/login-summary')
@login_required
def get_login_summary_data():
    _require_login_summary_access()
    dept_id = request.args.get('dept_id', type=int) or current_user.personal_info.org.id
    today = datetime.today().date()
    default_start = date(today.year, today.month, 1)
    start_date = _parse_login_summary_date(request.args.get('start'), default=default_start)
    end_date = _parse_login_summary_date(request.args.get('end'), default=today)
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    return jsonify(_build_login_summary_dashboard(start_date, end_date, dept_id))


@staff.route('/summary/logins/export', methods=['POST'])
@login_required
def export_login_summary():
    _require_login_summary_access()
    start_date, end_date = request.form.get('datePicker').split('-')
    start_date = datetime.strptime(start_date.strip(), '%d/%m/%Y')
    end_date = datetime.strptime(end_date.lstrip(), '%d/%m/%Y')
    query = StaffWorkLogin.query.filter(func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime)
                                        .between(start_date, end_date))
    query = query.join(StaffAccount, StaffWorkLogin.staff_id == StaffAccount.id) \
        .filter(StaffAccount.personal_info.has(org_id=current_user.personal_info.org_id))
    records = []
    for row in _daily_work_login_rows(query.all()):
        start = row['start']
        end = row['end']
        records.append({
            'staff_name': row['staff_name'],
            'startdate': datetime.fromisoformat(start).strftime('%Y-%m-%d') if start else '',
            'starttime': datetime.fromisoformat(start).strftime('%H:%M:%S') if start else '',
            'enddate': datetime.fromisoformat(end).strftime('%Y-%m-%d') if end else '',
            'endtime': datetime.fromisoformat(end).strftime('%H:%M:%S') if end else '',
            'lat': row['lat'],
            'lon': row['lon'],
            'start_expired': row['start_expired'],
            'end_expired': row['end_expired'],
        })
    columns = [
        'staff_name', 'startdate', 'starttime', 'start_expired', 'enddate',
        'endtime', 'end_expired', 'lat', 'lon'
    ]
    if records:
        df = pd.DataFrame(records)
    else:
        df = pd.DataFrame(columns=columns)

    df.to_excel('login_summary.xlsx',
                index=False,
                columns=columns,
                encoding='utf-8')
    return send_from_directory(os.getcwd(),
                               path='login_summary.xlsx',
                               as_attachment=True)


@staff.route('/api/staffids')
@login_required
def get_staffid():
    only_active = request.args.get('active', type=int) == 1
    if only_active:
        staffs = StaffAccount.get_active_accounts()
        staff_infos = [account.personal_info for account in staffs if account.personal_info]
    else:
        staff_infos = StaffPersonalInfo.query.all()

    staff = []
    for sid in staff_infos:
        academic_position = sid.academic_positions[0] if sid.academic_positions else None
        staff.append({
            'id': sid.id,
            'account_id': sid.staff_account.id if sid.staff_account else None,
            'fullname': sid.fullname,
            'org': sid.org.name if sid.org else 'ไม่มีต้นสังกัด'
            , 'email': sid.staff_account.email if sid.staff_account else ''
            , 'telephone': sid.telephone or ''
            , 'image_url': sid.image_url or ''
            , 'position': academic_position.position.fullname_th if academic_position else (
                sid.job_position.th_title if sid.job_position else sid.position_level or ''
            )
            , 'edit_url': url_for('staff.staff_edit_info', staff_id=sid.id)
        })

    return jsonify(staff)


@staff.route('/summary/org')
@login_required
def summary_org():
    gj = StaffSpecialGroup.query.filter_by(group_code='gj').first()
    secret = StaffSpecialGroup.query.filter_by(group_code='secretary').first()
    if current_user not in gj.staffs and current_user not in secret.staffs:
        return redirect(url_for("staff.index"))
    fiscal_year = request.args.get('fiscal_year')
    if fiscal_year is None:
        if today.month in [10, 11, 12]:
            fiscal_year = today.year + 1
        else:
            fiscal_year = today.year
        init_date = today
    else:
        fiscal_year = int(fiscal_year)
        init_date = date(fiscal_year - 1, 10, 1)

    curr_dept_id = request.args.get('curr_dept_id', current_user.personal_info.org.id)
    tab = request.args.get('tab', 'all')

    employees = StaffAccount.query.join(StaffPersonalInfo).filter(StaffPersonalInfo.org_id == int(curr_dept_id))

    leaves = []
    for emp in employees:
        if tab == 'leave' or tab == 'all':
            fiscal_years = StaffLeaveRequest.query.distinct(func.date_part('YEAR', StaffLeaveRequest.start_datetime))
            fiscal_years = [convert_to_fiscal_year(req.start_datetime) for req in fiscal_years]
            start_fiscal_date, end_fiscal_date = get_start_end_date_for_fiscal_year(fiscal_year)
            for leave_req in StaffLeaveRequest.query.filter_by(staff=emp) \
                    .filter(StaffLeaveRequest.start_datetime.between(start_fiscal_date, end_fiscal_date)):
                if not leave_req.cancelled_at:
                    if leave_req.get_approved:
                        text_color = '#ffffff'
                        bg_color = '#2b8c36'
                        border_color = '#ffffff'
                    else:
                        text_color = '#989898'
                        bg_color = '#d1e0e0'
                        border_color = '#ffffff'
                    leaves.append({
                        'id': leave_req.id,
                        'start': leave_req.start_datetime.astimezone(tz).isoformat() \
                            if leave_req.start_datetime else None,
                        'end': leave_req.end_datetime.astimezone(tz).isoformat() \
                            if leave_req.end_datetime else None,
                        'title': u'{} {}'.format(emp.personal_info.th_firstname, leave_req.quota.leave_type),
                        'backgroundColor': bg_color,
                        'borderColor': border_color,
                        'textColor': text_color,
                        'type': 'leave'
                    })
            all = leaves

    if tab == 'all':
        all = leaves

    return render_template('staff/summary_org.html', init_date=init_date,
                           curr_dept_id=int(curr_dept_id),
                           all=all, tab=tab, fiscal_years=fiscal_years, fiscal_year=fiscal_year)


@staff.route('/shift-schedule')
@login_required
def shift_schedule():
    employees = StaffPersonalInfo.query.all()
    shift_record = []
    for emp in employees:
        for record in StaffShiftSchedule.query.filter_by(staff=emp.staff_account):
            leave_request = StaffLeaveRequest.query.filter(cast(StaffLeaveRequest.start_datetime, Date)
                                                           == record.start_datetime.date()).all()
            if leave_request:
                text_color = '#ffffff'
                bg_color = '#D8D8D8'
            else:
                text_color = '#000000'
                bg_color = '#FFC300'
            border_color = '#ffffff'
            shift_record.append({
                'id': record.id,
                'start': record.start_datetime.astimezone(tz).isoformat(),
                'end': record.end_datetime.astimezone(tz).isoformat(),
                'title': emp.th_firstname,
                'backgroundColor': bg_color,
                'borderColor': border_color,
                'textColor': text_color,
                'type': 'ot'
            })
        all = shift_record
    return render_template('staff/shift_schedule.html', all=all)


@staff.route('/shift-schedule/create', methods=['GET', 'POST'])
@login_required
def create_shift_schedule():
    staff_list = []
    account_query = StaffAccount.query.all()
    for account in account_query:
        record = dict(staffid=account.id,
                      fullname=account.personal_info.fullname,
                      email=account.email)
        organization = account.personal_info.org
        record["org"] = organization.name if organization else ""
        staff_list.append(record)
    if request.method == "POST":
        form = request.form
        # TODO: auto generate end_datetime (8 hours from start datetime)
        start_datetime = datetime.strptime(form.get('start_dt'), '%d/%m/%Y %H:%M')
        end_datetime = datetime.strptime(form.get('end_dt'), '%d/%m/%Y %H:%M')
        timedelta = end_datetime - start_datetime
        if timedelta.days < 0 or timedelta.seconds == 0:
            flash('วันที่สิ้นสุดต้องไม่เร็วกว่าวันที่เริ่มต้น', 'danger')
            return render_template('staff/shift_schedule_create_schedule.html', staff_list=staff_list)
        else:
            for staff_id in form.getlist("worker"):
                schedule = StaffShiftSchedule(
                    staff_id=int(staff_id),
                    start_datetime=tz.localize(start_datetime),
                    end_datetime=tz.localize(end_datetime)
                )
                db.session.add(schedule)
            db.session.commit()
            flash('เพิ่มเวลาปฏิบัติงานเรียบร้อยแล้ว', 'success')
            return redirect(url_for('staff.shift_schedule'))
    return render_template('staff/shift_schedule_create_schedule.html', staff_list=staff_list)


@staff.route('/shift-schedule/edit/<int:schedule_id>', methods=['GET', 'POST'])
@login_required
def edit_shift_schedule(schedule_id):
    schedule = StaffShiftSchedule.query.get(schedule_id)
    if request.method == 'POST':
        form = request.form
        start_datetime = datetime.strptime(form.get('start_dt'), '%d/%m/%Y %H:%M')
        end_datetime = datetime.strptime(form.get('end_dt'), '%d/%m/%Y %H:%M')
        timedelta = end_datetime - start_datetime
        if timedelta.days < 0 or timedelta.seconds == 0:
            flash('วันที่สิ้นสุดต้องไม่เร็วกว่าวันที่เริ่มต้น', 'danger')
            return render_template('staff/shift_schedule_edit.html', schedule=schedule)
        else:
            schedule.start_datetime = tz.localize(start_datetime)
            schedule.end_datetime = tz.localize(end_datetime)
            db.session.add(schedule)
            db.session.commit()
            flash('การแก้ไขถูกบันทึกเรียบร้อย', 'success')
            return redirect(url_for('staff.shift_schedule'))
    return render_template('staff/shift_schedule_edit.html', schedule=schedule)


@staff.route('/for-hr/seminar')
@hr_permission.require()
@login_required
def seminar():
    return render_template('staff/seminar.html')


@staff.route('/for-hr/seminar/approval', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def seminar_approval_records():
    # this is for correct loop of approval
    # for seminars in StaffSeminarAttend.query.filter(StaffSeminarAttend.id ==
    #                                                 StaffSeminarProposal.seminar_attend_id).all():
    #     seminar_attend.append(seminars)
    start_fiscal_date, end_fiscal_date = get_fiscal_date(datetime.today())
    selected_dates = '{} - {}'.format(
        start_fiscal_date.strftime('%d/%m/%Y'),
        end_fiscal_date.strftime('%d/%m/%Y')
    )
    personal_info_id = ''
    selected_org = ''
    selected_staff_name = ''

    query = StaffSeminarAttend.query.join(StaffSeminar).filter(
        StaffSeminar.cancelled_at.is_(None),
        func.date(func.coalesce(StaffSeminarAttend.end_datetime,
                                StaffSeminarAttend.start_datetime)) >= start_fiscal_date.date(),
        func.date(StaffSeminarAttend.start_datetime) <= end_fiscal_date.date(),
    )

    if request.method == 'POST':
        selected_dates = request.form.get('dates') or selected_dates
        start_text, end_text = selected_dates.split(' - ')
        start_date = datetime.strptime(start_text, '%d/%m/%Y').date()
        end_date = datetime.strptime(end_text, '%d/%m/%Y').date()
        personal_info_id = request.form.get('staff') or ''
        selected_org = request.form.get('org') or ''

        query = StaffSeminarAttend.query.join(StaffSeminar).filter(
            StaffSeminar.cancelled_at.is_(None),
            func.date(func.coalesce(StaffSeminarAttend.end_datetime,
                                    StaffSeminarAttend.start_datetime)) >= start_date,
            func.date(StaffSeminarAttend.start_datetime) <= end_date,
        )

        if selected_org:
            org = Org.query.filter_by(name=selected_org).first()
            if org:
                org_ids = get_org_and_children_ids(org)
                query = query.join(StaffSeminarAttend.staff).join(StaffAccount.personal_info).filter(
                    StaffPersonalInfo.org_id.in_(org_ids)
                )

        if personal_info_id:
            query = query.filter(StaffSeminarAttend.staff.has(
                StaffAccount.personal_id == personal_info_id
            ))
            selected_staff = db.session.get(StaffPersonalInfo, personal_info_id)
            selected_staff_name = selected_staff.fullname if selected_staff else ''

    seminar_attend = query.order_by(StaffSeminarAttend.start_datetime.asc()).all()
    approval_query = query.join(StaffSeminarApproval).filter(
        StaffSeminarApproval.is_final_approved.is_(True)
    )
    seminar_approval_records = approval_query.order_by(
        StaffSeminarAttend.start_datetime.asc()
    ).distinct().all()
    distinct_org = db.session.query(Org.name).distinct().order_by(Org.id).all()
    return render_template(
        'staff/seminar_approval_info.html',
        seminar_attend=seminar_attend,
        seminar_approval_records=seminar_approval_records,
        selected_dates=selected_dates,
        personal_info_id=personal_info_id,
        selected_staff_id=personal_info_id,
        selected_staff_name=selected_staff_name,
        selected_org=selected_org,
        distinct_org=distinct_org,
    )


@staff.route('/for-hr/seminar/approval/add-approval/<int:attend_id>', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def seminar_add_approval(attend_id):
    attend = StaffSeminarAttend.query.get(attend_id)
    management = StaffSpecialGroup.query.filter_by(group_code='management').first()
    approvers = management.staffs
    current_approval = StaffSeminarApproval.query.filter_by(
        seminar_attend_id=attend_id, is_final_approved=True
    ).order_by(StaffSeminarApproval.id.desc()).first()
    if not current_approval:
        current_approval = StaffSeminarApproval.query.filter_by(
            seminar_attend_id=attend_id
        ).order_by(StaffSeminarApproval.id.desc()).first()
    approval_value = 'True'
    approval_comment = ''
    approved_at_value = arrow.now('Asia/Bangkok').date()
    if current_approval:
        approved_at_value = current_approval.approved_at or approved_at_value
        approval_comment = current_approval.approval_comment or ''
        if not current_approval.is_approved:
            approval_value = 'False'
        elif approval_comment:
            approval_value = 'Other'
    if request.method == 'POST':
        form = request.form
        approval_comment = (form.get('other_approval') or '').strip()
        if form.get('approval') == 'Other' and not approval_comment:
            flash('กรุณาระบุข้อคิดเห็นของคณบดี', 'warning')
            return render_template('staff/seminar_add_approval.html', attend=attend, approvers=approvers,
                                   current_approval=current_approval, approval_value='Other',
                                   approval_comment=approval_comment, approved_at_value=approved_at_value)
        if form.get('approval') == 'Other' and attend.budget not in (None, '') and not (form.get('budget') or '').strip():
            flash('กรุณาระบุรวมทั้งสิ้น', 'warning')
            return render_template('staff/seminar_add_approval.html', attend=attend, approvers=approvers,
                                   current_approval=current_approval, approval_value='Other',
                                   approval_comment=approval_comment, approved_at_value=approved_at_value)
        approved_at = datetime.strptime(form.get('approved_at'), '%d/%m/%Y').date()
        approval_comment = approval_comment if form.get('approval') == 'Other' else ''
        approval = current_approval or StaffSeminarApproval(seminar_attend=attend)
        approval.updated_at = arrow.now('Asia/Bangkok').datetime
        approval.approved_at = approved_at
        approval.recorded_account_id = current_user.id
        approval.final_approver_account_id = form.get('approver_id')
        approval.is_approved = False if form.get('approval') == 'False' else True
        approval.approval_comment = approval_comment
        approval.is_final_approved = True
        db.session.add(approval)
        db.session.commit()
        attends = StaffSeminarAttend.query.get(attend_id)
        attends.document_no = form.get('document_no') if form.get('document_no') else ''
        attends.registration_fee = form.get('registration_fee') or None
        attends.budget_type = form.get('budget_type') or attends.budget_type
        attends.budget = form.get('budget') or None
        attends.accommodation_cost = form.get('accommodation_cost') or None
        attends.fuel_cost = form.get('fuel_cost') or None
        attends.taxi_cost = form.get('taxi_cost') or None
        attends.train_ticket_cost = form.get('train_ticket_cost') or None
        attends.flight_ticket_cost = form.get('flight_ticket_cost') or None
        attends.transaction_fee = form.get('transaction_fee') or None
        db.session.add(attends)
        db.session.commit()
        if attends.start_datetime:
            get_seminar_yearly_budget(attends.staff_account_id, attends.start_datetime)

        if form.get('approval') == 'True':
            req_msg = u'ตามที่ท่านขออนุมัติ{} เรื่อง {} ระหว่างวันที่ {} ถึงวันที่ {}\n {}อนุมัติเรียบร้อยแล้ว' \
                      u'\n\n\nระบบขออนุมัติประชุมอบรมสัมนา\nคณะเทคนิคการแพทย์'. \
                format(attend.seminar.topic_type, attend.seminar.topic,
                       attend.start_datetime, attend.end_datetime, approval.approver.personal_info)
        elif form.get('approval') == 'False':
            req_msg = u'ตามที่ท่านขออนุมัติ{} เรื่อง {} ระหว่างวันที่ {} ถึงวันที่ {}\n {}ไม่อนุมัติคำขอของท่าน' \
                      u'\n\n\nระบบขออนุมัติประชุมอบรมสัมนา\nคณะเทคนิคการแพทย์'. \
                format(attend.seminar.topic_type, attend.seminar.topic,
                       attend.start_datetime, attend.end_datetime, approval.approver.personal_info)
        else:
            req_msg = u'ตามที่ท่านขออนุมัติ{} เรื่อง {} ระหว่างวันที่ {} ถึงวันที่ {}\n {}อนุมัติแบบมีเงื่อนไข {}' \
                      u'\n\n\nระบบขออนุมัติประชุมอบรมสัมนา\nคณะเทคนิคการแพทย์'. \
                format(attend.seminar.topic_type, attend.seminar.topic,
                       attend.start_datetime, attend.end_datetime,
                       approval.approver.personal_info, approval.approval_comment)
        req_title = u'ทดสอบแจ้งผลการขออนุมัติ' + attend.seminar.topic_type
        requester_email = attend.staff.email
        line_id = attend.staff.line_id
        if not current_app.debug:
            send_mail([requester_email + "@mahidol.ac.th"], req_title, req_msg)
            if line_id:
                try:
                    line_bot_api.push_message(to=line_id, messages=TextSendMessage(text=req_msg))
                except LineBotApiError:
                    flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
        else:
            print(req_msg, requester_email)
        flash('update รายการอนุมัติเรียบร้อยแล้ว', 'success')

        return redirect(url_for('staff.seminar_approval_records'))
    return render_template('staff/seminar_add_approval.html', attend=attend, approvers=approvers,
                           current_approval=current_approval, approval_value=approval_value,
                           approval_comment=approval_comment, approved_at_value=approved_at_value)


@staff.route('/seminar/pre-register/upcoming/records')
@login_required
def seminar_pre_register_upcoming_records():
    pre_seminars = StaffSeminar.query.filter(StaffSeminar.closed_at != None,
                                             StaffSeminar.end_datetime >= arrow.now('Asia/Bangkok').datetime).all()
    all_created_seminars = StaffSeminar.query.filter_by(created_by=current_user).all()
    is_secretary = True if secretary_permission else False
    return render_template('staff/seminar_pre_register.html', pre_seminars=pre_seminars, is_secretary=is_secretary,
                           all_created_seminars=all_created_seminars)


@staff.route('/seminar/pre-register/my-records')
@login_required
def seminar_pre_register_my_records():
    all_pre_seminars = StaffSeminarPreRegister.query.filter_by(staff=current_user).all()
    return render_template('staff/seminar_pre_register_my_records.html', all_pre_seminars=all_pre_seminars)


@staff.route('/seminar/pre-register/records', methods=['GET', 'POST'])
@staff.route('/seminar/pre-register/records/<seminar_id>', methods=['GET', 'POST'])
@login_required
def seminar_pre_register_records(seminar_id=None):
    pre_seminars = StaffSeminar.query.filter(StaffSeminar.closed_at != None).all()
    if not seminar_id:
        form = StaffSeminarForm()
    else:
        seminar = StaffSeminar.query.filter_by(id=seminar_id).first()
        form = StaffSeminarForm(obj=seminar)
    if form.validate_on_submit():
        if seminar_id:
            form.populate_obj(seminar)
            if not form.online_detail.data == "":
                seminar.is_online = True
            if not form.online_detail.data == "" and not form.location.data == "":
                seminar.is_hybrid = True
            if form.online_detail.data == "" and not form.location.data == "":
                seminar.require_food = False
            db.session.add(seminar)
            db.session.commit()
        else:
            is_duplicate = StaffSeminar.query.filter_by(topic=form.topic.data).first()
            if not is_duplicate:
                seminar = StaffSeminar()
                form.populate_obj(seminar)
                timedelta = form.end_datetime.data - form.start_datetime.data
                if timedelta.days < 0 and timedelta.seconds == 0:
                    flash('วันที่สิ้นสุดต้องไม่เร็วกว่าวันที่เริ่มต้น', 'danger')
                    return render_template('staff/seminar_pre_register_modal.html', form=form)
                else:
                    seminar.start_datetime = arrow.get(form.start_datetime.data, 'Asia/Bangkok').datetime
                    seminar.end_datetime = arrow.get(form.end_datetime.data, 'Asia/Bangkok').datetime
                    seminar.closed_at = arrow.get(form.closed_at.data, 'Asia/Bangkok').datetime
                    if not form.online_detail.data == "":
                        print('online_detail', form.online_detail)
                        seminar.is_online = True
                    if not form.online_detail.data == "" and not form.location.data == "":
                        seminar.is_hybrid = True
                    seminar.created_by = current_user
                    db.session.add(seminar)
                    db.session.commit()
                    flash('เพิ่มข้อมูลกิจกรรมเรียบร้อย', 'success')
            else:
                flash('มีการสร้างกิจกรรมชื่อนี้แล้ว', 'warning')
    else:
        for err in form.errors:
            flash('{}: {}'.format(err, form.errors[err]), 'danger')
    if request.headers.get('HX-Request') == 'true':
        resp = make_response()
        resp.headers['HX-Refresh'] = 'true'
        return resp
    return render_template('staff/seminar_pre_register_records.html', pre_seminars=pre_seminars)


@staff.route('/seminar/pre-register/manage', methods=['GET', 'POST'])
@staff.route('/seminar/pre-register/manage/<int:seminar_id>', methods=['GET', 'POST'])
@login_required
def seminar_pre_register_manage(seminar_id=None):
    if seminar_id:
        seminar = StaffSeminar.query.get(seminar_id)
        form = StaffSeminarForm(obj=seminar)
    else:
        form = StaffSeminarForm()
    template = render_template('staff/modal/seminar_pre_register_modal.html', form=form, seminar_id=seminar_id)
    resp = make_response(template)
    resp.headers['HX-Trigger-After-Swap'] = 'initDatePicker'
    return resp


@staff.route('/seminar/pre-register/<int:seminar_id>', methods=['GET', 'POST'])
@login_required
def seminar_pre_register_info(seminar_id):
    is_creator = True if StaffSeminar.query.filter_by(created_by=current_user).first() else False
    seminar = StaffSeminar.query.filter_by(id=seminar_id).first()
    all_registers = StaffSeminarPreRegister.query.filter_by(seminar_id=seminar_id).all()
    all_online = 0
    all_onsite = 0
    for all_register in all_registers:
        if all_register.attend_online:
            all_online += 1
        else:
            all_onsite += 1
    already_register = StaffSeminarPreRegister.query.filter_by(seminar_id=seminar_id, staff=current_user).first()
    is_register = True if already_register else False
    is_closed = False
    if seminar.closed_at:
        is_closed = True if seminar.closed_at <= arrow.now('Asia/Bangkok').datetime else False
    if request.method == 'POST':
        if not already_register:
            if seminar:
                pre_register = StaffSeminarPreRegister(
                    seminar=seminar,
                    created_at=arrow.now('Asia/Bangkok').datetime,
                    attend_online=True if request.form.get('attend_type') == 'online' else False,
                    staff=current_user,
                    food_type=request.form.get('food_type') if request.form.get('food_type') else ''
                )
                if seminar.is_online and not seminar.is_hybrid:
                    pre_register.attend_online = True
                db.session.add(pre_register)
                db.session.commit()
            else:
                flash('เกิดข้อผิดพลาดระหว่างการบันทึกข้อมูล กรุณาลงทะเบียนใหม่อีกครั้ง', 'danger')
        return redirect(url_for('staff.seminar_pre_register_info', seminar_id=seminar.id))
    all_hr = StaffSpecialGroup.query.filter_by(group_code='hr').first()
    for hr in all_hr.staffs:
        is_hr = True if hr.id == current_user.id else False
    return render_template('staff/seminar_pre_register_info.html', seminar=seminar, is_creator=is_creator,
                           all_registers=all_registers, is_register=is_register,
                           all_online=all_online, all_onsite=all_onsite, is_hr=is_hr, is_closed=is_closed)


@staff.route('/seminar/create', methods=['GET', 'POST'])
@login_required
def create_seminar():
    form = StaffSeminarForm()
    if form.validate_on_submit():
        selected_seminar_id = request.form.get('selected_seminar_id', type=int)
        selected_seminar = StaffSeminar.query.get(selected_seminar_id) if selected_seminar_id else None
        if selected_seminar:
            def local_datetime_value(value):
                if value is None:
                    return None
                if value.tzinfo:
                    value = value.astimezone(tz)
                return value.replace(tzinfo=None, microsecond=0)

            is_unchanged = (
                selected_seminar.topic_type == form.topic_type.data
                and selected_seminar.topic == form.topic.data
                and local_datetime_value(selected_seminar.start_datetime)
                == local_datetime_value(form.start_datetime.data)
                and local_datetime_value(selected_seminar.end_datetime)
                == local_datetime_value(form.end_datetime.data)
                and selected_seminar.organize_by == form.organize_by.data
                and selected_seminar.location == form.location.data
                and bool(selected_seminar.is_online) == bool(form.is_online.data)
            )
            if is_unchanged:
                flash('เลือกการอบรมที่มีอยู่แล้ว ระบบจะใช้รายการเดิม', 'success')
                if hr_permission.can():
                    return redirect(url_for('staff.seminar_attend_info_for_hr',
                                            seminar_id=selected_seminar.id))
                return redirect(url_for('staff.seminar_create_record', seminar_id=selected_seminar.id))
        is_duplicate = None if selected_seminar else StaffSeminar.query.filter_by(
            topic=form.topic.data, start_datetime=form.start_datetime.data
        ).first()
        if not is_duplicate:
            seminar = StaffSeminar()
            form.populate_obj(seminar)
            upload_file = request.files.get('document')
            if upload_file:
                upload_file_name = secure_filename(upload_file.filename)
                upload_file.save(upload_file_name)
                file_drive = drive.CreateFile({'title': upload_file_name})
                file_drive.SetContentFile(upload_file_name)
                file_drive.Upload()
                permission = file_drive.InsertPermission({'type': 'anyone', 'value': 'anyone', 'role': 'reader'})
                upload_file_url = file_drive['id']
                flash('Upload File เรียบร้อยแล้ว', 'success')
            else:
                upload_file_url = None
                # flash('Upload File ไม่สำเร็จ/ ไม่มีเอกสารแนบ', 'warning')
            seminar.upload_file_url = upload_file_url
            if form.end_datetime.data < form.start_datetime.data:
                flash('วันที่สิ้นสุดต้องไม่เร็วกว่าวันที่เริ่มต้น', 'danger')
                return render_template('staff/seminar_create_event.html', form=form)
            else:
                seminar.start_datetime = tz.localize(form.start_datetime.data)
                seminar.end_datetime = tz.localize(form.end_datetime.data)
                db.session.add(seminar)
                db.session.commit()
                flash('เพิ่มข้อมูลกิจกรรมเรียบร้อย', 'success')
            if hr_permission.can():
                return redirect(url_for('staff.seminar_attend_info_for_hr', seminar_id=seminar.id))
            else:
                return redirect(url_for('staff.seminar_create_record', seminar_id=seminar.id))
        else:
            return redirect(url_for('staff.seminar_create_record', seminar_id=is_duplicate.id))
    else:
        for err in form.errors:
            flash('{}: {}'.format(err, form.errors[err]), 'danger')
    return render_template('staff/seminar_create_event.html', form=form)


@staff.route('/seminar/suggest')
@login_required
def seminar_suggest():
    q = (request.args.get('topic') or request.args.get('q') or '').strip()
    if not q:
        return ''

    base_query = StaffSeminar.query.filter(
        StaffSeminar.cancelled_at.is_(None),
    )
    seminars = base_query.filter(
        StaffSeminar.topic.ilike(f'%{q}%'),
    ).order_by(StaffSeminar.start_datetime.desc()).limit(15).all()

    if len(q) >= 4 and len(seminars) < 15:
        parts = []
        for word in q.split():
            if len(word) <= 6:
                if len(word) >= 3:
                    parts.append(word)
            else:
                parts.extend(word[i:i + 5] for i in range(0, len(word) - 4, 4))
        parts = list(dict.fromkeys(parts))[:16]
        if parts:
            existing_ids = [seminar.id for seminar in seminars]
            candidates = base_query.filter(
                or_(*(StaffSeminar.topic.ilike(f'%{part}%') for part in parts)),
                StaffSeminar.id.notin_(existing_ids),
            ).order_by(StaffSeminar.start_datetime.desc()).limit(150).all()
            ranked = []
            for seminar in candidates:
                matcher = SequenceMatcher(None, q.casefold(), (seminar.topic or '').casefold())
                match = matcher.find_longest_match(0, len(q), 0, len(seminar.topic or ''))
                if match.size >= 4:
                    ranked.append((match.size, matcher.ratio(), seminar))
            ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
            seminars.extend(item[2] for item in ranked[:15 - len(seminars)])

    destination = 'staff.seminar_attend_info_for_hr' if hr_permission.can() else 'staff.seminar_create_record'
    suggestions = [
        {
            'topic': seminar.topic,
            'start': seminar.start_datetime,
            'end': seminar.end_datetime,
            'organize_by': seminar.organize_by,
            'url': url_for(destination, seminar_id=seminar.id),
        }
        for seminar in seminars
    ]
    return render_template_string("""
        <div class="box suggest-box">
            <div class="suggest-heading">
                <p class="is-size-7 has-text-grey">รายการอบรมที่ตรงหรือใกล้เคียง</p>
                <button type="button" class="delete is-small" aria-label="ปิดรายการแนะนำ"
                        onclick="closeSeminarSuggestions()"></button>
            </div>
            {% if suggestions %}
                <div class="suggest-results">
                    {% for s in suggestions %}
                        <a href="{{ s.url }}" class="button is-white is-fullwidth has-text-left">
                            <strong>{{ s.topic }}</strong>
                            <span class="is-size-7 has-text-grey">
                                {% if s.start %}{{ s.start|localdate }}{% endif %}
                                {% if s.end %} - {{ s.end|localdate }}{% endif %}
                                {% if s.organize_by %} | {{ s.organize_by }}{% endif %}
                            </span>
                        </a>
                    {% endfor %}
                </div>
            {% else %}
                <p class="help">ไม่พบรายการเดิม สามารถกรอกรายละเอียดเพื่อสร้างรายการใหม่ได้</p>
            {% endif %}
        </div>
    """, suggestions=suggestions)


@staff.route('/seminar/suggest-topic')
@login_required
@hr_permission.require()
def seminar_suggest_topic():
    search_term = (request.args.get('term') or '').strip()
    if not search_term:
        return jsonify({'results': []})
    seminars = StaffSeminar.query.filter(StaffSeminar.cancelled_at.is_(None),
                                         StaffSeminar.topic.ilike(f'%{search_term}%')
                                ).order_by(StaffSeminar.start_datetime.desc(), StaffSeminar.id.desc()).limit(20).all()
    results = []
    for seminar in seminars:
        label = seminar.topic or ''
        date_range = []
        if seminar.start_datetime:
            date_range.append(seminar.start_datetime.strftime('%d/%m/%Y'))
        if seminar.end_datetime:
            date_range.append(seminar.end_datetime.strftime('%d/%m/%Y'))
        if date_range:
            label = '{}: {}'.format(label, ' - '.join(date_range))
        results.append({'id': seminar.id, 'text': label})

    return jsonify({'results': results})


@staff.route('/seminar/add-attend/for-hr/<int:seminar_id>')
@login_required
@hr_permission.union(secretary_permission).union(event_staff_permission).require()
def seminar_attend_info_for_hr(seminar_id):
    seminar = StaffSeminar.query.get(seminar_id)
    attends = StaffSeminarAttend.query.filter_by(seminar_id=seminar_id).all()
    upload_file_url = None
    if seminar.upload_file_url:
        upload_file = drive.CreateFile({'id': seminar.upload_file_url})
        upload_file.FetchMetadata()
        upload_file_url = upload_file.get('embedLink')
    else:
        upload_file_url = None
    return render_template('staff/seminar_attend_info_for_hr.html', seminar=seminar, attends=attends,
                           upload_file_url=upload_file_url)


@staff.route('/seminar/info/<int:record_id>/for-hr')
@login_required
def show_seminar_info_each_person_for_hr(record_id):
    attend = StaffSeminarAttend.query.get(record_id)
    return render_template('staff/seminar_each_record_for_hr.html', attend=attend)


@staff.route('/seminar/change_seminar/<int:attend_id>', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def change_seminar_topic_for_hr(attend_id):
    attend = StaffSeminarAttend.query.get_or_404(attend_id)
    if request.method == 'POST':
        seminar_id = request.form.get('seminar_id', type=int)
        seminar = StaffSeminar.query.get(seminar_id) if seminar_id else None
        if not seminar or (seminar.cancelled_at is not None and seminar.id != attend.seminar_id):
            flash('กรุณาเลือกรายการอบรมที่ยังใช้งานอยู่', 'danger')
            return render_template('staff/modal/seminar_change_topic_for_hr.html',
                                   attend=attend)
        attend.seminar_id = seminar.id
        db.session.add(attend)
        db.session.commit()
        flash('แก้ไขหัวข้ออบรมของ {} เรียบร้อยแล้ว'.format(attend.staff.personal_info), 'success')
        if request.headers.get('HX-Request'):
            resp = make_response()
            resp.headers['HX-Redirect'] = url_for(
                'staff.seminar_attend_info_for_hr', seminar_id=attend.seminar_id
            )
            return resp
        return redirect(url_for('staff.seminar_attend_info_for_hr', seminar_id=attend.seminar_id))
    return render_template('staff/modal/seminar_change_topic_for_hr.html',
                           attend=attend)


@staff.route('/seminar/add-attend/<int:seminar_id>', methods=['GET', 'POST'])
@login_required
def seminar_attend_info(seminar_id):
    seminar = StaffSeminar.query.get(seminar_id)
    attends = StaffSeminarAttend.query.filter_by(seminar_id=seminar_id).all()
    current_user_attended = StaffSeminarAttend.query.filter_by(
        seminar_id=seminar_id, staff_account_id=current_user.id).first()
    upload_file_url = None
    if seminar.upload_file_url:
        upload_file = drive.CreateFile({'id': seminar.upload_file_url})
        upload_file.FetchMetadata()
        upload_file_url = upload_file.get('embedLink')
    else:
        upload_file_url = None
    already_attend = StaffSeminarAttend.query.filter_by(staff_account_id=current_user.id, seminar_id=seminar.id).first()
    is_secretary = bool(secretary_permission)
    return render_template('staff/seminar_attend_info.html', seminar=seminar, attends=attends,
                           already_attend=already_attend, current_user_attended=current_user_attended,
                           upload_file_url=upload_file_url, is_secretary=is_secretary)


@staff.route('/seminar/all-seminars', methods=['GET', 'POST'])
@login_required
def seminar_records():
    if request.method == "POST":
        form = request.form
        start_t = "00:00"
        end_t = "23:59"
        start_d, end_d = form.get('dates').split(' - ')
        start_dt = '{} {}'.format(start_d, start_t)
        end_dt = '{} {}'.format(end_d, end_t)
        start_datetime = datetime.strptime(start_dt, '%d/%m/%Y %H:%M')
        end_datetime = datetime.strptime(end_dt, '%d/%m/%Y %H:%M')
        records = []
        attends = StaffSeminarAttend.query.filter(and_(StaffSeminarAttend.start_datetime >= start_datetime,
                                                       StaffSeminarAttend.start_datetime <= end_datetime))
        columns = [u'ชื่อ-นามสกุล', u'สังกัด', u'สังกัดย่อย', u'ประเภท', u'ประเภทที่ไป', u'เรื่อง',
                   u'จำนวนเงิน', u'วันที่เริ่มต้น', u'วันที่สิ้นสุด', u'สถานที่', u'พัฒนาด้าน',
                   u'ภายใต้โครงการ']
        for attend in attends:
            staff_org = attend.staff.personal_info.org
            records.append({
                columns[0]: u"{}".format(attend.staff.personal_info.fullname),
                columns[1]: staff_org.parent.name if staff_org and staff_org.parent_id and staff_org.parent else staff_org,
                columns[2]: staff_org if staff_org and staff_org.parent_id else '',
                columns[3]: u"สายวิชาการ" if attend.staff.personal_info.academic_staff is True else u"สายสนับสนุน",
                columns[4]: u"{}".format(attend.role),
                columns[5]: u"{}".format(attend.seminar.topic),
                columns[6]: u"{}".format(attend.budget if attend.budget else ""),
                columns[7]: u"{}".format(attend.start_datetime.date()),
                columns[8]: u"{}".format(attend.end_datetime.date()
                                         if attend.end_datetime else attend.start_datetime.date()),
                columns[9]: u"{}".format(attend.seminar.location),
                columns[10]: ", ".join(str(mission.mission) for mission in attend.missions),
                columns[11]: ", ".join(str(objective.objective) for objective in attend.objectives),
            })
        df = DataFrame(records, columns=columns)
        df.to_excel('attend_summary.xlsx', index=False, columns=columns)
        return send_from_directory(os.getcwd(), 'attend_summary.xlsx')
    else:
        current_fiscal_year = convert_to_fiscal_year(date.today())
        default_start_date = date(current_fiscal_year - 2, 10, 1)
        default_end_date = date(current_fiscal_year, 9, 30)
        try:
            start_date = date.fromisoformat(request.args.get('start_date', ''))
        except ValueError:
            start_date = default_start_date
        try:
            end_date = date.fromisoformat(request.args.get('end_date', ''))
        except ValueError:
            end_date = default_end_date
        if start_date > end_date:
            start_date, end_date = end_date, start_date

        seminar_list = []
        # seminar_query = db.session.query(StaffSeminar). \
        #     outerjoin(StaffSeminarAttend, StaffSeminarAttend.seminar_id == StaffSeminar.id). \
        #     outerjoin(staff_seminar_mission_assoc_table,
        #               staff_seminar_mission_assoc_table.c.seminar_attend_id == StaffSeminarAttend.id). \
        #     outerjoin(StaffSeminarMission,
        #               StaffSeminarMission.id == staff_seminar_mission_assoc_table.c.seminar_mission_id). \
        #     filter(StaffSeminar.cancelled_at == None,
        #            func.date(func.coalesce(StaffSeminar.end_datetime, StaffSeminar.start_datetime)) >= start_date,
        #            func.date(StaffSeminar.start_datetime) <= end_date).all()
        seminar_query = db.session.query(StaffSeminar). \
            outerjoin(StaffSeminarAttend, StaffSeminarAttend.seminar_id == StaffSeminar.id). \
            outerjoin(staff_seminar_mission_assoc_table,
                      staff_seminar_mission_assoc_table.c.seminar_attend_id == StaffSeminarAttend.id). \
            outerjoin(StaffSeminarMission,
                      StaffSeminarMission.id == staff_seminar_mission_assoc_table.c.seminar_mission_id). \
            filter(
                   func.date(func.coalesce(StaffSeminar.end_datetime, StaffSeminar.start_datetime)) >= start_date,
                   func.date(StaffSeminar.start_datetime) <= end_date).all()
        for seminar in seminar_query:
            record = {}
            record["id"] = seminar.id
            record["topic_type"] = seminar.topic_type
            record["name"] = seminar.topic
            record["start"] = seminar.start_datetime
            record["end"] = seminar.end_datetime
            record["organize_by"] = seminar.organize_by
            missions = []
            for mission in db.session.query(StaffSeminarMission). \
                    join(staff_seminar_mission_assoc_table,
                         staff_seminar_mission_assoc_table.c.seminar_mission_id == StaffSeminarMission.id). \
                    join(StaffSeminarAttend,
                         StaffSeminarAttend.id == staff_seminar_mission_assoc_table.c.seminar_attend_id). \
                    filter(StaffSeminarAttend.seminar_id == seminar.id).all():
                missions.append(mission.mission)

            record["missions"] = missions
            record["cancelled_at"] = seminar.cancelled_at
            seminar_list.append(record)
        is_admin = False if not admin_permission.can() else True
        return render_template('staff/seminar_records.html', seminar_list=seminar_list,
                               start_date=start_date.isoformat(), end_date=end_date.isoformat(), is_admin=is_admin)


def _get_seminar_idp(staff_account_id, seminar):
    from app.PA.models import IDP, PAFunctionalCompetencyRound
    return IDP.query.filter_by(staff_account_id=staff_account_id).join(IDP.round) \
        .filter(PAFunctionalCompetencyRound.start <= seminar.start_datetime.date(),
                PAFunctionalCompetencyRound.end >= seminar.start_datetime.date()).first()


@staff.route('/seminar/create-record/<int:seminar_id>', methods=['GET', 'POST'])
@staff.route('/seminar/create-record-for-secretary/<int:seminar_id>', methods=['GET', 'POST'],
             endpoint='seminar_create_record_for_secretary')
@login_required
def seminar_create_record(seminar_id):
    is_secretary_proxy = request.endpoint == 'staff.seminar_create_record_for_secretary'
    if is_secretary_proxy and not secretary_permission.can():
        abort(403)
    seminar = StaffSeminar.query.get_or_404(seminar_id)
    is_bulk_edit = False
    bulk_ids = []
    bulk_attends = []
    if not is_secretary_proxy:
        bulk_ids_value = (request.form.get('bulk_ids') if request.method == 'POST'
                          else request.args.get('bulk_ids')) or ''
        bulk_ids = list(dict.fromkeys(
            int(value.strip()) for value in bulk_ids_value.split(',')
            if value.strip().isdigit()
        ))
        is_bulk_edit = len(bulk_ids) > 1
        if is_bulk_edit:
            attend_by_id = {
                attend.id: attend
                for attend in StaffSeminarAttend.query.filter(
                    StaffSeminarAttend.id.in_(bulk_ids)
                ).all()
            }
            if len(attend_by_id) != len(bulk_ids):
                abort(404)
            bulk_attends = [attend_by_id[attend_id] for attend_id in bulk_ids]
            first_batch_id = bulk_attends[0].batch_id
            if (any(attend.seminar_id != seminar.id or attend.batch_id != first_batch_id
                    for attend in bulk_attends) or first_batch_id is None):
                abort(404)
            created_by_current_user = all(
                attend.created_by_id == current_user.id for attend in bulk_attends
            )
            if not (secretary_permission.can() or hr_permission.can() or created_by_current_user):
                abort(403)
            if any(attend.seminar_approval for attend in bulk_attends):
                flash('รายการที่มีข้อมูลอนุมัติแล้วไม่สามารถแก้ไขเป็นชุดได้', 'warning')
                return redirect(url_for('staff.show_seminar_info_each_person',
                                        record_id=bulk_attends[0].id,
                                        bulk_ids=','.join(map(str, bulk_ids))))

    is_attend = None if is_secretary_proxy or is_bulk_edit else StaffSeminarAttend.query.filter_by(
        seminar_id=seminar_id, staff=current_user
    ).first()
    if is_attend:
        flash('พบข้อมูลของท่าน บันทึกเข้าร่วมกิจกรรมนี้แล้ว', 'success')
        return redirect(url_for('staff.show_seminar_info_each_person', record_id=is_attend.id))
    selected_staff_ids = []
    form_staff = current_user
    MyStaffSeminarAttendForm = create_seminar_attend_form(form_staff)
    form = MyStaffSeminarAttendForm(obj=bulk_attends[0] if is_bulk_edit else None)
    if is_secretary_proxy:
        selected_staff_ids = (request.form.getlist('bulk_staff_ids') if request.method == 'POST'
                              else request.args.getlist('bulk_staff_ids'))
        if len(selected_staff_ids) == 1 and selected_staff_ids[0].isdigit():
            form_staff = StaffAccount.query.get(int(selected_staff_ids[0])) or current_user
    document_approver = None
    if is_bulk_edit:
        selected_approver = StaffLeaveApprover.query.filter_by(
            staff_account_id=current_user.id,
            approver_account_id=bulk_attends[0].lower_level_approver_account_id,
            is_active=True,
        ).first() if bulk_attends[0].lower_level_approver_account_id else None
        if selected_approver:
            form.approver.data = selected_approver
        document_approver = StaffSeminarDocumentApprover.query.filter_by(
            seminar_attend_id=bulk_attends[0].id
        ).first()
    form_initial = {
        'start_datetime': seminar.start_datetime.isoformat(),
        'end_datetime': seminar.end_datetime.isoformat(),
        'payment': 'unpaid',
        'transportation': 'no_cost',
        'registration_fee': None,
        'accommodation_cost': None,
        'fuel_cost': None,
        'taxi_cost': None,
        'train_ticket_cost': None,
        'flight_ticket_cost': None,
        'budget_type': '',
        'is_online': False,
        'deduct_transfer': False,
        'objective': '',
        'idp_item_ids': [],
        'staff_account_id': form_staff.id,
    }
    if is_bulk_edit:
        first_attend = bulk_attends[0]
        first_objective = next((item.objective for item in first_attend.objectives), '')
        has_expense = any(getattr(first_attend, field) for field in (
            'registration_fee', 'accommodation_cost', 'fuel_cost', 'taxi_cost',
            'train_ticket_cost', 'flight_ticket_cost'
        )) or bool(first_attend.budget)
        if first_attend.taxi_cost:
            transportation = 'taxi_cost'
        elif first_attend.fuel_cost:
            transportation = 'fuel_cost'
        elif first_attend.train_ticket_cost:
            transportation = 'train_ticket_cost'
        elif first_attend.flight_ticket_cost:
            transportation = 'flight_ticket_cost'
        else:
            transportation = 'no_cost'
        form_initial.update({
            'start_datetime': first_attend.start_datetime.isoformat(),
            'end_datetime': first_attend.end_datetime.isoformat(),
            'payment': 'paid' if has_expense else 'unpaid',
            'transportation': transportation,
            'registration_fee': first_attend.registration_fee,
            'accommodation_cost': first_attend.accommodation_cost,
            'fuel_cost': first_attend.fuel_cost,
            'taxi_cost': first_attend.taxi_cost,
            'train_ticket_cost': first_attend.train_ticket_cost,
            'flight_ticket_cost': first_attend.flight_ticket_cost,
            'budget_type': first_attend.budget_type or '',
            'is_online': first_attend.attend_online,
            'deduct_transfer': first_attend.deduct_transfer,
            'objective': first_objective,
            'idp_item_ids': [item.id for item in first_attend.idp_items],
            'staff_account_id': first_attend.staff_account_id,
        })

    def apply_selected_seminar_expenses(attend):
        expense_fields = (
            'registration_fee', 'accommodation_cost', 'fuel_cost', 'taxi_cost',
            'train_ticket_cost', 'flight_ticket_cost'
        )
        if request.form.get('payment') != 'paid':
            for field in expense_fields:
                setattr(attend, field, None)
            attend.budget = None
            attend.deduct_transfer = False
            return

        active_travel_fields = {
            'fuel_cost': {'fuel_cost'},
            'train_ticket_cost': {'train_ticket_cost'},
            'taxi_cost': {'taxi_cost', 'train_ticket_cost', 'flight_ticket_cost'},
            'flight_ticket_cost': {'flight_ticket_cost'},
        }.get(request.form.get('transportation'), set())
        all_travel_fields = {'fuel_cost', 'taxi_cost', 'train_ticket_cost', 'flight_ticket_cost'}
        for field in all_travel_fields - active_travel_fields:
            setattr(attend, field, None)

        attend.budget = sum(
            float(getattr(attend, field) or 0)
            for field in ('registration_fee', 'accommodation_cost', *active_travel_fields)
        ) or None
        if attend.budget is None:
            attend.deduct_transfer = False

    if form.validate_on_submit():
        deduct_transfer = (
            request.form.get('deduct_transfer') == 'yes'
            and request.form.get('payment') == 'paid'
        )
        selected_staff_ids = request.form.getlist('bulk_staff_ids') if is_secretary_proxy else []
        is_idp_objective = 'IDP' in (request.form.get('objective') or '')
        selected_idp_items = []
        if is_bulk_edit:
            selected_objective = request.form.get('objective', '')
            original_objective = form_initial.get('objective', '')
            if 'IDP' in selected_objective and 'IDP' not in original_objective:
                flash('กรุณาแก้ไขรายการที่ใช้ IDP เป็นรายบุคคล', 'warning')
                return redirect(url_for('staff.seminar_create_record', seminar_id=seminar.id,
                                        bulk_ids=','.join(map(str, bulk_ids))))

            objective = StaffSeminarObjective.query.filter_by(
                objective=selected_objective
            ).first()
            position_id = request.form.get('position', type=int)
            old_start_dates = {
                attend.staff_account_id: attend.start_datetime for attend in bulk_attends
            }
            for attend in bulk_attends:
                original_idp_items = list(attend.idp_items)
                original_staff = attend.staff
                original_batch_id = attend.batch_id
                original_created_by_id = attend.created_by_id
                form.populate_obj(attend)
                attend.staff = original_staff
                attend.batch_id = original_batch_id
                attend.created_by_id = original_created_by_id
                attend.seminar = seminar
                attend.deduct_transfer = deduct_transfer
                apply_selected_seminar_expenses(attend)
                attend.start_datetime = (
                    tz.localize(form.start_datetime.data)
                    if form.start_datetime.data.tzinfo is None else form.start_datetime.data
                )
                attend.end_datetime = (
                    tz.localize(form.end_datetime.data)
                    if form.end_datetime.data.tzinfo is None else form.end_datetime.data
                )
                attend.attend_online = request.form.get('is_online') == 'on'
                attend.lower_level_approver_account_id = (
                    form.approver.data.approver_account_id if form.approver.data else None
                )
                attend.document_title = form.document_title.data
                if form.invited_document_id.data:
                    attend.invited_document_id = form.invited_document_id.data
                    attend.invited_organization = form.invited_organization.data
                    attend.invited_document_date = form.invited_document_date.data
                attend.objectives = [objective] if objective else []
                attend.idp_items = original_idp_items if is_idp_objective else []

                document_approver = StaffSeminarDocumentApprover.query.filter_by(
                    seminar_attend_id=attend.id
                ).first()
                if document_approver:
                    document_approver.position_id = position_id
                elif position_id:
                    db.session.add(StaffSeminarDocumentApprover(
                        seminar_attend=attend,
                        position_id=position_id,
                    ))
                db.session.add(attend)

            db.session.commit()
            for attend in bulk_attends:
                old_start = old_start_dates.get(attend.staff_account_id)
                if old_start:
                    get_seminar_yearly_budget(attend.staff_account_id, old_start)
                if attend.start_datetime:
                    get_seminar_yearly_budget(attend.staff_account_id, attend.start_datetime)
            flash('แก้ไขข้อมูลผู้เข้าร่วมในชุดนี้เรียบร้อยแล้ว', 'success')
            return redirect(url_for('staff.show_seminar_info_each_person',
                                    record_id=bulk_attends[0].id,
                                    bulk_ids=','.join(map(str, bulk_ids))))

        if is_secretary_proxy and not selected_staff_ids:
            flash('กรุณาเลือกบุคลากรที่ต้องการทำหนังสือแทน', 'warning')
            return redirect(url_for('staff.seminar_create_record_for_secretary', seminar_id=seminar_id))
        if is_secretary_proxy and any(not str(staff_id).isdigit() for staff_id in selected_staff_ids):
            flash('รายชื่อบุคลากรที่เลือกไม่ถูกต้อง กรุณาเลือกใหม่', 'warning')
            return redirect(url_for('staff.seminar_create_record_for_secretary', seminar_id=seminar_id))
        if is_secretary_proxy and is_idp_objective and len(selected_staff_ids) != 1:
            flash('กรุณาทำขออนุมัติรายบุคคล กรณีใช้ IDP หรือเปลี่ยนเป็นพัฒนาตามความสนใจ', 'warning')
            return redirect(url_for('staff.seminar_create_record_for_secretary',
                                    seminar_id=seminar_id, bulk_staff_ids=selected_staff_ids))
        if is_secretary_proxy and is_idp_objective:
            from app.PA.models import IDP, IDPItem, PAFunctionalCompetencyRound
            selected_item_ids = [int(item_id) for item_id in request.form.getlist('idps')
                                 if str(item_id).isdigit()]
            target_staff_id = int(selected_staff_ids[0])
            if selected_item_ids:
                selected_idp_items = IDPItem.query.join(IDPItem.idp).join(IDP.round).filter(
                    IDPItem.id.in_(selected_item_ids),
                    IDP.staff_account_id == target_staff_id,
                    PAFunctionalCompetencyRound.start <= seminar.start_datetime.date(),
                    PAFunctionalCompetencyRound.end >= seminar.start_datetime.date(),
                ).all()
            if not selected_idp_items:
                flash('กรุณาเลือก IDP ของบุคลากรที่เลือกอย่างน้อย 1 รายการก่อนบันทึก', 'warning')
                return redirect(url_for('staff.seminar_create_record_for_secretary',
                                        seminar_id=seminar_id, bulk_staff_ids=selected_staff_ids))

        if is_secretary_proxy and selected_staff_ids:
            batch = StaffSeminarBatch(seminar_id=seminar.id, created_by_id=current_user.id)
            db.session.add(batch)
            db.session.flush()
            created_ids = []
            missing = []
            for raw_id in selected_staff_ids:
                if not str(raw_id).isdigit():
                    continue
                staff_account = StaffAccount.query.get(int(raw_id))
                if not staff_account:
                    missing.append(raw_id)
                    continue
                is_attend = StaffSeminarAttend.query.filter_by(seminar=seminar, staff=staff_account).first()
                if is_attend:
                    continue
                attend = StaffSeminarAttend()
                form.populate_obj(attend)
                attend.deduct_transfer = deduct_transfer
                apply_selected_seminar_expenses(attend)
                objective = StaffSeminarObjective.query.filter_by(objective=request.form.get('objective')).first()
                if objective:
                    attend.objectives = [objective]
                attend.start_datetime = tz.localize(form.start_datetime.data)
                attend.end_datetime = tz.localize(form.end_datetime.data)
                attend.staff = staff_account
                attend.seminar = seminar
                if form.invited_document_id.data:
                    attend.invited_document_id = form.invited_document_id.data
                    attend.invited_organization = form.invited_organization.data
                    attend.invited_document_date = form.invited_document_date.data
                attend.attend_online = True if request.form.get('is_online') else False
                if form.approver.data:
                    leave_approver_id = request.form.get('approver')
                    leave_approver = StaffLeaveApprover.query.get(leave_approver_id)
                    attend.lower_level_approver_account_id = leave_approver.approver_account_id
                    attend.document_title = form.document_title.data
                attend.created_by_id = current_user.id
                attend.batch_id = batch.id
                db.session.add(attend)
                db.session.flush()
                document_approver = StaffSeminarDocumentApprover(
                    seminar_attend=attend,
                    position_id=request.form.get('position')
                )
                db.session.add(document_approver)
                if is_idp_objective:
                    yearly_budget = get_seminar_yearly_budget(staff_account.id, seminar.start_datetime)
                    attend.idp_items.extend(selected_idp_items)
                created_ids.append(attend.id)
            db.session.commit()
            if missing:
                flash('ไม่พบผู้ใช้งาน: {}'.format(", ".join(missing)), 'warning')
            if created_ids:
                flash('เพิ่มข้อมูลบุคลากรหลายคนเรียบร้อยแล้ว', 'success')
                return redirect(url_for('staff.show_seminar_info_each_person',
                                        record_id=created_ids[0],
                                        bulk_ids=",".join([str(i) for i in created_ids])))
            flash('ไม่พบรายการที่สามารถเพิ่มได้', 'warning')
            return redirect(url_for('staff.seminar_create_record_for_secretary', seminar_id=seminar_id))
        is_attend = StaffSeminarAttend.query.filter_by(seminar=seminar, staff=current_user).first()
        if not is_attend:
            attend = StaffSeminarAttend()
            form.populate_obj(attend)
            attend.deduct_transfer = deduct_transfer
            apply_selected_seminar_expenses(attend)
            objective = StaffSeminarObjective.query.filter_by(objective=request.form.get('objective')).first()
            if objective:
                attend.objectives = [objective]
            attend.start_datetime = tz.localize(form.start_datetime.data)
            attend.end_datetime = tz.localize(form.end_datetime.data)
            attend.staff = current_user
            attend.seminar = seminar
            if form.invited_document_id.data:
                attend.invited_document_id = form.invited_document_id.data
                attend.invited_organization = form.invited_organization.data
                attend.invited_document_date = form.invited_document_date.data
            attend.attend_online = True if request.form.get('is_online') else False
            if form.approver.data:
                # attend.lower_level_approver_account_id = form.approver.data.account.id
                leave_approver_id = request.form.get('approver')
                leave_approver = StaffLeaveApprover.query.get(leave_approver_id)
                attend.lower_level_approver_account_id = leave_approver.approver_account_id
                attend.document_title = form.document_title.data
            attend.created_by_id = current_user.id
            db.session.add(attend)

            document_approver = StaffSeminarDocumentApprover(
                seminar_attend=attend,
                position_id=request.form.get('position')
            )
            db.session.add(document_approver)
            if is_idp_objective:
                yearly_budget = get_seminar_yearly_budget(current_user.id, seminar.start_datetime)
                idp_items = request.form.getlist('idps')
                if idp_items:
                    from app.PA.models import IDPItem
                    for idp_item in idp_items:
                        item = IDPItem.query.get(idp_item)
                        if item:
                            attend.idp_items.append(item)
            db.session.commit()
            # req_title = u'ทดสอบแจ้งการขออนุมัติ' + attend.seminar.topic_type
            # req_msg = u'{} ขออนุมัติ{} เรื่อง {} ระหว่างวันที่ {} ถึงวันที่ {}\nคลิกที่ Link เพื่อดูรายละเอียดเพิ่มเติม {} ' \
            #           u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'. \
            #     format(attend.staff.personal_info, attend.seminar.topic_type, attend.seminar.topic,
            #            attend.start_datetime, attend.end_datetime,
            #            url_for("staff.seminar_request_for_proposal", seminar_attend_id=attend.id
            #                    , _external=True, _scheme='https'))
            # if attend.lower_level_approver_account_id:
            #     approver = StaffLeaveApprover.query.filter_by(
            #         approver_account_id=attend.lower_level_approver_account_id).first()
            #     approver_email = approver.account.email
            #     is_notify_line = approver.notified_by_line
            #     line_id = approver.account.line_id
            #     if not current_app.debug:
            #         send_mail([approver_email + "@mahidol.ac.th"], req_title, req_msg)
            #         if is_notify_line and line_id:
            #             try:
            #                 line_bot_api.push_message(to=line_id, messages=TextSendMessage(text=req_msg))
            #             except LineBotApiError:
            #                 flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
            #     else:
            #         print(req_msg, approver_email)
            #     flash('ส่งคำขอไปยังผู้บังคับบัญชาของท่านเรียบร้อยแล้ว ', 'success')
            # else:
            #     flash('เพิ่มรายชื่อของท่านเรียบร้อยแล้ว', 'success')
            flash('เพิ่มข้อมูลของท่านเแล้ว กรุณา Download เอกสารและจัดส่งให้ธุรการหน่วยงานเสนอขออนุมัติต่อไป', 'success')
            return redirect(url_for('staff.show_seminar_info_each_person', record_id=attend.id))
        else:
            flash('มีการลงชื่ออบรมนี้แล้ว', 'success')
        return redirect(url_for('staff.seminar_attend_info', seminar_id=seminar_id))
    else:
        for err in form.errors:
            flash('{}: {}'.format(err, form.errors[err]), 'danger')
    staff_list = []
    if is_secretary_proxy:
        for account in StaffAccount.query.filter(or_(StaffAccount.personal_info.has(retired=False),
                        StaffAccount.personal_info.has(retired=None))).all():
            staff_list.append({
                'id': account.id,
                'fullname': account.personal_info.fullname,
                'email': account.email
            })
    _, END_FISCAL_DATE = get_fiscal_date(seminar.start_datetime)
    return render_template('staff/seminar_create_record_for_secretary.html'
                           if is_secretary_proxy or is_bulk_edit
                           else 'staff/seminar_create_record.html', seminar=seminar, form=form,
                           is_secretary=secretary_permission.can(), staff_list=staff_list,
                           selected_staff_ids=selected_staff_ids,
                           fiscal_year=END_FISCAL_DATE.year, is_edit=is_bulk_edit,
                           is_bulk_edit=is_bulk_edit, bulk_ids=bulk_ids,
                           bulk_attends=bulk_attends,
                           attend=bulk_attends[0] if is_bulk_edit else None,
                           edit_position_id=document_approver.position_id if document_approver else None,
                           form_initial=form_initial)


@staff.route('/seminar/attend/<int:attend_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_seminar_attend(attend_id):
    attend = StaffSeminarAttend.query.get_or_404(attend_id)
    if current_user.id != attend.staff_account_id and not (
            secretary_permission.can() or hr_permission.can()):
        abort(403)

    seminar = attend.seminar
    leave_approver = None
    if attend.lower_level_approver_account_id:
        approver_query = StaffLeaveApprover.query.filter_by(
            approver_account_id=attend.lower_level_approver_account_id,
            is_active=True,
        )
        if attend.created_by_id:
            leave_approver = approver_query.filter_by(
                staff_account_id=attend.created_by_id
            ).first()
        if not leave_approver:
            leave_approver = approver_query.filter_by(
                staff_account_id=attend.staff_account_id
            ).first()
        if not leave_approver:
            leave_approver = approver_query.order_by(StaffLeaveApprover.id.asc()).first()
    approver_owner = leave_approver.requester if leave_approver else attend.staff
    MyStaffSeminarAttendForm = create_seminar_attend_form(
        approver_owner,
        selected_approver_account_id=attend.lower_level_approver_account_id,
    )
    form = MyStaffSeminarAttendForm(obj=attend)
    if leave_approver:
        form.approver.data = leave_approver
    document_approver = StaffSeminarDocumentApprover.query.filter_by(
        seminar_attend_id=attend.id
    ).first()
    objective_value = next((obj.objective for obj in attend.objectives), '')
    expense_fields = (
        'registration_fee', 'accommodation_cost', 'fuel_cost', 'taxi_cost',
        'train_ticket_cost', 'flight_ticket_cost'
    )
    has_expense = any(getattr(attend, field) for field in expense_fields) or bool(attend.budget)
    if attend.taxi_cost:
        transportation = 'taxi_cost'
    elif attend.fuel_cost:
        transportation = 'fuel_cost'
    elif attend.train_ticket_cost:
        transportation = 'train_ticket_cost'
    elif attend.flight_ticket_cost:
        transportation = 'flight_ticket_cost'
    else:
        transportation = 'no_cost'
    form_initial = {
        'start_datetime': attend.start_datetime.isoformat(),
        'end_datetime': attend.end_datetime.isoformat(),
        'payment': 'paid' if has_expense else 'unpaid',
        'transportation': transportation,
        'registration_fee': attend.registration_fee,
        'accommodation_cost': attend.accommodation_cost,
        'fuel_cost': attend.fuel_cost,
        'taxi_cost': attend.taxi_cost,
        'train_ticket_cost': attend.train_ticket_cost,
        'flight_ticket_cost': attend.flight_ticket_cost,
        'budget_type': attend.budget_type or '',
        'is_online': attend.attend_online,
        'deduct_transfer': attend.deduct_transfer,
        'objective': objective_value,
        'idp_item_ids': [item.id for item in attend.idp_items],
        'staff_account_id': attend.staff_account_id,
    }

    if form.validate_on_submit():
        form.populate_obj(attend)
        attend.deduct_transfer = (
            request.form.get('deduct_transfer') == 'yes'
            and request.form.get('payment') == 'paid'
        )
        if request.form.get('payment') != 'paid':
            for field in expense_fields:
                setattr(attend, field, None)
            attend.budget = None
            attend.budget_type = None
            attend.deduct_transfer = False
        else:
            active_travel_fields = {
                'fuel_cost': {'fuel_cost'},
                'train_ticket_cost': {'train_ticket_cost'},
                'taxi_cost': {'taxi_cost', 'train_ticket_cost', 'flight_ticket_cost'},
                'flight_ticket_cost': {'flight_ticket_cost'},
            }.get(request.form.get('transportation'), set())
            all_travel_fields = {'fuel_cost', 'taxi_cost', 'train_ticket_cost', 'flight_ticket_cost'}
            for field in all_travel_fields - active_travel_fields:
                setattr(attend, field, None)
            attend.budget = sum(
                float(getattr(attend, field) or 0)
                for field in ('registration_fee', 'accommodation_cost', *active_travel_fields)
            ) or None
            # if attend.budget and not (attend.budget_type or '').strip():
            #     flash('กรุณาระบุแหล่งงบประมาณ/เงินทุนเมื่อมีค่าใช้จ่าย', 'warning')
            #     return render_template(
            #         'staff/seminar_create_record.html', seminar=seminar, form=form,
            #         is_secretary=False, staff_list=[], fiscal_year=get_fiscal_date(seminar.start_datetime)[1].year,
            #         is_edit=True, attend=attend, form_initial=form_initial,
            #         edit_position_id=document_approver.position_id if document_approver else None,
            #     )
            if not attend.budget:
                attend.deduct_transfer = False
        attend.start_datetime = tz.localize(form.start_datetime.data) if form.start_datetime.data.tzinfo is None else form.start_datetime.data
        attend.end_datetime = tz.localize(form.end_datetime.data) if form.end_datetime.data.tzinfo is None else form.end_datetime.data
        attend.attend_online = request.form.get('is_online') == 'on'
        attend.lower_level_approver_account_id = (
            form.approver.data.approver_account_id if form.approver.data else None
        )
        objective = StaffSeminarObjective.query.filter_by(
            objective=request.form.get('objective')
        ).first()
        selected_objective = request.form.get('objective', '')
        objective_changed = selected_objective != objective_value
        if objective_changed:
            attend.idp_items = []
        attend.objectives = [objective] if objective else []
        from app.PA.models import IDPItem
        idp_item_ids = [int(item_id) for item_id in request.form.getlist('idps') if item_id.isdigit()]
        if 'IDP' in selected_objective:
            attend.idp_items = IDPItem.query.filter(IDPItem.id.in_(idp_item_ids)).all()
        else:
            attend.idp_items = []
        selected_position_id = request.form.get('position', type=int)
        if document_approver:
            document_approver.position_id = selected_position_id
        elif selected_position_id:
            db.session.add(StaffSeminarDocumentApprover(
                seminar_attend=attend,
                position_id=selected_position_id,
            ))
        db.session.commit()
        flash('บันทึกการแก้ไขข้อมูลเรียบร้อยแล้ว', 'success')
        return redirect(url_for('staff.show_seminar_info_each_person', record_id=attend.id))

    fiscal_year = get_fiscal_date(seminar.start_datetime)[1].year
    return render_template(
        'staff/seminar_create_record.html', seminar=seminar, form=form,
        is_secretary=False, staff_list=[], fiscal_year=fiscal_year,
        is_edit=True, attend=attend, form_initial=form_initial,
        edit_position_id=document_approver.position_id if document_approver else None,
    )


@staff.route('/seminar/batches')
@login_required
@secretary_permission.require()
def seminar_batch_history():
    current_fiscal_year = convert_to_fiscal_year(date.today())
    fiscal_year = request.args.get('fiscal_year', type=int) or current_fiscal_year
    query = StaffSeminarAttend.query
    selected_org = Org.query.filter(Org.id == current_user.personal_info.org_id).first()
    org_ids = get_org_and_children_ids(selected_org)
    all_seminar = query.join(StaffSeminarAttend.seminar).join(StaffSeminarAttend.staff) \
        .join(StaffAccount.personal_info) \
        .join(StaffPersonalInfo.org).filter(StaffPersonalInfo.org_id.in_(org_ids))
    earliest_attend_date = all_seminar.with_entities(func.min(StaffSeminarAttend.start_datetime)).scalar()
    first_fiscal_year = min(
        current_fiscal_year,
        convert_to_fiscal_year(earliest_attend_date) if earliest_attend_date else current_fiscal_year,
    )
    fiscal_year_options = list(range(current_fiscal_year, first_fiscal_year - 1, -1))
    if fiscal_year not in fiscal_year_options:
        fiscal_year = current_fiscal_year

    start_date, end_date = get_start_end_date_for_fiscal_year(fiscal_year)
    start_datetime = tz.localize(datetime.combine(start_date, time.min))
    end_datetime = tz.localize(datetime.combine(end_date + timedelta(days=1), time.min))
    batches = StaffSeminarBatch.query.filter_by(created_by_id=current_user.id) \
        .join(StaffSeminarBatch.attends).filter(
            StaffSeminarAttend.start_datetime >= start_datetime,
            StaffSeminarAttend.start_datetime < end_datetime,
        ).distinct().order_by(StaffSeminarBatch.created_at.desc()).all()
    all_seminar = all_seminar.filter(
        StaffSeminarAttend.start_datetime >= start_datetime,
        StaffSeminarAttend.start_datetime < end_datetime,
    ).order_by(StaffSeminarAttend.start_datetime.desc())
    return render_template('staff/seminar_batch_history.html', batches=batches,
                           all_seminar=all_seminar, fiscal_year=fiscal_year,
                           fiscal_year_options=fiscal_year_options)


@staff.route('/seminar/batch/<int:batch_id>')
@login_required
@secretary_permission.require()
def seminar_batch_detail(batch_id):
    batch = StaffSeminarBatch.query.get(batch_id)
    if not batch or batch.created_by_id != current_user.id:
        flash('ไม่พบข้อมูลชุดบันทึก', 'warning')
        return redirect(url_for('staff.seminar_batch_history'))
    attend_ids = [a.id for a in batch.attends.all()]
    if not attend_ids:
        flash('ไม่พบรายการผู้เข้าร่วมในชุดนี้', 'warning')
        return redirect(url_for('staff.seminar_batch_history'))
    return redirect(url_for('staff.show_seminar_info_each_person',
                            record_id=attend_ids[0],
                            bulk_ids=",".join([str(i) for i in attend_ids])))


@staff.route('/seminar/get-idp/<int:seminar_id>', methods=['GET'])
@login_required
def get_idp_for_seminar(seminar_id):
    option = request.args.get('objective') or ''
    if "IDP" in option:
        is_secretary_request = request.args.get('for_secretary') == 'true'
        staff_account_id = request.args.get('staff_account_id', type=int)
        if is_secretary_request and not staff_account_id:
            return make_response('<p>กรุณาเลือกบุคลากรหนึ่งคนเพื่อแสดงรายการ IDP</p>')
        staff_account_id = staff_account_id or current_user.id
        if staff_account_id != current_user.id and not (
                secretary_permission.can() or hr_permission.can()):
            abort(403)
        seminar = StaffSeminar.query.get(seminar_id)
        from app.PA.models import IDP, PAFunctionalCompetencyRound
        idp = IDP.query.filter_by(staff_account_id=staff_account_id).join(IDP.round) \
            .filter(PAFunctionalCompetencyRound.start <= seminar.start_datetime.date(),
                    PAFunctionalCompetencyRound.end >= seminar.start_datetime.date()).first()
        if not idp:
            html_content = "<p>ไม่พบ IDP ที่ตรงกับช่วงเวลาที่ไปอบรม กรุณาดำเนินการบันทึก IDP ก่อนการขออนุมัติ</p>"
        else:
            html_content = '''<p class="is-size-5"><strong>IDP ที่เกี่ยวข้อง</strong></p>'''
            for item in idp.idp_item:
                html_content += f'''
                    <table class="table is-striped">
                        <thead>
                        <tr>
                        <th></th>
                        <th>สมรรถนะ/ทักษะ ที่ต้องได้รับการพัฒนา</th>
                        <th>วิธีการพัฒนา</th>
                        </tr>
                        </thead>
                        <tbody>
                        <tr>
                            <td><input type="checkbox" name="idps" value="{item.id}"></td>
                            <td>{item.plan}</td>
                            <td>{item.learning_type}</td>
                        </tr>
                        </tbody>
                    </table>
                '''
            yearly_budget = get_seminar_yearly_budget(staff_account_id, seminar.start_datetime)
            html_content += f'''<p class="is-size-5">วงเงิน {yearly_budget.budget:,.2f} บาท ยอดที่ใช้(ยังไม่รวมครั้งนี้) {yearly_budget.total_used:,.2f} บาท คงเหลือ {yearly_budget.remaining:,.2f} บาท</p>'''
        resp = make_response(html_content)
        resp.headers['HX-Trigger-After-Swap'] = 'initSelect2'
        return resp
    else:
        return ''


@staff.route('/seminar/head-position', methods=['GET'])
@login_required
def get_positions():
    approver_id = request.args.get('approver', type=int)
    if not approver_id:
        select_html = ''
        resp = make_response(select_html)
        resp.headers['HX-Trigger-After-Swap'] = 'initSelect2'
        return resp
    try:
        leave_approver = StaffLeaveApprover.query.get(approver_id)
        approver_id = leave_approver.approver_account_id
    except ValueError:
        return "Invalid approver ID", 400

    positions = StaffHeadPosition.query.filter_by(staff_account_id=approver_id).all()
    if not positions:
        return "<p>No positions found for this approver.</p>"
    select_html = '<label>ตำแหน่ง</label>'
    select_html += '<div class="select">'
    select_html += '<select name="position" class="form-control">'
    selected_position_id = request.args.get('selected_position_id', type=int)
    if not any(pos.id == selected_position_id for pos in positions):
        selected_position_id = None
        if request.args.get('prefer_current_user_org') == '1':
            current_org_id = current_user.personal_info.org_id if current_user.personal_info else None
            matching_org_positions = [
                pos for pos in positions
                if current_org_id is not None and pos.org_id == current_org_id
            ]
            if matching_org_positions:
                selected_position_id = matching_org_positions[0].id
    if selected_position_id is None:
        selected_position_id = positions[0].id
    for pos in positions:
        selected = ' selected' if pos.id == selected_position_id else ''
        select_html += f'<option value="{pos.id}"{selected}>{pos.position}</option>'
    select_html += '</select></div>'

    resp = make_response(select_html)
    resp.headers['HX-Trigger-After-Swap'] = 'initSelect2'
    return resp


@staff.route('/seminar/requests/proposal/info')
@login_required
def show_seminar_proposal_info():
    leave_approver = StaffLeaveApprover.query.filter_by(approver_account_id=current_user.id).first()
    if not leave_approver:
        return redirect(url_for('staff.seminar_attends_each_person', staff_id=current_user.id))
    all_requesters = StaffLeaveApprover.query.filter_by(approver_account_id=current_user.id, is_active=True).all()
    lower_level_requests = StaffSeminarAttend.query.filter_by(lower_level_approver=current_user).all()
    middle_level_requests = StaffSeminarAttend.query.filter_by(middle_level_approver=current_user).all()
    last_two_month = datetime.now() - timedelta(60)
    pending_proposal = StaffSeminarProposal.query.filter_by(proposer=current_user) \
        .filter(StaffSeminarProposal.approved_at >= last_two_month).all()
    return render_template('staff/seminar_request_for_proposal.html', lower_level_requests=lower_level_requests,
                           middle_level_requests=middle_level_requests, pending_proposal=pending_proposal,
                           all_requesters=all_requesters)


@staff.route('/seminar/request/proposal/detail/<int:seminar_attend_id>', methods=['GET', 'POST'])
@login_required
def seminar_request_for_proposal(seminar_attend_id):
    seminar_attend = StaffSeminarAttend.query.get(seminar_attend_id)
    another_proposer = StaffLeaveApprover.query.filter_by(staff_account_id=seminar_attend.staff_account_id).filter(
        StaffLeaveApprover.approver_account_id != current_user.id).all()
    registration_fee = seminar_attend.registration_fee if seminar_attend.registration_fee else '-'
    transaction_fee = u'ค่าธรรมเนียมการโอนเงิน(ถ้ามี) {} บาท '.format(
        seminar_attend.transaction_fee) if seminar_attend.transaction_fee else ''
    budget = seminar_attend.budget if seminar_attend.budget else '-'
    accommodation_cost = u'ค่าที่พัก {} บาท '.format(
        seminar_attend.accommodation_cost) if seminar_attend.accommodation_cost else ''
    flight_ticket_cost = u'ค่าตั๋วเครื่องบิน {} บาท '.format(
        seminar_attend.flight_ticket_cost) if seminar_attend.flight_ticket_cost else ''
    train_ticket_cost = u'ค่ารถไฟ {} บาท '.format(
        seminar_attend.train_ticket_cost) if seminar_attend.train_ticket_cost else ''
    taxi_cost = u'ค่าแท็กซี่ {} บาท '.format(seminar_attend.taxi_cost) if seminar_attend.taxi_cost else ''
    fuel_cost = u'ค่าน้ำมัน {} บาท '.format(seminar_attend.fuel_cost) if seminar_attend.fuel_cost else ''
    attend_online = u' เข้าร่วมผ่านช่องทางออนไลน์' if seminar_attend.attend_online else ''
    position = StaffHeadPosition.query.filter_by(staff_account_id=current_user.id).all()
    upload_file_url = None
    if seminar_attend.seminar.upload_file_url:
        upload_file = drive.CreateFile({'id': seminar_attend.seminar.upload_file_url})
        upload_file.FetchMetadata()
        upload_file_url = upload_file.get('embedLink')
    else:
        upload_file_url = None

    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    current_fee = 0
    for a in StaffSeminarAttend.query.filter_by(staff_account_id=seminar_attend.staff.id).filter(and_(
            StaffSeminarAttend.start_datetime >= START_FISCAL_DATE,
            StaffSeminarAttend.end_datetime <= END_FISCAL_DATE)).all():
        if a.budget:
            current_fee += a.budget
    # TODO: generate document no
    if request.method == 'POST':
        form = request.form
        is_previous_proposer = StaffSeminarProposal.query.filter_by(seminar_attend_id=seminar_attend_id).first()
        proposal = StaffSeminarProposal(
            seminar_attend_id=seminar_attend_id,
            approved_at=tz.localize(datetime.today()),
            is_approved=True if form.get('status') == 'yes' else False,
            comment=form.get('comment') if form.get('comment') else None,
            proposer_account_id=current_user.id,
            previous_proposal_id=is_previous_proposer.id if is_previous_proposer else None,
            proposer_head_position_id=form.get('position_id'),
        )
        db.session.add(proposal)
        db.session.commit()
        if form.get('status') == 'yes':
            # TODO: recheck process of approver level
            if form.get('another_proposer_id'):
                middle_level_approver_account_id = form.get('another_proposer_id')
                seminar_attend.middle_level_approver_account_id = middle_level_approver_account_id
                db.session.add(seminar_attend)
                db.session.commit()
                flash(u'ส่งคำขอต่อไปยังรองคณบดี/ผู้ช่วยคณบดีเรียบร้อยแล้ว ', 'success')
                return redirect(url_for('staff.show_seminar_proposal_info'))
            else:
                req_title = u'ทดสอบแจ้งผลการขออนุมัติโดยผู้บังคับบัญชาขั้นต้น' + seminar_attend.seminar.topic_type
                req_msg = u'ตามที่ท่านขออนุมัติ{} เรื่อง {} ระหว่างวันที่ {} ถึงวันที่ {}\n ผู้บังคับบัญชาขั้นต้นอนุมัติแล้ว อยู่ในขั้นตอนเสนอคณบดีขออนุมัติต่อไป' \
                          u'รายละเอียดคลิ๊ก {}' \
                          u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'. \
                    format(seminar_attend.seminar.topic_type, seminar_attend.seminar.topic,
                           seminar_attend.start_datetime, seminar_attend.end_datetime, proposal.comment,
                           url_for("staff.show_seminar_info_each_person",
                                   record_id=seminar_attend.id, _external=True, _scheme='https'))
                requester_email = seminar_attend.staff.email
                line_id = seminar_attend.staff.line_id
                if not current_app.debug:
                    send_mail([requester_email + "@mahidol.ac.th"], req_title, req_msg)
                    if line_id:
                        try:
                            line_bot_api.push_message(to=line_id, messages=TextSendMessage(text=req_msg))
                        except LineBotApiError:
                            flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
                else:
                    print(req_msg, requester_email)
                flash(
                    u'ระบบบันทึกการอนุมัติของท่านแล้ว กรุณา Downloadเอกสาร และ Uploadเมื่อท่านลงลายเซนต์ เข้าระบบต่อไป',
                    'success')
                return redirect(url_for('staff.seminar_upload_proposal', seminar_attend_id=seminar_attend_id,
                                        proposal_id=proposal.id))
        else:
            req_title = u'ทดสอบแจ้งผลการขออนุมัติโดยผู้บังคับบัญชาขั้นต้น' + seminar_attend.seminar.topic_type
            req_msg = u'ตามที่ท่านขออนุมัติ{} เรื่อง {} ระหว่างวันที่ {} ถึงวันที่ {}\n ผู้บังคับบัญชาขั้นต้นไม่อนุมัติเนื่องจาก {} รายละเอียดคลิ๊ก{}' \
                      u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'. \
                format(seminar_attend.seminar.topic_type, seminar_attend.seminar.topic,
                       seminar_attend.start_datetime, seminar_attend.end_datetime, proposal.comment,
                       url_for("staff.show_seminar_info_each_person",
                               record_id=seminar_attend.id, _external=True, _scheme='https'))
            requester_email = seminar_attend.staff.email
            line_id = seminar_attend.staff.line_id
            if not current_app.debug:
                send_mail([requester_email + "@mahidol.ac.th"], req_title, req_msg)
                if line_id:
                    try:
                        line_bot_api.push_message(to=line_id, messages=TextSendMessage(text=req_msg))
                    except LineBotApiError:
                        flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
            else:
                print(req_msg, requester_email)
            flash('ระบบบันทึกการอนุมัติของท่านแล้ว', 'success')
            return redirect(url_for('staff.show_seminar_proposal_info'))
    return render_template('staff/seminar_request_for_proposal_detail.html', seminar_attend=seminar_attend,
                           another_proposer=another_proposer, upload_file_url=upload_file_url,
                           registration_fee=registration_fee, transaction_fee=transaction_fee, budget=budget,
                           accommodation_cost=accommodation_cost, flight_ticket_cost=flight_ticket_cost,
                           train_ticket_cost=train_ticket_cost, taxi_cost=taxi_cost, fuel_cost=fuel_cost,
                           attend_online=attend_online, position=position, current_fee=current_fee)


@staff.route('/seminar/request/upload/<int:seminar_attend_id>/<int:proposal_id>', methods=['GET', 'POST'])
@login_required
def seminar_upload_proposal(seminar_attend_id, proposal_id):
    proposal = StaffSeminarProposal.query.filter_by(seminar_attend_id=seminar_attend_id).all()
    this_proposal = StaffSeminarProposal.query.get(proposal_id)
    seminar_attend = StaffSeminarAttend.query.get(seminar_attend_id)
    if seminar_attend.staff.personal_info.org.parent:
        org_name = seminar_attend.staff.personal_info.org.parent.name
    else:
        org_name = seminar_attend.staff.personal_info.org.name
    registration_fee = seminar_attend.registration_fee if seminar_attend.registration_fee else '-'
    transaction_fee = u'ค่าธรรมเนียมการโอนเงิน(ถ้ามี) {} บาท '.format(
        seminar_attend.transaction_fee) if seminar_attend.transaction_fee else ''
    budget = seminar_attend.budget if seminar_attend.budget else '-'
    accommodation_cost = u'ค่าที่พัก {} บาท '.format(
        seminar_attend.accommodation_cost) if seminar_attend.accommodation_cost else ''
    flight_ticket_cost = u'ค่าตั๋วเครื่องบิน {} บาท '.format(
        seminar_attend.flight_ticket_cost) if seminar_attend.flight_ticket_cost else ''
    train_ticket_cost = u'ค่ารถไฟ {} บาท '.format(
        seminar_attend.train_ticket_cost) if seminar_attend.train_ticket_cost else ''
    taxi_cost = u'ค่าแท็กซี่ {} บาท '.format(seminar_attend.taxi_cost) if seminar_attend.taxi_cost else ''
    fuel_cost = u'ค่าน้ำมัน {} บาท '.format(seminar_attend.fuel_cost) if seminar_attend.fuel_cost else ''
    attend_online = u' เข้าร่วมผ่านช่องทางออนไลน์' if seminar_attend.attend_online else ''
    academic_position = StaffAcademicPositionRecord.query.filter_by \
        (personal_info_id=current_user.personal_info.id).first()
    if academic_position:
        prefix_position = academic_position.position.fullname_th
    elif current_user.personal_info.academic_staff:
        prefix_position = u'อาจารย์'
    else:
        prefix_position = ''
    telephone = seminar_attend.staff.personal_info.telephone if seminar_attend.staff.personal_info.telephone \
        else '.......'
    if request.method == 'POST':
        upload_file = request.files.get('document')
        if upload_file:
            upload_file_name = secure_filename(upload_file.filename)
            upload_file.save(upload_file_name)
            file_drive = drive.CreateFile({'title': upload_file_name})
            file_drive.SetContentFile(upload_file_name)
            file_drive.Upload()
            permission = file_drive.InsertPermission({'type': 'anyone', 'value': 'anyone', 'role': 'reader'})
            upload_file_url = file_drive['id']
            flash('Upload File เรียบร้อยแล้ว', 'success')
        else:
            upload_file_url = None
            # flash('Upload File ไม่สำเร็จ', 'warning')
        this_proposal.upload_file_url = upload_file_url
        db.session.add(this_proposal)
        db.session.commit()

        if this_proposal.upload_file_url:
            upload_file = drive.CreateFile({'id': this_proposal.upload_file_url})
            upload_file.FetchMetadata()
            upload_file_url = upload_file.get('embedLink')
        else:
            upload_file_url = None

        # req_title = u'หนังสือขออนุมัติอบรมเรื่องใหม่มาแล้ว'
        # req_msg = u'{} ขออนุมัติ{} เรื่อง {} ระหว่างวันที่ {} ถึงวันที่ {}\n โดย{}เป็นผู้บังคับบัญชาชั้นต้น \nคลิกที่ Link เพื่อดูเอกสาร{}' \
        #           u'\n\n\nหน่วยIT \nคณะเทคนิคการแพทย์'. \
        #     format(seminar_attend.staff.personal_info, seminar_attend.seminar.topic_type,
        #            seminar_attend.seminar.topic, seminar_attend.start_datetime, seminar_attend.end_datetime,
        #            this_proposal.proposer.personal_info, upload_file_url)
        # general_account = StaffAccount.query.filter_by(email='natchaya.rit').first()
        # if not current_app.debug:
        #     send_mail([general_account.email + "@mahidol.ac.th"], req_title, req_msg)
        #     if general_account.line_id:
        #         try:
        #             line_bot_api.push_message(to=general_account.line_id, messages=TextSendMessage(text=req_msg))
        #         except LineBotApiError:
        #             flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
        # else:
        #     print(req_msg, general_account.email)
        flash('ระบบบันทึกการอนุมัติของท่านแล้ว', 'success')
        return redirect(url_for('staff.show_seminar_proposal_info'))
    return render_template('staff/seminar_upload_proposal.html', proposal=proposal, this_proposal=this_proposal,
                           registration_fee=registration_fee, seminar_attend=seminar_attend,
                           transaction_fee=transaction_fee, budget=budget, accommodation_cost=accommodation_cost,
                           flight_ticket_cost=flight_ticket_cost, train_ticket_cost=train_ticket_cost,
                           taxi_cost=taxi_cost, fuel_cost=fuel_cost, org_name=org_name, attend_online=attend_online,
                           prefix_position=prefix_position, telephone=telephone)


@staff.route('/seminar/all-proposal')
@login_required
def seminar_proposal():
    seminar_attend_list = []
    attend_query = StaffSeminarAttend.query.all()
    for attend in attend_query:
        if attend.is_approved_by(current_user):
            seminar_attend_list.append(attend)
    return render_template('staff/seminar_all_proposal.html', seminar_attend_list=seminar_attend_list)


@staff.route('/seminar/add-attend/add-attendee/<int:seminar_id>', methods=['GET', 'POST'])
@hr_permission.require()
def seminar_add_attendee(seminar_id):
    seminar = StaffSeminar.query.get(seminar_id)
    if request.method == "POST":
        form = request.form
        start_datetime = datetime.strptime(form.get('start_dt'), '%d/%m/%Y %H:%M')
        end_datetime = datetime.strptime(form.get('end_dt'), '%d/%m/%Y %H:%M')
        objective = StaffSeminarObjective.query.filter_by(objective=form.get('objective')).first()
        mission = StaffSeminarMission.query.filter_by(mission=form.get('mission')).first()
        for personal_info_id in form.getlist("participants"):
            personal_info = StaffPersonalInfo.query.get(personal_info_id)
            account = personal_info.staff_account if personal_info else None
            if not account:
                continue
            attend = StaffSeminarAttend(
                staff_account_id=account.id,
                seminar_id=seminar_id,
                role=form.get('role'),
                registration_fee=form.get('registration_fee') if form.get("registration_fee") else 0,
                budget_type=form.get('budget_type'),
                budget=form.get('budget'),
                start_datetime=tz.localize(start_datetime),
                end_datetime=tz.localize(end_datetime),
                attend_online=True if form.get("attend_online") else False,
                accommodation_cost=form.get('accommodation_cost') if form.get("accommodation_cost") else 0,
                fuel_cost=form.get('fuel_cost') if form.get("fuel_cost") else 0,
                taxi_cost=form.get('taxi_cost') if form.get("taxi_cost") else 0,
                train_ticket_cost=form.get('train_ticket_cost') if form.get("train_ticket_cost") else 0,
                flight_ticket_cost=form.get('flight_ticket_cost') if form.get("flight_ticket_cost") else 0
            )
            db.session.add(attend)
            if attend:
                if form.get('objective'):
                    if objective:
                        objective.objective_attends.append(attend)
                        mission.mission_attends.append(attend)
                    else:
                        flash('ไม่สามารถบันทึก วัตถุประสงค์ได้', 'danger')
            db.session.commit()
            if attend.budget:
                get_seminar_yearly_budget(account.id, seminar.start_datetime or attend.start_datetime)
        flash('เพิ่มผู้เข้าร่วมใหม่เรียบร้อยแล้ว', 'success')
        return redirect(url_for('staff.seminar_attend_info_for_hr', seminar_id=seminar_id))
    return render_template('staff/seminar_add_attendee.html', seminar=seminar)


@staff.route('/seminar/add-attend/add-attendee/<int:seminar_attend_id>/edit', methods=['GET', 'POST'])
@login_required
@hr_permission.require()
def edit_seminar_attend_for_hr(seminar_attend_id):
    seminar_attend = StaffSeminarAttend.query.get_or_404(seminar_attend_id)
    seminar = seminar_attend.seminar
    form_class = create_seminar_attend_form(seminar_attend.staff)
    form = form_class(obj=seminar_attend)
    leave_approver = StaffLeaveApprover.query.filter_by(
        staff_account_id=seminar_attend.staff_account_id,
        approver_account_id=seminar_attend.lower_level_approver_account_id,
        is_active=True,
    ).first() if seminar_attend.lower_level_approver_account_id else None
    if leave_approver:
        form.approver.data = leave_approver
    document_approver = StaffSeminarDocumentApprover.query.filter_by(
        seminar_attend_id=seminar_attend.id
    ).first()
    objective_value = next((obj.objective for obj in seminar_attend.objectives), '')
    expense_fields = (
        'registration_fee', 'accommodation_cost', 'fuel_cost', 'taxi_cost',
        'train_ticket_cost', 'flight_ticket_cost'
    )
    has_expense = any(getattr(seminar_attend, field) for field in expense_fields) \
        or bool(seminar_attend.budget)
    if seminar_attend.taxi_cost:
        transportation = 'taxi_cost'
    elif seminar_attend.fuel_cost:
        transportation = 'fuel_cost'
    elif seminar_attend.train_ticket_cost:
        transportation = 'train_ticket_cost'
    elif seminar_attend.flight_ticket_cost:
        transportation = 'flight_ticket_cost'
    else:
        transportation = 'no_cost'
    form_initial = {
        'start_datetime': seminar_attend.start_datetime.isoformat(),
        'end_datetime': seminar_attend.end_datetime.isoformat(),
        'budget': seminar_attend.budget,
        'payment': 'paid' if has_expense else 'unpaid',
        'transportation': transportation,
        'registration_fee': seminar_attend.registration_fee,
        'accommodation_cost': seminar_attend.accommodation_cost,
        'fuel_cost': seminar_attend.fuel_cost,
        'taxi_cost': seminar_attend.taxi_cost,
        'train_ticket_cost': seminar_attend.train_ticket_cost,
        'flight_ticket_cost': seminar_attend.flight_ticket_cost,
        'budget_type': seminar_attend.budget_type or '',
        'is_online': seminar_attend.attend_online,
        'deduct_transfer': seminar_attend.deduct_transfer,
        'objective': objective_value,
        'idp_items': [item.plan for item in seminar_attend.idp_items],
        'staff_account_id': seminar_attend.staff_account_id,
    }
    if form.validate_on_submit():
        previous_budget = seminar_attend.budget
        change_labels = {
            'role': 'บทบาท',
            'start_datetime': 'วันเวลาเริ่มต้น',
            'end_datetime': 'วันเวลาสิ้นสุด',
            'registration_fee': 'ค่าลงทะเบียน',
            'accommodation_cost': 'ค่าที่พัก',
            'fuel_cost': 'ค่าน้ำมัน',
            'taxi_cost': 'ค่า Taxi',
            'train_ticket_cost': 'ค่ารถไฟ',
            'flight_ticket_cost': 'ค่าตั๋วเครื่องบิน',
            'budget': 'ค่าใช้จ่ายรวม',
            'attend_online': 'ช่องทางการอบรม',
            'deduct_transfer': 'วิธีตัดโอน',
            'approver': 'ผู้อนุมัติ',
            'approver_position': 'ตำแหน่งผู้อนุมัติ',
        }
        old_values = {
            'role': seminar_attend.role,
            'start_datetime': seminar_attend.start_datetime,
            'end_datetime': seminar_attend.end_datetime,
            **{field: getattr(seminar_attend, field) for field in expense_fields},
            'budget': seminar_attend.budget,
            'attend_online': seminar_attend.attend_online,
            'deduct_transfer': seminar_attend.deduct_transfer,
            'approver': seminar_attend.lower_level_approver.personal_info.fullname
            if seminar_attend.lower_level_approver else None,
            'approver_position': document_approver.position.position
            if document_approver and document_approver.position else None,
        }
        locked_objectives = list(seminar_attend.objectives)
        locked_idp_items = list(seminar_attend.idp_items)
        form.populate_obj(seminar_attend)
        seminar_attend.objectives = locked_objectives
        seminar_attend.idp_items = locked_idp_items
        seminar_attend.deduct_transfer = request.form.get('deduct_transfer') == 'yes'
        expense_total = sum(
            float(getattr(seminar_attend, field) or 0)
            for field in expense_fields
        )
        has_cost_breakdown = any(getattr(seminar_attend, field) for field in expense_fields)
        costs_edited = request.form.get('costs_edited') == 'yes'
        if expense_total:
            seminar_attend.budget = expense_total
        elif not costs_edited and not has_cost_breakdown:
            # Preserve legacy records that only stored the aggregate budget.
            seminar_attend.budget = previous_budget
        else:
            seminar_attend.budget = None
        if not seminar_attend.budget:
            seminar_attend.deduct_transfer = False

        seminar_attend.start_datetime = (
            tz.localize(form.start_datetime.data)
            if form.start_datetime.data.tzinfo is None else form.start_datetime.data
        )
        seminar_attend.end_datetime = (
            tz.localize(form.end_datetime.data)
            if form.end_datetime.data.tzinfo is None else form.end_datetime.data
        )
        seminar_attend.attend_online = request.form.get('is_online') == 'on'
        seminar_attend.lower_level_approver_account_id = (
            form.approver.data.approver_account_id if form.approver.data else None
        )
        selected_position_id = request.form.get('position', type=int)
        if document_approver:
            document_approver.position_id = selected_position_id
        elif selected_position_id:
            db.session.add(StaffSeminarDocumentApprover(
                seminar_attend=seminar_attend,
                position_id=selected_position_id,
            ))
        new_position = StaffHeadPosition.query.get(selected_position_id) if selected_position_id else None
        new_values = {
            'role': seminar_attend.role,
            'start_datetime': seminar_attend.start_datetime,
            'end_datetime': seminar_attend.end_datetime,
            **{field: getattr(seminar_attend, field) for field in expense_fields},
            'budget': seminar_attend.budget,
            'attend_online': seminar_attend.attend_online,
            'deduct_transfer': seminar_attend.deduct_transfer,
            'approver': form.approver.data.account.personal_info.fullname
            if form.approver.data and form.approver.data.account else None,
            'approver_position': new_position.position if new_position else None,
        }

        def format_change_value(value):
            if value is None or value == '':
                return 'ไม่มีข้อมูล'
            if isinstance(value, datetime):
                return value.strftime('%d/%m/%Y %H:%M')
            if isinstance(value, bool):
                return 'ใช่' if value else 'ไม่ใช่'
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return '{:,.2f}'.format(value)
            return str(value)

        changes = []
        for field, label in change_labels.items():
            old_value = old_values[field]
            new_value = new_values[field]
            if isinstance(old_value, (int, float)) and not isinstance(old_value, bool):
                old_value = float(old_value or 0)
            if isinstance(new_value, (int, float)) and not isinstance(new_value, bool):
                new_value = float(new_value or 0)
            if old_value != new_value:
                changes.append('• {}: {} → {}'.format(
                    label, format_change_value(old_value), format_change_value(new_value)))
        change_summary = '\n'.join(changes) if changes else 'ไม่มีรายการที่เปลี่ยนแปลง'
        if changes:
            req_msg = '{} ได้แก้ไขข้อมูลอบรม เรื่อง {} ของท่าน\n\nรายการที่แก้ไข:\n{}' \
                      '\n\nสามารถดูรายละเอียดได้ที่ระบบ MIS คณะฯ\n\n\nคณะเทคนิคการแพทย์'.format(
                current_user.personal_info.fullname, seminar_attend.seminar.topic, change_summary)
            db.session.add(seminar_attend)
            db.session.commit()
            if seminar_attend.start_datetime:
                get_seminar_yearly_budget(seminar_attend.staff_account_id, seminar_attend.start_datetime)
            req_title = 'แจ้งการแก้ไขข้อมูล'
            recipients = []
            for account in (current_user, seminar_attend.staff):
                email = (account.email or '').strip() if account else ''
                if email and '@' not in email:
                    email = email + '@mahidol.ac.th'
                if email and email not in recipients:
                    recipients.append(email)
            if not current_app.debug:
                if recipients:
                    send_mail(recipients, req_title, req_msg)
            else:
                print(recipients, req_title, req_msg)
            flash('แก้ไขข้อมูลเรียบร้อยแล้ว', 'success')
        else:
            flash('ไม่มีการแก้ไขข้อมูล', 'warning')
        return redirect(url_for('staff.show_seminar_info_each_person_for_hr', record_id=seminar_attend.id))

    for error_field, errors in form.errors.items():
        flash('{}: {}'.format(error_field, errors), 'danger')
    fiscal_year = get_fiscal_date(seminar.start_datetime or seminar_attend.start_datetime)[1].year
    return render_template(
        'staff/HR/edit_seminar_attend_for_hr.html',
        form=form,
        seminar=seminar,
        attend=seminar_attend,
        is_edit=True,
        is_hr_edit=True,
        is_secretary=False,
        fiscal_year=fiscal_year,
        form_initial=form_initial,
        edit_position_id=document_approver.position_id if document_approver else None,
    )


@staff.route('/seminar/seminar-attend/<int:attend_id>')
@hr_permission.require()
def delete_participant(attend_id):
    attend = StaffSeminarAttend.query.get(attend_id)
    seminar_id = attend.seminar_id
    staff_account_id = attend.staff_account_id
    seminar_start_datetime = attend.seminar.start_datetime if attend.seminar else attend.start_datetime
    if attend.budget:
        fiscal_start, _ = get_fiscal_date(seminar_start_datetime)
        yearly_budget = SeminarYearlyBudget.query.filter_by(
            staff_account_id=staff_account_id,
            year=fiscal_start.year
        ).first()
        if yearly_budget:
            yearly_budget.total_used = yearly_budget.total_used - attend.budget
            yearly_budget.remaining = yearly_budget.remaining + attend.budget
            db.session.add(yearly_budget)
    db.session.delete(attend)
    db.session.commit()
    req_msg = u'เจ้าหน้าที่ HR ได้ดำเนินการยกเลิกรายการเข้าร่วม {} ของ {} เรียบร้อยแล้ว\n\n คณะเทคนิคการแพทย์'.format(attend.seminar.topic, attend.staff.personal_info)
    req_title = u'แจ้งยกเลิกรายการเข้าร่วมอบรม สัมมนา'
    recipients = []
    for account in (current_user, attend.staff):
        email = (account.email or '').strip() if account else ''
        if email and '@' not in email:
            email = email + '@mahidol.ac.th'
        if email and email not in recipients:
            recipients.append(email)
    if not current_app.debug:
        if recipients:
            send_mail(recipients, req_title, req_msg)
    else:
        print(recipients, req_title, req_msg)
    seminar = StaffSeminar.query.get(seminar_id)
    attends = StaffSeminarAttend.query.filter_by(seminar_id=seminar_id).all()
    return render_template('staff/seminar_attend_info_for_hr.html', seminar=seminar, attends=attends)


@staff.route('/seminar/info/<int:record_id>')
@login_required
def show_seminar_info_each_person(record_id):
    attend = StaffSeminarAttend.query.get(record_id)
    prevent_edit = request.args.get('prevent_edit', '').lower() in {'1', 'true', 'yes'}
    bulk_ids_param = request.args.get('bulk_ids', '').strip()
    bulk_ids = []
    if bulk_ids_param:
        for raw_id in bulk_ids_param.split(','):
            raw_id = raw_id.strip()
            if raw_id.isdigit():
                bulk_ids.append(int(raw_id))
    proposal = StaffSeminarProposal.query.filter_by(seminar_attend_id=attend.id).all()
    approval = StaffSeminarApproval.query.filter_by(seminar_attend_id=attend.id).first()
    all_hr = StaffSpecialGroup.query.filter_by(group_code='hr').first()
    for hr in all_hr.staffs:
        is_hr = True if hr.id == current_user.id else False
    upload_file_url = None
    for p in proposal:
        if p.upload_file_url:
            upload_file = drive.CreateFile({'id': p.upload_file_url})
            upload_file.FetchMetadata()
            upload_file_url = upload_file.get('embedLink')
        else:
            upload_file_url = None

    seminar_attend = StaffSeminarAttend.query.get(record_id)
    if seminar_attend.staff.personal_info.org.parent:
        org_name = seminar_attend.staff.personal_info.org.parent.name
    else:
        org_name = seminar_attend.staff.personal_info.org.name
    registration_fee = f'{seminar_attend.registration_fee:,.2f}' if seminar_attend.registration_fee else '-'
    transaction_fee = u'ค่าธรรมเนียมการโอนเงิน(ถ้ามี) {} บาท '.format(
        seminar_attend.transaction_fee) if seminar_attend.transaction_fee else ''
    budget = f'{seminar_attend.budget:,.2f}' if seminar_attend.budget else '-'
    accommodation_cost = f'ค่าที่พัก {seminar_attend.accommodation_cost:,.2f} บาท ' if seminar_attend.accommodation_cost else ''
    flight_ticket_cost = f'ค่าตั๋วเครื่องบิน {seminar_attend.flight_ticket_cost:,.2f} บาท ' if seminar_attend.flight_ticket_cost else ''
    train_ticket_cost = f'ค่ารถไฟ {seminar_attend.train_ticket_cost:,.2f} บาท ' if seminar_attend.train_ticket_cost else ''
    taxi_cost = f'ค่าแท็กซี่ {seminar_attend.taxi_cost:,.2f} บาท ' if seminar_attend.taxi_cost else ''
    fuel_cost = f'ค่าน้ำมัน {seminar_attend.fuel_cost:,.2f} บาท ' if seminar_attend.fuel_cost else ''
    attend_online = u' เข้าร่วมผ่านช่องทางออนไลน์' if seminar_attend.attend_online else ''
    academic_position = StaffAcademicPositionRecord.query.filter_by \
        (personal_info_id=current_user.personal_info.id).first()
    if academic_position:
        prefix_position = academic_position.position.fullname_th
    elif current_user.personal_info.academic_staff:
        prefix_position = u'อาจารย์'
    else:
        prefix_position = ''
    telephone = seminar_attend.staff.personal_info.telephone if seminar_attend.staff.personal_info.telephone \
        else '.......'
    proposer_list_text = str(seminar_attend.staff.personal_info)
    proposer_names = []
    if bulk_ids:
        attend_map = {a.id: a for a in StaffSeminarAttend.query.filter(StaffSeminarAttend.id.in_(bulk_ids)).all()}
        names = []
        for attend_id in bulk_ids:
            record = attend_map.get(attend_id)
            if record:
                proposer_names.append(str(record.staff.personal_info))
        if len(proposer_names) == 1:
            names = proposer_names
        elif proposer_names:
            names = [f"{idx}) {name}" for idx, name in enumerate(proposer_names, start=1)]
        if names:
            proposer_list_text = " ".join(names)
    else:
        proposer_names = [str(seminar_attend.staff.personal_info)]
    if len(proposer_names) > 1 and seminar_attend.budget:
        pdf_budget_text = 'จำนวน {} คน รวมทั้งสิ้น {:,.2f} บาท '.format(
            len(proposer_names), seminar_attend.budget * len(proposer_names)
        )
    else:
        pdf_budget_text = 'รวมทั้งสิ้น {} บาท '.format(budget)
    approver = seminar_attend.lower_level_approver.fullname_with_full_position if seminar_attend.lower_level_approver else ''
    document_approver = StaffSeminarDocumentApprover.query.filter_by(seminar_attend=seminar_attend).first()
    approver_position = document_approver.position.position if document_approver else ''
    idp_value = ''
    idp_item = ''
    idp_pre_item = ''
    if seminar_attend.objectives:
        for obj in seminar_attend.objectives:
            if "IDP" in obj.objective:
                if seminar_attend.budget:
                    yearly_budget = get_seminar_yearly_budget(
                        seminar_attend.staff_account_id,
                        seminar_attend.start_datetime,
                    )
                    idp_value = f'\\nวงเงิน {yearly_budget.budget:,.2f} บาท ยอดที่ใช้(รวมครั้งนี้) {yearly_budget.total_used:,.2f} บาท คงเหลือ {yearly_budget.remaining:,.2f} บาท'
                idp_pre_item = ': '
                idp_item = ''
                for item in seminar_attend.idp_items:
                    if idp_item:
                        idp_item += ", "
                    idp_item += f'{item.plan}'
    _,END_FISCAL_DATE  = get_fiscal_date(attend.start_datetime)
    fiscal_year = END_FISCAL_DATE.year+543
    is_deduct_transfer = '' if not attend.deduct_transfer else f'ใช้วิธีการตัดโอนเงินรายได้คณะฯ ประจำปีงบประมาณ {fiscal_year}'
    seminar_start_local = seminar_attend.start_datetime.astimezone(tz) if seminar_attend.start_datetime else None
    thai_months = ['มกราคม', 'กุมภาพันธ์', 'มีนาคม', 'เมษายน', 'พฤษภาคม', 'มิถุนายน',
                   'กรกฎาคม', 'สิงหาคม', 'กันยายน', 'ตุลาคม', 'พฤศจิกายน', 'ธันวาคม']
    seminar_start_date_thai = (
        f'{seminar_start_local.day} {thai_months[seminar_start_local.month - 1]} '
        f'{seminar_start_local.year + 543}'
        if seminar_start_local else ''
    )
    seminar_end_local = seminar_attend.end_datetime.astimezone(tz) if seminar_attend.end_datetime else None
    seminar_end_date_thai = (
        f'{seminar_end_local.day} {thai_months[seminar_end_local.month - 1]} '
        f'{seminar_end_local.year + 543}'
        if seminar_end_local else ''
    )
    return render_template('staff/seminar_each_record.html', attend=attend, approval=approval,
                           proposal=proposal, is_hr=is_hr, upload_file_url=upload_file_url,
                           registration_fee=registration_fee, seminar_attend=seminar_attend,
                           transaction_fee=transaction_fee, budget=budget, accommodation_cost=accommodation_cost,
                           flight_ticket_cost=flight_ticket_cost, train_ticket_cost=train_ticket_cost,
                           taxi_cost=taxi_cost, fuel_cost=fuel_cost, org_name=org_name, attend_online=attend_online,
                           prefix_position=prefix_position, telephone=telephone,
                           proposer_list_text=proposer_list_text, proposer_names=proposer_names,
                           pdf_budget_text=pdf_budget_text,
                           seminar_start_date_thai=seminar_start_date_thai,
                           seminar_end_date_thai=seminar_end_date_thai,
                           approver=approver, approver_position=approver_position, idp_value=idp_value,
                           idp_pre_item=idp_pre_item, idp_item=idp_item, is_deduct_transfer=is_deduct_transfer,
                           prevent_edit=prevent_edit)


@staff.route('/seminar/info/<int:record_id>/download-docx')
@login_required
def download_seminar_request_docx(record_id):
    attend = StaffSeminarAttend.query.get_or_404(record_id)
    template_path = os.path.join(current_app.root_path, 'static', 'docs', 'seminar-request.docx')
    logo_path = os.path.join(current_app.root_path, 'static', 'img', 'logo-MU_blackwhite.png')
    if not all(os.path.isfile(path) for path in (template_path, logo_path)):
        current_app.logger.error('Seminar Word export assets missing: %s', ', '.join(
            path for path in (template_path, logo_path) if not os.path.isfile(path)
        ))
        flash('ไม่สามารถดาวน์โหลดไฟล์ Word ได้ เนื่องจากระบบยังไม่มีไฟล์แม่แบบหรือโลโก้ '
              'กรุณาแจ้งผู้ดูแลระบบ และใช้ไฟล์ PDF ระหว่างนี้', 'warning')
        return redirect(url_for('staff.show_seminar_info_each_person', record_id=record_id,
                                bulk_ids=request.args.get('bulk_ids')))
    bulk_ids = [int(value) for value in request.args.get('bulk_ids', '').split(',') if value.strip().isdigit()]
    attendees = []
    if bulk_ids:
        queried_attendees = StaffSeminarAttend.query.filter(
            StaffSeminarAttend.id.in_(bulk_ids),
            StaffSeminarAttend.seminar_id == attend.seminar_id,
        ).all()
        attendee_map = {item.id: item for item in queried_attendees}
        attendees = [attendee_map[item_id] for item_id in bulk_ids if item_id in attendee_map]
    if not attendees:
        attendees = [attend]
    attendee_names = [str(item.staff.personal_info) for item in attendees]

    def local_datetime(value):
        if not value:
            return None
        return tz.localize(value) if value.tzinfo is None else value.astimezone(tz)

    start_date = local_datetime(attend.start_datetime)
    end_date = local_datetime(attend.end_datetime)
    event_start = local_datetime(attend.seminar.start_datetime)
    event_end = local_datetime(attend.seminar.end_datetime)
    thai_months = ['มกราคม', 'กุมภาพันธ์', 'มีนาคม', 'เมษายน', 'พฤษภาคม', 'มิถุนายน',
                   'กรกฎาคม', 'สิงหาคม', 'กันยายน', 'ตุลาคม', 'พฤศจิกายน', 'ธันวาคม']

    def thai_date(value):
        return f'{value.day} {thai_months[value.month - 1]} {value.year + 543}' if value else '-'

    org = attend.staff.personal_info.org
    org_name = org.parent.name if org and org.parent else (org.name if org else 'คณะเทคนิคการแพทย์')
    def money(value):
        return f'{value:,.2f}' if value else '-'

    def time_text(value):
        return value.strftime('%H:%M') if value else ''

    cost_items = []
    for label, amount in (
        ('ค่าลงทะเบียน', attend.registration_fee), ('ค่าที่พัก', attend.accommodation_cost),
        ('ค่าน้ำมัน', attend.fuel_cost), ('ค่ารถไฟ', attend.train_ticket_cost),
        ('ค่าแท็กซี่', attend.taxi_cost), ('ค่าตั๋วเครื่องบิน', attend.flight_ticket_cost),
        ('ค่าธรรมเนียมการโอน', attend.transaction_fee),
    ):
        if amount:
            cost_items.append(f'{label} {amount:,.2f} บาท')
    if attend.budget:
        total_budget = attend.budget * len(attendee_names)
        cost_items.append(
            f'จำนวน {len(attendee_names)} คน รวมทั้งสิ้น {total_budget:,.2f} บาท'
            if len(attendee_names) > 1 else f'รวมทั้งสิ้น {attend.budget:,.2f} บาท'
        )
    if attend.deduct_transfer:
        _, fiscal_end = get_fiscal_date(attend.start_datetime)
        cost_items.append(f'ใช้วิธีการตัดโอนเงินรายได้คณะฯ ประจำปีงบประมาณ {fiscal_end.year + 543}')
    costs_text = ' '.join(cost_items) if cost_items else ''
    objective_names = ', '.join(attend.objective_list) or '-'
    mission_names = ', '.join(attend.mission_list) or '-'
    is_idp_objective = any('IDP' in objective.objective for objective in attend.objectives)
    idp_value = ''
    if is_idp_objective and attend.budget:
        yearly_budget = get_seminar_yearly_budget(attend.staff_account_id, attend.start_datetime)
        idp_value = (
            f'วงเงิน {yearly_budget.budget:,.2f} บาท '
            f'ยอดที่ใช้ (รวมครั้งนี้) {yearly_budget.total_used:,.2f} บาท '
            f'คงเหลือ {yearly_budget.remaining:,.2f} บาท'
        )
    idp_items_text = ', '.join(item.plan for item in attend.idp_items) \
        if is_idp_objective and attend.idp_items else ''
    topic_type = attend.seminar.topic_type or 'กิจกรรม'
    online_text = 'เข้าร่วมผ่านช่องทางออนไลน์' if attend.attend_online else ''
    start_time = time_text(start_date)
    end_time = time_text(end_date)
    signature_names = ' '.join(f'{idx}) {name}' for idx, name in enumerate(attendee_names, 1)) \
        if len(attendee_names) > 1 else (attendee_names[0] if attendee_names else '-')
    signer = attend.lower_level_approver if attend.lower_level_approver else None
    signer_name = signer.fullname_with_full_position if signer else ''
    doc_approver = StaffSeminarDocumentApprover.query.filter_by(seminar_attend=attend).first()
    signer_position = doc_approver.position.position if doc_approver and doc_approver.position else ''
    _, END_FISCAL_DATE = get_fiscal_date(attend.start_datetime)
    fiscal_year = END_FISCAL_DATE.year + 543
    is_deduct_transfer = '' if not attend.deduct_transfer else f'ใช้วิธีการตัดโอนเงินรายได้คณะฯ ประจำปีงบประมาณ {fiscal_year}'

    replacements = {
        '{{ org_name }}': org_name,
        '{{ seminar_attend.seminar.topic_type }}': topic_type,
        '{{ proposer_list_text }}': signature_names,
        '{{ seminar_attend.seminar.organize_by }}': attend.seminar.organize_by or '-',
        '{{ seminar_attend.seminar.topic }}': attend.seminar.topic or '-',
        '{{ seminar_start_date_thai }}': thai_date(start_date),
        '{{ seminar_attend.start_datetime|localtime }}': start_time,
        '{{ seminar_end_date_thai }}': thai_date(end_date),
        '{{ seminar_attend.end_datetime|localtime  }}': end_time,
        '{{ seminar_attend.seminar.location }}': attend.seminar.location or '-',
        '{{ attend_online }}': online_text,
        '{{ registration_fee }}': money(attend.registration_fee),
        '{{ transaction_fee }}': f'ค่าธรรมเนียมการโอนเงิน(ถ้ามี) {money(attend.transaction_fee)} บาท' if attend.transaction_fee else '',
        '{{ accommodation_cost }}': f'ค่าที่พัก {money(attend.accommodation_cost)} บาท' if attend.accommodation_cost else '',
        '{{ flight_ticket_cost }}': f'ค่าตั๋วเครื่องบิน {money(attend.flight_ticket_cost)} บาท' if attend.flight_ticket_cost else '',
        '{{ train_ticket_cost }}': f'ค่ารถไฟ {money(attend.train_ticket_cost)} บาท' if attend.train_ticket_cost else '',
        '{{ taxi_cost }}': f'ค่าแท็กซี่ {money(attend.taxi_cost)} บาท' if attend.taxi_cost else '',
        '{{ fuel_cost }}': f'ค่าน้ำมัน {money(attend.fuel_cost)} บาท' if attend.fuel_cost else '',
        '{{ pdf_budget_text }}': f' {costs_text}',
        '{{ is_deduct_transfer }}': f' {is_deduct_transfer}' if is_deduct_transfer else '',
        '{{ seminar_attend.objective_list|join(", ") }}': objective_names,
        '{{ idp_pre_item }}': ': ' if idp_items_text else '',
        '{{ idp_item }}': idp_items_text,
        '{{ idp_value }}': idp_value,
        '{{ seminar_attend.mission_list|join(", ") }}': mission_names,
        '{{ approver }}': signer_name,
        '{{ approver_position }}': signer_position,
    }

    # Replace placeholders within existing runs to preserve the template's
    # paragraph formatting, tabs, numbering, and spacing. Several template
    # placeholders are split across runs, so merge only paragraphs containing
    # placeholders and carry forward their paragraph-level formatting.
    document = Document(template_path)
    # Remove the template's floating logo paragraph first. Its old drawing
    # points at rId5 and can be clipped by Word when retained beside a new
    # inline image in the header table.
    for drawing in document._element.body.xpath('.//wp:anchor'):
        drawing.getparent().remove(drawing)
    # Build a stable five-column header from the same proportions used by the
    # PDF: centered seal, with right-aligned organization details beside it.
    header_paragraph = document.paragraphs[0]
    header_paragraph.text = ''
    for paragraph in document.paragraphs[1:3]:
        paragraph._element.getparent().remove(paragraph._element)
    header_table = document.add_table(rows=1, cols=5)
    header_table.autofit = False
    header_table.alignment = WD_TABLE_ALIGNMENT.CENTER
    # PDF widths are points; convert them to centimeters for Word.
    widths = [Cm(value * 0.0352777778) for value in (100, 92, 66, 212, 1)]
    for cell, width in zip(header_table.rows[0].cells, widths):
        cell.width = width
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
        for paragraph in cell.paragraphs:
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            paragraph.paragraph_format.space_after = 0
            paragraph.paragraph_format.space_before = 0
    header_table.rows[0].cells[2].paragraphs[0].add_run().add_picture(logo_path, width=Cm(2.0))
    org_paragraph = header_table.rows[0].cells[3].paragraphs[0]
    org_run = org_paragraph.add_run(f'{org_name}\nคณะเทคนิคการแพทย์ มหาวิทยาลัยมหิดล\nโทร. 02-441-4371')
    # Set every script font explicitly: table styles and theme fonts can
    # otherwise substitute a different font for Thai text.
    org_run.font.name = 'TH SarabunPSK'
    org_run.font.size = Pt(16)
    org_run.font.complex_script = True
    org_run.font.bold = False
    org_run.font.cs_bold = False
    run_properties = org_run._r.get_or_add_rPr()
    fonts = run_properties.get_or_add_rFonts()
    for script in ('ascii', 'hAnsi', 'eastAsia', 'cs'):
        fonts.set(qn(f'w:{script}'), 'TH SarabunPSK')
    for theme in ('asciiTheme', 'hAnsiTheme', 'eastAsiaTheme', 'cstheme'):
        fonts.attrib.pop(qn(f'w:{theme}'), None)
    complex_size = OxmlElement('w:szCs')
    complex_size.set(qn('w:val'), '32')
    run_properties.append(complex_size)
    org_paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    # Keep the header in the original first-paragraph position, ahead of the
    # memo metadata, and remove the now-empty placeholder paragraph.
    header_paragraph._p.addnext(header_table._tbl)
    header_paragraph._element.getparent().remove(header_paragraph._element)
    for paragraph in document.paragraphs:
        original_text = paragraph.text
        if not any(token in original_text for token in replacements):
            continue
        rendered_text = original_text
        for token, value in replacements.items():
            rendered_text = rendered_text.replace(token, str(value or ''))
        if paragraph.runs:
            paragraph.runs[0].text = rendered_text
            for run in paragraph.runs[1:]:
                run.text = ''
    # Replace each existing footer-slot paragraph's full text while retaining
    # the paragraph formatting and the first run's character formatting.
    for paragraph in document.paragraphs:
        if 'จึงเรียนมาเพื่อโปรดพิจารณาอนุมัติ' in paragraph.text:
            paragraph.paragraph_format.keep_with_next = True
    if document.paragraphs:
        document.paragraphs[-2].paragraph_format.keep_with_next = True
    output = BytesIO()
    document.save(output)
    output.seek(0)
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        as_attachment=True,
        download_name=f'seminar-request-{record_id}.docx',
    )


@staff.route('/seminar/edit-seminar/<int:seminar_id>', methods=['GET', 'POST'])
@login_required
def edit_seminar_info(seminar_id):
    seminar = StaffSeminar.query.get(seminar_id)
    if request.method == 'POST':
        form = request.form
        start_datetime = datetime.strptime(form.get('start_datetime'), '%d/%m/%Y %H:%M')
        end_datetime = datetime.strptime(form.get('end_datetime'), '%d/%m/%Y %H:%M')
        seminar.start_datetime = tz.localize(start_datetime)
        seminar.end_datetime = tz.localize(end_datetime)
        seminar.topic_type = form.get('topic_type')
        seminar.topic = form.get('topic')
        seminar.organize_by = form.get('organize_by')
        seminar.location = form.get('location')
        seminar.country = form.get('country')
        seminar.is_online = True if form.getlist("online") else False
        db.session.add(seminar)
        db.session.commit()
        flash('การแก้ไขถูกบันทึกเรียบร้อย', 'success')
        return redirect(url_for('staff.seminar_records'))

    return render_template('staff/seminar_edit_seminar_info.html', seminar=seminar)


@staff.route('/seminar/cancel-seminar/<int:seminar_id>', methods=['GET', 'POST'])
@login_required
def cancel_seminar(seminar_id):
    seminar = StaffSeminar.query.get(seminar_id)
    attends = StaffSeminarAttend.query.filter_by(seminar_id=seminar_id).all()
    if attends:
        flash('ไม่สามารถลบกิจกรรมนี้ได้ เนื่องจากมีข้อมูลผู้เข้าร่วมอยู่ในกิจกรรม จำเป็นต้องลบข้อมูลผู้เข้าร่วมก่อน',
              'danger')
    else:
        seminar.cancelled_at = tz.localize(datetime.today())
        db.session.add(seminar)
        db.session.commit()
        flash('ลบกิจกรรมเรียบร้อยแล้ว', 'success')
    return redirect(url_for('staff.seminar_records'))


@staff.route('/seminar/attends-each-person', methods=['GET', 'POST'])
@login_required
def seminar_attends_each_person():
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    seminar_records = StaffSeminar.query.filter(StaffSeminar.cancelled_at == None,
                                        StaffSeminar.end_datetime >= START_FISCAL_DATE - timedelta(days=60),
                                        StaffSeminar.start_datetime <= END_FISCAL_DATE + timedelta(days=60)).all()
    # for seminars in seminar_query:
        # if seminars.upload_file_url:
        #     upload_file = drive.CreateFile({'id': seminars.upload_file_url})
        #     upload_file.FetchMetadata()
        #     seminars.upload_file_url = upload_file.get('embedLink')
        # else:
        #     seminars.upload_file_url = None
        # seminar_records.append(seminars)
    approver = StaffLeaveApprover.query.filter_by(approver_account_id=current_user.id).first()

    START_FISCAL_DATE, _ = get_fiscal_date(datetime.today())
    yearly_budget = get_seminar_yearly_budget(current_user.id, START_FISCAL_DATE)
    return render_template('staff/seminar_records_each_person.html',
                           seminar_records=seminar_records, approver=approver, yearly_budget=yearly_budget,
                           secretary_permission=secretary_permission)


@staff.route('/seminar/attends-each-person/details/<int:staff_account_id>', methods=['GET', 'POST'])
@login_required
def seminar_attends_each_person_details(staff_account_id):
    account = StaffAccount.query.filter_by(id=staff_account_id).first()
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    attends = StaffSeminarAttend.query.filter_by(staff_account_id=staff_account_id).join(
        StaffSeminar, StaffSeminarAttend.seminar_id == StaffSeminar.id
    ).filter(
        StaffSeminar.cancelled_at == None,
        func.date(func.coalesce(StaffSeminarAttend.end_datetime, StaffSeminarAttend.start_datetime)) >= START_FISCAL_DATE.date(),
        func.date(StaffSeminarAttend.start_datetime) <= END_FISCAL_DATE.date()
    ).all()
    current_fee = 0
    for a in attends:
        if a.budget:
            current_fee += a.budget
    attends_query = StaffSeminarAttend.query.filter_by(staff_account_id=staff_account_id).all()
    total_fee = 0
    for attend in attends_query:
        if attend.budget:
            total_fee += attend.budget
    selected_dates = None
    if request.method == 'POST':
        form = request.form
        selected_dates = request.form.get('dates', None)
        start_dt, end_dt = form.get('dates').split(' - ')
        start_date = datetime.strptime(start_dt, '%d/%m/%Y').date()
        end_date = datetime.strptime(end_dt, '%d/%m/%Y').date()
        attends_query = StaffSeminarAttend.query.filter_by(staff_account_id=staff_account_id).filter(
            func.date(StaffSeminarAttend.end_datetime) >= start_date,
            func.date(StaffSeminarAttend.start_datetime) <= end_date
        )
        total_fee = 0
        for attend in attends_query:
            if attend.budget:
                total_fee += attend.budget
    return render_template('staff/seminar_records_each_person_details.html', attends_query=attends_query,
                           current_fee=current_fee, total_fee=total_fee, account=account, selected_dates=selected_dates)


@staff.route('/seminar/attends-each-person/current-attends/<int:staff_account_id>')
@login_required
def current_seminar_attends(staff_account_id):
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    attends = StaffSeminarAttend.query.filter_by(staff_account_id=staff_account_id).join(
        StaffSeminar, StaffSeminarAttend.seminar_id == StaffSeminar.id
    ).filter(
        StaffSeminar.cancelled_at == None,
        func.date(func.coalesce(StaffSeminarAttend.end_datetime, StaffSeminarAttend.start_datetime)) >= START_FISCAL_DATE.date(),
        func.date(StaffSeminarAttend.start_datetime) <= END_FISCAL_DATE.date()
    ).all()
    total_fee = 0
    for a in attends:
        if a.budget:
            total_fee += a.budget
    return render_template('staff/seminar_current_attends.html', attends=attends, total_fee=total_fee)


@staff.route('/seminar/attend/search-result', methods=['GET', 'POST'])
@login_required
def seminar_attend_search_result():
    budget = 0
    distinct_topic_types = db.session.query(StaffSeminar.topic_type) \
        .filter(StaffSeminar.topic_type.isnot(None), StaffSeminar.topic_type != '') \
        .distinct().all()
    distinct_role = db.session.query(StaffSeminarAttend.role) \
        .filter(StaffSeminarAttend.role.isnot(None), StaffSeminarAttend.role != '') \
        .distinct().all()
    distinct_org = db.session.query(Org.name).distinct().order_by(Org.id).all()
    distinct_objective = db.session.query(StaffSeminarObjective.objective).distinct().all()
    START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
    seminar_attend_records = StaffSeminarAttend.query \
        .filter(func.date(func.coalesce(StaffSeminarAttend.end_datetime,
                                        StaffSeminarAttend.start_datetime)) >= START_FISCAL_DATE.date(),
                func.date(StaffSeminarAttend.start_datetime) <= END_FISCAL_DATE) \
        .order_by(StaffSeminarAttend.start_datetime.desc())
    selected_dates = "{} - {}".format(
        START_FISCAL_DATE.strftime('%d/%m/%Y'),
        END_FISCAL_DATE.strftime('%d/%m/%Y')
    )

    if request.method == 'POST' or request.args.get('staff') or request.args.get('dates'):
        form = request.form if request.method == 'POST' else request.args
        selected_dates = form.get('dates') or selected_dates
        start_d, end_d = selected_dates.split(' - ')
        start = datetime.strptime(start_d, '%d/%m/%Y')
        end = datetime.strptime(end_d, '%d/%m/%Y')
        personal_info_id = form.get('staff')
        staff_account = StaffAccount.query.filter_by(personal_id=personal_info_id).first()
        org = form.get('org')
        topic_type = form.get('topic_type')
        role = form.get('role')
        objective = form.get('objective')
        query = StaffSeminarAttend.query

        if start:
            query = query.filter(
                and_(
                    func.date(func.coalesce(StaffSeminarAttend.end_datetime,
                                            StaffSeminarAttend.start_datetime)) >= start.date(),
                    func.date(StaffSeminarAttend.start_datetime) <= end.date()
                )
            )

        if org:
            selected_org = Org.query.filter(Org.name == org).first()
            org_ids = get_org_and_children_ids(selected_org)
            query = query.join(StaffSeminarAttend.staff).join(StaffAccount.personal_info) \
                    .join(StaffPersonalInfo.org).filter(StaffPersonalInfo.org_id.in_(org_ids))

        if personal_info_id:
            query = query.filter(StaffSeminarAttend.staff == staff_account)

        if role:
            query = query.filter(StaffSeminarAttend.role == role)

        if topic_type:
            query = query.filter(StaffSeminarAttend.seminar.has(StaffSeminar.topic_type == topic_type))

        if objective:
            query = query.join(StaffSeminarAttend.objectives).filter(StaffSeminarObjective.objective == objective)

        query = query.order_by(StaffSeminarAttend.start_datetime.asc())
        seminar_attend_records = query.all()

        for s in seminar_attend_records:
            if s.budget:
                budget += s.budget
        selected_staff = db.session.get(StaffPersonalInfo, personal_info_id) if personal_info_id else None
        return render_template('staff/seminar_attend_search_result.html', seminar_attend_records=seminar_attend_records,
                               budget=budget, selected_dates=selected_dates,
                               personal_info_id=personal_info_id,
                               selected_staff_id=personal_info_id,
                               selected_staff_name=selected_staff.fullname if selected_staff else "",
                               selected_topic_type=topic_type or '', selected_role=role or '',
                               selected_objective=objective or '',
                               distinct_topic_types=distinct_topic_types, distinct_role=distinct_role,
                               distinct_org=distinct_org, selected_org=org, distinct_objective=distinct_objective)
    return render_template('staff/seminar_attend_search_result.html', seminar_attend_records=seminar_attend_records,
                           budget=budget, distinct_topic_types=distinct_topic_types, distinct_role=distinct_role,
                           distinct_org=distinct_org, distinct_objective=distinct_objective, selected_dates=selected_dates,
                           selected_topic_type='', selected_role='', selected_objective='')


@staff.route('/seminar/yearly-budgets', methods=['GET'])
@hr_permission.require()
def seminar_yearly_budgets():
    current_fiscal_year = convert_to_fiscal_year(date.today())
    fiscal_year = request.args.get('fiscal_year', type=int) or current_fiscal_year
    selected_org_id = request.args.get('org', type=int)
    selected_staff_id = request.args.get('staff', type=int)

    available_budget_years = [row[0] for row in db.session.query(SeminarYearlyBudget.year)
                              .distinct().order_by(SeminarYearlyBudget.year.desc()).all()]
    fiscal_year_options = sorted(
        {current_fiscal_year, *(budget_year + 1 for budget_year in available_budget_years)},
        reverse=True,
    )

    query = SeminarYearlyBudget.query.join(SeminarYearlyBudget.staff) \
        .join(StaffAccount.personal_info).outerjoin(StaffPersonalInfo.org) \
        .filter(SeminarYearlyBudget.year == fiscal_year - 1)
    orgs = Org.query.order_by(Org.name).all()
    selected_staff = StaffPersonalInfo.query.get(selected_staff_id) if selected_staff_id else None
    if selected_org_id:
        selected_org = Org.query.get(selected_org_id)
        if selected_org:
            query = query.filter(StaffPersonalInfo.org_id.in_(get_org_and_children_ids(selected_org)))
        else:
            selected_org_id = None
    if selected_staff_id:
        query = query.filter(StaffPersonalInfo.id == selected_staff_id)

    budget_records = query.order_by(Org.name, StaffPersonalInfo.th_firstname,
                                   StaffPersonalInfo.en_firstname).all()
    seminar_search_dates = '{} - {}'.format(
        datetime(fiscal_year - 1, 10, 1).strftime('%d/%m/%Y'),
        datetime(fiscal_year, 9, 30).strftime('%d/%m/%Y'),
    )
    return render_template(
        'staff/seminar_yearly_budgets.html',
        budget_records=budget_records,
        orgs=orgs,
        selected_org_id=selected_org_id,
        selected_staff_id=selected_staff_id,
        selected_staff=selected_staff,
        fiscal_year=fiscal_year,
        fiscal_year_options=fiscal_year_options,
        seminar_search_dates=seminar_search_dates,
    )


@staff.route('/seminar/yearly-budgets/recalculate<fiscal_year>/<staff_account_id>', methods=['GET'])
@hr_permission.require()
def recalculate_seminar_budget(fiscal_year, staff_account_id):
    start_fiscal_date, end_fiscal_date = get_start_end_date_for_fiscal_year(int(fiscal_year))
    get_seminar_yearly_budget(staff_account_id, start_fiscal_date)
    staff = StaffAccount.query.get(staff_account_id)
    flash('update วงเงินอบรมปีงบประมาณ {} ของ {} เรียบร้อยแล้ว'.format(int(fiscal_year), staff.personal_info), 'success')
    return redirect(url_for('staff.seminar_yearly_budgets'))


@staff.route('/seminar/yearly-budgets/recalculate-all', methods=['POST'])
@hr_permission.require()
def recalculate_all_seminar_budgets():
    fiscal_year = request.form.get('fiscal_year', type=int)
    current_fiscal_year = convert_to_fiscal_year(date.today())
    if not fiscal_year or fiscal_year < 1900 or fiscal_year > current_fiscal_year + 1:
        flash('ไม่พบปีงบประมาณที่ต้องการคำนวณ', 'warning')
        return redirect(url_for('staff.seminar_yearly_budgets'))

    start_fiscal_date, _ = get_start_end_date_for_fiscal_year(fiscal_year)
    active_staff_accounts = StaffAccount.query.join(
        StaffPersonalInfo,
        StaffAccount.personal_id == StaffPersonalInfo.id,
    ).filter(
        StaffPersonalInfo.retirement_date.is_(None),
        StaffPersonalInfo.resignation_date.is_(None),
        or_(StaffPersonalInfo.retired.is_(False), StaffPersonalInfo.retired.is_(None)),
    ).all()

    try:
        for staff_account in active_staff_accounts:
            get_seminar_yearly_budget(
                staff_account.id,
                start_fiscal_date,
                commit=False,
            )
        db.session.commit()
        flash(
            'คำนวณวงเงินอบรมปีงบประมาณ {} ของบุคลากรทั้งหมด {} คนเรียบร้อยแล้ว'.format(
                fiscal_year, len(active_staff_accounts)
            ),
            'success',
        )
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Failed to recalculate seminar yearly budgets for all staff')
        flash('คำนวณวงเงินไม่สำเร็จ กรุณาลองใหม่อีกครั้ง', 'danger')

    redirect_filters = {'fiscal_year': fiscal_year}
    org_id = request.form.get('org')
    staff_id = request.form.get('staff')
    if org_id:
        redirect_filters['org'] = org_id
    if staff_id:
        redirect_filters['staff'] = staff_id
    return redirect(url_for('staff.seminar_yearly_budgets', **redirect_filters))


@staff.route('/api/time-report')
@login_required
def send_time_report_data():
    cal_start = request.args.get('start')
    cal_end = request.args.get('end')
    if cal_start:
        cal_start = parser.isoparse(cal_start)
    if cal_end:
        cal_end = parser.isoparse(cal_end)
    rows = _daily_work_login_rows(
        StaffWorkLogin.query
        .filter(func.timezone('Asia/Bangkok', StaffWorkLogin.start_datetime).between(cal_start, cal_end))
        .filter_by(staff=current_user)
        .all()
    )
    records = []
    office_start_time = datetime.strptime('09:00', '%H:%M').time()
    for row in rows:
        start_dt = parser.isoparse(row['start']) if row['start'] else None
        end_dt = parser.isoparse(row['end']) if row['end'] else None
        hours_is_negative = False
        worked_hours_display = None
        worked_hours = _calculate_work_hours(start_dt, end_dt)
        half_day_period = _approved_half_day_leave_period(current_user, row['date'])
        required_hours = 3.5 if half_day_period else 8.0
        if worked_hours is not None:
            worked_hours_display = f'{worked_hours:.1f} hrs.'
            hours_is_negative = bool(
                start_dt and end_dt and worked_hours < required_hours
            )

        is_late = bool(
            start_dt
            and start_dt.time() > office_start_time
            and half_day_period != 'morning'
        )
        text_color, bg_color, border_color, class_names = _work_login_event_style(
            is_late, hours_is_negative, bool(row['end'])
        )
        records.append({
            'id': f"{row['staff_id']}-{row['date'].isoformat()}",
            'start': row['start'],
            'end': row['end'],
            'title': u'{}'.format(current_user.personal_info.th_firstname),
            'backgroundColor': bg_color,
            'borderColor': border_color,
            'textColor': text_color,
            'worked_hours_display': worked_hours_display,
            'worked_hours': worked_hours,
            'required_hours': required_hours,
            'hours_is_negative': hours_is_negative,
            'is_late': is_late,
            'approved_checkin': row['approved_checkin'],
            'approved_checkout': row['approved_checkout'],
            'has_approved_correction': row['has_approved_correction'],
            'className': class_names,
            'type': 'login'
        })
    return jsonify(records)


@staff.route('/api/time-report/requests')
@login_required
def send_time_report_requests():
    query = StaffRequestWorkLogin.query.filter_by(
        staff_account_id=current_user.id, approved_at=None,
    )
    cal_start = request.args.get('start')
    cal_end = request.args.get('end')
    try:
        if cal_start:
            query = query.filter(StaffRequestWorkLogin.work_datetime >= parser.isoparse(cal_start))
        if cal_end:
            query = query.filter(StaffRequestWorkLogin.work_datetime < parser.isoparse(cal_end))
    except (ValueError, TypeError):
        abort(400, description='Invalid calendar date range')
    events = []
    for record in query.all():
        if not record.work_datetime:
            continue
        if record.revoked_approved_at:
            status, color = 'เพิกถอนโดย HR', '#6b7280'
        elif record.cancelled_at:
            status, color = 'ยกเลิก/ไม่อนุมัติ', '#b91c1c'
        else:
            status, color = 'รออนุมัติ', '#92400e'
        request_type = 'เข้างาน' if record.is_checkin else 'ออกงาน'
        events.append({
            'id': f'checkin-request-{record.id}',
            'start': _to_bangkok(record.work_datetime).isoformat(),
            'allDay': False,
            'title': f'คำขอ{request_type} · {status}',
            'type': 'checkin_request',
            'backgroundColor': color,
            'borderColor': color,
            'textColor': '#ffffff',
            'url': url_for('staff.approved_for_clockin_clockout', request_id=record.id),
        })
    return jsonify(events)


@staff.route('/api/time-report/quota')
@login_required
def send_time_report_quota():
    return jsonify(_build_login_quota_summary(current_user.personal_info))


@staff.route('/api/time-report/records')
@login_required
def send_time_report_records():
    draw = request.args.get('draw', 0, type=int)
    start = max(request.args.get('start', 0, type=int), 0)
    length = min(max(request.args.get('length', 25, type=int), 1), 100)

    query = StaffWorkLogin.query.filter(StaffWorkLogin.staff_id == current_user.id)
    records_total = query.count()

    search_value = (request.args.get('search[value]') or '').strip()
    if search_value:
        search_pattern = f'%{search_value}%'
        query = query.filter(or_(
            StaffWorkLogin.record_source.ilike(search_pattern),
            StaffWorkLogin.note.ilike(search_pattern),
        ))

    records_filtered = query.count()
    order_columns = {
        0: StaffWorkLogin.id,
        1: StaffWorkLogin.start_datetime,
        2: StaffWorkLogin.end_datetime,
        3: StaffWorkLogin.record_source,
        4: StaffWorkLogin.note,
    }
    order_index = request.args.get('order[0][column]', 1, type=int)
    order_column = order_columns.get(order_index, StaffWorkLogin.start_datetime)
    order_direction = request.args.get('order[0][dir]', 'desc')
    if order_direction == 'asc':
        query = query.order_by(order_column.asc(), StaffWorkLogin.id.asc())
    else:
        query = query.order_by(order_column.desc(), StaffWorkLogin.id.desc())

    def isoformat(value):
        return _to_bangkok(value).isoformat() if value else None

    data = []
    for record in query.offset(start).limit(length).all():
        checkout_datetime = record.end_datetime
        if checkout_datetime is None and (
            record.correction_type == 'checkout'
            or (record.record_source == 'scan' and (record.num_scans or 0) > 1)
        ):
            checkout_datetime = record.start_datetime

        data.append({
            'id': record.id,
            'checkin': isoformat(record.start_datetime),
            'checkout': isoformat(checkout_datetime),
            'record_source': record.record_source or '',
            'note': record.note or '',
        })

    return jsonify({
        'draw': draw,
        'recordsTotal': records_total,
        'recordsFiltered': records_filtered,
        'data': data,
    })


@staff.route('/api/for-hr/login-report/quota/<int:staff_id>')
@hr_permission.require()
@login_required
def get_hr_login_quota_summary(staff_id):
    staff_personal_info = StaffPersonalInfo.query.get_or_404(staff_id)
    if (
        staff_personal_info.retired
        or staff_personal_info.retirement_date
        or staff_personal_info.resignation_date
        or staff_personal_info.staff_account is None
    ):
        abort(404)

    quota = _build_login_quota_summary(staff_personal_info)
    quota.update({
        'staff_id': staff_personal_info.id,
        'staff_name': staff_personal_info.fullname,
        'staff_image_url': staff_personal_info.image_url or '',
        'employment_type': (
            staff_personal_info.employment.title
            if staff_personal_info.employment else 'ไม่ระบุ'
        ),
    })
    return jsonify(quota)


@staff.route('/time-report/reminder-settings', methods=['POST'])
@login_required
def save_checkin_reminder_settings():
    enabled = request.form.get('enabled') == 'on'
    modes = request.form.getlist('reminder_modes')
    weekdays = request.form.getlist('weekdays')
    if (any(mode not in {'system', 'average'} for mode in modes)
            or any(day not in {'0', '1', '2', '3', '4', '5', '6'} for day in weekdays)
            or (enabled and (not weekdays or not modes))):
        abort(400)
    setting = StaffCheckinReminderSetting.query.filter_by(staff_id=current_user.id).first()
    if setting is None:
        setting = StaffCheckinReminderSetting(staff_id=current_user.id)
        db.session.add(setting)
    setting.enabled = enabled
    setting.system_reminder = 'system' in modes
    setting.average_reminder = 'average' in modes
    if setting.reminder_time is None:
        setting.reminder_time = time(8, 29)
    setting.weekdays = ','.join(sorted(set(weekdays)))
    db.session.commit()
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'status': 'success', 'message': 'บันทึกการตั้งค่าแจ้งเตือนแล้ว'})
    flash('บันทึกการตั้งค่าแจ้งเตือนแล้ว', 'success')
    return redirect(url_for('staff.show_time_report'))


@staff.route('/time-report/reminder-settings/content', methods=['GET'])
@login_required
def load_checkin_reminder_settings_content():
    from .reminder_times import calculate_reminder_time

    today = datetime.now(tz).date()
    setting = StaffCheckinReminderSetting.query.filter_by(staff_id=current_user.id).first()
    if setting and setting.calculated_for == today:
        calculation = {
            'sample_days': setting.sample_days,
            'average_checkin_time': setting.average_checkin_time,
            'reminder_time': setting.reminder_time,
        }
    else:
        start = tz.localize(datetime.combine(today - timedelta(days=56), time.min))
        end = tz.localize(datetime.combine(today, time.min))
        records = StaffWorkLogin.query.filter(
            StaffWorkLogin.staff_id == current_user.id,
            StaffWorkLogin.start_datetime >= start,
            StaffWorkLogin.start_datetime < end,
        ).all()
        calculation = calculate_reminder_time(records, today)
        if setting:
            setting.sample_days = calculation['sample_days']
            setting.average_checkin_time = calculation['average_checkin_time']
            setting.reminder_time = calculation['reminder_time']
            setting.calculated_for = today
            db.session.add(setting)
            db.session.commit()

    return render_template(
        'staff/_checkin_reminder_settings_content.html',
        reminder=setting,
        reminder_calculation=calculation,
        calculation_date=today,
    )


@staff.route('/time-report/report')
@login_required
def show_time_report():
    pending_clockin_requests = StaffRequestWorkLogin.query.filter_by(
        staff_account_id=current_user.id,
        approved_at=None,
        cancelled_at=None,
    ).order_by(StaffRequestWorkLogin.work_datetime.asc()).all()
    recent_clockin_requests = StaffRequestWorkLogin.query.filter_by(
        staff_account_id=current_user.id,
    ).order_by(StaffRequestWorkLogin.requested_at.desc()).limit(10).all()
    return render_template('staff/time_report.html',
                           logins=current_user.work_logins.order_by(StaffWorkLogin.start_datetime.desc()),
                           pending_clockin_requests=pending_clockin_requests,
                           recent_clockin_requests=recent_clockin_requests)


@staff.route('/time-report/records')
@login_required
def show_time_report_records():
    return render_template('staff/time_report_records.html')


def _active_staff_filters():
    return (
        StaffPersonalInfo.retirement_date.is_(None),
        StaffPersonalInfo.resignation_date.is_(None),
        or_(StaffPersonalInfo.retired == False, StaffPersonalInfo.retired.is_(None)),
    )


@staff.route('/for-hr/staff-info')
@hr_permission.require()
@login_required
def staff_index():
    return render_template('staff/staff_index.html')


@staff.route('/for-hr/staff-info/sync-faculty-directory', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def sync_faculty_directory():
    active_org_ids = {
        org_id for (org_id,) in StaffPersonalInfo.query.with_entities(StaffPersonalInfo.org_id)
        .filter(*_active_staff_filters())
        .distinct()
        .all()
        if org_id is not None
    }
    parent_by_id = dict(Org.query.with_entities(Org.id, Org.parent_id).all())
    selectable_org_ids = organization_ids_with_ancestors(active_org_ids, parent_by_id)
    organizations = (
        Org.query.filter(Org.id.in_(selectable_org_ids)).order_by(Org.name.asc()).all()
        if selectable_org_ids else []
    )
    organization_options = organizations_in_hierarchy(organizations)
    if request.method == 'POST':
        org_id = request.form.get('org_id', type=int)
        uploaded = request.files.get('html_file')
        org = Org.query.filter(Org.id == org_id, Org.id.in_(selectable_org_ids)).first()
        if not org:
            flash('กรุณาเลือกหน่วยงานที่ถูกต้อง', 'danger')
            return render_template(
                'staff/sync_faculty_directory.html',
                organization_options=organization_options,
            )
        if not uploaded or not uploaded.filename:
            flash('กรุณาเลือกไฟล์ HTML ที่บันทึกจากเว็บไซต์คณะ', 'danger')
            return render_template(
                'staff/sync_faculty_directory.html',
                organization_options=organization_options,
            )

        import tempfile
        with tempfile.NamedTemporaryFile(suffix='.html') as saved:
            uploaded.save(saved.name)
            page = parse_saved_page(saved.name, source_url=org.directory_url or uploaded.filename)

        organization_ids = [org.id]
        pending_organization_ids = [child.id for child in org.children]
        while pending_organization_ids:
            organization_id = pending_organization_ids.pop()
            if organization_id in organization_ids:
                continue
            organization_ids.append(organization_id)
            child_org = Org.query.get(organization_id)
            if child_org:
                pending_organization_ids.extend(child.id for child in child_org.children)

        staff_by_email = {
            email_local_part(account.email): account.personal_info
            for account in StaffAccount.query.join(StaffAccount.personal_info)
            if account.email and account.personal_info
            and account.personal_info.org_id in organization_ids
        }
        matched = updated = position_updated = position_level_updated = academic_updated = 0
        unmatched = []
        for employee in page['employees']:
            email = email_local_part(employee.get('email'))
            person = staff_by_email.get(email)
            if not person:
                unmatched.append(employee.get('email') or employee.get('name'))
                continue
            matched += 1
            person.telephone = employee.get('phone') or person.telephone
            # A missing image means the parser could not resolve a usable
            # photo from the source page. Preserve an existing avatar rather
            # than replacing it with null or an empty value.
            parsed_image_url = (employee.get('image_url') or '').strip() or None
            if parsed_image_url:
                person.image_url = parsed_image_url
            parsed_position = (employee.get('position') or '').strip() or None
            parsed_position_level = (employee.get('position_level') or '').strip() or None
            if parsed_position:
                person.position = parsed_position
                position_updated += 1
            if parsed_position_level:
                person.position_level = parsed_position_level
                position_level_updated += 1
            updated += 1

            rank = employee.get('academic_rank') or academic_rank_from_name(employee.get('name'))
            if rank:
                academic_position = StaffAcademicPosition.query.filter(
                    StaffAcademicPosition.fullname_th == rank
                ).first()
                if academic_position:
                    current_record = (
                        StaffAcademicPositionRecord.query
                        .filter_by(personal_info_id=person.id)
                        .order_by(StaffAcademicPositionRecord.appointed_at.desc().nullslast())
                        .first()
                    )
                    if current_record:
                        current_record.position_id = academic_position.id
                    else:
                        db.session.add(StaffAcademicPositionRecord(
                            personal_info_id=person.id,
                            position_id=academic_position.id,
                            appointed_at=None,
                        ))
                    person.academic_staff = True
                    academic_updated += 1

        db.session.commit()
        flash(
            f'ซิงค์ข้อมูลสำเร็จ: พบ {len(page["employees"])} รายการ, จับคู่ได้ {matched}, '
            f'อัปเดตข้อมูล {updated}, ตำแหน่ง {position_updated}, '
            f'ระดับตำแหน่ง {position_level_updated}, ตำแหน่งวิชาการ {academic_updated}',
            'success',
        )
        if unmatched:
            flash('ไม่พบอีเมลในหน่วยงานที่เลือก: ' + ', '.join(unmatched), 'warning')
        return render_template(
            'staff/sync_faculty_directory.html',
            organization_options=organization_options,
            selected_org_id=org.id,
        )

    return render_template(
        'staff/sync_faculty_directory.html',
        organization_options=organization_options,
    )


@staff.route('/for-hr/staff-info/dashboard')
@hr_permission.require()
@login_required
def staff_info_dashboard():
    active_filters = _active_staff_filters()
    active_query = StaffPersonalInfo.query.filter(*active_filters)
    total_staff = active_query.count()
    academic_staff = active_query.filter(StaffPersonalInfo.academic_staff.is_(True)).count()
    non_academic_staff = total_staff - academic_staff

    organization_rows = (
        db.session.query(Org.name, func.count(StaffPersonalInfo.id))
        .select_from(StaffPersonalInfo)
        .outerjoin(Org, StaffPersonalInfo.org_id == Org.id)
        .filter(*active_filters)
        .group_by(Org.id, Org.name)
        .order_by(func.count(StaffPersonalInfo.id).desc(), Org.name.asc())
        .all()
    )
    employment_rows = (
        db.session.query(StaffEmployment.title, func.count(StaffPersonalInfo.id))
        .select_from(StaffPersonalInfo)
        .outerjoin(StaffEmployment, StaffPersonalInfo.employment_id == StaffEmployment.id)
        .filter(*active_filters)
        .group_by(StaffEmployment.id, StaffEmployment.title)
        .order_by(func.count(StaffPersonalInfo.id).desc(), StaffEmployment.title.asc())
        .all()
    )

    def build_distribution(rows):
        return [{
            'label': label or 'ไม่ระบุ',
            'count': int(count),
            'percentage': round((count / total_staff) * 100, 1) if total_staff else 0,
        } for label, count in rows]

    return render_template(
        'staff/partials/staff_info_dashboard.html',
        total_staff=total_staff,
        academic_staff=academic_staff,
        non_academic_staff=non_academic_staff,
        organizations=build_distribution(organization_rows),
        employment_types=build_distribution(employment_rows),
    )


@staff.route('/for-hr/staff-info/category/<string:category>')
@hr_permission.require()
@login_required
def staff_info_category(category):
    category_config = {
        'academic': {
            'title': 'สายวิชาการ',
            'filter': StaffPersonalInfo.academic_staff.is_(True),
            'icon': 'fa-graduation-cap',
        },
        'support': {
            'title': 'สายสนับสนุน',
            'filter': or_(
                StaffPersonalInfo.academic_staff.is_(False),
                StaffPersonalInfo.academic_staff.is_(None),
            ),
            'icon': 'fa-briefcase',
        },
    }
    selected_category = category_config.get(category)
    if selected_category is None:
        abort(404)

    employees = (
        StaffPersonalInfo.query
        .filter(*_active_staff_filters())
        .filter(selected_category['filter'])
        .order_by(
            StaffPersonalInfo.th_firstname.asc(),
            StaffPersonalInfo.th_lastname.asc(),
            StaffPersonalInfo.en_firstname.asc(),
        )
        .all()
    )
    return render_template(
        'staff/staff_info_category.html',
        category=category,
        category_title=selected_category['title'],
        category_icon=selected_category['icon'],
        employees=employees,
    )


@staff.route('/for-hr/staff-info/create', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def staff_create_info():
    if request.method == 'POST':
        form = request.form
        org_id = form.get('org_id', type=int)
        selected_org = Org.query.get(org_id) if org_id else None
        is_external_account = bool(selected_org and selected_org.is_external)
        getemail = form.get('email')
        for staff in StaffAccount.query.all():
            if staff.email == getemail:
                flash('มีบัญชีนี้อยู่ในระบบแล้ว', 'warning')
                departments = Org.query.order_by(Org.id.asc()).all()
                employments = StaffEmployment.query.all()
                return render_template('staff/staff_create_info.html', departments=departments, employments=employments)

        start_d = form.get('employed_date')
        start_date = datetime.strptime(start_d, '%d/%m/%Y').date()
        createstaff = StaffPersonalInfo(
            en_firstname=form.get('en_firstname'),
            en_lastname=form.get('en_lastname'),
            th_firstname=form.get('th_firstname'),
            th_title=form.get('th_title'),
            th_lastname=form.get('th_lastname'),
            position=form.get('position'),
            employed_date=start_date,
            finger_scan_id=form.get('finger_scan_id'),
            sap_id=form.get('sap_id'),
            employment_id=form.get('employment_id'),
            job_position_id=form.get('job_id'),
            org_id=form.get('org_id')
        )
        academic_staff = True if form.getlist("academic_staff") else False
        createstaff.academic_staff = academic_staff

        db.session.add(createstaff)
        db.session.commit()
        # create_email = StaffAccount(
        #     personal_id=createstaff.id,
        #     email=form.get('email'),
        #     password=form.get('password')
        # )
        create_email = StaffAccount(
            personal_id=createstaff.id,
            email=form.get('email'),
            external_email=((form.get('external_email') or '').strip().lower() or None)
        )
        db.session.add(create_email)
        db.session.commit()

        START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(datetime.today())
        missing_quota_types = []
        for type in StaffLeaveType.query.all():
            quota = StaffLeaveQuota.query.filter_by(employment_id=createstaff.employment_id,
                                                    leave_type_id=type.id).first()
            if not quota:
                missing_quota_types.append(type.type_)
                continue
            new_used_quota = StaffLeaveUsedQuota(
                leave_type_id=type.id,
                staff_account_id=create_email.id,
                fiscal_year=END_FISCAL_DATE.year,
                used_days=0,
                pending_days=0,
                quota_days=quota.first_year
            )
            db.session.add(new_used_quota)
            db.session.commit()

        if missing_quota_types:
            flash(
                'เพิ่มบุคลากรเรียบร้อย แต่ไม่พบ quota การลาสำหรับประเภท: {}'.format(', '.join(missing_quota_types)),
                'warning'
            )
        else:
            flash('เพิ่มบุคลากรเรียบร้อย และเพิ่มข้อมูล quota การลาให้กับพนักงานใหม่เรียบร้อย', 'success')

        if is_external_account:
            return redirect(url_for('staff.staff_edit_pwd', staff_id=create_email.id))

        staff = StaffPersonalInfo.query.get(createstaff.id)
        return render_template('staff/staff_show_info.html', staff=staff)
    departments = Org.query.order_by(Org.id.asc()).all()
    employments = StaffEmployment.query.all()
    jobs = StaffJobPosition.query.order_by(StaffJobPosition.id.asc()).all()
    return render_template('staff/staff_create_info.html', departments=departments, employments=employments, jobs=jobs)


@staff.route('/for-hr/staff-info/search-info', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def staff_search_info():
    if request.method == 'POST':
        staff_id = request.form.get('staffname')
        staff = StaffPersonalInfo.query.get(staff_id)
        emp_date = staff.employed_date
        resign_date = staff.resignation_date
        retired_date = staff.retirement_date
        employments = StaffEmployment.query.all()
        departments = Org.query.order_by(Org.id.asc()).all()
        jobs = StaffJobPosition.query.order_by(StaffJobPosition.id.asc()).all()
        staff_account = StaffAccount.query.filter_by(personal_id=staff_id).first()
        staff_resign = StaffResignation.query.filter_by(staff=staff_account).all()
        return render_template('staff/staff_edit_info.html', staff=staff, emp_date=emp_date, retired_date=retired_date,
                               resign_date=resign_date, employments=employments, departments=departments, jobs=jobs,
                               staff_resign=staff_resign)
    return render_template('staff/staff_find_name_to_edit.html')


@staff.route('/for-hr/staff-info/search-results')
@hr_permission.require()
@login_required
def staff_search_info_results():
    search_term = (request.args.get('q') or '').strip()
    if not search_term:
        return ''
    employees = []
    pattern = f'%{search_term}%'
    employees = (
        StaffPersonalInfo.query
        .outerjoin(StaffAccount, StaffPersonalInfo.id == StaffAccount.personal_id)
        .outerjoin(Org, StaffPersonalInfo.org_id == Org.id)
        .filter(or_(
            StaffPersonalInfo.th_firstname.ilike(pattern),
            StaffPersonalInfo.th_lastname.ilike(pattern),
            StaffPersonalInfo.en_firstname.ilike(pattern),
            StaffPersonalInfo.en_lastname.ilike(pattern),
            StaffAccount.email.ilike(pattern),
            Org.name.ilike(pattern),
        ))
        .order_by(StaffPersonalInfo.th_firstname.asc(), StaffPersonalInfo.en_firstname.asc())
        .limit(30)
        .all()
    )
    return render_template('staff/partials/staff_edit_search_results.html', employees=employees)


@staff.route('/for-hr/staff-info/edit-info/<int:staff_id>', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def staff_edit_info(staff_id):
    staff = StaffPersonalInfo.query.get_or_404(staff_id)
    if request.method == 'POST':
        form = request.form
        staff_account = StaffAccount.query.filter_by(personal_id=staff_id).first()
        if staff_account:
            staff_account.email = form.get('email')
            staff_account.external_email = ((form.get('external_email') or '').strip().lower() or None)
            db.session.add(staff_account)
        else:
            createstaff = StaffAccount(
                personal_id=staff_id,
                email=form.get('email'),
                external_email=((form.get('external_email') or '').strip().lower() or None)
            )
            db.session.add(createstaff)

        retired = True if form.getlist("retired") else False
        if form.getlist("rejoined"):
            create_resign = StaffResignation(
                staff_account_id=staff_account.id,
                hire_date=staff_account.personal_info.employed_date,
                resign_date=staff_account.personal_info.resignation_date,
            )
            db.session.add(create_resign)
            db.session.commit()
            retired = False

        start_d = form.get('employed_date')
        start_date = datetime.strptime(start_d, '%d/%m/%Y').date() if start_d else None
        resign_date = datetime.strptime(form.get('resignation_date'), '%d/%m/%Y').date() \
            if form.get('resignation_date') else None
        retired_date = datetime.strptime(form.get('retirement_date'), '%d/%m/%Y').date() \
            if form.get('retirement_date') else None
        staff.th_title = form.get('th_title') if form.get('th_title') != 'None' else ''
        staff.en_title = form.get('en_title') if form.get('th_title') != 'None' else ''
        staff.en_firstname = form.get('en_firstname')
        staff.en_lastname = form.get('en_lastname')
        staff.th_firstname = form.get('th_firstname')
        staff.th_lastname = form.get('th_lastname')
        staff.image_url = (form.get('image_url') or '').strip() or None
        staff.sap_id = form.get('sap_id')
        staff.position = form.get('position')
        if not staff.academic_staff:
            staff.position_level = form.get('position_level')
        staff.employed_date = start_date
        staff.resignation_date = resign_date
        staff.retirement_date = retired_date
        if form.get('finger_scan_id'):
            staff.finger_scan_id = form.get('finger_scan_id')
        if staff.employment_id:
            if not int(staff.employment_id) == int(form.get('employment_id')):
                staff_account = StaffAccount.query.filter_by(personal_id=staff_id).first()
                if staff_account:
                    _, END_FISCAL_DATE = get_fiscal_date(datetime.today())
                    this_year_quota = StaffLeaveUsedQuota.query.filter_by(staff=staff_account,
                                                                          fiscal_year=END_FISCAL_DATE.year).all()
                    if this_year_quota:
                        for quota in this_year_quota:
                            new_quota = StaffLeaveQuota.query.filter_by(employment_id=form.get('employment_id'),
                                                                        leave_type_id=quota.leave_type_id).first()
                            if new_quota.max_per_year:
                                quota.quota_days = new_quota.max_per_year
                                flash('แก้ไข quota {} เป็น {} วัน หลังจากปรับสถานะการจ้างเรียบร้อยแล้ว'
                                      .format(new_quota.leave_type, new_quota.max_per_year), 'warning')
                else:
                    flash('ไม่สามารถแก้ไข quota การลา หลังจากปรับสถานะการจ้างได้ กรุณาติดต่อ IT', 'danger')
        staff.employment_id = form.get('employment_id')
        staff.job_position_id = form.get('job_id')
        staff.org_id = form.get('org_id')
        academic_staff = True if form.getlist("academic_staff") else False
        staff.academic_staff = academic_staff
        staff.retired = retired
        if not staff.retired:
            if staff.resignation_date:
                staff.resignation_date = None
        db.session.add(staff)
        db.session.commit()
        if staff.retired:
            last_working_day = staff.resignation_date or staff.retirement_date
            job_position = staff.job_position.th_title if staff.job_position else '-'
            org_name = staff.org.name if staff.org else '-'
            retire_type = 'ลาออก' if staff.resignation_date else 'เกษียณอายุ'
            staff_details = u'ชื่อ-นามสกุล: {}\n' \
                            u'ตำแหน่ง: {}\n' \
                            u'สังกัด: {}\n' \
                            u'ประเภทการสิ้นสุดการทำงาน: {}\n' \
                            u'วันสุดท้ายของการทำงาน: {}\n\n\nคณะเทคนิคการแพทย์'.format(
                                staff.fullname,
                                job_position,
                                org_name, retire_type,
                                last_working_day.strftime('%d/%m/%Y') if last_working_day else '-'
                            )
            req_msg = u'ระบบได้รับการบันทึกข้อมูลการลาออก/เกษียณอายุของบุคลากร โดยมีรายละเอียดดังนี้\n{}'.format(staff_details)
            req_title = u'แจ้งบุคลากรลาออก/เกษียณอายุ ระบบ MIS'
            responsible_org = Org.query.filter_by(name='หน่วยข้อมูลและสารสนเทศ').first()
            responsible_person = StaffAccount.query.filter_by(email=responsible_org.head).first() if responsible_org and responsible_org.head else None
            if responsible_person and req_msg:
                if not current_app.debug:
                    send_mail([responsible_person.email + "@mahidol.ac.th"], req_title, req_msg)
                else:
                    print(req_msg, responsible_person.email)

            from app.PA.models import IDP, PAFunctionalCompetencyEvaluation
            all_idp = IDP.query.filter_by(staff_account_id=staff_account.id).all()
            for idp in all_idp:
                idp.is_active = False
                db.session.add(idp)
            all_fc = PAFunctionalCompetencyEvaluation.query.filter_by(staff_account_id=staff_account.id).all()
            for fc in all_fc:
                fc.is_active = False
                db.session.add(fc)
            db.session.commit()
            flash('ยกเลิกรายการ IDP และ FC ที่เกี่ยวข้องเรียบร้อยแล้ว', 'success')

        flash('แก้ไขข้อมูลบุคลากรเรียบร้อย', 'success')
        return redirect(url_for('staff.staff_show_info', staff_id=staff_id))
    staff_account = StaffAccount.query.filter_by(personal_id=staff_id).first()
    return render_template(
        'staff/staff_edit_info.html',
        staff=staff,
        emp_date=staff.employed_date,
        retired_date=staff.retirement_date,
        resign_date=staff.resignation_date,
        employments=StaffEmployment.query.all(),
        departments=Org.query.order_by(Org.id.asc()).all(),
        jobs=StaffJobPosition.query.order_by(StaffJobPosition.id.asc()).all(),
        staff_resign=StaffResignation.query.filter_by(staff=staff_account).all(),
    )


@staff.route('/for-hr/staff-info/edit-info/<int:staff_id>/show-info')
@hr_permission.require()
@login_required
def staff_show_info(staff_id):
    staff = StaffPersonalInfo.query.get(staff_id)
    staff_account = StaffAccount.query.filter_by(personal_id=staff_id).first()
    staff_resign = StaffResignation.query.filter_by(staff=staff_account).all()
    return render_template('staff/staff_show_info.html', staff=staff, staff_resign=staff_resign)


@staff.route('/api/academic-records')
@staff.route('/api/academic-records/<int:personal_id>')
@login_required
def get_academic_records(personal_id=None):
    results = []
    if not personal_id:
        return jsonify({'data': results})

    for rec in StaffAcademicPositionRecord.query.filter_by(personal_info_id=personal_id).all():
        results.append({
            "fullname": rec.personal_info.fullname,
            "appointed_at": rec.appointed_at,
            "position": rec.position.fullname_th
        })
    print(results)
    return jsonify({'data': results})


@staff.route('/for-hr/add-academic-position/', methods=['GET', 'POST'])
@login_required
@hr_permission.require()
def staff_add_academic_position():
    position = StaffAcademicPosition.query.all()
    if request.method == 'POST':
        appoint_d = request.form.get('appointed_date')
        appoint_date = datetime.strptime(appoint_d, '%d/%m/%Y')
        add_position = StaffAcademicPositionRecord(
            personal_info_id=request.form.get('staff'),
            position_id=request.form.get('position_id'),
            appointed_at=tz.localize(appoint_date),
            updated_at=datetime.now(tz)
        )
        db.session.add(add_position)
        db.session.commit()
        flash('เพิ่มตำแหน่งทางวิชาการเรียบร้อยแล้ว', 'success')
        staff = StaffPersonalInfo.query.get(int(request.form.get('staff')))
        return render_template('staff/staff_show_info.html', staff=staff)
    return render_template('staff/staff_add_academic_position.html', position=position)


@staff.route('/for-hr/staff-info/search-account', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def staff_search_to_change_pwd():
    if request.method == 'POST':
        staff_id = request.form.get('staffname')
        if not staff_id:
            flash('กรุณาเลือกชื่อบุคลากร')
            return render_template('staff/staff_search_to_change_pwd.html')
        account = StaffAccount.query.filter_by(personal_id=staff_id).first()
        if not account:
            flash('ไม่พบบัญชีของบุคลากรที่เลือก')
            return render_template('staff/staff_search_to_change_pwd.html')
        return render_template('staff/staff_edit_pwd.html', account=account)
    return render_template('staff/staff_search_to_change_pwd.html')


@staff.route('/for-hr/staff-info/search-account/edit-pwd/<int:staff_id>', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def staff_edit_pwd(staff_id):
    if request.method == 'POST':
        staff_email = StaffAccount.query.filter_by(id=staff_id).first()
        if not staff_email:
            abort(404)

        new_password = (request.form.get('pwd') or '').strip()
        if not new_password:
            flash('กรุณากรอกรหัสผ่านใหม่')
            return render_template('staff/staff_edit_pwd.html', account=staff_email)

        staff_email.password = new_password
        db.session.add(staff_email)
        db.session.commit()
        flash('แก้ไขรหัสผ่านเรียบร้อย')
        return redirect(url_for('staff.staff_search_to_change_pwd'))
    staff_email = StaffAccount.query.filter_by(id=staff_id).first()
    if not staff_email:
        abort(404)
    return render_template('staff/staff_edit_pwd.html', account=staff_email)


@staff.route('/for-hr/staff-info/search-account/send-reset-pwd/<int:staff_id>', methods=['POST'])
@hr_permission.require()
@login_required
def staff_send_reset_pwd_email(staff_id):
    account = StaffAccount.query.filter_by(id=staff_id).first()
    if not account:
        abort(404)

    email = (request.form.get('email') or '').strip()
    if not email:
        flash('กรุณากรอกอีเมล')
        return redirect(url_for('staff.staff_edit_pwd', staff_id=staff_id))

    email = _normalize_staff_email(email)
    if not email:
        flash('กรุณากรอกอีเมล')
        return redirect(url_for('staff.staff_edit_pwd', staff_id=staff_id))

    serializer = TimedJSONWebSignatureSerializer(app.config.get('SECRET_KEY'))
    token = serializer.dumps({'email': email})
    url = external_url('auth.reset_password', token=token, email=email)
    message = (
        u'Click the link below to reset the password.'
        u' กรุณาคลิกที่ลิงค์เพื่อทำการตั้งค่ารหัสผ่านใหม่\n\n{}'
    ).format(url)

    try:
        mail.send(Message(
            subject='MUMT-MIS: Password Reset. ตั้งรหัสผ่านใหม่สำหรับระบบ MUMT-MIS',
            body=message,
            recipients=[f'{email}@mahidol.ac.th']
        ))
    except:
        flash(u'Failed to send an email to {}. ระบบไม่สามารถส่งอีเมลได้กรุณาตรวจสอบอีกครั้ง'.format(email), 'danger')
    else:
        flash(u'Please check your mahidol.ac.th email for the link to reset the password within 20 minutes.'
              u' โปรดตรวจสอบอีเมล mahidol.ac.th ของท่านเพื่อทำการแก้ไขรหัสผ่านภายใน 20 นาที', 'success')

    return redirect(url_for('staff.staff_edit_pwd', staff_id=staff_id))


@staff.route('/for-hr/staff-info/approvers',
             methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def staff_show_approvers():
    org_id = request.args.get('deptid')
    departments = Org.query.order_by(Org.id.asc()).all()
    if org_id is None:
        account_query = StaffAccount.query.filter(StaffAccount.personal_info.has(retired=False))
    else:
        account_query = StaffAccount.query.filter(StaffAccount.personal_info.has(org_id=org_id)) \
            .filter(or_(StaffAccount.personal_info.has(retired=False),
                        StaffAccount.personal_info.has(retired=None)))

    return render_template('staff/show_leave_approver.html',
                           sel_dept=org_id, account_list=account_query,
                           departments=[{'id': d.id, 'name': d.name} for d in departments])


@staff.route('/for-hr/staff-info/approvers/add/<int:approver_id>',
             methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def staff_add_approver(approver_id):
    if request.method == 'POST':
        staff_account_id = request.form.get('staffname')
        find_requester = StaffLeaveApprover.query.filter_by \
            (approver_account_id=approver_id, staff_account_id=staff_account_id).first()
        if find_requester:
            flash('ไม่สามารถเพิ่มบุคลากรท่านนี้ได้ เนื่องจากมีข้อมูลบุคลากรท่านนี้อยู่แล้ว', 'warning')
        else:
            createrequester = StaffLeaveApprover(
                staff_account_id=staff_account_id,
                approver_account_id=approver_id
            )
            db.session.add(createrequester)
            db.session.commit()
            flash('เพิ่มบุคลากรเรียบร้อยแล้ว', 'success')
    approvers = StaffLeaveApprover.query.filter_by(approver_account_id=approver_id)
    return render_template('staff/leave_request_manage_approver.html', approvers=approvers)


@staff.route('/for-hr/staff-info/approvers/edit/<int:approver_id>/<int:requester_id>/change-active-status')
@hr_permission.require()
@login_required
def staff_approver_change_active_status(approver_id, requester_id):
    approver = StaffLeaveApprover.query.filter_by(approver_account_id=approver_id,
                                                  staff_account_id=requester_id).first()
    approver.is_active = True if not approver.is_active else False
    db.session.add(approver)
    db.session.commit()
    flash('แก้ไขสถานะการอนุมัติเรียบร้อยแล้ว', 'success')
    return redirect(request.referrer)


@staff.route('/for-hr/staff-info/approvers/edit/<int:approver_id>/<int:requester_id>/change-lower-level-status')
@hr_permission.require()
@login_required
def staff_approver_change_lower_level_status(approver_id, requester_id):
    approver = StaffLeaveApprover.query.filter_by(approver_account_id=approver_id,
                                                  staff_account_id=requester_id).first()
    if not approver:
        flash('ไม่พบข้อมูลผู้อนุมัติ', 'warning')
        return redirect(request.referrer)
    if approver.is_lower_level:
        approver.is_lower_level = False
    else:
        approver.is_lower_level = True
    db.session.add(approver)
    db.session.commit()
    flash('แก้ไขสถานะหัวหน้างานเรียบร้อยแล้ว', 'success')
    return redirect(request.referrer)


@staff.route('/for-hr/staff-info/approvers/edit/<int:approver_id>/<int:requester_id>/change-middle-level-status')
@hr_permission.require()
@login_required
def staff_approver_change_middle_level_status(approver_id, requester_id):
    approver = StaffLeaveApprover.query.filter_by(approver_account_id=approver_id,
                                                  staff_account_id=requester_id).first()
    if not approver:
        flash('ไม่พบข้อมูลผู้อนุมัติ', 'warning')
        return redirect(request.referrer)
    if approver.is_middle_level:
        approver.is_middle_level = False
    else:
        approver.is_middle_level = True
    db.session.add(approver)
    db.session.commit()
    flash('แก้ไขสถานะผู้บังคับบัญชาเรียบร้อยแล้ว', 'success')
    return redirect(request.referrer)


@staff.route('/for-hr/staff-info/approvers/add/requester/<int:requester_id>',
             methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def staff_add_requester(requester_id):
    if request.method == 'POST':
        approver_account_id = int(request.form.get('staffname'))
        find_approver = StaffLeaveApprover.query.filter_by \
            (approver_account_id=approver_account_id, staff_account_id=requester_id).first()
        if find_approver:
            flash('ไม่สามารถเพิ่มผู้อนุมัติได้เนื่องจากมีผู้อนุมัตินี้อยู่แล้ว', 'warning')
        else:
            createapprover = StaffLeaveApprover(
                approver_account_id=approver_account_id,
                staff_account_id=requester_id
            )
            db.session.add(createapprover)
            db.session.commit()
            flash('เพิ่มผู้อนุมัติเรียบร้อยแล้ว', 'success')

    requester = StaffLeaveApprover.query.filter_by(staff_account_id=requester_id)
    requester_name = StaffLeaveApprover.query.filter_by(staff_account_id=requester_id).first()
    name = StaffAccount.query.filter_by(id=requester_id).first()
    return render_template('staff/leave_request_manage_requester.html', approvers=requester,
                           requester_name=requester_name, name=name)


@staff.route('/for-hr/search', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def search_person_for_add_leave_request():
    if request.method == 'POST':
        staff_id = request.form.get('staffname')
        staff = StaffPersonalInfo.query.get(staff_id)
        leave_types = StaffLeaveQuota.query.filter_by(employment_id=staff.employment_id).all()
        approvers = StaffLeaveApprover.query.filter_by(is_active=True).filter_by(
            staff_account_id=staff.staff_account.id).all()
        return render_template('staff/leave_request_add_by_hr.html', staff=staff, approvers=approvers,
                               leave_types=leave_types)
    return render_template('staff/leave_request_search_person_for_hr.html')


@staff.route('/for-hr/search/add-leave-request/<int:staff_id>',
             methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def add_leave_request_by_hr(staff_id):
    staff = StaffPersonalInfo.query.get(staff_id)
    leave_types = StaffLeaveQuota.query.filter_by(employment_id=staff.employment_id).all()
    approvers = StaffLeaveApprover.query.filter_by(is_active=True).filter_by(
        staff_account_id=staff.staff_account.id).all()
    if request.method == 'POST':
        form = request.form
        staff_id = StaffAccount.query.filter_by(personal_id=staff_id).first()
        start_t = "08:30"
        end_t = "16:30"
        start_d, end_d = form.get('dates').split(' - ')
        start_dt = '{} {}'.format(start_d, start_t)
        end_dt = '{} {}'.format(end_d, end_t)
        start_datetime = datetime.strptime(start_dt, '%d/%m/%Y %H:%M')
        end_datetime = datetime.strptime(end_dt, '%d/%m/%Y %H:%M')

        START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(start_datetime)
        if start_datetime.date() <= END_FISCAL_DATE.date() and end_datetime.date() > END_FISCAL_DATE.date():
            flash('ไม่สามารถลาข้ามปีงบประมาณได้ กรุณาส่งคำร้องแยกกัน 2 ครั้ง โดยแยกตามปีงบประมาณ', 'warning')
            return render_template('staff/leave_request_add_by_hr.html',
                                   staff=staff, approvers=approvers, leave_types=leave_types)
        createleave = StaffLeaveRequest(
            leave_quota_id=form.get('type_id'),
            staff_account_id=staff_id.id,
            created_at=tz.localize(datetime.today()),
            total_leave_days=form.get('total_leave_days'),
            start_datetime=tz.localize(start_datetime),
            end_datetime=tz.localize(end_datetime),
        )
        createleave.after_hour = True if form.getlist("after_hour") else False
        if form.get('traveldates'):
            start_travel_dt, end_travel_dt = form.get('traveldates').split(' - ')
            start_travel_datetime = datetime.strptime(start_travel_dt, '%d/%m/%Y')
            end_travel_datetime = datetime.strptime(end_travel_dt, '%d/%m/%Y')
            createleave.start_travel_datetime = tz.localize(start_travel_datetime)
            createleave.end_travel_datetime = tz.localize(end_travel_datetime)
        if form.get('reason'):
            createleave.reason = form.get('reason')
        if form.get('country'):
            createleave.country = form.get('country')
        upload_file = request.files.get('document')
        if upload_file:
            upload_file_name = secure_filename(upload_file.filename)
            upload_file.save(upload_file_name)
            file_drive = drive.CreateFile({'title': upload_file_name})
            file_drive.SetContentFile(upload_file_name)
            file_drive.Upload()
            permission = file_drive.InsertPermission({'type': 'anyone', 'value': 'anyone', 'role': 'reader'})
            upload_file_id = file_drive['id']
        else:
            upload_file_id = None
        createleave.upload_file_url = upload_file_id
        db.session.add(createleave)
        if form.get('moreapprovedAt'):
            if form.get('moreapprover_id') == form.get('approver_id'):
                flash('ผู้อนุมัติเป็นคนเดียวกัน กรุณาตรวจสอบอีกครั้ง', 'danger')
                return render_template('staff/leave_request_add_by_hr.html',
                                       staff=staff, approvers=approvers, leave_types=leave_types)
        db.session.commit()

        apprved_dt = form.get('approvedAt')
        start_dt = '{} {}'.format(apprved_dt, start_t)
        approved_at = datetime.strptime(start_dt, '%d/%m/%Y %H:%M')
        createleaveapproval = StaffLeaveApproval(
            request_id=createleave.id,
            approver_id=form.get('approver_id'),
            is_approved=True,
            updated_at=tz.localize(approved_at)
        )
        db.session.add(createleaveapproval)
        if form.get('moreapprovedAt'):
            moreapprved_dt = form.get('moreapprovedAt')
            start_dt = '{} {}'.format(moreapprved_dt, start_t)
            moreapproved_at = datetime.strptime(start_dt, '%d/%m/%Y %H:%M')
            createmoreleaveapproval = StaffLeaveApproval(
                request_id=createleave.id,
                approver_id=form.get('moreapprover_id'),
                is_approved=True,
                updated_at=tz.localize(moreapproved_at)
            )
            db.session.add(createmoreleaveapproval)
        if form.get('deanapprovedAt'):
            dean = StaffAccount.query.filter_by(email='chotiros.pla').first()
            if not StaffLeaveApprover.query.filter_by(approver_account_id=dean.id).filter_by(
                    staff_account_id=staff_id.id).first():
                createdeanapprover = StaffLeaveApprover(
                    approver_account_id=dean.id,
                    staff_account_id=staff_id.id,
                    is_active=False,
                    notified_by_line=False
                )
                db.session.add(createdeanapprover)
                db.session.commit()
            dean_approver = StaffLeaveApprover.query.filter_by(approver_account_id=dean.id).filter_by(
                staff_account_id=staff_id.id).first()
            start_dean_dt = form.get('deanapprovedAt')
            dean_dt = '{} {}'.format(start_dean_dt, start_t)
            dean_approved_at = datetime.strptime(dean_dt, '%d/%m/%Y %H:%M')
            createdeanapproval = StaffLeaveApproval(
                request_id=createleave.id,
                approver_id=dean_approver.id,
                is_approved=True,
                updated_at=tz.localize(dean_approved_at)
            )
            db.session.add(createdeanapproval)
        db.session.commit()

        START_FISCAL_DATE, END_FISCAL_DATE = get_fiscal_date(createleave.start_datetime)
        quota = StaffLeaveQuota.query.get(createleave.quota.id)
        use_quota = staff.get_total_leaves(quota.id, tz.localize(START_FISCAL_DATE),
                                           tz.localize(END_FISCAL_DATE))
        pending_days = staff.get_total_pending_leaves_request \
            (quota.id, tz.localize(START_FISCAL_DATE), tz.localize(END_FISCAL_DATE))
        quota_limit = calculate_leave_quota_limit(createleave.staff.id, quota.id, createleave.start_datetime)

        used_quota = StaffLeaveUsedQuota.query.filter_by(leave_type_id=createleave.quota.leave_type_id,
                                                         staff_account_id=createleave.staff_account_id,
                                                         fiscal_year=END_FISCAL_DATE.year).first()
        if used_quota:
            new_used = used_quota.used_days + createleave.total_leave_days
            used_quota.used_days = new_used
            db.session.add(used_quota)
            db.session.commit()
            if not quota.max_per_leave:
                next_used_quota = StaffLeaveUsedQuota.query.filter_by(
                    leave_type_id=createleave.quota.leave_type_id,
                    staff_account_id=createleave.staff_account_id,
                    fiscal_year=END_FISCAL_DATE.year + 1).first()
                if next_used_quota:
                    next_quota_limit = calculate_leave_quota_limit(
                        createleave.staff.id, quota.id, END_FISCAL_DATE + timedelta(days=2))
                    next_used_quota.quota_days = next_quota_limit
                    db.session.add(next_used_quota)
                    db.session.commit()
        else:
            new_used_quota = StaffLeaveUsedQuota(
                leave_type_id=createleave.quota.leave_type_id,
                staff_account_id=staff_id.id,
                fiscal_year=END_FISCAL_DATE.year,
                used_days=use_quota,
                pending_days=pending_days,
                quota_days=quota_limit
            )
            db.session.add(new_used_quota)
            db.session.commit()

        mails = []
        req_title = u'แจ้งการบันทึกการขอลา' + createleave.quota.leave_type.type_
        req_msg = u'การขออนุมัติ{} ของ{} ระหว่างวันที่ {} ถึงวันที่ {}\nเจ้าหน้าที่หน่วยพัฒนาบุคลากรและการเจ้าหน้าที่ได้ทำการบันทึกลงระบบเรียบร้อยแล้ว' \
                  u'\nคลิกที่ Link เพื่อดูรายละเอียดเพิ่มเติม {}\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'. \
            format(createleave.quota.leave_type.type_, createleave.staff.personal_info.fullname,
                   start_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                   end_datetime.astimezone(tz).strftime('%d/%m/%Y %H:%M'),
                   url_for("staff.record_each_request_leave_request", request_id=createleave.id, _external=True
                           , _scheme='https'))
        if not current_app.debug:
            try:
                line_bot_api.push_message(to=staff_id.line_id, messages=TextSendMessage(text=req_msg))
            except LineBotApiError:
                flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
        else:
            print(req_msg, staff_id.email)
        mails.append(staff_id.email + "@mahidol.ac.th")
        if not current_app.debug:
            send_mail(mails, req_title, req_msg)
        flash('บันทึกการลาเรียบร้อยแล้ว', 'success')
        return redirect(url_for('staff.record_each_request_leave_request', request_id=createleave.id))
    return render_template('staff/leave_request_add_by_hr.html', staff=staff, approvers=approvers,
                           leave_types=leave_types)


@staff.route('/for-hr/cancel-leave-requests/<int:req_id>')
@hr_permission.require()
def cancel_leave_request_by_hr(req_id):
    req = StaffLeaveRequest.query.get(req_id)
    req.cancelled_at = tz.localize(datetime.today())
    req.cancelled_account_id = current_user.id
    db.session.add(req)
    db.session.commit()

    _, END_FISCAL_DATE = get_fiscal_date(req.start_datetime)
    is_used_quota = StaffLeaveUsedQuota.query.filter_by(leave_type_id=req.quota.leave_type_id,
                                                        staff_account_id=req.staff_account_id,
                                                        fiscal_year=END_FISCAL_DATE.year).first()
    quota = req.quota
    used_quota = req.staff.personal_info.get_total_leaves(quota.id, tz.localize(START_FISCAL_DATE),
                                                          tz.localize(END_FISCAL_DATE))
    pending_days = req.staff.personal_info.get_total_pending_leaves_request \
        (quota.id, tz.localize(START_FISCAL_DATE), tz.localize(END_FISCAL_DATE))
    quota_limit = calculate_leave_quota_limit(req.staff.id, quota.id, req.start_datetime)

    if is_used_quota:
        new_used = is_used_quota.used_days - req.total_leave_days
        is_used_quota.used_days = new_used
        db.session.add(is_used_quota)
        db.session.commit()
        if not quota.max_per_leave:
            next_used_quota = StaffLeaveUsedQuota.query.filter_by(
                leave_type_id=req.quota.leave_type_id,
                staff_account_id=req.staff_account_id,
                fiscal_year=END_FISCAL_DATE.year + 1).first()
            if next_used_quota:
                next_quota_limit = calculate_leave_quota_limit(
                    req.staff.id, quota.id, END_FISCAL_DATE + timedelta(days=2))
                next_used_quota.quota_days = next_quota_limit
                db.session.add(next_used_quota)
                db.session.commit()
    else:
        new_used_quota = StaffLeaveUsedQuota(
            leave_type_id=req.quota.leave_type_id,
            staff_account_id=req.staff_account_id,
            fiscal_year=END_FISCAL_DATE.year,
            used_days=used_quota,
            pending_days=pending_days,
            quota_days=quota_limit
        )
        db.session.add(new_used_quota)
        db.session.commit()

    cancelled_msg = u'การลา{} ในวันที่ {} ถึง {} ถูกยกเลิกโดย {} เจ้าหน้าที่หน่วย HR แล้ว' \
                    u'\n\n\nหน่วยพัฒนาบุคลากรและการเจ้าหน้าที่\nคณะเทคนิคการแพทย์'.format(req.quota.leave_type.type_,
                                                                                          req.start_datetime,
                                                                                          req.end_datetime,
                                                                                          req.cancelled_by.personal_info
                                                                                          , _external=True
                                                                                          , _scheme='https')
    if req.notify_to_line and req.staff.line_id:
        if not current_app.debug:
            try:
                line_bot_api.push_message(to=req.staff.line_id, messages=TextSendMessage(text=cancelled_msg))
            except LineBotApiError:
                flash('ไม่สามารถส่งแจ้งเตือนทางไลน์ได้ เนื่องจากระบบไลน์ขัดข้อง', 'warning')
        else:
            print(cancelled_msg, req.staff.id)
    cancelled_title = u'แจ้งยกเลิกการขอ' + req.quota.leave_type.type_ + u'โดยเจ้าหน้าที่หน่วย HR'
    if not current_app.debug:
        send_mail([req.staff.email + "@mahidol.ac.th"], cancelled_title, cancelled_msg)
    return redirect(request.referrer)


@staff.route('/api/holidays')
@login_required
def send_holidays_data():
    records = []
    for rec in Holidays.query.all():
        # The event object is a dict object with a 'summary' key.
        text_color = '#ffffff'
        bg_color = '#ff9f1a'
        border_color = '#ffffff'
        holiday_day = _to_bangkok(rec.holiday_date).date() if rec.holiday_date else None
        records.append({
            'id': rec.id,
            'start': holiday_day.isoformat() if holiday_day else None,
            'end': (holiday_day + timedelta(days=1)).isoformat() if holiday_day else None,
            'title': u'{}'.format(rec.holiday_name),
            'backgroundColor': bg_color,
            'borderColor': border_color,
            'textColor': text_color,
            'type': 'holiday',
            'allDay': True,
            'className': ['holiday-event']
        })
    return jsonify(records)


@staff.route('/for-hr/holiday', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def add_holiday():
    holiday = Holidays.query.all()
    if request.method == 'POST':
        holiday_d = request.form.get('holiday_date')
        holiday_date = datetime.strptime(holiday_d, '%d/%m/%Y')
        holiday = Holidays(
            holiday_name=request.form.get('holiday_name'),
            holiday_date=tz.localize(holiday_date),
        )
        db.session.add(holiday)
        db.session.commit()
        flash('เพิ่มวันหยุดเรียบร้อยแล้ว', 'success')
        return render_template('staff/add_Holiday.html', holiday=holiday)
    return render_template('staff/add_Holiday.html', holiday=holiday)


@staff.route('/for-hr/organizations', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def edit_organizations():
    if request.method == 'POST':
        org = Org.query.get(request.form.get('org_id', type=int))
        if org:
            org.is_external = bool(request.form.get('is_external'))
            db.session.add(org)
            db.session.commit()
            flash('บันทึกสถานะหน่วยงานเรียบร้อยแล้ว', 'success')
        return redirect(url_for('staff.edit_organizations'))
    orgs = Org.query.all()
    head_positions = StaffHeadPosition.query.all()
    return render_template('staff/organizations.html', orgs=orgs, head_positions=head_positions)


@staff.route('/for-hr/organizations/head-position/<int:head_position_id>', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def change_head_position(head_position_id):
    head_position = StaffHeadPosition.query.get(head_position_id)
    form = HeadPositionForm(obj=head_position)
    if form.validate_on_submit():
        form.populate_obj(head_position)
        db.session.add(head_position)
        if head_position.org_id:
            org = Org.query.filter_by(id=head_position.org_id).first()
            if org.head:
                if not org.head == head_position.org.head:
                    org.head = head_position.staff.email
            else:
                org.head = head_position.staff.email
            db.session.add(org)
        db.session.commit()
        flash('แก้ไขข้อมูลเรียบร้อยแล้ว', 'success')
        resp = make_response("")
        resp.headers["HX-Refresh"] = "true"
        return resp
    else:
        for er in form.errors:
            flash("{}:{}".format(er, form.errors[er]), 'danger')
    return render_template('staff/modal/staff_change_head_position.html', form=form, head_position=head_position)


@staff.route('/for-hr/organizations/<int:org_id>/staff', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def list_org_staff(org_id):
    org = Org.query.get(org_id)
    org_head = StaffAccount.query.filter_by(email=org.head).first()
    if org_head:
        org_head_name = org_head.personal_info.fullname
    else:
        org_head_name = 'N/A'
    if request.method == 'POST':
        for emp_id in request.form.getlist('employees'):
            staff = StaffPersonalInfo.query.get(int(emp_id))
            staff.org = org
            db.session.add(staff)
        db.session.commit()
        flash('เพิ่มบุคลากรเข้าสังกัดเรียบร้อยแล้ว', 'success')
    return render_template('staff/org_staff.html', org=org, org_head_name=org_head_name)


@staff.route('/api/staff', methods=['GET'])
@login_required
def get_all_employees():
    search_term = request.args.get('term', '')
    key = request.args.get('key', 'id')
    group = request.args.get('group')
    include_exemployees = request.args.get('include_exemployees', '').lower() in ('1', 'true', 'yes')
    results = []
    query = StaffPersonalInfo.query
    if group == 'academic':
        query = query.filter_by(academic_staff=True)

    if not include_exemployees:
        query = query.filter(StaffPersonalInfo.retirement_date == None).\
            filter(StaffPersonalInfo.resignation_date == None).\
            filter(or_(StaffPersonalInfo.retired==False, StaffPersonalInfo.retired.is_(None)))
    for staff in query:
        if (search_term in staff.fullname) or (search_term in staff.staff_account.email):
            index_ = getattr(staff, key) if hasattr(staff, key) else getattr(staff.staff_account, key)
            results.append({
                "id": index_,
                "text": staff.fullname
            })
    return jsonify({'results': results})


@staff.route('/for-hr/organizations/<int:org_id>/staff/<string:email>/make-head')
@hr_permission.require()
@login_required
def make_org_head(org_id, email):
    org = Org.query.get(org_id)
    org.head = email
    db.session.add(org)
    db.session.commit()
    return redirect(url_for('staff.list_org_staff', org_id=org_id))


@staff.route('/for-hr/organizations/<int:org_id>/edit-head-email', methods=['GET', 'POST'])
@hr_permission.require()
@login_required
def edit_org_head_email(org_id):
    org = Org.query.get(org_id)
    if request.method == 'POST':
        email = request.form.get('org_head_email')
        if StaffAccount.get_account_by_email(email):
            org.head = email
            db.session.add(org)
            db.session.commit()
            flash('แก้ไขชื่อหัวหน้าหน่วยงานเรียบร้อย', 'success')
            return redirect(url_for('staff.list_org_staff', org_id=org_id))
        else:
            flash('ไม่พบบัญชีที่ใช้อีเมล {} กรุณาตรวจสอบอีกครั้ง'.format(email), 'danger')
    return render_template('staff/org_head_email_form.html', org_id=org_id)


@staff.route('/api/users/<int:account_id>/qrcode')
@login_required
def create_qrcode(account_id):
    latitude = request.args.get('lat', '')
    longitude = request.args.get('long', '')
    account = StaffAccount.query.get(account_id)
    if not account or not account.personal_info:
        abort(404)
    if account_id != current_user.id:
        abort(403)
    org = account.personal_info.org if account and account.personal_info else None
    org_th_name = org.display_name if org else u'ไม่มีสังกัด'
    org_en_name = org.en_name or org.name if org else 'NO ORG'
    qr = qrcode.QRCode(version=1, box_size=20)
    current_time = datetime.now(pytz.utc)
    expired_time = current_time + timedelta(minutes=10)
    qr_data = '|'.join([
        str(account.id),
        latitude,
        longitude,
        expired_time.astimezone(tz).strftime('%H:%M:%S'),
        expired_time.astimezone(tz).strftime('%d/%m/%Y'),
        "",
        account.personal_info.th_title or u'คุณ',
        account.personal_info.th_firstname + ' ' + account.personal_info.th_lastname,
        "",
        account.personal_info.en_title or '',
        account.personal_info.en_firstname + ' ' + account.personal_info.en_lastname,
        org_th_name,
        org_en_name,
    ])
    qr.add_data(qr_data)
    qr.make(fit=True)
    qr_img = qr.make_image()
    qr_img.save('personal_qrcode.png')
    import base64
    with open("personal_qrcode.png", "rb") as img_file:
        qrcode_base64 = base64.b64encode(img_file.read())
    return jsonify(qrcode=qrcode_base64.decode(),
                   expDateTime=expired_time.astimezone(tz).isoformat())


@staff.route('/users/qrcode')
@login_required
def show_qrcode():
    return render_template('staff/qrcode.html')


@staff.route('/users/geo-checkin', methods=['GET', 'POST'])
@login_required
def geo_checkin():
    if request.method == 'POST':
        req_data = request.get_json()
        place = req_data['data'].get('place', '0.0')
        lat = req_data['data'].get('lat', '0.0')
        lon = req_data['data'].get('lon', '0.0')
        now = datetime.now(pytz.utc)
        early_checkout = _get_early_checkout_info(current_user, now)
        confirm_checkout = req_data['data'].get('confirm_checkout')
        if early_checkout and not confirm_checkout:
            return jsonify({
                'message': 'checkout_confirmation_required',
                'workedHours': early_checkout['worked_hours'],
            }), 409
        record, activity, num_scans = _create_work_login_record(
            current_user,
            now,
            lat,
            lon,
            note=place,
        )
        try:
            if activity == 'checked in':
                msg = f'ท่านได้ทำสแกนเข้างานล่าสุดเมื่อ {now.astimezone(tz).strftime("%d/%m/%Y %H:%M:%S")}'
            elif activity == 'checked out':
                msg = f'ท่านได้ทำสแกนออกงานล่าสุดเมื่อ {now.astimezone(tz).strftime("%d/%m/%Y %H:%M:%S")}'
            else:
                msg = f'ท่านได้ทำสแกนเข้า/ออกงานล่าสุดเมื่อ {now.astimezone(tz).strftime("%d/%m/%Y %H:%M:%S")}'
            line_bot_api.push_message(to=current_user.line_id, messages=TextSendMessage(text=msg))
        except LineBotApiError:
            pass
        return jsonify({'message': 'success',
                        'activity': activity,
                        'name': current_user.fullname,
                        'time': now.isoformat(),
                        'numScans': num_scans
                        })
    return render_template('staff/geo_checkin.html')


@staff.route('/users/pa_index')
@login_required
def pa_index():
    return render_template('staff/pa_index.html')


@staff.route('/users/teaching-calendar')
@login_required
def teaching_calendar():
    instructor = EduQAInstructor.query.filter_by(account=current_user).first()
    year = request.args.get('year')
    # revision = EduQACurriculumnRevision.query.get(revision_id)
    data = []
    years = set()
    # for session in EduQACourseSession.query.filter(EduQACourseSession.course.has(revision_id=revision_id)).all():
    if instructor:
        for session in instructor.sessions:
            if session.course:
                session_detail = session.details.filter_by(staff_id=current_user.id).first()
                if session_detail:
                    factor = session_detail.factor if session_detail.factor else 1
                else:
                    factor = 1
                print(session.total_seconds * factor, session.total_seconds, factor)
                d = {
                    'course': '<a href="{}">{} ({}/{})</a>'.format(
                        url_for('eduqa.show_course_detail', course_id=session.course.id),
                        session.course.en_code,
                        session.course.semester,
                        session.course.academic_year),
                    'instructor': instructor.account.personal_info.fullname,
                    'seconds': session.total_seconds * factor
                }
                years.add(str(session.course.academic_year))
                if year:
                    if str(session.course.academic_year) == year:
                        data.append(d)
                else:
                    data.append(d)
        df = DataFrame(data)
    else:
        df = DataFrame(columns=['course', 'instructor', 'seconds'])
    sum_hours = df.pivot_table(index='course',
                               values='seconds',
                               aggfunc='sum',
                               margins=True).apply(lambda x: (x / 3600.0)).fillna('')
    years = sorted(years)
    return render_template('staff/teaching_calendar.html',
                           year=year,
                           instructor=instructor,
                           sum_hours=sum_hours,
                           years=years)


@staff.route('/api/my-teaching-events')
@login_required
def get_my_teaching_events():
    events = []
    end = request.args.get('end')
    start = request.args.get('start')
    if start:
        start = parser.isoparse(start)
    if end:
        end = parser.isoparse(end)
    instructor = EduQAInstructor.query.filter_by(account=current_user).first()
    for evt in instructor.sessions:
        if evt.start >= start and evt.end <= end:
            events.append(evt.to_event())
    return jsonify(events)


@staff.route('/users/teaching-hours/summary')
@login_required
def show_teaching_hours_summary():
    instructor = EduQAInstructor.query.filter_by(account=current_user).first()
    year = request.args.get('year')
    # revision = EduQACurriculumnRevision.query.get(revision_id)
    data = []
    years = set()
    # for session in EduQACourseSession.query.filter(EduQACourseSession.course.has(revision_id=revision_id)).all():
    for session in instructor.sessions:
        if session.course:
            d = {
                'course': '<a href="{}">{}</a>'.format(url_for('eduqa.show_course_detail', course_id=session.course.id),
                                                       session.course.en_code),
                'instructor': instructor.account.personal_info.fullname,
                'seconds': session.total_seconds
            }
            years.add(str(session.course.academic_year))
            if year:
                if str(session.course.academic_year) == year:
                    data.append(d)
            else:
                data.append(d)
    df = DataFrame(data)
    sum_hours = df.pivot_table(index='course',
                               values='seconds',
                               aggfunc='sum',
                               margins=True).apply(lambda x: (x / 3600.0)).fillna('')
    years = sorted(years)
    return render_template('eduqa/QA/hours_summary.html',
                           year=year,
                           instructor=instructor,
                           sum_hours=sum_hours,
                           years=years)


@staff.route('/work-processes')
@login_required
def list_work_processes():
    return render_template('staff/work_processes.html')


@staff.route('/group')
@login_required
def list_group_detail():
    group_detail = StaffGroupDetail.query.filter_by(creator=current_user)
    return render_template('staff/group.html', group_detail=group_detail)


@staff.route('/group/add', methods=['GET', 'POST'])
@staff.route('/group/edit/<int:group_detail_id>', methods=['GET', 'POST'])
@login_required
def create_group_detail(group_detail_id=None):
    if group_detail_id:
        group_detail = StaffGroupDetail.query.get(group_detail_id)
        form = StaffGroupDetailForm(obj=group_detail)
    else:
        form = StaffGroupDetailForm()
        group_detail = None
    if form.validate_on_submit():
        if not form.group_members.data:
            flash('กรุณาเพิ่มรายชื่อคณะกรรมการ', 'danger')
            return render_template('staff/add_group.html', form=form, group_detail_id=group_detail_id,
                                   group_detail=group_detail)
        if group_detail_id is None:
            group_detail = StaffGroupDetail()

        form.populate_obj(group_detail)
        group_type = request.form.get('group_type')
        group_detail.public = group_type == 'public'
        group_detail.official = group_type == 'private'
        file = form.file_upload.data
        if file and allowed_file(file.filename):
            mime_type = file.mimetype
            file_name = os.path.basename(file.filename)
            file_data = file.stream.read()
            response = s3.put_object(
                Bucket=S3_BUCKET_NAME,
                Key=file_name,
                Body=file_data,
                ContentType=mime_type
            )
            group_detail.file = file_name
        if group_detail_id is None:
            group_detail.creator = current_user
        db.session.add(group_detail)
        db.session.commit()
        flash('บันทึกข้อมูลสำเร็จ.', 'success')
        return redirect(url_for('staff.list_group_detail'))
    else:
        if form.group_members.errors:
            flash('กรุณาเพิ่มรายชื่อคณะกรรมการ', 'danger')
        for field_name, errors in form.errors.items():
            if field_name == 'group_members':
                continue
            for error in errors:
                flash(error, 'danger')
    return render_template('staff/add_group.html', form=form, group_detail_id=group_detail_id,
                           group_detail=group_detail)


@staff.route('/api/group/add_group', methods=['POST'])
@login_required
def add_group():
    form = StaffGroupDetailForm()
    form.group_members.append_entry()
    group_member = form.group_members[-1]
    template = """
        <div id="{}">
            <div class="field">
                <label class="label">{}</label>
                <div class="control">
                    {}
                </div>
            </div>
            <div class="field">
                <label class="label">{}</label>
                <div class="control">
                    {}
                </div>
            </div>
        </div>
    """
    resp = template.format(group_member.id,
                           group_member.staff.label,
                           group_member.staff(class_='js-example-basic-single'),
                           group_member.position.label,
                           group_member.position(class_='js-example-basic-single'))
    resp = make_response(resp)
    resp.headers['HX-Trigger-After-Swap'] = 'initSelect2'
    return resp


@staff.route('/api/group/remove_group', methods=['DELETE'])
@login_required
def remove_group():
    form = StaffGroupDetailForm()
    form.group_members.pop_entry()
    resp = ''
    for group_member in form.group_members:
        template = """
            <div id="{}" hx-preserve>
                <div class="field">
                    <label class="label">{}</label>
                    <div class="control">
                        {}
                    </div>
                </div>
                <div class="field">
                    <label class="label">{}</label>
                    <div class="control">
                        {}
                    </div>
                </div>
            </div>
        """.format(group_member.id,
                   group_member.staff.label,
                   group_member.staff(class_='js-example-basic-single'),
                   group_member.position.label,
                   group_member.position(class_='js-example-basic-single'))
        resp += template
    resp = make_response(resp)
    return resp


@staff.route('/group/delete/<int:group_detail_id>')
@login_required
def delete_group_detail(group_detail_id):
    if group_detail_id:
        group_detail = StaffGroupDetail.query.get(group_detail_id)
        flash(u'The group detail has been removed.')
        db.session.delete(group_detail)
        db.session.commit()
        return redirect(url_for('staff.list_group_detail', group_detail_id=group_detail_id))


@staff.route('/committee/show_committee/<int:group_detail_id>')
@login_required
def show_group(group_detail_id):
    group_detail = StaffGroupDetail.query.get(group_detail_id)
    return render_template('staff/modal/show_group_modal.html', group_detail=group_detail)


@staff.route('/group/index')
@login_required
def group_index():
    tab = request.args.get('tab', 'me')
    year = request.args.get('year')
    query = StaffGroupDetail.query
    years = []
    for group in query.distinct(extract('year', StaffGroupDetail.appointment_date)):
        if group.appointment_date:
            years.append(group.appointment_date.year)
    my_private_groups = []
    my_public_groups = []
    if year:
        query = query.filter(extract('year', StaffGroupDetail.appointment_date) == year)
    for group in query:
        if group.official and StaffGroupAssociation.query.filter_by(staff=current_user, group_detail=group).first():
            my_private_groups.append(group)
        elif group.public and StaffGroupAssociation.query.filter_by(staff=current_user, group_detail=group).first():
            my_public_groups.append(group)

    groups = my_private_groups if tab == 'me' else my_public_groups

    return render_template('staff/group_index.html', groups=groups, tab=tab, year=year,
                           years=[{'year': y} for y in years])


@staff.route('/api/group', methods=['GET'])
@login_required
def get_groups():
    results = []
    search = request.args.get('term', '')
    date_now = arrow.now('Asia/Bangkok').date()
    public_groups = set(StaffGroupDetail.query.filter(StaffGroupDetail.public == True,
                                                      or_(StaffGroupDetail.expiration_date == None,
                                                          StaffGroupDetail.expiration_date >= date_now
                                                          )
                                                      )
                        )
    own_groups = set([team.group_detail for team in current_user.teams if team.group_detail.expiration_date == None or
                      team.group_detail.expiration_date >= date_now])
    groups = public_groups.union(own_groups)
    if search:
        groups = [group for group in groups if search.lower() in group.activity_name.lower()]
    for group in groups:
        results.append({
            "id": group.id,
            "text": group.activity_name
        })
    return jsonify({'results': results})
