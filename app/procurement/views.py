# -*- coding:utf-8 -*-
import io
import arrow
import os, requests
from base64 import b64decode

import dateutil
import pandas as pd
from pandas import read_excel,isna
from dateutil import parser
import pytz
from flask import render_template, request, flash, redirect, url_for, send_file, send_from_directory, jsonify, session, abort, \
    make_response, current_app
from flask_login import current_user, login_required
from flask_mail import Message
from pandas import DataFrame
from reportlab.lib.units import mm
from app.linebot_compat import LineBotApiError, TextSendMessage
from app.auth.views import line_bot_api
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from sqlalchemy import cast, Date, or_, String, case
from sqlalchemy.orm import aliased, load_only
from sqlalchemy.sql import func
from werkzeug.utils import secure_filename
from . import procurementbp as procurement
from .forms import *
from .plan_import import (
    ProcurementPlanImportError,
    normalise_procurement_method,
    parse_procurement_plan_workbook,
)
from datetime import datetime, date, timedelta
from pytz import timezone
from reportlab.platypus import SimpleDocTemplate, Paragraph, PageBreak, TableStyle, Table, Spacer
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.platypus import Image
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from app.google_credential_utils import load_google_credentials_json

from ..main import csrf, db, mail
from ..roles import procurement_committee_permission, procurement_permission, procurement_plan_permission, finance_permission, \
    center_standardization_product_validation_permission

style_sheet = getSampleStyleSheet()
style_sheet.add(ParagraphStyle(name='ThaiStyle', fontName='Times-Bold'))
style_sheet.add(ParagraphStyle(name='ThaiStyleNumber', fontName='Sarabun', alignment=TA_RIGHT))
style_sheet.add(ParagraphStyle(name='ThaiStyleCenter', fontName='Sarabun', alignment=TA_CENTER))

# Upload images for Google Drive


FOLDER_ID = "1JYkU2kRvbvGnmpQ1Tb-TcQS-vWQKbXvy"

json_keyfile = load_google_credentials_json()

bangkok = timezone('Asia/Bangkok')
tz = pytz.timezone('Asia/Bangkok')

ALLOWED_EXTENSIONS = {'txt', 'pdf', 'png', 'jpg', 'jpeg', 'gif','xlsx', 'xls'}


@procurement.route('/new/add', methods=['GET', 'POST'])
@login_required
def add_procurement():
    form = ProcurementDetailForm()

    if form.validate_on_submit():
        procurement = ProcurementDetail()
        form.populate_obj(procurement)
        procurement.creation_date = bangkok.localize(datetime.now())
        file = form.image_file_upload.data

        mime_type = file.mimetype
        file_name = '{}.{}'.format(procurement.erp_code, file.filename.split('.')[-1])
        file_data = file.stream.read()
        #print(f'{file_name}')
        if file and allowed_file(file.filename):
            img_name = file_name

            response =  s3.put_object(
                Bucket=S3_BUCKET_NAME,
                Key=img_name,
                Body=file_data,
                ContentType=mime_type
            )

            procurement.image_url = img_name

        db.session.add(procurement)
        db.session.commit()
        record = procurement.records.order_by(ProcurementRecord.id.desc()).first()
        record.updater = current_user
        record.updated_at = bangkok.localize(datetime.now())
        db.session.add(record)
        db.session.commit()
        flash(u'บันทึกข้อมูลสำเร็จ.', 'success')
        return redirect(url_for('procurement.view_procurement'))
        # Check Error
    else:
        for er in form.errors:
            flash("{} {}".format(er, form.errors[er]), 'danger')
    return render_template('procurement/new_procurement.html', form=form)

def allowed_file(filename):
    return '.' in filename and \
        filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def convert_date(date_data):
    if isna(date_data):
        return None
    if isinstance(date_data, datetime):
        return date_data.date() # Extract date part if it's already a datetime object
    try:
        # Attempt to parse as 'DD/MM/YYYY' for string inputs
        return datetime.strptime(str(date_data), '%d/%m/%Y').date()
    except (ValueError, TypeError):
        # Handle cases where conversion fails or if it's an unexpected type
        return None

bangkok = timezone('Asia/Bangkok')

@procurement.route('/new/add/upload', methods=['GET', 'POST'])
@login_required
def add_procurement_upload():
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file alert')
            return redirect(request.url)

        file = request.files['file']
        if file.filename == '':
            flash('No file selected')
            return redirect(request.url)

        if file and allowed_file(file.filename):
            try:
                df = read_excel(file, dtype='object')
            except Exception as e:
                flash(f'เกิดข้อผิดพลาดในการอ่านไฟล์ Excel: {e}', 'error')
                return redirect(request.url)

            error_messages = []
            success_count = 0

            allowed_bought_by_choices = {
                'ประกาศเชิญชวนทั่วไป(E-Bidding)',
                'วิธีคัดเลือก',
                'วิธีเฉพาะเจาะจง',
                'รับบริจาค/รับโอน',
                'สำรวจเจอ/แจ้งขึ้นทะเบียน'
            }

            for idx, rec in df.iterrows():
                row_num = idx + 2
                try:
                    (no, cost_center, erp_code, procurement_no, sub_number, name, category,
                     bought_by, document_no, serial_no, model, size, maker, guarantee,
                     received_date, start_guarantee_date, end_guarantee_date, budget_year,
                     purchasing_type, price, curr_acq_value, org, comment, staff_responsible,
                     location, available, status) = rec.values
                except ValueError as e:
                    error_messages.append(f'แถวที่ {row_num}: ข้อมูลไม่ครบ ({e})')
                    continue

                category_ = ProcurementCategory.query.filter_by(category=category).first()
                if not category_:
                    error_messages.append(f'แถวที่ {row_num}: ไม่พบหมวดหมู่ "{category}"')
                    continue

                org_ = Org.query.filter_by(name=org).first()
                if not org_:
                    error_messages.append(f'แถวที่ {row_num}: ไม่พบภาควิชา "{org}"')
                    continue

                staff_ = None
                if not isna(staff_responsible) and str(staff_responsible).strip():
                    parts = staff_responsible.split()
                    if len(parts) >= 2:
                        staff_ = StaffPersonalInfo.query.filter_by(th_firstname=parts[0], th_lastname=parts[1]).first()
                    if not staff_:
                        error_messages.append(f'แถวที่ {row_num}: ไม่พบผู้ดูแล "{staff_responsible}"')

                purchasing_ = ProcurementPurchasingType.query.filter_by(purchasing_type=purchasing_type).first()
                if not purchasing_:
                    error_messages.append(f'แถวที่ {row_num}: ไม่พบประเภทการจัดซื้อ "{purchasing_type}"')
                    continue

                status_ = ProcurementStatus.query.filter_by(status=status).first()
                if not status_:
                    error_messages.append(f'แถวที่ {row_num}: ไม่พบสถานะ "{status}"')
                    continue

                room_ = None
                if not isna(location) and str(location).strip():
                    loc_parts = location.split()
                    if len(loc_parts) >= 2:
                        room_ = RoomResource.query.filter_by(number=loc_parts[0], location=loc_parts[1]).first()
                    if not room_:
                        error_messages.append(f'แถวที่ {row_num}: ไม่พบสถานที่ "{location}"')
                        continue

                if bought_by not in allowed_bought_by_choices:
                    error_messages.append(f'แถวที่ {row_num}: วิธีจัดซื้อ "{bought_by}" ไม่ถูกต้อง')
                    continue

                model = None if isna(model) else model
                size = None if isna(size) else size
                maker = None if isna(maker) else maker
                guarantee = None if isna(guarantee) else guarantee
                price = None if isna(price) else price
                curr_acq_value = None if isna(curr_acq_value) else curr_acq_value

                received_date_conv = convert_date(received_date)
                start_date_conv = convert_date(start_guarantee_date)
                end_date_conv = convert_date(end_guarantee_date)

                if received_date and not received_date_conv:
                    error_messages.append(f'แถวที่ {row_num}: วันที่ได้รับไม่ถูกต้อง')
                    continue
                if start_guarantee_date and not start_date_conv:
                    error_messages.append(f'แถวที่ {row_num}: วันที่เริ่มประกันไม่ถูกต้อง')
                    continue
                if end_guarantee_date and not end_date_conv:
                    error_messages.append(f'แถวที่ {row_num}: วันที่สิ้นสุดประกันไม่ถูกต้อง')
                    continue

                try:
                    procurement = ProcurementDetail.query.filter_by(erp_code=erp_code).first()
                    if not procurement:
                        procurement = ProcurementDetail(erp_code=erp_code)
                        db.session.add(procurement)

                    procurement.cost_center = cost_center
                    procurement.procurement_no = procurement_no
                    procurement.sub_number = sub_number
                    procurement.name = name
                    procurement.bought_by = bought_by
                    procurement.document_no = document_no
                    procurement.serial_no = serial_no
                    procurement.model = model
                    procurement.size = size
                    procurement.maker = maker
                    procurement.guarantee = guarantee
                    procurement.budget_year = budget_year
                    procurement.purchasing_type_id = purchasing_.id
                    procurement.category_id = category_.id
                    procurement.received_date = received_date_conv
                    procurement.start_guarantee_date = start_date_conv
                    procurement.end_guarantee_date = end_date_conv
                    procurement.price = price
                    procurement.curr_acq_value = curr_acq_value
                    procurement.org_id = org_.id
                    procurement.available = available

                    erpcode_impcopy = request.form.get('erpcode_imgcopy')
                    if erpcode_impcopy:
                        imgcopy = ProcurementDetail.query.filter_by(erp_code=erpcode_impcopy).first()
                        if imgcopy and imgcopy.image_url:
                            procurement.image_url = imgcopy.image_url

                    recode = ProcurementRecord(
                        item_id=procurement.id,
                        updated_at=datetime.now(tz=bangkok),
                        updater=current_user,
                        staff_responsible_id=staff_.id if staff_ else None,
                        status_id=status_.id,
                        location_id=room_.id if room_ else None
                    )
                    db.session.add(recode)

                    db.session.commit()
                    success_count += 1
                except Exception as e:
                    db.session.rollback()
                    error_messages.append(f'แถวที่ {row_num}: บันทึกข้อมูลไม่สำเร็จ: {e}')

            if success_count:
                flash(f'อัปโหลดข้อมูลสำเร็จ {success_count} รายการ', 'success')
            for msg in error_messages:
                flash(msg, 'warning')

        return render_template('procurement/new_procurement_upload.html')

    return render_template('procurement/new_procurement_upload.html')


@procurement.route('/main')
@login_required
def main_procurement_page():
    return render_template('procurement/main_procurement_page.html', finance_permission=finance_permission,
                           center_standardization_product_validation_permission=center_standardization_product_validation_permission)


@procurement.route('/budget-tracking')
@login_required
def procurement_budget_tracking_landing():
    return render_template('procurement/budget_tracking_landing.html')


@procurement.route('/financial-dashboard')
@login_required
def procurement_financial_dashboard():
    return render_template('procurement/financial_dashboard.html')


@procurement.route('/financial-dashboard/overtime')
@login_required
def procurement_overtime_dashboard():
    from ..ot.models import OtRecord, OtShift

    today = datetime.now(timezone('Asia/Bangkok')).date()
    fiscal_year = today.year + 1 if today.month >= 10 else today.year
    shift_start = func.lower(OtShift.datetime)
    first_shift_start = (
        db.session.query(func.min(shift_start))
        .select_from(OtRecord)
        .join(OtShift, OtRecord.shift_id == OtShift.id)
        .scalar()
    )
    first_fiscal_year = (
        first_shift_start.year + (1 if first_shift_start.month >= 10 else 0)
        if first_shift_start else fiscal_year
    )
    available_fiscal_years = list(range(first_fiscal_year, fiscal_year + 1))
    return render_template(
        'procurement/overtime_payment_dashboard.html',
        fiscal_year=fiscal_year,
        available_fiscal_years=sorted(available_fiscal_years, reverse=True),
    )


def _calculate_overtime_payment(amount_paid, total_hours, total_minutes, per_hour, per_period, per_day,
                                is_count_in_mins, shift_start, shift_end):
    if amount_paid is not None:
        return float(amount_paid)
    if per_hour is not None:
        scheduled_minutes = max(0, (shift_end - shift_start).total_seconds() / 60)
        if is_count_in_mins:
            worked_minutes = float(total_minutes) if total_minutes is not None else None
            if worked_minutes is None and total_hours is not None:
                worked_minutes = float(total_hours) * 60
            return (worked_minutes if worked_minutes is not None else scheduled_minutes) / 60 * float(per_hour)
        worked_hours = float(total_hours) if total_hours is not None else None
        if worked_hours is None and total_minutes is not None:
            worked_hours = float(total_minutes)
        if worked_hours is None:
            worked_hours = scheduled_minutes / 60
        return worked_hours * float(per_hour)
    if per_period is not None:
        return float(per_period)
    if per_day is not None:
        return float(per_day)
    return 0


@procurement.route('/financial-dashboard/overtime/data')
@login_required
def procurement_overtime_dashboard_data():
    from ..ot.models import (
        OtCompensationRate,
        OtPaymentAnnounce,
        OtRecord,
        OtShift,
    )

    today = datetime.now(timezone('Asia/Bangkok')).date()
    current_fiscal_year = today.year + 1 if today.month >= 10 else today.year
    fiscal_year = request.args.get('fiscal_year', current_fiscal_year, type=int)
    if fiscal_year is None or fiscal_year < 1900 or fiscal_year > current_fiscal_year:
        return jsonify(error='Invalid fiscal year'), 400
    fiscal_start = date(fiscal_year - 1, 10, 1)
    fiscal_end = date(fiscal_year, 10, 1)
    shift_start = func.lower(OtShift.datetime)
    shift_end = func.upper(OtShift.datetime)
    payment_rows = (
        db.session.query(
            shift_start,
            shift_end,
            OtRecord.amount_paid,
            OtRecord.total_hours,
            OtRecord.total_minutes,
            OtRecord.staff_account_id,
            OtCompensationRate.announce_id,
            OtPaymentAnnounce.topic,
            OtCompensationRate.per_hour,
            OtCompensationRate.per_period,
            OtCompensationRate.per_day,
            OtCompensationRate.is_count_in_mins,
        )
        .select_from(OtRecord)
        .join(OtShift, OtRecord.shift_id == OtShift.id)
        .outerjoin(OtCompensationRate, OtRecord.compensation_id == OtCompensationRate.id)
        .outerjoin(OtPaymentAnnounce, OtCompensationRate.announce_id == OtPaymentAnnounce.id)
        .filter(shift_start >= fiscal_start)
        .filter(shift_start < fiscal_end)
        .filter(OtRecord.canceled_at.is_(None))
        .all()
    )
    month_numbers = list(range(10, 13)) + list(range(1, 10))
    month_names = ['ต.ค.', 'พ.ย.', 'ธ.ค.', 'ม.ค.', 'ก.พ.', 'มี.ค.',
                   'เม.ย.', 'พ.ค.', 'มิ.ย.', 'ก.ค.', 'ส.ค.', 'ก.ย.']
    totals_by_month = {month: 0 for month in month_numbers}
    paid_staff_by_month = {month: set() for month in month_numbers}
    totals_by_announcement = {}
    announcement_titles = {}
    for (shift_datetime, shift_end_datetime, amount_paid, total_hours, total_minutes, staff_account_id,
         announcement_id, announcement_title, per_hour, per_period, per_day, is_count_in_mins) in payment_rows:
        month = shift_datetime.month
        payment = _calculate_overtime_payment(
            amount_paid, total_hours, total_minutes, per_hour, per_period, per_day,
            is_count_in_mins, shift_datetime, shift_end_datetime,
        )
        totals_by_month[month] += payment
        announcement_months = totals_by_announcement.setdefault(
            announcement_id,
            {fiscal_month: 0 for fiscal_month in month_numbers},
        )
        announcement_months[month] += payment
        announcement_titles[announcement_id] = (
            announcement_title or (f'ประกาศ #{announcement_id}' if announcement_id is not None else 'ไม่ระบุประกาศ')
        )
        if payment > 0 and staff_account_id is not None:
            paid_staff_by_month[month].add(staff_account_id)
    monthly_totals = [totals_by_month[month] for month in month_numbers]
    monthly_staff_counts = [len(paid_staff_by_month[month]) for month in month_numbers]

    announcements = [
        {
            'title': announcement_titles[announcement_id],
            'totals': [monthly[month] for month in month_numbers],
        }
        for announcement_id, monthly in totals_by_announcement.items()
    ]
    announcements.sort(key=lambda item: sum(item['totals']), reverse=True)

    return jsonify(
        fiscal_year=fiscal_year,
        labels=month_names,
        totals=monthly_totals,
        staff_counts=monthly_staff_counts,
        announcements=announcements,
    )


@procurement.route('/financial-dashboard/overtime/fiscal-years/data')
@login_required
def procurement_overtime_fiscal_year_data():
    from ..ot.models import OtCompensationRate, OtRecord, OtShift

    today = datetime.now(timezone('Asia/Bangkok')).date()
    current_fiscal_year = today.year + 1 if today.month >= 10 else today.year
    shift_start = func.lower(OtShift.datetime)
    shift_end = func.upper(OtShift.datetime)
    year_value = func.extract('year', shift_start)
    month_value = func.extract('month', shift_start)
    fiscal_year_value = case(
        [(month_value >= 10, year_value + 1)],
        else_=year_value,
    )
    scheduled_minutes = func.extract('epoch', shift_end - shift_start) / 60.0
    count_minutes = case(
        [
            (OtRecord.total_minutes.isnot(None), OtRecord.total_minutes),
            (OtRecord.total_hours.isnot(None), OtRecord.total_hours * 60.0),
        ],
        else_=scheduled_minutes,
    )
    count_hours = case(
        [
            (OtRecord.total_hours.isnot(None), OtRecord.total_hours),
            (OtRecord.total_minutes.isnot(None), OtRecord.total_minutes),
        ],
        else_=scheduled_minutes / 60.0,
    )
    hourly_payment = case(
        [
            (
                OtCompensationRate.is_count_in_mins.is_(True),
                count_minutes / 60.0 * OtCompensationRate.per_hour,
            ),
        ],
        else_=count_hours * OtCompensationRate.per_hour,
    )
    payment_value = case(
        [
            (OtRecord.amount_paid.isnot(None), OtRecord.amount_paid),
            (OtCompensationRate.per_hour.isnot(None), hourly_payment),
            (OtCompensationRate.per_period.isnot(None), OtCompensationRate.per_period),
            (OtCompensationRate.per_day.isnot(None), OtCompensationRate.per_day),
        ],
        else_=0.0,
    )
    rows = (
        db.session.query(fiscal_year_value, func.sum(payment_value))
        .select_from(OtRecord)
        .join(OtShift, OtRecord.shift_id == OtShift.id)
        .outerjoin(OtCompensationRate, OtRecord.compensation_id == OtCompensationRate.id)
        .filter(shift_start.isnot(None))
        .filter(OtRecord.canceled_at.is_(None))
        .group_by(fiscal_year_value)
        .all()
    )
    totals_by_year = {
        int(fiscal_year): float(total or 0)
        for fiscal_year, total in rows
        if int(fiscal_year) <= current_fiscal_year
    }
    first_available_year = min(totals_by_year) if totals_by_year else current_fiscal_year
    fiscal_years = list(range(first_available_year, current_fiscal_year + 1))
    totals = [totals_by_year.get(fiscal_year, 0) for fiscal_year in fiscal_years]
    percent_changes = [None]
    for index in range(1, len(fiscal_years)):
        previous_total = totals[index - 1]
        current_total = totals[index]
        percent_changes.append(
            ((current_total - previous_total) / previous_total * 100)
            if previous_total else None
        )

    return jsonify(
        fiscal_years=fiscal_years,
        totals=totals,
        percent_changes=percent_changes,
    )


@procurement.route('/official/login')
@login_required
def first_page():
    return render_template('procurement/select_type_login.html')


@procurement.route('/official/for-user/login')
def user_first():
    return render_template('procurement/user_first_page.html', name=current_user)


@procurement.route('/official/for-procurement-staff/login')
@login_required
@procurement_permission.require()
def landing():
    return render_template('procurement/landing.html')


@procurement.route('/index/planning')
@login_required
@procurement_plan_permission.require()
def index_planning():
    return render_template('procurement/index_planning.html')


@procurement.route('/planning')
@login_required
@procurement_plan_permission.require()
def procurement_planning_landing():
    today = date.today()
    current_fiscal_year = today.year + (1 if today.month >= 10 else 0) + 543
    selected_fiscal_year = request.args.get('fiscal_year', type=int) or current_fiscal_year
    available_years = [
        year for year, in ProcurementPlan.query.with_entities(ProcurementPlan.fiscal_year)
        .distinct()
        .order_by(ProcurementPlan.fiscal_year.desc())
        .all()
    ]
    if selected_fiscal_year not in available_years:
        available_years.append(selected_fiscal_year)
        available_years.sort(reverse=True)

    plans = ProcurementPlan.query.filter_by(fiscal_year=selected_fiscal_year).all()
    total_plans = len(plans)
    total_amount = sum((plan.amount or 0 for plan in plans), 0)
    completed_count = sum(plan.inspection_date is not None for plan in plans)
    completed_percentage = (completed_count / total_plans * 100) if total_plans else 0
    unapproved_count = sum(plan.principle_approval_date is None for plan in plans)
    unapproved_percentage = (unapproved_count / total_plans * 100) if total_plans else 0
    pending_tor_count = sum(plan.tor_completed_date is None for plan in plans)
    pending_tor_percentage = (pending_tor_count / total_plans * 100) if total_plans else 0
    overdue_tor_count = sum(
        plan.tor_completed_date is None and plan.tor_due_date is not None and plan.tor_due_date < today
        for plan in plans
    )
    status_order = (
        ('planned', u'จัดสรรงบประมาณแล้ว'),
        ('principle_approved', u'อนุมัติหลักการแล้ว'),
        ('tor_completed', u'จัดทำ TOR แล้ว'),
        ('quotation_submitted', u'ยื่นเสนอราคาแล้ว'),
        ('contract_signed', u'ลงนามสัญญาแล้ว'),
        ('completed', u'ตรวจรับแล้ว'),
    )
    plan_count_stages = [
        {'key': 'planned', 'label': u'แผนทั้งหมด', 'date_field': None},
        {'key': 'principle_approved', 'label': u'อนุมัติหลักการแล้ว', 'date_field': 'principle_approval_date'},
        {'key': 'tor_completed', 'label': u'จัดทำ TOR แล้ว', 'date_field': 'tor_completed_date'},
        {'key': 'quotation_submitted', 'label': u'ยื่นเสนอราคาแล้ว', 'date_field': 'quotation_submission_date'},
        {'key': 'contract_signed', 'label': u'ลงนามสัญญาแล้ว', 'date_field': 'contract_signed_date'},
        {'key': 'completed', 'label': u'ตรวจรับแล้ว', 'date_field': 'inspection_date'},
    ]
    plan_count_categories = {}
    for plan in plans:
        category_label = plan.funding_source_label
        category = plan_count_categories.setdefault(category_label, {
            'label': category_label,
            'counts': [0 for _ in plan_count_stages],
        })
        category['counts'][0] += 1
        for index, stage in enumerate(plan_count_stages[1:], start=1):
            if getattr(plan, stage['date_field']):
                category['counts'][index] += 1
    plan_count_series = [
        {'label': category['label'], 'counts': category['counts']}
        for category in sorted(plan_count_categories.values(), key=lambda item: item['label'])
    ]
    plan_count_chart_rows = [
        {
            'label': stage['label'],
            'counts': [category['counts'][stage_index] for category in plan_count_series],
        }
        for stage_index, stage in enumerate(plan_count_stages)
    ]
    status_summary = [
        {
            'key': status,
            'label': label,
            'count': sum(plan.status == status for plan in plans),
        }
        for status, label in status_order
    ]
    milestone_counts = [
        total_plans,
        total_plans,
        sum(plan.principle_approval_date is not None for plan in plans),
        sum(plan.tor_completed_date is not None for plan in plans),
        sum(plan.quotation_submission_date is not None for plan in plans),
        sum(plan.contract_signed_date is not None for plan in plans),
        completed_count,
    ]
    progress_stages = [{'label': u'แผนทั้งหมด', 'count': total_plans}] + [
        {'label': label, 'count': milestone_counts[index + 1]}
        for index, (status, label) in enumerate(status_order)
    ]
    for stage in progress_stages:
        stage['percentage'] = (stage['count'] / total_plans * 100) if total_plans else 0
    progress_flows = [
        {
            'count': progress_stages[index + 1]['count'],
        }
        for index in range(len(status_order))
    ]
    fiscal_year_start = date(selected_fiscal_year - 543 - 1, 10, 1)
    milestone_fields = (
        (None, 'principle_approval_date'),
        ('principle_approval_date', 'tor_completed_date'),
        ('tor_completed_date', 'quotation_submission_date'),
        ('quotation_submission_date', 'contract_signed_date'),
        ('contract_signed_date', 'inspection_date'),
    )
    duration_stages = [
        {'key': '{}_to_{}'.format(start_field or 'fiscal_year_start', end_field), 'label': label}
        for (start_field, end_field), label in zip(milestone_fields, (
            u'1 ต.ค. → อนุมัติหลักการ',
            u'อนุมัติหลักการ → จัดทำ TOR',
            u'จัดทำ TOR → ยื่นเสนอราคา',
            u'ยื่นเสนอราคา → ลงนามสัญญา',
            u'ลงนามสัญญา → ตรวจรับ',
        ))
    ]
    duration_categories = {}
    for plan in plans:
        category_label = plan.funding_source_label
        category = duration_categories.setdefault(category_label, {
            'label': category_label,
            'durations': [[] for _ in milestone_fields],
        })
        for index, (start_field, end_field) in enumerate(milestone_fields):
            start_date = fiscal_year_start if start_field is None else getattr(plan, start_field)
            end_date = getattr(plan, end_field)
            if start_date and end_date and end_date >= start_date:
                category['durations'][index].append((end_date - start_date).days)
    stage_duration_series = []
    for category in sorted(duration_categories.values(), key=lambda item: item['label']):
        stage_duration_series.append({
            'label': category['label'],
            'stage_values': category['durations'],
        })
    stage_duration_boxplots = []
    for stage_index, stage in enumerate(duration_stages):
        distributions = []
        for category_index, category in enumerate(stage_duration_series):
            durations = sorted(category['stage_values'][stage_index])
            if not durations:
                continue

            def percentile(sorted_values, fraction):
                if len(sorted_values) == 1:
                    return float(sorted_values[0])
                position = (len(sorted_values) - 1) * fraction
                lower = int(position)
                upper = min(lower + 1, len(sorted_values) - 1)
                weight = position - lower
                return sorted_values[lower] * (1 - weight) + sorted_values[upper] * weight

            distributions.append({
                'category_index': category_index,
                'category_label': category['label'],
                'count': len(durations),
                'minimum': durations[0],
                'q1': percentile(durations, 0.25),
                'median': percentile(durations, 0.5),
                'q3': percentile(durations, 0.75),
                'maximum': durations[-1],
                'values': ', '.join(str(value) for value in durations),
            })
        stage_duration_boxplots.append({
            'label': stage['label'],
            'distributions': distributions,
        })
    funding_summary = {}
    for plan in plans:
        label = plan.funding_source_label
        summary = funding_summary.setdefault(label, {'label': label, 'count': 0, 'amount': 0})
        summary['count'] += 1
        summary['amount'] += plan.amount or 0

    return render_template(
        'procurement/procurement_planning_landing.html',
        active_page='dashboard',
        fiscal_year=selected_fiscal_year,
        available_years=available_years,
        total_plans=total_plans,
        total_amount=total_amount,
        completed_count=completed_count,
        completed_percentage=completed_percentage,
        unapproved_count=unapproved_count,
        unapproved_percentage=unapproved_percentage,
        pending_tor_count=pending_tor_count,
        pending_tor_percentage=pending_tor_percentage,
        overdue_tor_count=overdue_tor_count,
        status_summary=status_summary,
        plan_count_stages=plan_count_stages,
        plan_count_series=plan_count_series,
        plan_count_chart_rows=plan_count_chart_rows,
        progress_stages=progress_stages,
        progress_flows=progress_flows,
        duration_stages=duration_stages,
        stage_duration_series=stage_duration_series,
        stage_duration_boxplots=stage_duration_boxplots,
        funding_summary=sorted(funding_summary.values(), key=lambda item: item['amount'], reverse=True),
    )


def _procurement_plan_query():
    query = ProcurementPlan.query.order_by(ProcurementPlan.fiscal_year.desc(), ProcurementPlan.id.desc())
    fiscal_year = request.args.get('fiscal_year', type=int)
    funding_source_id = request.args.get('funding_source_id', type=int)
    if fiscal_year:
        query = query.filter(ProcurementPlan.fiscal_year == fiscal_year)
    if funding_source_id:
        query = query.filter(ProcurementPlan.funding_source_id == funding_source_id)
    return query


@procurement.route('/planning/plans')
@login_required
@procurement_plan_permission.require()
def procurement_plans():
    plans = _procurement_plan_query().all()
    status = request.args.get('status')
    if status:
        plans = [plan for plan in plans if plan.status == status]
    if request.args.get('approval_status') == 'pending':
        plans = [plan for plan in plans if plan.principle_approval_date is None]
    funding_sources = ProcurementFundingSource.query.filter_by(is_active=True).order_by(
        ProcurementFundingSource.code.asc()
    ).all()
    return render_template('procurement/plans.html', plans=plans, funding_sources=funding_sources,
                           active_page='plans', selected_fiscal_year=request.args.get('fiscal_year', ''),
                           selected_status=request.args.get('status', ''),
                           selected_funding_source_id=request.args.get('funding_source_id', ''))


@procurement.route('/planning/plans/new', methods=['GET', 'POST'])
@login_required
@procurement_plan_permission.require()
def new_procurement_plan():
    form = ProcurementPlanForm()
    if form.validate_on_submit():
        if not form.tor_due_date.data:
            form.tor_due_date.data = date(form.fiscal_year.data, 12, 31)
        plan = ProcurementPlan()
        form.populate_obj(plan)
        db.session.add(plan)
        db.session.commit()
        flash(u'เพิ่มแผนการจัดซื้อจัดจ้างเรียบร้อยแล้ว', 'success')
        return redirect(url_for('procurement.procurement_plans'))
    return render_template('procurement/plan_form.html', form=form,
                           upload_form=ProcurementPlanUploadForm(), active_page='plans',
                           page_title=u'เพิ่มแผนการจัดซื้อจัดจ้าง')


@procurement.route('/planning/plans/import', methods=['POST'])
@login_required
@procurement_plan_permission.require()
def import_procurement_plans():
    selected_year = request.form.get('fiscal_year', type=int)
    if not selected_year or selected_year < 2500 or selected_year > 2700:
        flash(u'กรุณาระบุปีงบประมาณเป็นปี พ.ศ. ระหว่าง 2500 ถึง 2700', 'danger')
        return redirect(url_for('procurement.new_procurement_plan'))

    uploaded_workbook = request.files.get('workbook')
    if not uploaded_workbook or not uploaded_workbook.filename:
        flash(u'กรุณาเลือกไฟล์ Excel', 'danger')
        return redirect(url_for('procurement.new_procurement_plan'))
    if not uploaded_workbook.filename.lower().endswith('.xlsx'):
        flash(u'รองรับเฉพาะไฟล์ .xlsx', 'danger')
        return redirect(url_for('procurement.new_procurement_plan'))

    upload_stream = uploaded_workbook.stream
    upload_stream.seek(0, os.SEEK_END)
    upload_size = upload_stream.tell()
    upload_stream.seek(0)
    if upload_size > 10 * 1024 * 1024:
        flash(u'ไฟล์ Excel ต้องมีขนาดไม่เกิน 10 MB', 'danger')
        return redirect(url_for('procurement.new_procurement_plan'))

    try:
        _, imported_rows = parse_procurement_plan_workbook(upload_stream, selected_year)
    except ProcurementPlanImportError as exc:
        for message in str(exc).splitlines()[:20]:
            flash(message, 'danger')
        return redirect(url_for('procurement.new_procurement_plan'))

    funding_codes = {row['funding_source'] for row in imported_rows}
    product_codes = {row['product_code'] for row in imported_rows}
    cost_center_codes = {row['cost_center'] for row in imported_rows}
    funding_sources = {
        source.code: source for source in ProcurementFundingSource.query.filter(
            ProcurementFundingSource.code.in_(funding_codes)).all()
    }
    products = {
        product.id: product for product in ProductCode.query.filter(ProductCode.id.in_(product_codes)).all()
    }
    cost_centers = {
        center.id: center for center in CostCenter.query.filter(CostCenter.id.in_(cost_center_codes)).all()
    }

    reference_errors = []
    for row in imported_rows:
        if row['funding_source'] not in funding_sources:
            reference_errors.append(u'แถวที่ {}: ไม่พบแหล่งงบประมาณ "{}"'.format(
                row['row_number'], row['funding_source']))
        if row['cost_center'] not in cost_centers:
            reference_errors.append(u'แถวที่ {}: ไม่พบศูนย์ต้นทุน "{}"'.format(
                row['row_number'], row['cost_center']))
    if reference_errors:
        for message in reference_errors[:20]:
            flash(message, 'danger')
        flash(u'ยกเลิกการนำเข้า ยังไม่มีรายการใดถูกบันทึก', 'danger')
        return redirect(url_for('procurement.new_procurement_plan'))

    fiscal_years = {row['fiscal_year'] for row in imported_rows}
    existing_plans = ProcurementPlan.query.filter(ProcurementPlan.fiscal_year.in_(fiscal_years)).all()
    existing_signatures = {
        (plan.fiscal_year, plan.funding_source_id, plan.item, plan.product_code_id,
         plan.cost_center_id, plan.amount, plan.fund_code)
        for plan in existing_plans
    }
    added_count = 0
    skipped_count = 0
    try:
        for row in imported_rows:
            code = row['product_code']
            if code not in products:
                products[code] = ProductCode(id=code, name=row['product_name'] or code)
                db.session.add(products[code])

        for row in imported_rows:
            funding_source = funding_sources[row['funding_source']]
            product = products[row['product_code']]
            cost_center = cost_centers[row['cost_center']]
            signature = (
                row['fiscal_year'], funding_source.id, row['item'], product.id,
                cost_center.id, row['amount'], row['fund_code'],
            )
            if signature in existing_signatures:
                skipped_count += 1
                continue
            db.session.add(ProcurementPlan(
                fiscal_year=row['fiscal_year'],
                funding_source=funding_source,
                item=row['item'],
                product_code=product,
                cost_center=cost_center,
                procurement_method=normalise_procurement_method(row['procurement_method']),
                amount=row['amount'],
                fund_code=row['fund_code'],
                tor_due_date=date(row['fiscal_year'], 12, 31),
            ))
            added_count += 1
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Unable to import procurement plans')
        flash(u'เกิดข้อผิดพลาดระหว่างบันทึก ยกเลิกการนำเข้าทั้งหมดแล้ว', 'danger')
        return redirect(url_for('procurement.new_procurement_plan'))

    flash(u'นำเข้าแผนการจัดซื้อจัดจ้าง {} รายการเรียบร้อยแล้ว'.format(added_count), 'success')
    if skipped_count:
        flash(u'ข้าม {} รายการที่มีอยู่แล้ว'.format(skipped_count), 'warning')
    return redirect(url_for('procurement.procurement_plans', fiscal_year=imported_rows[0]['fiscal_year']))


@procurement.route('/planning/plans/<int:plan_id>/edit', methods=['GET', 'POST'])
@login_required
@procurement_plan_permission.require()
def edit_procurement_plan(plan_id):
    plan = ProcurementPlan.query.get_or_404(plan_id)
    form = ProcurementPlanForm(obj=plan)
    if form.validate_on_submit():
        if not form.tor_due_date.data:
            form.tor_due_date.data = date(form.fiscal_year.data, 12, 31)
        form.populate_obj(plan)
        db.session.commit()
        flash(u'แก้ไขแผนการจัดซื้อจัดจ้างเรียบร้อยแล้ว', 'success')
        return redirect(url_for('procurement.procurement_plan_detail', plan_id=plan.id))
    return render_template('procurement/plan_form.html', form=form, plan=plan, active_page='plans',
                           page_title=u'แก้ไขแผนการจัดซื้อจัดจ้าง')


@procurement.route('/planning/plans/<int:plan_id>/delete', methods=['POST'])
@login_required
@procurement_plan_permission.require()
def delete_procurement_plan(plan_id):
    plan = ProcurementPlan.query.get_or_404(plan_id)
    if plan.besttime_polls.count():
        flash(u'ไม่สามารถลบแผนนี้ได้ เนื่องจากมีแบบสำรวจคณะกรรมการเชื่อมโยงอยู่', 'warning')
        return redirect(url_for('procurement.edit_procurement_plan', plan_id=plan.id))

    db.session.delete(plan)
    db.session.commit()
    flash(u'ลบแผนการจัดซื้อจัดจ้างเรียบร้อยแล้ว', 'success')
    return redirect(url_for('procurement.procurement_plans'))


def _procurement_plan_gantt_data(plan):
    """Build completed milestone markers for the plan's fiscal-year timeline."""
    milestones = [
        ('principle_approval_date', u'อนุมัติหลักการ', 1),
        ('tor_completed_date', u'จัดทำ TOR', 2),
        ('quotation_submission_date', u'ยื่นเสนอราคา', 3),
        ('contract_signed_date', u'ลงนามสัญญา', 4),
        ('inspection_date', u'ตรวจรับ', 5),
    ]
    completed_dates = [getattr(plan, field_name) for field_name, _, _ in milestones]
    completed_dates = [completed_date for completed_date in completed_dates if completed_date]
    fiscal_year = plan.fiscal_year
    # The form commonly stores Buddhist fiscal years (e.g. 2569), while
    # database date values may be Gregorian (e.g. 2026). Use one calendar
    # consistently so marker positions line up with the displayed dates.
    if fiscal_year > 2400 and not any(completed_date.year > 2400 for completed_date in completed_dates):
        fiscal_year -= 543
    fiscal_start = date(fiscal_year - 1, 10, 1)
    fiscal_end = date(fiscal_year, 9, 30)
    total_days = (fiscal_end - fiscal_start).days + 1
    activities = []
    for field_name, label, _ in milestones:
        completed_date = getattr(plan, field_name)
        if not completed_date:
            continue
        position = ((completed_date - fiscal_start).days / total_days) * 100
        activities.append({
            'id': field_name,
            'label': label,
            'date': completed_date.strftime('%d/%m/%Y'),
            'position': round(min(max(position, 0), 100), 3),
            '_date_value': completed_date,
        })
    activities.sort(key=lambda activity: activity['_date_value'])
    connections = []
    if activities:
        first_activity = activities[0]
        connections.append({
            'left': 0,
            'width': first_activity['position'],
            'days': (first_activity['_date_value'] - fiscal_start).days,
        })
    for previous, current in zip(activities, activities[1:]):
        connections.append({
            'left': previous['position'],
            'width': round(max(current['position'] - previous['position'], 0), 3),
            'days': (current['_date_value'] - previous['_date_value']).days,
        })
    for activity in activities:
        del activity['_date_value']
    return {
        'start': fiscal_start.strftime('%Y-%m-%d'),
        'start_label': fiscal_start.strftime('%d/%m/%Y'),
        'end': fiscal_end.strftime('%Y-%m-%d'),
        'end_label': fiscal_end.strftime('%d/%m/%Y'),
        'activities': activities,
        'connections': connections,
        'boundary_markers': [
            {'position': 0, 'label': u'วันเริ่มปีงบ', 'date': fiscal_start.strftime('%d/%m/%Y')},
            {'position': 100, 'label': u'วันสิ้นสุดปีงบ', 'date': fiscal_end.strftime('%d/%m/%Y')},
        ],
        'quarter_markers': [
            {'position': 25, 'label': u'ไตรมาส 2'},
            {'position': 50, 'label': u'ไตรมาส 3'},
            {'position': 75, 'label': u'ไตรมาส 4'},
        ],
    }


def _can_create_plan_poll(plan):
    return procurement_plan_permission.can() or ProcurementPlanCommitteeMember.query.filter_by(
        plan_id=plan.id,
        staff_id=current_user.id,
        role='chairman',
    ).first() is not None


def _can_view_procurement_plan(plan):
    return procurement_plan_permission.can() or plan.budget_proposer_id == current_user.id or ProcurementPlanCommitteeMember.query.filter_by(
        plan_id=plan.id,
        staff_id=current_user.id,
    ).first() is not None


@procurement.route('/planning/plans/<int:plan_id>')
@login_required
def procurement_plan_detail(plan_id):
    plan = ProcurementPlan.query.get_or_404(plan_id)
    if not _can_view_procurement_plan(plan):
        abort(403)
    committee_form = ProcurementPlanCommitteeMemberForm()
    return render_template('procurement/plan_detail.html', plan=plan, committee_form=committee_form,
                           active_page='plans', gantt_data=_procurement_plan_gantt_data(plan),
                           can_manage_procurement=procurement_plan_permission.can(),
                           can_edit_plan=procurement_plan_permission.can(),
                           can_create_plan_poll=_can_create_plan_poll(plan))


@procurement.route('/planning/plans/<int:plan_id>/polls/new')
@login_required
def new_procurement_plan_poll(plan_id):
    plan = ProcurementPlan.query.get_or_404(plan_id)
    staff_view = request.args.get('staff_view', type=int) == 1
    is_committee_chairman = ProcurementPlanCommitteeMember.query.filter_by(
        plan_id=plan.id, staff_id=current_user.id, role='chairman'
    ).first() is not None
    if (staff_view and not is_committee_chairman) or (not staff_view and not _can_create_plan_poll(plan)):
        abort(403)
    if plan.committee_members.count() == 0:
        flash(u'ต้องมีคณะกรรมการอย่างน้อย 1 คนก่อนสร้างแบบสำรวจ', 'warning')
        if staff_view:
            return redirect(url_for('staff.procurement_budget_plan_detail',
                                    plan_id=plan.id, fiscal_year=plan.fiscal_year))
        return redirect(url_for('procurement.procurement_plan_detail', plan_id=plan.id))
    from app.besttime.forms import BestTimePollForm

    form = BestTimePollForm()
    committee_members = plan.committee_members.all()
    chairman = next((member.staff for member in committee_members
                     if member.role == 'chairman'), None)
    invitees = [member.staff for member in committee_members
                if member.role != 'chairman']
    today = date.today()
    form.title.data = u'ประชุมคณะกรรมการจัดซื้อจัดจ้าง: {}'.format(
        plan.item or plan.product_code or plan.output_project_report
    )
    form.vote_start_date.data = today
    form.vote_end_date.data = today + timedelta(days=7)
    form.desc.data = u'''รายการจัดซื้อจัดจ้าง: {}
ผลผลิต/โครงการ/รายงาน: {}
ปีงบประมาณ: {}
จำนวนเงิน: {:,.2f} บาท'''.format(
        plan.item or '-',
        plan.product_code or plan.output_project_report or '-',
        plan.fiscal_year,
        plan.amount or 0,
    )
    form.chairman.data = chairman
    form.invitees.data = invitees

    return render_template(
        'besttime/poll-setup-form.html',
        form=form,
        poll_id=None,
        tab='voter',
        form_action=url_for('besttime.add_poll', procurement_plan_id=plan.id,
                            return_to_plan=plan.id,
                            return_to_staff=1 if staff_view else None),
        cancel_url=(url_for('staff.procurement_budget_plan_detail', plan_id=plan.id,
                            fiscal_year=plan.fiscal_year)
                    if staff_view
                    else url_for('procurement.procurement_plan_detail', plan_id=plan.id)),
        procurement_plan=plan,
    )


@procurement.route('/planning/plans/<int:plan_id>/polls/<int:poll_id>')
@login_required
def procurement_plan_poll_results(plan_id, poll_id):
    plan = ProcurementPlan.query.get_or_404(plan_id)
    if not _can_view_procurement_plan(plan):
        abort(403)
    from app.besttime.models import BestTimeDateTimeSlot, BestTimePoll

    poll = BestTimePoll.query.filter_by(
        id=poll_id,
        procurement_plan_id=plan.id,
    ).first_or_404()
    slots = BestTimeDateTimeSlot.query.filter_by(poll_id=poll.id).order_by(
        BestTimeDateTimeSlot.start.asc()
    )
    selected_slot = BestTimeDateTimeSlot.query.filter_by(
        poll_id=poll.id,
        is_best=True,
    ).first()
    staff_view = request.args.get('staff_view', type=int) == 1
    return render_template(
        'procurement/plan_poll_results.html',
        plan=plan,
        poll=poll,
        slots=slots,
        selected_slot=selected_slot,
        tab='voter',
        can_select_best_slot=(
            ProcurementPlanCommitteeMember.query.filter_by(
                plan_id=plan.id, staff_id=current_user.id, role='chairman'
            ).first() is not None
            if staff_view else _can_create_plan_poll(plan)
        ),
        staff_view=staff_view,
        back_url=(url_for('staff.procurement_budget_plan_detail', plan_id=plan.id,
                          fiscal_year=plan.fiscal_year)
                  if staff_view else url_for('procurement.procurement_plan_detail', plan_id=plan.id)),
    )


@procurement.route('/planning/plans/<int:plan_id>/polls/<int:poll_id>/vote')
@login_required
def procurement_plan_poll_vote(plan_id, poll_id):
    plan = ProcurementPlan.query.get_or_404(plan_id)
    if not _can_view_procurement_plan(plan):
        abort(403)
    from app.besttime.forms import BestTimePollMessageForm, BestTimePollVoteForm
    from app.besttime.models import BestTimePoll, BestTimePollVote
    from app.besttime.views import _populate_vote_form

    poll = BestTimePoll.query.filter_by(
        id=poll_id,
        procurement_plan_id=plan.id,
    ).first_or_404()
    staff_view = request.args.get('staff_view', type=int) == 1
    today = arrow.now('Asia/Bangkok').date()
    if today < poll.vote_start_date or today > poll.vote_end_date:
        flash(u'ขณะนี้ไม่อยู่ในช่วงระยะเวลาการโหวตของแบบสำรวจ', 'danger')
        return redirect(url_for('procurement.procurement_plan_poll_results',
                                plan_id=plan.id, poll_id=poll.id))
    if poll.closed_at:
        flash(u'แบบสำรวจนี้ปิดการโหวตแล้ว', 'warning')
        return redirect(url_for('procurement.procurement_plan_poll_results',
                                plan_id=plan.id, poll_id=poll.id))
    vote = BestTimePollVote.query.filter_by(
        poll_id=poll.id,
        voter=current_user,
    ).first()
    form = BestTimePollVoteForm()
    _populate_vote_form(form, poll, vote)
    return render_template(
        'besttime/poll-form.html',
        form=form,
        poll=poll,
        tab='voter',
        message_form=BestTimePollMessageForm(),
        form_action=url_for('besttime.vote_poll', poll_id=poll.id,
                            tab='voter', return_to_plan=plan.id,
                            return_to_staff=1 if staff_view else None),
        cancel_url=url_for('procurement.procurement_plan_poll_results',
                           plan_id=plan.id, poll_id=poll.id,
                           staff_view=1 if staff_view else None),
        procurement_plan=plan,
    )


@procurement.route('/planning/plans/<int:plan_id>/committee', methods=['POST'])
@login_required
@procurement_plan_permission.require()
def add_procurement_plan_committee_member(plan_id):
    plan = ProcurementPlan.query.get_or_404(plan_id)
    form = ProcurementPlanCommitteeMemberForm()
    if not plan.principle_approval_date:
        flash(u'ต้องระบุวันที่อนุมัติหลักการก่อนจึงจะเพิ่มคณะกรรมการได้', 'warning')
        return redirect(url_for('procurement.procurement_plan_detail', plan_id=plan.id))
    if form.validate_on_submit():
        existing_member = ProcurementPlanCommitteeMember.query.filter_by(
            plan_id=plan.id, staff_id=form.staff.data.id
        ).first()
        existing_role = ProcurementPlanCommitteeMember.query.filter_by(
            plan_id=plan.id, role=form.role.data
        ).first()
        if existing_member:
            flash(u'บุคลากรคนนี้อยู่ในคณะกรรมการของแผนนี้แล้ว', 'warning')
        elif form.role.data in ('chairman', 'secretary') and existing_role:
            flash(u'แผนนี้มี{}แล้ว'.format(existing_role.role_label), 'warning')
        else:
            committee_member = ProcurementPlanCommitteeMember(
                plan=plan,
                staff=form.staff.data,
                role=form.role.data,
            )
            db.session.add(committee_member)
            db.session.commit()
            flash(u'เพิ่มกรรมการเรียบร้อยแล้ว', 'success')
    else:
        for field_name, errors in form.errors.items():
            field = getattr(form, field_name)
            for error in errors:
                flash(u'{}: {}'.format(field.label.text, error), 'danger')
    return redirect(url_for('procurement.procurement_plan_detail', plan_id=plan.id))


@procurement.route('/planning/plans/<int:plan_id>/committee/<int:member_id>/delete', methods=['POST'])
@login_required
@procurement_plan_permission.require()
def delete_procurement_plan_committee_member(plan_id, member_id):
    member = ProcurementPlanCommitteeMember.query.filter_by(
        id=member_id, plan_id=plan_id
    ).first_or_404()
    db.session.delete(member)
    db.session.commit()
    flash(u'นำบุคลากรออกจากคณะกรรมการเรียบร้อยแล้ว', 'success')
    return redirect(url_for('procurement.procurement_plan_detail', plan_id=plan_id))


def _procurement_plan_committee_email_defaults(plan, due_date=None):
    due_date = due_date or plan.tor_due_date or date(plan.fiscal_year, 12, 31)
    item = plan.item or '-'
    short_item = item if len(item) <= 100 else '{}...'.format(item[:97])
    plan_url = url_for('staff.procurement_budget_plan_detail', plan_id=plan.id,
                       fiscal_year=plan.fiscal_year, _external=True)
    title = u'แจ้งคณะกรรมการจัดทำ TOR: {}'.format(short_item)
    message = u'''เรียน คณะกรรมการ

เนื่องจากท่านได้รับการแต่งตั้งให้เป็นคณะกรรมการจัดซื้อจัดจ้างสำหรับรายการ {}
ผลผลิต/โครงการ/รายงาน: {}
ปีงบประมาณ: {}

ขอเรียนแจ้งว่าท่านต้องดำเนินการจัดทำ TOR ภายในวันที่ {}
กรุณาดำเนินการและเตรียมข้อมูลที่เกี่ยวข้องภายในกำหนดเวลา

ดูรายละเอียดแผนจัดซื้อจัดจ้างได้ที่
{}

ขอแสดงความนับถือ
หน่วยงานผู้รับผิดชอบ'''.format(
        item, plan.product_code or plan.output_project_report, plan.fiscal_year,
        due_date.strftime('%d/%m/%Y'), plan_url
    )
    return title, message, due_date


@procurement.route('/planning/plans/<int:plan_id>/tor-reminder/email', methods=['GET', 'POST'])
@login_required
@procurement_plan_permission.require()
def send_procurement_plan_tor_reminder(plan_id):
    plan = ProcurementPlan.query.get_or_404(plan_id)
    if plan.tor_completed_date:
        flash(u'แผนนี้จัดทำ TOR แล้ว ไม่จำเป็นต้องส่งการแจ้งเตือน', 'warning')
        return redirect(url_for('procurement.procurement_plan_detail', plan_id=plan.id))

    default_title, default_message, default_due_date = _procurement_plan_committee_email_defaults(plan)
    form = ProcurementPlanCommitteeEmailForm()
    if request.method == 'GET':
        form.title.data = default_title
        form.message.data = default_message
        form.tor_due_date.data = default_due_date
    elif form.validate_on_submit():
        members = plan.committee_members.all()
        recipients = []
        for member in members:
            email = member.staff.email
            if email:
                recipients.append(email if '@' in email else '{}@mahidol.ac.th'.format(email))
        recipients = sorted(set(recipients))
        if not recipients:
            flash(u'ไม่พบอีเมลของคณะกรรมการสำหรับส่งการแจ้งเตือน', 'danger')
        else:
            # Keep the generated body synchronized with a changed due date,
            # but preserve the body when the sender has customized it.
            _, default_message, _ = _procurement_plan_committee_email_defaults(plan)
            message = form.message.data
            if message == default_message:
                _, message, _ = _procurement_plan_committee_email_defaults(
                    plan, due_date=form.tor_due_date.data
                )
            try:
                subject = form.title.data.strip()
                if current_app.debug:
                    print('\n--- Procurement TOR reminder (debug; not sent) ---')
                    print('Recipients: {}'.format(', '.join(recipients)))
                    print('Subject: {}'.format(subject))
                    print('Message:\n{}'.format(message))
                    print('--- End procurement TOR reminder ---\n')
                else:
                    mail.send(Message(subject=subject, body=message, recipients=recipients))
                plan.tor_due_date = form.tor_due_date.data
                if not current_app.debug:
                    db.session.add(ProcurementPlanTORReminder(
                        plan=plan,
                        sent_by=current_user,
                        recipients_count=len(recipients),
                        subject=subject,
                        tor_due_date=form.tor_due_date.data,
                    ))
                db.session.commit()
            except Exception:
                db.session.rollback()
                current_app.logger.exception('Failed to send procurement TOR reminder for plan %s', plan.id)
                flash(u'ไม่สามารถส่งอีเมลแจ้งเตือนได้ กรุณาตรวจสอบการตั้งค่าอีเมล', 'danger')
            else:
                if current_app.debug:
                    flash(u'โหมด debug: แสดงรายละเอียดอีเมลใน terminal แล้ว ไม่มีการส่งอีเมล', 'info')
                else:
                    flash(u'ส่งอีเมลแจ้งเตือนไปยังคณะกรรมการแล้ว {} ราย'.format(len(recipients)), 'success')
                return redirect(url_for('procurement.procurement_plan_detail', plan_id=plan.id))
    else:
        for field_name, errors in form.errors.items():
            field = getattr(form, field_name)
            for error in errors:
                flash(u'{}: {}'.format(field.label.text, error), 'danger')

    return render_template('procurement/tor_reminder_email_form.html', plan=plan, form=form,
                           active_page='plans')


@procurement.route('/planning/funding-sources', methods=['GET', 'POST'])
@login_required
def procurement_funding_sources():
    form = ProcurementFundingSourceForm()
    if form.validate_on_submit():
        duplicate = ProcurementFundingSource.query.filter(
            (ProcurementFundingSource.code == form.code.data.strip()) |
            (ProcurementFundingSource.name == form.name.data.strip())
        ).first()
        if duplicate:
            if duplicate.code == form.code.data.strip():
                form.code.errors.append(u'รหัสแหล่งงบประมาณนี้มีอยู่แล้ว')
            if duplicate.name == form.name.data.strip():
                form.name.errors.append(u'ชื่อแหล่งงบประมาณนี้มีอยู่แล้ว')
        else:
            source = ProcurementFundingSource(
                code=form.code.data.strip(),
                name=form.name.data.strip(),
                description=form.description.data,
                is_active=form.is_active.data,
            )
            db.session.add(source)
            db.session.commit()
            flash(u'เพิ่มแหล่งงบประมาณเรียบร้อยแล้ว', 'success')
            return redirect(url_for('procurement.procurement_funding_sources'))

    sources = ProcurementFundingSource.query.order_by(
        ProcurementFundingSource.is_active.desc(),
        ProcurementFundingSource.code.asc()
    ).all()
    return render_template('procurement/funding_sources.html', form=form, sources=sources,
                           active_page='funding_sources')


@procurement.route('/planning/funding-sources/<int:source_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_procurement_funding_source(source_id):
    source = ProcurementFundingSource.query.get_or_404(source_id)
    form = ProcurementFundingSourceForm(obj=source)
    if form.validate_on_submit():
        duplicate = ProcurementFundingSource.query.filter(
            ProcurementFundingSource.id != source.id,
            (ProcurementFundingSource.code == form.code.data.strip()) |
            (ProcurementFundingSource.name == form.name.data.strip())
        ).first()
        if duplicate:
            if duplicate.code == form.code.data.strip():
                form.code.errors.append(u'รหัสแหล่งงบประมาณนี้มีอยู่แล้ว')
            if duplicate.name == form.name.data.strip():
                form.name.errors.append(u'ชื่อแหล่งงบประมาณนี้มีอยู่แล้ว')
        else:
            source.code = form.code.data.strip()
            source.name = form.name.data.strip()
            source.description = form.description.data
            source.is_active = form.is_active.data
            db.session.commit()
            flash(u'แก้ไขแหล่งงบประมาณเรียบร้อยแล้ว', 'success')
            return redirect(url_for('procurement.procurement_funding_sources'))

    sources = ProcurementFundingSource.query.order_by(
        ProcurementFundingSource.is_active.desc(),
        ProcurementFundingSource.code.asc()
    ).all()
    return render_template('procurement/funding_sources.html', form=form, sources=sources,
                           active_page='funding_sources', editing_source=source)


@procurement.route('/planning/output-project-reports', methods=['GET', 'POST'])
@login_required
def procurement_output_project_reports():
    form = ProcurementOutputProjectReportForm()
    if form.validate_on_submit():
        name = form.name.data.strip()
        duplicate = ProcurementOutputProjectReport.query.filter_by(name=name).first()
        if duplicate:
            form.name.errors.append(u'ผลผลิต/โครงการ/รายงานนี้มีอยู่แล้ว')
        else:
            db.session.add(ProcurementOutputProjectReport(name=name))
            db.session.commit()
            flash(u'เพิ่มผลผลิต/โครงการ/รายงานเรียบร้อยแล้ว', 'success')
            return redirect(url_for('procurement.procurement_output_project_reports'))

    reports = ProcurementOutputProjectReport.query.order_by(
        ProcurementOutputProjectReport.name.asc()
    ).all()
    return render_template('procurement/output_project_reports.html', form=form, reports=reports,
                           active_page='output_project_reports')


@procurement.route('/planning/output-project-reports/<int:report_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_procurement_output_project_report(report_id):
    report = ProcurementOutputProjectReport.query.get_or_404(report_id)
    form = ProcurementOutputProjectReportForm(obj=report)
    if form.validate_on_submit():
        name = form.name.data.strip()
        duplicate = ProcurementOutputProjectReport.query.filter(
            ProcurementOutputProjectReport.id != report.id,
            ProcurementOutputProjectReport.name == name,
        ).first()
        if duplicate:
            form.name.errors.append(u'ผลผลิต/โครงการ/รายงานนี้มีอยู่แล้ว')
        else:
            report.name = name
            db.session.commit()
            flash(u'แก้ไขผลผลิต/โครงการ/รายงานเรียบร้อยแล้ว', 'success')
            return redirect(url_for('procurement.procurement_output_project_reports'))

    reports = ProcurementOutputProjectReport.query.order_by(
        ProcurementOutputProjectReport.name.asc()
    ).all()
    return render_template('procurement/output_project_reports.html', form=form, reports=reports,
                           editing_report=report, active_page='output_project_reports')


@procurement.route('/planning/output-project-reports/<int:report_id>/delete', methods=['POST'])
@login_required
def delete_procurement_output_project_report(report_id):
    report = ProcurementOutputProjectReport.query.get_or_404(report_id)
    if report.procurement_plans.count():
        flash(u'ไม่สามารถลบรายการนี้ได้ เนื่องจากมีแผนจัดซื้อจัดจ้างใช้งานอยู่', 'warning')
    else:
        db.session.delete(report)
        db.session.commit()
        flash(u'ลบผลผลิต/โครงการ/รายงานเรียบร้อยแล้ว', 'success')
    return redirect(url_for('procurement.procurement_output_project_reports'))


@procurement.route('/planning/funding-sources/<int:source_id>/delete', methods=['POST'])
@login_required
def delete_procurement_funding_source(source_id):
    source = ProcurementFundingSource.query.get_or_404(source_id)
    if source.procurement_plans.count() > 0:
        flash(u'ไม่สามารถลบแหล่งงบประมาณที่ถูกใช้งานในแผนการจัดซื้อจัดจ้างแล้วได้', 'warning')
    else:
        db.session.delete(source)
        db.session.commit()
        flash(u'ลบแหล่งงบประมาณเรียบร้อยแล้ว', 'success')
    return redirect(url_for('procurement.procurement_funding_sources'))


@procurement.route('/official/for-committee/login')
@login_required
@procurement_committee_permission.require()
def committee_first():
    today_bkk = datetime.now(bangkok).date()
    year_expr = func.extract('year', func.timezone('Asia/Bangkok', ProcurementCommitteeApproval.updated_at))

    total_approvals = ProcurementCommitteeApproval.query.order_by(None).count()
    approvals_today = ProcurementCommitteeApproval.query.filter(
        cast(func.timezone('Asia/Bangkok', ProcurementCommitteeApproval.updated_at), Date) == today_bkk
    ).order_by(None).count()
    pending_records = ProcurementRecord.query.outerjoin(ProcurementCommitteeApproval).filter(
        ProcurementCommitteeApproval.id.is_(None)
    ).order_by(None).count()
    flagged_assets = ProcurementCommitteeApproval.query.filter(
        ProcurementCommitteeApproval.asset_status.in_([u'เสื่อมสภาพ/รอจำหน่าย', u'หมดความจำเป็น'])
    ).order_by(None).count()

    yearly_approval_rows = db.session.query(
        year_expr.label('year'),
        func.count(ProcurementCommitteeApproval.id).label('total')
    ).filter(
        ProcurementCommitteeApproval.updated_at.isnot(None)
    ).group_by(
        year_expr
    ).order_by(
        year_expr.asc()
    ).all()

    yearly_flagged_rows = db.session.query(
        year_expr.label('year'),
        func.count(ProcurementCommitteeApproval.id).label('flagged')
    ).filter(
        ProcurementCommitteeApproval.updated_at.isnot(None),
        ProcurementCommitteeApproval.asset_status.in_([u'เสื่อมสภาพ/รอจำหน่าย', u'หมดความจำเป็น'])
    ).group_by(
        year_expr
    ).order_by(
        year_expr.asc()
    ).all()

    yearly_flagged_map = {int(row.year): int(row.flagged) for row in yearly_flagged_rows}
    yearly_stats = []
    for row in yearly_approval_rows:
        year_value = int(row.year)
        yearly_stats.append({
            'year': year_value,
            'approved': int(row.total),
            'flagged': yearly_flagged_map.get(year_value, 0)
        })

    stats = {
        'total_approvals': total_approvals,
        'approvals_today': approvals_today,
        'pending_records': pending_records,
        'flagged_assets': flagged_assets
    }

    return render_template(
        'procurement/committee_first_page.html',
        name=current_user,
        stats=stats,
        yearly_stats=yearly_stats
    )


# @procurement.route('/info/by-committee/view', methods=['GET', 'POST'])
# @login_required
# def view_procurement_by_committee():
#     start_date = None
#     end_date = None
#     form = ProcurementApprovalForm()
#     if request.method == 'POST':
#         if form.validate_on_submit():
#             start_date = datetime.strptime(form.updated_at.data, '%d-%m-%Y')
#             end_date = datetime.strptime(form.updated_at.data, '%d-%m-%Y')
#
#         else:
#             flash(form.errors, 'danger')
#     return render_template('procurement/view_procurement_by_committee.html',
#                             start_date=start_date, end_date=end_date, form=form)
@procurement.route('/info/by-committee/view')
@login_required
def view_procurement_by_committee():
    return render_template('procurement/view_procurement_by_committee.html')


@procurement.route('/api/data/committee')
def get_procurement_data_to_committee():
    draw = request.args.get('draw', type=int)
    start = request.args.get('start', type=int, default=0)
    length = request.args.get('length', type=int, default=10)
    search = (request.args.get('search[value]') or '').strip()

    latest_record_sq = db.session.query(
        ProcurementRecord.item_id.label('item_id'),
        func.max(ProcurementRecord.id).label('latest_record_id')
    ).group_by(ProcurementRecord.item_id).subquery()

    current_record = aliased(ProcurementRecord)
    approval_alias = aliased(ProcurementCommitteeApproval)
    approver_model = ProcurementCommitteeApproval.approver.property.mapper.class_
    approver_alias = aliased(approver_model)
    approver_personal_info_model = approver_model.personal_info.property.mapper.class_
    approver_personal_info_alias = aliased(approver_personal_info_model)

    base_query = db.session.query(
        ProcurementDetail,
        approval_alias,
        approver_personal_info_alias
    ).outerjoin(
        latest_record_sq,
        latest_record_sq.c.item_id == ProcurementDetail.id
    ).outerjoin(
        current_record,
        current_record.id == latest_record_sq.c.latest_record_id
    ).outerjoin(
        approval_alias,
        approval_alias.record_id == current_record.id
    ).outerjoin(
        approver_alias,
        approver_alias.id == approval_alias.approver_id
    ).outerjoin(
        approver_personal_info_alias,
        approver_personal_info_alias.id == approver_alias.personal_info_id
    )
    query = base_query

    if search:
        search_pattern = u'%{}%'.format(search)
        query = query.filter(db.or_(
            ProcurementDetail.procurement_no.ilike(search_pattern),
            ProcurementDetail.name.ilike(search_pattern),
            ProcurementDetail.erp_code.ilike(search_pattern)
        ))

    records_total = db.session.query(ProcurementDetail.id).count()
    records_filtered = query.order_by(None).count() if search else records_total
    results = query.offset(start).limit(length).all()

    data = []
    for item, approval, approver_personal_info in results:
        data.append({
            'name': item.name,
            'procurement_no': item.procurement_no,
            'erp_code': item.erp_code,
            'updated_at': approval.updated_at.strftime('%d/%m/%Y') if approval and approval.updated_at else '',
            'checking_result': approval.checking_result if approval else '',
            'approver': approver_personal_info.fullname if approver_personal_info else '',
            'status': approval.asset_status if approval else '',
            'approver_comment': approval.approval_comment if approval else ''
        })
    return jsonify({'data': data,
                    'recordsFiltered': records_filtered,
                    'recordsTotal': records_total,
                    'draw': draw,
                    })


@procurement.route('/by-committee/export', methods=['POST'])
@login_required
def export_by_committee_summary():
    start_date, end_date = request.form.get('datePicker').split('-')
    start_date = datetime.strptime(start_date.strip(), '%d/%m/%Y')
    end_date = datetime.strptime(end_date.lstrip(), '%d/%m/%Y')
    if not start_date == end_date:
        query = ProcurementCommitteeApproval.query.filter(func.timezone('Asia/Bangkok', ProcurementCommitteeApproval.updated_at)
            .between(start_date, end_date))
    else:
        query = ProcurementCommitteeApproval.query.filter(cast(func.timezone('Asia/Bangkok', ProcurementCommitteeApproval.updated_at), Date) == start_date)

    records = []
    columns = [
        u'รายการ',
        u'Inventory Number/ERP',
        u'สถานที่',
        u'หน่วย/ภาควิชา',
        u'วันที่รับ',
        u'ปีงบประมาณ',
        u'วัน-เวลาที่ตรวจ',
        u'ผลการตรวจสอบ',
        u'ผู้ตรวจสอบ',
        u'สถานะ',
        u'Comment'
    ]
    for approval in query:
        current_record = approval.record

        records.append({
        columns[0]: u"{}".format(current_record.item.name),
        columns[1]: u"{}".format(current_record.item.erp_code),
        columns[2]: u"{}".format(current_record.location),
        columns[3]: u"{}".format(current_record.item.org),
        columns[4]: u"{}".format(current_record.item.received_date),
        columns[5]: u"{}".format(current_record.item.budget_year),
        columns[6]: u"{}".format(approval.updated_at),
        columns[7]: u"{}".format(approval.checking_result),
        columns[8]: u"{}".format(approval.approver.personal_info.fullname),
        columns[9]: u"{}".format(approval.asset_status),
        columns[10]: u"{}".format(approval.approval_comment)
        })
    if records:
        df = pd.DataFrame(records)
    else:
        df = pd.DataFrame(columns=columns)

    df.to_excel('committee_summary.xlsx',
                index=False,
                columns=columns,
                encoding='utf-8')
    return send_file(os.path.join(os.getcwd(), 'committee_summary.xlsx'))


@procurement.route('/for-committee/search-info', methods=['GET', 'POST'])
@login_required
def search_erp_code_info():
    return render_template('procurement/committee_find_erp_code_to_approve.html')


@procurement.route('/api/data/search')
def get_procurement_search_data():

    draw = request.args.get('draw', type=int)
    start = request.args.get('start', type=int, default=0)
    length = request.args.get('length', type=int, default=10)
    search = request.args.get('search[value]', '').strip()

    base_query = ProcurementDetail.query.options(
        load_only(
            ProcurementDetail.id,
            ProcurementDetail.name,
            ProcurementDetail.procurement_no,
            ProcurementDetail.erp_code,
            ProcurementDetail.budget_year,
            ProcurementDetail.received_date,
            ProcurementDetail.available,
            ProcurementDetail.image_thumbnail_url,
            ProcurementDetail.image_url
        )
    )
    query = base_query

    if search:
        search_pattern = f'%{search}%'
        search_filters = [
            ProcurementDetail.name.ilike(search_pattern),
            ProcurementDetail.procurement_no.ilike(search_pattern),
            ProcurementDetail.erp_code.ilike(search_pattern),
            cast(ProcurementDetail.budget_year, String).ilike(search_pattern),
            cast(ProcurementDetail.received_date, String).ilike(search_pattern)
        ]

        # รองรับวันที่ในรูปแบบเดียวกับที่แสดงในตาราง เช่น 31/01/2026
        for date_format in ('%d/%m/%Y', '%d-%m-%Y'):
            try:
                searched_date = datetime.strptime(search, date_format).date()
                search_filters.append(ProcurementDetail.received_date == searched_date)
                break
            except ValueError:
                pass

        query = query.filter(or_(*search_filters))

    if search:
        records_filtered = query.order_by(None).count()
        records_total = base_query.order_by(None).count()
    else:
        records_total = base_query.order_by(None).count()
        records_filtered = records_total

    sortable_columns = {
        'name': ProcurementDetail.name,
        'procurement_no': ProcurementDetail.procurement_no,
        'erp_code': ProcurementDetail.erp_code,
        'budget_year': ProcurementDetail.budget_year,
        'received_date': ProcurementDetail.received_date,
        'available': ProcurementDetail.available,
    }
    ordering = []
    order_index = 0
    while f'order[{order_index}][column]' in request.args:
        column_index = request.args.get(f'order[{order_index}][column]', type=int)
        column_name = request.args.get(f'columns[{column_index}][data]')
        column = sortable_columns.get(column_name)
        if column is not None:
            direction = request.args.get(f'order[{order_index}][dir]', 'asc')
            ordering.append(column.desc() if direction == 'desc' else column.asc())
        order_index += 1

    # Break ties consistently so records do not move between pages.
    query = query.order_by(None).order_by(*ordering, ProcurementDetail.id.asc())
    results = query.offset(start).limit(length).all()

    data = []
    for item in results:
        image_thumbnail_url = item.generate_thumbnail_presigned_url()
        if not image_thumbnail_url and item.image_url:
            image_thumbnail_url = item.generate_presigned_url()

        data.append({
            'thumbnail': ('<img style="display:block; width:56px; height:56px; object-fit:cover;" '
                          'src="{}" alt="thumbnail">'.format(image_thumbnail_url)) if image_thumbnail_url else '',
            'view': '<a href="{}"><i class="fas fa-search"></i></a>'.format(
                url_for(
                    'procurement.view_procurement_for_mumt',
                    procurement_no=item.procurement_no
                )
            ),
            'check': '<a href="{}"><i class="far fa-check-circle"></i></a>'.format(
                url_for(
                    'procurement.view_procurement_on_scan',
                    procurement_no=item.procurement_no
                )
            ),
            'name': item.name,
            'procurement_no': item.procurement_no,
            'erp_code': item.erp_code,
            'budget_year': item.budget_year,
            'received_date': item.received_date.strftime('%d/%m/%Y') if item.received_date else '',
            'available': item.available
        })

    return jsonify({
        'data': data,
        'recordsFiltered': records_filtered,
        'recordsTotal': records_total,
        'draw': draw
    })


@procurement.route('/information/view')
@login_required
def view_procurement():
    return render_template('procurement/view_all_data.html')


@procurement.route('/api/data')
def get_procurement_data():

    draw = request.args.get('draw', type=int)
    start = request.args.get('start', type=int, default=0)
    length = request.args.get('length', type=int, default=10)
    search = request.args.get('search[value]', '').strip()

    base_query = ProcurementDetail.query.options(
        load_only(
            ProcurementDetail.id,
            ProcurementDetail.name,
            ProcurementDetail.procurement_no,
            ProcurementDetail.erp_code,
            ProcurementDetail.budget_year,
            ProcurementDetail.received_date,
            ProcurementDetail.available,
            ProcurementDetail.image_thumbnail_url,
            ProcurementDetail.image_url
        )
    )
    query = base_query

    # search
    if search:
        search_pattern = f'%{search}%'
        query = query.filter(db.or_(
            ProcurementDetail.procurement_no.ilike(search_pattern),
            ProcurementDetail.name.ilike(search_pattern),
            ProcurementDetail.erp_code.ilike(search_pattern),
            ProcurementDetail.available.ilike(search_pattern)
        ))

    # order
    direction = request.args.get('order[0][dir]', 'asc')
    col_idx = request.args.get('order[0][column]')
    col_name = request.args.get(f'columns[{col_idx}][data]')

    try:
        column = getattr(ProcurementDetail, col_name)
    except AttributeError:
        column = ProcurementDetail.received_date

    if direction == 'desc':
        column = column.desc()
    else:
        column = column.asc()

    query = query.order_by(column)

    # count
    if search:
        records_filtered = query.order_by(None).count()
        records_total = base_query.order_by(None).count()
    else:
        records_total = base_query.order_by(None).count()
        records_filtered = records_total

    # pagination
    results = query.offset(start).limit(length).all()

    data = []
    for item in results:
        image_thumbnail_url = item.generate_thumbnail_presigned_url()
        if not image_thumbnail_url and item.image_url:
            image_thumbnail_url = item.generate_presigned_url()

        data.append({
            'thumbnail': (
                '<div class="thumbnail-wrapper">'
                '<div class="thumbnail-loader"></div>'
                '<img class="thumbnail-image" style="display:block; width:56px; height:56px; object-fit:cover;" '
                'src="{}" alt="thumbnail">'
                '</div>'
            ).format(image_thumbnail_url) if image_thumbnail_url else '',
            'view': '<a href="{}"><i class="fas fa-eye"></i></a>'.format(
                url_for('procurement.view_qrcode', procurement_id=item.id)
            ),
            'edit': '<a href="{}"><i class="fas fa-edit"></i></a>'.format(
                url_for('procurement.edit_procurement', procurement_id=item.id)
            ),
            'name': item.name,
            'procurement_no': item.procurement_no,
            'erp_code': item.erp_code,
            'budget_year': item.budget_year,
            'received_date': item.received_date.strftime('%d/%m/%Y') if item.received_date else '',
            'available': item.available
        })

    return jsonify({
        'data': data,
        'recordsFiltered': records_filtered,
        'recordsTotal': records_total,
        'draw': draw
    })

@procurement.route('/information/updated')
@login_required
def view_procurement_updated():
    return render_template('procurement/view_all_data_is_updated.html')


@procurement.route('/api/data/updated')
def get_procurement_data_is_updated():

    draw = request.args.get('draw', type=int)
    start = request.args.get('start', type=int, default=0)
    length = request.args.get('length', type=int, default=10)
    latest_record_sq = db.session.query(
        ProcurementRecord.item_id.label('item_id'),
        func.max(ProcurementRecord.id).label('latest_record_id')
    ).group_by(ProcurementRecord.item_id).subquery()

    current_record = aliased(ProcurementRecord)
    status_model = ProcurementRecord.status.property.mapper.class_
    updater_model = ProcurementRecord.updater.property.mapper.class_
    location_model = ProcurementRecord.location.property.mapper.class_
    status_alias = aliased(status_model)
    updater_alias = aliased(updater_model)
    location_alias = aliased(location_model)

    base_query = db.session.query(
        ProcurementDetail,
        current_record,
        location_alias,
        status_alias,
        updater_alias
    ).outerjoin(
        latest_record_sq,
        latest_record_sq.c.item_id == ProcurementDetail.id
    ).outerjoin(
        current_record,
        current_record.id == latest_record_sq.c.latest_record_id
    ).outerjoin(
        location_alias,
        location_alias.id == current_record.location_id
    ).outerjoin(
        status_alias,
        status_alias.id == current_record.status_id
    ).outerjoin(
        updater_alias,
        updater_alias.id == current_record.updater_id
    )

    query = base_query

    # 3. Individual Column Search
    i = 0
    while True:
        col_data = request.args.get(f'columns[{i}][data]')
        if not col_data:
            break

        col_search_val = request.args.get(f'columns[{i}][search][value]', '').strip()

        if col_search_val:
            # ค้นหาใน Model หลัก
            if hasattr(ProcurementDetail, col_data):
                column_attr = getattr(ProcurementDetail, col_data)
                query = query.filter(column_attr.ilike(f'%{col_search_val}%'))

            # ค้นหาในส่วน Location (อ้างอิงตาม Model RoomResource)
            elif col_data == 'location':
                query = query.filter(or_(
                    location_alias.number.ilike(f'%{col_search_val}%'),
                    location_alias.location.ilike(f'%{col_search_val}%'),
                    location_alias.desc.ilike(f'%{col_search_val}%')
                ))
            elif col_data == 'status':
                query = query.filter(status_alias.status.ilike(f'%{col_search_val}%'))
            elif col_data == 'updater':
                query = query.filter(updater_alias.email.ilike(f'%{col_search_val}%'))

        i += 1

    # order
    direction = request.args.get('order[0][dir]', 'asc')
    col_idx = request.args.get('order[0][column]')
    col_name = request.args.get(f'columns[{col_idx}][data]')

    order_map = {
        'received_date': ProcurementDetail.received_date,
        'name': ProcurementDetail.name,
        'procurement_no': ProcurementDetail.procurement_no,
        'erp_code': ProcurementDetail.erp_code,
        'budget_year': ProcurementDetail.budget_year,
        'location': location_alias.location,
        'status': status_alias.status,
        'updater': updater_alias.email,
        'updated_at': current_record.updated_at,
    }
    column = order_map.get(col_name, ProcurementDetail.received_date)

    if direction == 'desc':
        column = column.desc()
    else:
        column = column.asc()

    query = query.order_by(column)

    # count
    records_total = db.session.query(ProcurementDetail.id).count()
    records_filtered = query.order_by(None).count()

    # pagination
    results = query.offset(start).limit(length).all()

    data = []
    for item, record, location, status, updater in results:
        image_thumbnail_url = item.generate_thumbnail_presigned_url()
        if not image_thumbnail_url and item.image_url:
            image_thumbnail_url = item.generate_presigned_url()

        thumbnail = (
            '<div class="thumbnail-wrapper">'
            '<div class="thumbnail-loader"></div>'
            '<img class="thumbnail-image" style="display:block; width:56px; height:56px; object-fit:cover;" '
            'src="{}" alt="thumbnail">'
            '</div>'
        ).format(image_thumbnail_url) if image_thumbnail_url else ''
        data.append({
            'thumbnail': thumbnail,
            'received_date': item.received_date.strftime('%d/%m/%Y') if item.received_date else '',
            'name': item.name,
            'procurement_no': item.procurement_no,
            'erp_code': item.erp_code,
            'budget_year': item.budget_year,
            'location': str(location or ''),
            'status': str(status or ''),
            'updater': str(updater or ''),
            'updated_at': str(record.updated_at or '') if record else '',
        })

    return jsonify({
        'data': data,
        'recordsFiltered': records_filtered,
        'recordsTotal': records_total,
        'draw': draw
    })


@procurement.route('/information/find', methods=['POST', 'GET'])
@login_required
def find_data():
    return render_template('procurement/find_data.html')


@procurement.route('/edit/<int:procurement_id>', methods=['GET', 'POST'])
@login_required
def edit_procurement(procurement_id):
    procurement = ProcurementDetail.query.get(procurement_id)
    form = ProcurementDetailForm(obj=procurement)
    if request.method == 'POST':
        form.populate_obj(procurement)
        current_record = procurement.current_record
        if current_record:
            current_record.updated_at = bangkok.localize(datetime.now())
            db.session.add(current_record)

        file = form.image_file_upload.data

        mime_type = file.mimetype
        file_name = '{}.{}'.format(procurement.erp_code, file.filename.split('.')[-1])
        file_data = file.stream.read()
        #print(f'Form {file.filename} and new file name {file_name}')
        if file and allowed_file(file.filename):
            img_name = file_name

            response = s3.put_object(
                Bucket=S3_BUCKET_NAME,
                Key=img_name,
                Body=file_data,
                ContentType=mime_type
            )
            procurement.image_url = img_name


        db.session.add(procurement)
        db.session.commit()
        flash(u'แก้ไขข้อมูลเรียบร้อย', 'success')
        return redirect(url_for('procurement.view_qrcode', procurement_id=procurement_id, url_next=url_for('procurement.view_procurement')))
    return render_template('procurement/edit_procurement.html', form=form, procurement=procurement,
                           url_callback=request.referrer)


# @procurement.route('information/report')
# @login_required
# def report_info():
#     data = ProcurementDetail.query
#     return render_template('procurement/report_info.html', data=data)


@procurement.route('/qrcode/view/<int:procurement_id>')
@login_required
def view_qrcode(procurement_id):
    item = ProcurementDetail.query.get(procurement_id)
    next_url = request.args.get('url_next', url_for('procurement.view_procurement'))
    return render_template('procurement/view_qrcode.html',
                           model=ProcurementRecord,
                           item=item, url_next=next_url)

def gen_image_url(procurement_image_url):
    url = s3.generate_presigned_url('get_object',
                                    Params={'Bucket': S3_BUCKET_NAME, 'Key': procurement_image_url},
                                    ExpiresIn=3600)  # when 604800 = 7 days
    return url

@procurement.route('/items/<int:item_id>/records/add', methods=['GET', 'POST'])
@login_required
def add_record(item_id):
    item = ProcurementDetail.query.get(item_id)
    current_record = item.current_record
    form = ProcurementUpdateRecordForm(obj=current_record)
    if request.method == 'POST':
        if form.validate_on_submit():
            new_record = ProcurementRecord()
            form.populate_obj(new_record)
            new_record.item_id = item_id
            new_record.updater = current_user
            new_record.updated_at = datetime.now(tz=bangkok)
            db.session.add(new_record)
            db.session.commit()
            flash(u'บันทึกสำเร็จ', 'success')
        else:
            for er in form.errors:
                flash(er, 'danger')
        return redirect(url_for('procurement.view_qrcode', procurement_id=item_id))
    return render_template('procurement/record_form.html', form=form, url_callback=request.referrer)


@procurement.route('/category/add', methods=['GET', 'POST'])
def add_category_ref():
    category = db.session.query(ProcurementCategory)
    form = ProcurementCategoryForm()
    if request.method == 'POST':
        if form.validate_on_submit():
            new_category = ProcurementCategory()
            form.populate_obj(new_category)
            db.session.add(new_category)
            db.session.commit()
            flash('New category has been added.', 'success')
            return redirect(url_for('procurement.add_procurement'))
    return render_template('procurement/category_ref.html', form=form, category=category, url_callback=request.referrer)


@procurement.route('/api/category-code')
def get_category_by_code():
    code = request.args.get('category_code')
    category = ProcurementCategory.query.filter_by(code=code).first()
    return jsonify({'category_id':category.id})


@procurement.route('/status/add', methods=['GET', 'POST'])
def add_status_ref():
    status = db.session.query(ProcurementStatus)
    form = ProcurementStatusForm()
    if request.method == 'POST':
        if form.validate_on_submit():
            new_status = ProcurementStatus()
            form.populate_obj(new_status)
            db.session.add(new_status)
            db.session.commit()
            flash('New status has been added.', 'success')
            return redirect(url_for('procurement.add_procurement'))
    return render_template('procurement/status_ref.html', form=form, status=status, url_callback=request.referrer)


@procurement.route('/qrcode/scanner')
def qrcode_scanner():
    return render_template('procurement/qr_scanner.html')


@procurement.route('/qrcode/render/<string:procurement_no>')
def qrcode_render(procurement_no):
    item = ProcurementDetail.query.filter_by(procurement_no=procurement_no)
    return render_template('procurement/qrcode_render.html',
                           item=item)


@procurement.route('/qrcode/list', methods=['GET', 'POST'])
def list_qrcode():
    session['selected_procurement_items_printing'] = []

    def all_page_setup(canvas, doc):
        canvas.saveState()
        # logo_image = ImageReader('app/static/img/mumt-logo.png')
        # canvas.drawImage(logo_image, 10, 700, width=250, height=100)
        canvas.restoreState()

    if request.method == "POST":
        pdf_buffer = io.BytesIO()
        doc = SimpleDocTemplate(pdf_buffer,
                                rightMargin=7,
                                leftMargin=5,
                                topMargin=32,
                                bottomMargin=0,
                                pagesize=(170, 150)
                                )
        data = []
        selected_item_ids = []
        seen_item_ids = set()
        for raw_item_id in request.form.getlist('selected_items'):
            item_id = str(raw_item_id).strip()
            if not item_id or item_id in seen_item_ids:
                continue
            seen_item_ids.add(item_id)
            selected_item_ids.append(item_id)

        for item_id in selected_item_ids:
            item = ProcurementDetail.query.get(int(item_id))
            if not item:
                continue

            base64_qr = item.generate_qrcode()
            img_ = io.BytesIO(b64decode(base64_qr))

            item.qrcode = 'GENERATE'
            db.session.commit()

            im = Image(img_, 50 * mm, 30 * mm, kind='bound')
            data.append(im)
            data.append(Paragraph('<para align=center leading=12><font size=12>{}</font></para>'
                                  .format(item.erp_code),
                                  style=style_sheet['ThaiStyle']))
            data.append(Paragraph('<para align=center leading=1><font size=10>{}</font></para>'
                                  .format(item.procurement_no),
                                  style=style_sheet['ThaiStyle']))
            data.append(PageBreak())
        if not data:
            flash(u'กรุณาเลือกรายการอย่างน้อย 1 รายการ', 'warning')
            return redirect(url_for('procurement.list_qrcode'))
        doc.build(data, onLaterPages=all_page_setup, onFirstPage=all_page_setup)
        if 'selected_procurement_items_printing' in session:
            del session['selected_procurement_items_printing']
        pdf_buffer.seek(0)
        return send_file(
            pdf_buffer,
            mimetype='application/pdf',
            as_attachment=True,
            download_name='qrcode.pdf'
        )

    return render_template('procurement/list_qrcode.html')


@procurement.route('/api/data/selected-items', methods=['POST'])
def select_items_for_printing_qrcode():
    if request.method == 'POST':
        items = ''
        print_items = session.get('selected_procurement_items_printing', [])
        selected_ids = []
        for _id in request.form.getlist('selected_items'):
            if _id not in print_items:
                print_items.append(_id)
                selected_ids.append(int(_id))
        session['selected_procurement_items_printing'] = print_items

        if not selected_ids:
            return items

        selected_items = ProcurementDetail.query.options(
            load_only(
                ProcurementDetail.id,
                ProcurementDetail.name,
                ProcurementDetail.procurement_no,
                ProcurementDetail.erp_code
            )
        ).filter(ProcurementDetail.id.in_(selected_ids)).all()
        item_by_id = {item.id: item for item in selected_items}

        for selected_id in selected_ids:
            item = item_by_id.get(selected_id)
            if not item:
                continue
            _id = str(selected_id)
            items += (u'<tr id="selected_row_{}" data-item-id="{}"><td>'
                      u'<a class="delete-selected-item has-text-danger" data-item-id="{}" title="Remove">'
                      u'<i class="fas fa-times"></i></a></td>'
                      u'<td>{}</td><td>{}</td><td>{}</td></tr>').format(_id, _id, _id, _id, item.name,
                                                                        item.procurement_no, item.erp_code)
        return items


@procurement.route('/api/data/selected-items/list')
def list_selected_items_for_printing_qrcode():
    print_items = session.get('selected_procurement_items_printing', [])
    if not print_items:
        return ''

    selected_ids = [int(_id) for _id in print_items if str(_id).isdigit()]
    if not selected_ids:
        return ''

    selected_items = ProcurementDetail.query.options(
        load_only(
            ProcurementDetail.id,
            ProcurementDetail.name,
            ProcurementDetail.procurement_no,
            ProcurementDetail.erp_code
        )
    ).filter(ProcurementDetail.id.in_(selected_ids)).all()
    item_by_id = {item.id: item for item in selected_items}

    rows = ''
    for selected_id in selected_ids:
        item = item_by_id.get(selected_id)
        if not item:
            continue
        _id = str(selected_id)
        rows += (u'<tr id="selected_row_{}" data-item-id="{}"><td>'
                 u'<a class="delete-selected-item has-text-danger" data-item-id="{}" title="Remove">'
                 u'<i class="fas fa-times"></i></a></td>'
                 u'<td>{}</td><td>{}</td><td>{}</td></tr>').format(_id, _id, _id, _id, item.name,
                                                                   item.procurement_no, item.erp_code)
    return rows


@procurement.route('/api/data/selected-items/remove', methods=['POST'])
def remove_selected_items_for_printing_qrcode():
    print_items = session.get('selected_procurement_items_printing', [])
    remove_ids = set(request.form.getlist('selected_items'))
    if remove_ids:
        print_items = [item_id for item_id in print_items if item_id not in remove_ids]
        session['selected_procurement_items_printing'] = print_items
    return '', 204


@procurement.route('/api/data/selected-items/clear', methods=['POST'])
def clear_selected_items_for_printing_qrcode():
    session['selected_procurement_items_printing'] = []
    return '', 204


@procurement.route('/api/data/qrcode/list')
def get_procurement_data_qrcode_list():
    draw = request.args.get('draw', type=int)
    start = request.args.get('start', type=int, default=0)
    length = request.args.get('length', type=int, default=10)
    search = (request.args.get('search[value]') or '').strip()
    direction = request.args.get('order[0][dir]', 'asc')
    col_idx = request.args.get('order[0][column]')
    col_name = request.args.get('columns[{}][data]'.format(col_idx))

    base_query = ProcurementDetail.query.options(
        load_only(
            ProcurementDetail.id,
            ProcurementDetail.name,
            ProcurementDetail.procurement_no,
            ProcurementDetail.erp_code,
            ProcurementDetail.budget_year,
            ProcurementDetail.received_date,
            ProcurementDetail.available
        )
    )
    query = base_query
    if search:
        search_pattern = u'%{}%'.format(search)
        query = query.filter(db.or_(
            ProcurementDetail.procurement_no.ilike(search_pattern),
            ProcurementDetail.name.ilike(search_pattern),
            ProcurementDetail.erp_code.ilike(search_pattern),
            ProcurementDetail.budget_year.ilike(search_pattern),
            ProcurementDetail.available.ilike(search_pattern)
        ))

    try:
        column = getattr(ProcurementDetail, col_name)
    except AttributeError:
        column = getattr(ProcurementDetail, 'erp_code')

    if direction == 'desc':
        column = column.desc()
    else:
        column = column.asc()
    query = query.order_by(column)

    records_total = base_query.order_by(None).count()
    records_filtered = query.order_by(None).count() if search else records_total
    results = query.offset(start).limit(length).all()

    data = []
    selected_items = set(session.get('selected_procurement_items_printing', []))
    for item in results:
        checked = ' checked' if str(item.id) in selected_items else ''
        data.append({
            'name': item.name,
            'procurement_no': item.procurement_no,
            'erp_code': item.erp_code,
            'budget_year': item.budget_year,
            'received_date': item.received_date.strftime('%d/%m/%Y') if item.received_date else '',
            'available': item.available,
            'select_item': (
            '<input class="is-checkradio qtable-checkbox" id="pro_no{}" type="checkbox" name="selected_items" value="{}"{}>'
            '<label for="pro_no{}"></label>').format(item.id, item.id, checked, item.id),
            'print': '<a href="{}"><i class="fas fa-print"></i></a>'.format(
                url_for('procurement.export_qrcode_pdf', procurement_id=item.id))
        })
    return jsonify({'data': data,
                    'recordsFiltered': records_filtered,
                    'recordsTotal': records_total,
                    'draw': draw,
                    })


@procurement.route('/qrcode/pdf/list/<int:procurement_id>')
def export_qrcode_pdf(procurement_id):
    procurement = ProcurementDetail.query.get(procurement_id)

    def all_page_setup(canvas, doc):
        canvas.saveState()
        # logo_image = ImageReader('app/static/img/mumt-logo.png')
        # canvas.drawImage(logo_image, 10, 700, width=250, height=100)
        canvas.restoreState()

    pdf_buffer = io.BytesIO()
    doc = SimpleDocTemplate(pdf_buffer,
                            rightMargin=7,
                            leftMargin=5,
                            topMargin=32,
                            bottomMargin=0,
                            pagesize=(170, 150)
                            )
    data = []

    base64_qr = procurement.generate_qrcode()

    img_ = io.BytesIO(b64decode(base64_qr))
    im = Image(img_, 50 * mm, 30 * mm, kind='bound')
    data.append(im)
    data.append(Paragraph('<para align=center leading=12><font size=12>{}</font></para>'
                          .format(procurement.erp_code),
                          style=style_sheet['ThaiStyle']))
    data.append(Paragraph('<para align=center leading=1><font size=10>{}</font></para>'
                          .format(procurement.procurement_no),
                          style=style_sheet['ThaiStyle']))
    doc.build(data, onLaterPages=all_page_setup, onFirstPage=all_page_setup)

    procurement.qrcode = 'GENERATE'
    db.session.commit()

    pdf_buffer.seek(0)
    return send_file(
        pdf_buffer,
        mimetype='application/pdf',
        as_attachment=True,
        download_name='qrcode.pdf'
    )


@procurement.route('/scan-qrcode', methods=['GET'])
@csrf.exempt
@login_required
def qrcode_scan():
    return render_template('procurement/qr_scanner.html')


@procurement.route('/scan-qrcode/mumt', methods=['GET'])
@csrf.exempt
@login_required
def qrcode_scan_mumt():
    return render_template('procurement/scan_qrcode_for_mumt.html')


@procurement.route('/scan-qrcode/user-scan-or-search', methods=['GET'])
@login_required
def user_scan_or_search():
    return render_template('procurement/user_scan_or_search.html')


@procurement.route('/scan-qrcode/user-find-item', methods=['GET'])
@login_required
def user_find_item():
    return render_template('procurement/user_find_item.html')


@procurement.route('/scan-qrcode/info/view')
@procurement.route('/scan-qrcode/info/view/procurement_no/<string:procurement_no>')
def view_procurement_on_scan(procurement_no=None):
    procurement_id = request.args.get('procurement_id')
    if procurement_id:
        item = ProcurementDetail.query.get(procurement_id)
    if procurement_no:
        item_count = ProcurementDetail.query.filter_by(procurement_no=procurement_no).count()
        if item_count > 1:
            return redirect(url_for('procurement.view_sub_items', procurement_no=procurement_no,
                                    next_view="procurement.view_procurement_on_scan"))
        else:
            item = ProcurementDetail.query.filter_by(procurement_no=procurement_no).first()

    return render_template('procurement/view_data_on_scan.html', item=item,
                           procurement_no=item.procurement_no, url_callback=request.referrer)


@procurement.route('/items/<int:procurement_id>/check', methods=['GET', 'POST'])
@login_required
def check_procurement(procurement_id):
    procurement = ProcurementDetail.query.get(procurement_id)
    current_record = procurement.current_record
    approval = current_record.approval if current_record else None
    if approval:
        form = ProcurementApprovalForm(obj=approval)
    else:
        form = ProcurementApprovalForm()
        approval = ProcurementCommitteeApproval()
    if request.method == 'POST':
        if form.validate_on_submit():
            form.populate_obj(approval)
            approval.approver = current_user
            approval.updated_at = datetime.now(tz=bangkok)
            if current_record:
                approval.record = current_record
            else:
                flash(u'ไม่พบประวัติรายการล่าสุด กรุณาเพิ่มรายการบันทึกก่อนตรวจสอบ', 'danger')
                return redirect(url_for('procurement.view_procurement_on_scan', procurement_no=procurement.procurement_no))
            db.session.add(approval)
            db.session.commit()
            flash(u'ตรวจสอบเรียบร้อย.', 'success')
        return redirect(url_for('procurement.view_procurement_on_scan', procurement_no=procurement.procurement_no))
    return render_template('procurement/approval_by_committee.html', form=form, procurement_no=procurement.procurement_no)


@procurement.route('/item/image/view')
def view_img_procurement():
    return render_template('procurement/view_img_procurement.html')


@procurement.route('/api/data/image/view')
def get_procurement_image_data():
    draw = request.args.get('draw', type=int)
    start = request.args.get('start', type=int, default=0)
    length = request.args.get('length', type=int, default=10)
    search = (request.args.get('search[value]') or '').strip()

    base_query = ProcurementDetail.query.options(
        load_only(
            ProcurementDetail.id,
            ProcurementDetail.name,
            ProcurementDetail.procurement_no,
            ProcurementDetail.erp_code,
            ProcurementDetail.image_url,
            ProcurementDetail.image_thumbnail_url
        )
    )
    query = base_query

    if search:
        search_pattern = u'%{}%'.format(search)
        query = query.filter(db.or_(
            ProcurementDetail.procurement_no.ilike(search_pattern),
            ProcurementDetail.name.ilike(search_pattern),
            ProcurementDetail.erp_code.ilike(search_pattern),
        ))

    records_total = base_query.order_by(None).count()
    records_filtered = query.order_by(None).count() if search else records_total
    results = query.offset(start).limit(length).all()

    data = []
    for item in results:
        full_image_url = item.generate_presigned_url()
        thumbnail_url = item.generate_thumbnail_presigned_url() or full_image_url
        view_img = (
            '<div class="thumbnail-wrapper">'
            '<div class="thumbnail-loader"></div>'
            '<img class="thumbnail-image" style="display:block; width:56px; height:56px; object-fit:cover;" '
            'id="base64image" src="{}" alt="thumbnail">'
            '</div>'
        ).format(thumbnail_url) if thumbnail_url else ''

        data.append({
            'view_img': view_img,
            'name': item.name,
            'procurement_no': item.procurement_no,
            'erp_code': item.erp_code,
            'img': '<a href="{}"><i class="fas fa-image"></a>'.format(
                url_for('procurement.add_img_procurement', procurement_id=item.id)),
            'edit': '<a href="{}"><i class="fas fa-edit"></i></a>'.format(
                url_for('procurement.edit_procurement', procurement_id=item.id)),
        })

    return jsonify({'data': data,
                    'recordsFiltered': records_filtered,
                    'recordsTotal': records_total,
                    'draw': draw,
                    })


@procurement.route('/item/<int:procurement_id>/img/add', methods=['GET', 'POST'])
@login_required
def add_img_procurement(procurement_id):
    procurement = ProcurementDetail.query.get(procurement_id)
    form = ProcurementAddImageForm(obj=procurement)
    if form.validate_on_submit():
        form.populate_obj(procurement)
        file = form.image_upload.data

        mime_type = file.mimetype
        file_name = '{}.{}'.format(procurement.erp_code, file.filename.split('.')[-1])
        file_data = file.stream.read()
        #print(f'Form {file.filename} and new file name {file_name}')
        if file and allowed_file(file.filename):
            img_name = file_name

            response = s3.put_object(
                Bucket=S3_BUCKET_NAME,
                Key=img_name,
                Body=file_data,
                ContentType=mime_type
            )
            procurement.image_url = img_name

        db.session.add(procurement)
        db.session.commit()
        flash(u'บันทึกรูปภาพสำเร็จ.', 'success')
        return redirect(url_for('procurement.view_img_procurement'))
        # Check Error
    else:
        for er in form.errors:
            flash(er, 'danger')
    return render_template('procurement/add_img_procurement.html', form=form, procurement_id=procurement_id,
                           procurement=procurement, url_callback=request.referrer)


@procurement.route('/scan-qrcode/location/status/update', methods=['GET'])
@csrf.exempt
@login_required
def update_location_and_status():
    return render_template('procurement/update_location_and_status.html')


@procurement.route('/scan-qrcode/info/location-status')
@procurement.route('/scan-qrcode/info/location-status/view/<string:procurement_no>')
def view_location_and_status_on_scan(procurement_no=None):
    procurement_id = request.args.get('procurement_id')
    if procurement_id:
        item = ProcurementDetail.query.get(procurement_id)
    if procurement_no:
        item_count = ProcurementDetail.query.filter_by(procurement_no=procurement_no).count()
        if item_count > 1:
            return redirect(url_for('procurement.view_sub_items', procurement_no=procurement_no,
                                    next_view="procurement.view_location_and_status_on_scan"))
        else:
            item = ProcurementDetail.query.filter_by(procurement_no=procurement_no).first()

    return render_template('procurement/view_location_and_status_on_scan.html', item=item,
                           procurement_no=item.procurement_no, url_callback=request.referrer)


@procurement.route('/scan-qrcode/info/mumt', methods=['GET', 'POST'])
@procurement.route('/scan-qrcode/info/mumt/view/<string:procurement_no>', methods=['GET', 'POST'])
@login_required
def view_procurement_for_mumt(procurement_no=None):
    from app.complaint_tracker.models import ComplaintAdmin, ComplaintRecord

    procurement_id = request.args.get('procurement_id')
    if procurement_id:
        item = ProcurementDetail.query.get(procurement_id)
    if procurement_no:
        items = ProcurementDetail.query.filter_by(procurement_no=procurement_no).all()
        from_scan = request.args.get('from_scan') == '1'
        if from_scan:
            for qr_item in items:
                qr_item.qr_code_attached = True
                db.session.add(qr_item)
            db.session.commit()
        item_count = len(items)
        if item_count > 1:
            return redirect(url_for('procurement.view_sub_items', procurement_no=procurement_no,
                                    next_view="procurement.view_procurement_for_mumt"))
        else:
            item = items[0] if items else None

    current_record = item.current_record
    location_display = ''
    if current_record and current_record.location:
        location_display = '{} {}'.format(
            current_record.location.number or '',
            current_record.location.location or ''
        ).strip()
    form = ProcurementLocationForm(obj=current_record)
    if request.method == 'POST':
        if current_record and form.validate_on_submit():
            form.populate_obj(current_record)
            qr_code_attached = request.form.get('qr_code_attached')
            if qr_code_attached == '1':
                item.qr_code_attached = True
            elif qr_code_attached == '0':
                item.qr_code_attached = False
            else:
                item.qr_code_attached = None
            item.comment = request.form.get('comment', '').strip() or None
            current_record.updater_id = current_user.id
            current_record.updated_at = arrow.now('Asia/Bangkok').datetime
            db.session.add(item)
            db.session.add(current_record)
            db.session.commit()
            flash('แก้ไขสถานที่เรียบร้อย', 'success')
            return redirect(url_for('procurement.view_procurement_for_mumt', procurement_no=item.procurement_no))
        for er in form.errors:
            flash("{} {}".format(er, form.errors[er]), 'danger')

    repair_history = (ComplaintRecord.query
                      .join(ComplaintRecord.procurements)
                      .filter(ProcurementDetail.procurement_no == item.procurement_no)
                      .distinct()
                      .order_by(ComplaintRecord.created_at.desc())
                      .all())
    repair_spare_parts_total = sum(record.grand_total for record in repair_history)
    repair_company_total = sum(
        company.repair_offer_price or 0
        for record in repair_history
        for company in record.repair_companies
    )
    total_repair_expense = repair_spare_parts_total + repair_company_total
    repair_record_ids_with_expense = {
        record.id for record in repair_history
        if record.grand_total > 0
        or any((company.repair_offer_price or 0) > 0 for company in record.repair_companies)
    }
    can_access_complaint_admin_index = ComplaintAdmin.query.filter_by(admin=current_user).first() is not None

    return render_template('procurement/view_procurement_for_mumt.html', item=item,
                           current_record=current_record, location_display=location_display, form=form,
                           repair_history=repair_history,
                           repair_spare_parts_total=repair_spare_parts_total,
                           repair_company_total=repair_company_total,
                           total_repair_expense=total_repair_expense,
                           repair_record_ids_with_expense=repair_record_ids_with_expense,
                           can_access_complaint_admin_index=can_access_complaint_admin_index,
                           procurement_no=item.procurement_no, url_callback=request.referrer)


@procurement.route('/<string:procurement_no>/sub-items')
@login_required
def view_sub_items(procurement_no):
    sub_items = ProcurementDetail.query.filter_by(procurement_no=procurement_no).all()
    next_view = request.args.get('next_view')
    return render_template('procurement/view_sub_items.html', next_view=next_view, sub_items=sub_items,
                           request_args=request.args, procurement_no=procurement_no)


@procurement.route('/room/add', methods=['GET', 'POST'])
@login_required
def add_room_ref():
    form = ProcurementRoomForm()
    if request.method == 'POST':
       new_room = RoomResource()
       form.populate_obj(new_room)
       db.session.add(new_room)
       db.session.commit()
       flash('New room has been added.', 'success')
       return redirect(url_for('procurement.view_room'))
    return render_template('procurement/room_ref.html', form=form, url_callback=request.referrer)


@procurement.route('/room/all')
@login_required
def view_room():
    room_list = []
    room = RoomResource.query.all()
    for r in room:
        record = {}
        record["id"] = r.id
        record["location"] = r.location
        record["number"] = r.number
        record["floor"] = r.floor
        record["desc"] = r.desc
        room_list.append(record)
    return render_template('procurement/view_room.html', room_list=room_list)


@procurement.route('/room/<int:room_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_room(room_id):
    room = RoomResource.query.get(room_id)
    form = ProcurementRoomForm(obj=room)
    if request.method == 'POST':
        if form.validate_on_submit():
            form.populate_obj(room)
            db.session.add(room)
            db.session.commit()
            flash(u'แก้ไขข้อมูลเรียบร้อย', 'success')
        return redirect(url_for('procurement.view_room', room_id=room_id))
    return render_template('procurement/edit_room.html',
                           room_id=room_id, form=form)


@procurement.route('/official/for-information-technology-and-maintenance/login')
def information_technology_first_page():
    return render_template('procurement/information_technology_first_page.html', name=current_user)


@procurement.route('/official/for-information-technology-and-maintenance/landing')
def landing_survey_info():
    return render_template('procurement/landing_survey_info.html')


@procurement.route('computer/<int:procurement_id>/checking/edit', methods=['GET', 'POST'])
def new_checking_computer_info(procurement_id):
    procurement = ProcurementDetail.query.get(procurement_id)
    if procurement.computer_info:
        computer_info = procurement.computer_info
        form = ProcurementComputerInfoForm(obj=computer_info)
    else:
        form = ProcurementComputerInfoForm()
        computer_info = None
    if form.validate_on_submit():
        if not computer_info:
            computer_info = ProcurementInfoComputer()
        form.populate_obj(computer_info)
        computer_info.detail_id = procurement_id
        db.session.add(computer_info)
        db.session.commit()
        flash(u'บันทึกข้อมูลสำเร็จ.', 'success')
    else:
        for er in form.errors:
            flash("{} {}".format(er, form.errors[er]), 'danger')
    return render_template('procurement/new_checking_computer_info.html',
                           form=form, procurement_id=procurement_id,
                           procurement_no=procurement.procurement_no,
                           computer_info=computer_info,
                           procurement=procurement)


@procurement.route('computer/check', methods=['GET', 'POST'])
def view_all_check_computer():
    return render_template('procurement/view_all_check_computer.html')


@procurement.route('api/computer/check')
def get_check_computer():
    query = ProcurementInfoComputer.query
    search = request.args.get('search[value]')
    query = query.filter(db.or_(
        ProcurementInfoComputer.computer_name.ilike(u'%{}%'.format(search))
    ))
    start = request.args.get('start', type=int)
    length = request.args.get('length', type=int)
    total_filtered = query.count()
    query = query.offset(start).limit(length)
    data = []
    for item in query:
        item_data = item.to_dict()
        item_data['survey_record'] = '<a href="{}" class="button is-small is-rounded is-info is-outlined">Survey</a>'.format(
            url_for('procurement.add_survey_computer_info', procurement_no=item.detail.procurement_no))
        item_data[
            'view_survey'] = '<a href="{}" class="button is-small is-rounded is-primary is-outlined">View</a>'.format(
            url_for('procurement.view_survey_computer_info', procurement_id=item.id))
        item_data['erp_code'] = u'{}'.format(item.detail.erp_code)
        item_data['procurement_no'] = u'{}'.format(item.detail.procurement_no)
        data.append(item_data)
    return jsonify({'data': data,
                    'recordsFiltered': total_filtered,
                    'recordsTotal': ProcurementInfoComputer.query.count(),
                    'draw': request.args.get('draw', type=int),
                    })


@procurement.route('/scan-qrcode/survey/new', methods=['GET'])
@csrf.exempt
def qrcode_scan_to_survey():
    return render_template('procurement/qr_code_scan_to_survey.html')


@procurement.route('/computer/survey/add/<string:procurement_no>', methods=['GET', 'POST'])
def add_survey_computer_info(procurement_no):
    procurement = ProcurementDetail.query.filter_by(procurement_no=procurement_no).first()
    form = ProcurementSurveyComputerForm()
    if form.validate_on_submit():
        survey_com = ProcurementSurveyComputer()
        form.populate_obj(survey_com)
        survey_com.surveyor = current_user
        survey_com.survey_date = bangkok.localize(datetime.now())
        survey_com.computer_info = procurement.computer_info
        db.session.add(survey_com)
        db.session.commit()
        flash(u'บันทึกข้อมูลสำเร็จ.', 'success')
        return redirect(url_for('procurement.new_checking_computer_info', procurement_id=procurement.id))
    else:
        for er in form.errors:
            flash("{} {}".format(er, form.errors[er]), 'danger')
    return render_template('procurement/add_survey_computer_info.html',
                           form=form, procurement=procurement, url_callback=request.referrer)


@procurement.route('/info-tests/view/<int:survey_id>')
def view_survey_computer_info(survey_id):
    survey = ProcurementSurveyComputer.query.get(survey_id)
    return render_template('procurement/view_survey_computer_info.html', survey=survey)


@procurement.route('/computer/erp_code/search')
@login_required
def computer_search_by_erp_code():
    return render_template('procurement/computer_search_by_erp_code.html')


@procurement.route('/list', methods=['POST', 'GET'])
@login_required
def computer_list():
    if request.method == 'GET':
        computers_detail = ProcurementDetail.query.filter(ProcurementDetail.erp_code.contains("41000"))
    else:
        erp_code = request.form.get('erp_code', None)
        if erp_code:
            computers_detail = ProcurementDetail.query.filter(ProcurementDetail.erp_code.like('%{}%'.format(erp_code)))
        else:
            computers_detail = []
        if request.headers.get('HX-Request') == 'true':
            return render_template('procurement/partials/computer_list.html', computers_detail=computers_detail)

    return render_template('procurement/computer_list.html', computers_detail=computers_detail)


@procurement.route('/borrow-return/index')
def index_borrow_detail():
    return render_template('procurement/borrow_detail_index.html', list_type='default')


@procurement.route('/borrow-return/available/<list_type>')
def procurement_available_list(list_type='timelineDay'):
    return render_template('procurement/procurement_available_list.html', list_type=list_type)


@procurement.route('/events/<int:borrow_id>', methods=['POST', 'GET'])
def show_detail_to_reserve(borrow_id=None):
    tz = pytz.timezone('Asia/Bangkok')
    if borrow_id:
        event = ProcurementBorrowDetail.query.get(borrow_id)
        if event:
            event.start_date = event.start_date.astimezone(tz)
            event.end_date = event.end_date.astimezone(tz)
            return render_template('procurement/borrow_event_detail.html', event=event)
    else:
        return 'No event ID specified.'


@procurement.route('/api/events')
def get_events():
    cal_start = request.args.get('start')
    cal_end = request.args.get('end')
    if cal_start:
        cal_start = parser.isoparse(cal_start)
    if cal_end:
        cal_end = parser.isoparse(cal_end)
    all_events = []
    for event in ProcurementBorrowDetail.query.filter(ProcurementBorrowDetail.start_date.between(cal_start, cal_end )):

        start = event.start_date
        end = event.end_date
        borrower = event.borrower
        if event.start_date:
            text_color = '#ffffff'
            bg_color = '#2b8c36'
            border_color = '#ffffff'
        else:
            text_color = '#000000'
            bg_color = '#f0f0f5'
            border_color = '#ff4d4d'
        evt = {
            'title': event.items.first().procurement_detail.name,
            'start': start.isoformat(),
            'end': end.isoformat(),
            'resourceId': borrower.fullname,
            'borderColor': border_color,
            'backgroundColor': bg_color,
            'textColor': text_color,
            'id': event.id,
        }
        all_events.append(evt)
    return jsonify(all_events)


@procurement.route('/reservation/new')
def new_reservation():
    return render_template('procurement/new_reservation.html')


@procurement.route('/list/search', methods=['POST', 'GET'])
def procurement_list():
    erp_code = request.form.get('erp_code', None)
    if erp_code:
        procurements = ProcurementDetail.query.filter_by(erp_code=erp_code)
    else:
        procurements = []

    return render_template('procurement/procurement_list.html', procurements=procurements)


@procurement.route('procurement_list/all', methods=['GET', 'POST'])
def view_all_procurement_to_borrow():
    return render_template('procurement/view_all_procurement_to_borrow.html')


@procurement.route('api/procurement_list/all')
def get_procurement_list():
    query = ProcurementDetail.query.filter_by(is_reserved=True)
    search = request.args.get('search[value]')
    query = query.filter(db.or_(
        ProcurementDetail.erp_code.ilike(u'%{}%'.format(search)),
        ProcurementDetail.procurement_no.ilike(u'%{}%'.format(search)),
        ProcurementDetail.name.ilike(u'%{}%'.format(search))
    ))
    start = request.args.get('start', type=int)
    length = request.args.get('length', type=int)
    total_filtered = query.count()
    query = query.offset(start).limit(length)
    data = []
    for item in query:
        item_data = item.to_dict()
        item_data['reserve'] = '<a href="{}" class="button is-small is-rounded is-info is-outlined">จอง</a>'.format(
            url_for('procurement.add_borrow_detail', procurement_no=item.procurement_no))
        data.append(item_data)
    return jsonify({'data': data,
                    'recordsFiltered': total_filtered,
                    'recordsTotal': ProcurementDetail.query.count(),
                    'draw': request.args.get('draw', type=int),
                    })


@procurement.route('/borrow-return/detail/add/<string:procurement_no>', methods=['GET', 'POST'])
def add_borrow_detail(procurement_no):
    procurement = ProcurementDetail.query.filter_by(procurement_no=procurement_no).first()
    form = ProcurementBorrowDetailForm()
    if form.validate_on_submit():
        borrow_detail = ProcurementBorrowDetail()
        form.populate_obj(borrow_detail)
        borrow_detail.borrower = current_user
        db.session.add(borrow_detail)
        db.session.commit()
        flash(u'บันทึกข้อมูลสำเร็จ.', 'success')
        return redirect(url_for('procurement.view_borrow_detail'))
    else:
        for er in form.errors:
            flash("{} {}".format(er, form.errors[er]), 'danger')
    return render_template('procurement/add_borrow_detail.html',
                           form=form, url_callback=request.referrer,
                           procurement_no=procurement_no,
                           procurement=procurement)


@procurement.route('procurement_list/reserve/all', methods=['GET', 'POST'])
def view_all_procurement_to_reserve():
    return render_template('procurement/view_all_procurement_to_reserve.html')


@procurement.route('api/procurement_list/reserve/all')
def get_procurement_to_reserve():
    query = ProcurementDetail.query
    search = request.args.get('search[value]')
    query = query.filter(db.or_(
        ProcurementDetail.erp_code.ilike(u'%{}%'.format(search)),
        ProcurementDetail.procurement_no.ilike(u'%{}%'.format(search)),
        ProcurementDetail.name.ilike(u'%{}%'.format(search))
    ))
    start = request.args.get('start', type=int)
    length = request.args.get('length', type=int)
    total_filtered = query.count()
    query = query.offset(start).limit(length)
    data = []
    for item in query:
        item_data = item.to_dict()
        item_data['add'] = '<a href="{}" class="button is-small is-rounded is-info is-outlined">View</a>'.format(
            url_for('procurement.view_desc_procurement_to_borrow', procurement_id=item.id))
        data.append(item_data)
    return jsonify({'data': data,
                    'recordsFiltered': total_filtered,
                    'recordsTotal': ProcurementDetail.query.count(),
                    'draw': request.args.get('draw', type=int),
                    })


@procurement.route('/desc/view/<int:procurement_id>')
def view_desc_procurement_to_borrow(procurement_id):
    item = ProcurementDetail.query.get(procurement_id)
    return render_template('procurement/view_desc_procurement_to_borrow.html',
                           item=item)


@procurement.route('/borrow/<int:procurement_id>/add')
def add_procurement_to_borrow(procurement_id):
    procurement_query = ProcurementDetail.query.filter_by(id=procurement_id).first()
    procurement_query.is_reserved = True if not procurement_query.is_reserved else False
    db.session.add(procurement_query)
    db.session.commit()
    flash(u'แก้ไขสถานะเรียบร้อยแล้ว', 'success')
    return redirect(url_for('procurement.view_all_procurement_to_reserve'))


@procurement.route('/api/procurements/reserved')
def get_procurement_to_reserved():
    procurement = ProcurementDetail.query.filter_by(is_reserved=True)
    resources = []
    for pc in procurement:
        resources.append({
            'id': pc.id,
            'title': pc.name,
            'erp':pc.erp_code
        })
    return jsonify(resources)


@procurement.route('/list/add-items', methods=['POST', 'GET'])
def list_add_items():
    form = ProcurementBorrowDetailForm()
    form.items.append_entry()
    item_form = form.items[-1]
    form_text = u'''
    <div class="field">
        <label class="label">{}</label>
        <div class="control">
            {}
        </div>
    </div>
    <div class="field-body">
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
    <div class="field">
        <label class="label">{}</label>
        <div class="control">
            {}
        </div>
    </div>
    '''.format(item_form.item.label, item_form.item(class_="input"),
               item_form.quantity.label, item_form.quantity(class_="input"),
               item_form.unit.label, item_form.unit(class_="input"),
               item_form.note.label, item_form.note(class_="textarea")
               )
    resp = make_response(form_text)
    return resp


@procurement.route('/list/delete-items', methods=['POST', 'GET'])
def delete_items():
    form = ProcurementBorrowDetailForm()
    if len(form.items.entries) > 1:
        form.items.pop_entry()
        alert = False
    else:
        alert = True
    form_text = ''
    for item_form in form.items.entries:
        form_text += u'''
            <div class="field">
                <label class="label">{}</label>
                <div class="control">
                    {}
                </div>
            </div>
             <div class="field-body">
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
            <div class="field">
                <label class="label">{}</label>
                <div class="control">
                    {}
                </div>
            </div>
            '''.format(item_form.item.label, item_form.item(class_="input"),
                       item_form.quantity.label, item_form.quantity(class_="input"),
                       item_form.unit.label, item_form.unit(class_="input"),
                       item_form.note.label, item_form.note(class_="textarea")
                       )
    resp = make_response(form_text)
    if alert:
        resp.headers['HX-Trigger-After-Swap'] = 'delete_warning'
    return resp


@procurement.route('/scan-qrcode/borrow', methods=['GET'])
@csrf.exempt
def qrcode_scan_to_borrow():
    return render_template('procurement/qr_code_scan_to_borrow.html')


@procurement.route('detail/borrow', methods=['GET', 'POST'])
def view_borrow_detail():
    return render_template('procurement/view_borrow_detail.html')


@procurement.route('api/detail/borrow')
def get_borrow_detail():
    query = ProcurementBorrowItem.query
    search = request.args.get('search[value]')
    query = query.filter(db.or_(
        ProcurementBorrowItem.item.ilike(u'%{}%'.format(search))
    ))
    start = request.args.get('start', type=int)
    length = request.args.get('length', type=int)
    total_filtered = query.count()
    query = query.offset(start).limit(length)
    data = []
    for item in query:
        item_data = item.to_dict()
        # item_data['view_record'] = '<a href="{}" class="button is-small is-rounded is-info is-outlined">View</a>'.format(
        #     url_for('procurement.add_survey_computer_info', procurement_no=item.detail.procurement_no))
        # item_data['print_record'] = '<a href="{}" class="button is-small is-rounded is-primary is-outlined">Print</a>'.format(
        #     url_for('procurement.view_survey_computer_info', procurement_id=item.id))
        # item_data['erp_code'] = u'{}'.format(item.procurement_detail.erp_code)
        item_data['purpose'] = u'{}'.format(item.borrow_detail.purpose)
        item_data['location_of_use'] = u'{}'.format(item.borrow_detail.location_of_use)
        data.append(item_data)
    return jsonify({'data': data,
                    'recordsFiltered': total_filtered,
                    'recordsTotal': ProcurementBorrowItem.query.count(),
                    'draw': request.args.get('draw', type=int),
                    })

# sarabun_font = TTFont('Sarabun', 'app/static/fonts/THSarabunNew.ttf')
# pdfmetrics.registerFont(sarabun_font)
# style_sheet = getSampleStyleSheet()
# style_sheet.add(ParagraphStyle(name='ThaiStyle', fontName='Sarabun'))
# style_sheet.add(ParagraphStyle(name='ThaiStyleNumber', fontName='Sarabun', alignment=TA_RIGHT))
# style_sheet.add(ParagraphStyle(name='ThaiStyleCenter', fontName='Sarabun', alignment=TA_CENTER))
#
#
# @procurement.route('/borrow-form/pdf/<int:borrow_id>')
# def export_borrow_form_pdf(borrow_id):
#     borrow_detail = ProcurementBorrowDetail.query.get(borrow_id)
#
#     def all_page_setup(canvas, doc):
#         canvas.saveState()
#         logo_image = ImageReader('app/static/img/logo-MU_black-white-2-1.png')
#         canvas.drawImage(logo_image, 200, 200, mask='auto')
#         canvas.restoreState()
#
#     doc = SimpleDocTemplate("app/borrow_form.pdf",
#                             rightMargin=20,
#                             leftMargin=20,
#                             topMargin=20,
#                             bottomMargin=10,
#                             )
#     no = borrow_detail.number
#     booking_date = borrow_detail.book_date
#     data = []
#
#     borrow_info = '''<font size=15>
#     {original}</font><br/><br/>
#     <font size=11>
#     เลขที่ {no}<br/>
#     วันที่ {booking_date}
#     </font>
#     '''
#     borrow_info_ori = borrow_info.format(original=u'ต้นฉบับ<br/>(Original)'.encode('utf-8'),
#                                            no=no,
#                                            booking_date=booking_date
#                                            )
#
#     header_content_ori = [[Paragraph(borrow_info_ori, style=style_sheet['ThaiStyle'])]]
#
#     header_styles = TableStyle([
#         ('VALIGN', (0, 0), (-1, -1), 'TOP'),
#         ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
#     ])
#
#     header_ori = Table(header_content_ori, colWidths=[150, 200, 50, 100])
#
#     header_ori.hAlign = 'CENTER'
#     header_ori.setStyle(header_styles)
#
#     form_borrow_detail = '''<para><font size=12>
#     ข้าพเจ้า {borrower}<br/>
#     ตำแหน่ง {position}
#     สังกัด คณะ/สถาบัน/ภาควิชา/หน่วยงาน {org}
#     โทร {telephone}
#     มือถือ {mobile_phone}
#     มีความประสงค์ขอยืมพัสดุของ คณะเทคนิคการแพทย์ มหาวิทยาลัยมหิดล<br/>
#     {}<br/>
#     เพื่อใช้ในงาน {}<br/>
#     ระบุเหตุผลความจำเป็น {}<br/>
#     สถานที่นำไปใช้งาน {} เลขที่ {} หมู่ที่ {} ถนน {} ตำบล/แขวง {} อำเภอ/เขต {} จังหวัด {} รหัสไปรษณีย์ {}
#     โดยมีกำหนดการยืมคืนในระหว่างวันที่ {} ถึง {}
#     &nbsp;และข้าพเจ้าขอนำส่งพัสดุในสภาพที่ใช้การได้ตามปกติ ภายใน 7 วันนับแต่วันที่ครบกำหนดการยืมโดยเป็นไปตามประกาศ มหาวิทยาลัยมหิดล
#     เรื่องหลักเกณฑ์และวิธีการยืมพัสดุของมหาวิทยาลัยมหิดล พ.ศ. 2563 ดังมีรายการยืมดังต่อไปนี้
#     </font></para>
#     '''.format(borrower=borrow_detail.borrower.encode('utf-8'),
#                position=borrow_detail.borrower.personal_info.position.encode('utf-8'),
#                org=borrow_detail.borrower.personal_info.org.encode('utf-8'),
#                telephone=borrow_detail.borrower.personal_info.telephone.encode('utf-8'),
#                mobile_phone=borrow_detail.borrower.personal_info.mobile_phone.encode('utf-8'),
#                type_of_purpose=borrow_detail.type_of_purpose.encode('utf-8'),
#                purpose=borrow_detail.purpose.encode('utf-8'),
#                reason=borrow_detail.reason.encode('utf-8'),
#                location_of_use=borrow_detail.location_of_use.encode('utf-8'),
#                address_number=borrow_detail.address_number.encode('utf-8'),
#                moo=borrow_detail.moo.encode('utf-8'),
#                road=borrow_detail.road.encode('utf-8'),
#                sub_district=borrow_detail.sub_district.encode('utf-8'),
#                district=borrow_detail.district.encode('utf-8'),
#                province=borrow_detail.province.encode('utf-8'),
#                postal_code=borrow_detail.postal_code.encode('utf-8'),
#                start_date=borrow_detail.start_date.encode('utf-8'),
#                end_date=borrow_detail.end_date.encode('utf-8')
#                )
#
#     form_detail = Table([[Paragraph(form_borrow_detail, style=style_sheet['ThaiStyle']),
#                     ]],
#                      colWidths=[580, 200]
#                      )
#     form_detail.setStyle(TableStyle([('ALIGN', (0, 0), (-1, -1), 'CENTER'),
#                                   ('VALIGN', (0, 0), (-1, -1), 'TOP')]))
#     items = [[Paragraph('<font size=10>ลำดับ</font>', style=style_sheet['ThaiStyleCenter']),
#               Paragraph('<font size=10>รายการ</font>', style=style_sheet['ThaiStyleCenter']),
#               Paragraph('<font size=10>รหัสพัสดุ</font>', style=style_sheet['ThaiStyleCenter']),
#               Paragraph('<font size=10>จำนวน</font>', style=style_sheet['ThaiStyleCenter']),
#               Paragraph('<font size=10>หน่วยนับ</font>', style=style_sheet['ThaiStyleCenter']),
#               Paragraph('<font size=10>หมายเหตุ</font>', style=style_sheet['ThaiStyleCenter']),
#               ]]
#
#     for n, item in enumerate(borrow_detail.items, start=1):
#         item_record = [Paragraph('<font size=12>{}</font>'.format(n), style=style_sheet['ThaiStyleCenter']),
#                 Paragraph('<font size=12>{}</font>'.format(item.item.encode('utf-8')), style=style_sheet['ThaiStyle']),
#                 Paragraph('<font size=12>{}</font>'.format(item.erp_code.encode('utf-8')), style=style_sheet['ThaiStyle']),
#                 Paragraph('<font size=12>{}</font>'.format(item.quantity.encode('utf-8')), style=style_sheet['ThaiStyle']),
#                 Paragraph('<font size=12>{}</font>'.format(item.unit.encode('utf-8')), style=style_sheet['ThaiStyle']),
#                 Paragraph('<font size=12>{}</font>'.format(item.note.encode('utf-8')), style=style_sheet['ThaiStyle']),
#                 ]
#         items.append(item_record)
#
#     n = len(items)
#     for i in range(5-n):
#         items.append([
#             Paragraph('<font size=12>&nbsp; </font>', style=style_sheet['ThaiStyleNumber']),
#             Paragraph('<font size=12> </font>', style=style_sheet['ThaiStyleNumber']),
#             Paragraph('<font size=12> </font>', style=style_sheet['ThaiStyleNumber']),
#         ])
#     item_table = Table(items, colWidths=[50, 450, 75])
#     item_table.setStyle(TableStyle([
#         ('BOX', (0, 0), (-1, 0), 0.25, colors.black),
#         ('BOX', (0, -1), (-1, -1), 0.25, colors.black),
#         ('BOX', (0, 0), (0, -1), 0.25, colors.black),
#         ('BOX', (1, 0), (1, -1), 0.25, colors.black),
#         ('BOX', (2, 0), (2, -1), 0.25, colors.black),
#         ('BOX', (3, 0), (3, -1), 0.25, colors.black),
#         ('BOX', (4, 0), (4, -1), 0.25, colors.black),
#         ('BOTTOMPADDING', (0, 0), (-1, 0), 10),
#         ('BOTTOMPADDING', (0, -1), (-1, -1), 10),
#         ('BOTTOMPADDING', (0, -2), (-1, -2), 10),
#     ]))
#     item_table.setStyle([('VALIGN', (0, 0), (-1, -1), 'MIDDLE')])
#     item_table.setStyle([('SPAN', (0, -1), (1, -1))])
   # # ผู้ยืม
   #  sign_text = Paragraph(
   #      '<br/><font size=12>............................................................................ ผู้ยืม<br/></font>',
   #      style=style_sheet['ThaiStyle'])
   #  borrower = [[sign_text,
   #              Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
   #              Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
   #  borrower_officer = Table(borrower, colWidths=[0, 80, 20])
   #  fullname = Paragraph(
   #      '<font size=12>({})<br/></font>'.format(borrow_detail.borrower.personal_info.fullname.encode('utf-8')),
   #      style=style_sheet['ThaiStyle'])
   #  personal_info = [[fullname,
   #                    Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
   #  borrower_personal_info = Table(personal_info, colWidths=[0, 30, 20])
   #  # หัวหน้าหน่วยงานผู้ยืม
   #  sign_text = Paragraph(
   #      '<br/><font size=12>............................................................................ หัวหน้าหน่วยงานผู้ยืม<br/></font>',
   #      style=style_sheet['ThaiStyle'])
   #  receive = [[sign_text,
   #              Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
   #              Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
   #  receive_officer = Table(receive, colWidths=[0, 80, 20])
   #  fullname = Paragraph(
   #      '<font size=12>({})<br/></font>'.format(borrow_detail.borrower.personal_info.fullname.encode('utf-8')),
   #      style=style_sheet['ThaiStyle'])
   #  personal_info = [[fullname,
   #                    Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
   #  hrad_borrower_personal_info = Table(personal_info, colWidths=[0, 30, 20])
   #
   #  position = Paragraph('<font size=12>..............{}..................... ตำแหน่ง / POSITION </font>'.format(
   #      borrow_detail.borrower.personal_info.position.encode('utf-8')),
   #                       style=style_sheet['ThaiStyle'])
   #  position_info = [[position,
   #                    Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
   #  hrad_borrower_position = Table(position_info, colWidths=[0, 80, 20])
   #
   #  notice_text = '''<para align=left><font size=10>
   #  ส่วนที่ 2 สำหรับผู้อนุมัติ : หัวหน้าส่วนงาน </font></para>
   #  '''
   #  notice = Table([[Paragraph(notice_text, style=style_sheet['ThaiStyle'])]])
   #  #หัวหน้าส่วนงาน
   #  sign_text = Paragraph('<br/><font size=12>............................................................................ หัวหน้าหน่วยพัสดุ<br/></font>',
   #                        style=style_sheet['ThaiStyle'])
   #  receive = [[sign_text,
   #                    Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
   #                    Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
   #  receive_officer = Table(receive, colWidths=[0, 80, 20])
   #
   #  fullname = Paragraph('<font size=12>({})<br/></font>'.format(borrow_detail.borrower.personal_info.fullname.encode('utf-8')),
   #                       style=style_sheet['ThaiStyle'])
   #  personal_info = [[fullname,
   #              Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
   #  head_personal_info = Table(personal_info, colWidths=[0, 30, 20])
   #
   #  position = Paragraph('<font size=12>..............{}..................... ตำแหน่ง / POSITION </font>'.format(borrow_detail.borrower.personal_info.position.encode('utf-8')),
   #                       style=style_sheet['ThaiStyle'])
   #  position_info = [[position,
   #                    Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
   #  head_position = Table(position_info, colWidths=[0, 80, 20])
   #  # หัวหน้าหน่วยพัสดุ
   #  sign_text = Paragraph(
   #      '<br/><font size=12>............................................................................ หัวหน้าหน่วยพัสดุ<br/></font>',
   #      style=style_sheet['ThaiStyle'])
   #  receive = [[sign_text,
   #              Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
   #              Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
   #  receive_officer = Table(receive, colWidths=[0, 80, 20])
   #
   #  fullname = Paragraph(
   #      '<font size=12>({})<br/></font>'.format(borrow_detail.borrower.personal_info.fullname.encode('utf-8')),
   #      style=style_sheet['ThaiStyle'])
   #  personal_info = [[fullname,
   #                    Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
   #  head_procurement_personal_info = Table(personal_info, colWidths=[0, 30, 20])
   #
   #  position = Paragraph('<font size=12>..............{}..................... ตำแหน่ง / POSITION </font>'.format(
   #      borrow_detail.borrower.personal_info.position.encode('utf-8')),
   #                       style=style_sheet['ThaiStyle'])
   #  position_info = [[position,
   #                    Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
   #  head_procurementposition = Table(position_info, colWidths=[0, 80, 20])

    # data.append(form_detail)
    # data.append(Spacer(1, 12))
    # data.append(Spacer(1, 6))
    # data.append(item_table)
    # data.append(Spacer(1, 6))
    # data.append(Spacer(1, 12))
    # data.append(PageBreak())
    # doc.build(data, onLaterPages=all_page_setup, onFirstPage=all_page_setup)
    #
    # return send_file('borrow_form.pdf')


@procurement.route('check-instruments/all', methods=['GET', 'POST'])
def view_all_procurement_to_check_instruments():
    return render_template('procurement/view_all_procurement_to_check_instruments.html')


@procurement.route('api/check-instruments/all')
def get_procurement_to_check_instruments():
    draw = request.args.get('draw', type=int)
    start = request.args.get('start', type=int, default=0)
    length = request.args.get('length', type=int, default=10)
    search = (request.args.get('search[value]') or '').strip()
    only_instruments = request.args.get('only_instruments', '1') == '1'

    base_query = ProcurementDetail.query.options(
        load_only(
            ProcurementDetail.id,
            ProcurementDetail.name,
            ProcurementDetail.erp_code,
            ProcurementDetail.procurement_no,
            ProcurementDetail.image_url,
            ProcurementDetail.image_thumbnail_url,
            ProcurementDetail.is_instruments
        )
    )
    if only_instruments:
        base_query = base_query.filter(ProcurementDetail.is_instruments.is_(True))

    query = base_query
    if search:
        search_pattern = u'%{}%'.format(search)
        query = query.filter(db.or_(
            ProcurementDetail.erp_code.ilike(search_pattern),
            ProcurementDetail.procurement_no.ilike(search_pattern),
            ProcurementDetail.name.ilike(search_pattern)
        ))

    records_total = base_query.order_by(None).count()
    records_filtered = query.order_by(None).count() if search else records_total
    results = query.offset(start).limit(length).all()

    data = []
    for item in results:
        image_thumbnail_url = item.generate_thumbnail_presigned_url()
        if not image_thumbnail_url and item.image_url:
            image_thumbnail_url = item.generate_presigned_url()

        thumbnail = (
            '<div class="thumbnail-wrapper">'
            '<div class="thumbnail-loader"></div>'
            '<img class="thumbnail-image" style="display:block; width:56px; height:56px; object-fit:cover;" '
            'src="{}" alt="thumbnail">'
            '</div>'
        ).format(image_thumbnail_url) if image_thumbnail_url else ''

        data.append({
            'thumbnail': thumbnail,
            'name': item.name,
            'erp_code': item.erp_code,
            'add': '<a href="{}" class="button is-small is-rounded is-info is-outlined">View</a>'.format(
                url_for('procurement.view_desc_procurement_to_check_instruments', procurement_id=item.id))
        })
    return jsonify({'data': data,
                    'recordsFiltered': records_filtered,
                    'recordsTotal': records_total,
                    'draw': draw,
                    })


@procurement.route('/instruments/view/<int:procurement_id>')
def view_desc_procurement_to_check_instruments(procurement_id):
    item = ProcurementDetail.query.get(procurement_id)
    return render_template('procurement/view_desc_procurement_to_check_instruments.html',
                           item=item)


@procurement.route('/instruments/<int:procurement_id>/change-instruments-status')
def instruments_change_status(procurement_id):
    procurement_query = ProcurementDetail.query.filter_by(id=procurement_id).first()
    procurement_query.is_instruments = True if not procurement_query.is_instruments else False
    db.session.add(procurement_query)
    db.session.commit()
    flash(u'แก้ไขสถานะเรียบร้อยแล้ว', 'success')
    return redirect(url_for('procurement.view_all_procurement_to_check_instruments'))


@procurement.route('audio-visual-equipment/view', methods=['GET', 'POST'])
def view_all_procurement_for_audio_visual_equipment():
    return render_template('procurement/view_all_procurement_for_audio_visual_equipment.html')


@procurement.route('api/audio-visual-equipment/list')
def get_procurement_for_audio_visual_equipment():
    draw = request.args.get('draw', type=int)
    start = request.args.get('start', type=int, default=0)
    length = request.args.get('length', type=int, default=10)
    search = (request.args.get('search[value]') or '').strip()
    only_audio_visual = request.args.get('only_audio_visual', '1') == '1'

    base_query = ProcurementDetail.query.options(
        load_only(
            ProcurementDetail.id,
            ProcurementDetail.name,
            ProcurementDetail.erp_code,
            ProcurementDetail.procurement_no,
            ProcurementDetail.image_url,
            ProcurementDetail.image_thumbnail_url,
            ProcurementDetail.is_audio_visual_equipment
        )
    )
    if only_audio_visual:
        base_query = base_query.filter(ProcurementDetail.is_audio_visual_equipment.is_(True))

    query = base_query
    if search:
        search_pattern = u'%{}%'.format(search)
        query = query.filter(db.or_(
            ProcurementDetail.erp_code.ilike(search_pattern),
            ProcurementDetail.procurement_no.ilike(search_pattern),
            ProcurementDetail.name.ilike(search_pattern)
        ))

    records_total = base_query.order_by(None).count()
    records_filtered = query.order_by(None).count() if search else records_total
    results = query.offset(start).limit(length).all()

    data = []
    for item in results:
        image_thumbnail_url = item.generate_thumbnail_presigned_url()
        if not image_thumbnail_url and item.image_url:
            image_thumbnail_url = item.generate_presigned_url()

        thumbnail = (
            '<div class="thumbnail-wrapper">'
            '<div class="thumbnail-loader"></div>'
            '<img class="thumbnail-image" style="display:block; width:56px; height:56px; object-fit:cover;" '
            'src="{}" alt="thumbnail">'
            '</div>'
        ).format(image_thumbnail_url) if image_thumbnail_url else ''

        data.append({
            'thumbnail': thumbnail,
            'name': item.name,
            'erp_code': item.erp_code,
            'is_audio_visual_equipment': 'Yes' if item.is_audio_visual_equipment else 'No',
            'add': '<a href="{}" class="button is-small is-rounded is-info is-outlined">View</a>'.format(
                url_for('procurement.view_desc_procurement_for_audio_visual_equipment', procurement_id=item.id))
        })
    return jsonify({'data': data,
                    'recordsFiltered': records_filtered,
                    'recordsTotal': records_total,
                    'draw': draw,
                    })


@procurement.route('/audio-visual-equipment/view/<int:procurement_id>')
def view_desc_procurement_for_audio_visual_equipment(procurement_id):
    item = ProcurementDetail.query.get(procurement_id)
    return render_template('procurement/view_desc_procurement_for_audio_visual_equipment.html',
                           item=item)


@procurement.route('/audio-visual-equipment/<int:procurement_id>/update')
def update_to_audio_visual_equipment(procurement_id):
    procurement_query = ProcurementDetail.query.filter_by(id=procurement_id).first()
    procurement_query.is_audio_visual_equipment = True if not procurement_query.is_audio_visual_equipment else False
    db.session.add(procurement_query)
    db.session.commit()
    flash(u'แก้ไขสถานะเรียบร้อยแล้ว', 'success')
    return redirect(url_for('procurement.view_all_procurement_for_audio_visual_equipment'))


@procurement.route('/repair_landing')
@login_required
def repair_landing():
    return render_template('procurement/repair_landing.html')


@procurement.route('/repair/erp_code/search')
@login_required
def search_by_erp_code_with_repair_online():
    return render_template('procurement/search_by_erp_code_with_repair_online.html')


@procurement.route('/repair/erp_code/search/list', methods=['POST', 'GET'])
@login_required
def erp_code_procurement_list():
    if request.method == 'GET':
        procurement_detail = ProcurementDetail.query.all()
    else:
        erp_code = request.form.get('erp_code', None)
        if erp_code:
            procurement_detail = ProcurementDetail.query.filter(ProcurementDetail.erp_code.like('%{}%'.format(erp_code)))
        else:
            procurement_detail = []
        if request.headers.get('HX-Request') == 'true':
            return render_template('procurement/partials/erp_code_procurement_list.html', procurement_detail=procurement_detail)
    return render_template('procurement/erp_code_procurement_list.html', procurement_detail=procurement_detail)


@procurement.route('/repair/<int:procurement_id>/add', methods=['GET', 'POST'])
@login_required
def add_repair_online_service(procurement_id):
    form = ProcurementRequireForm()
    item = ProcurementDetail.query.get(procurement_id)
    if item.repair_records:
        repair_records = item.repair_records
    if form.validate_on_submit():
        add_record = ProcurementRequire()
        form.populate_obj(add_record)
        add_record.detail_id = procurement_id
        add_record.notice_date = bangkok.localize(datetime.now())
        db.session.add(add_record)
        db.session.commit()
        flash(u'บันทึกการแจ้งซ่อมเรียบร้อย', 'success')
    return render_template('procurement/add_repair_online_service.html',
                           form=form, procurement_id=procurement_id,
                           item=item, url_next=url_for('procurement.search_by_erp_code_with_repair_online'),
                           repair_records=repair_records, url_callback=request.referrer)


@procurement.route('/repair/<int:procurement_id>/view/<int:repair_id>')
def view_repair_info(repair_id, procurement_id):
    repair_record = ProcurementRequire.query.get(repair_id)
    return render_template('procurement/view_repair_info.html',
                           repair_record=repair_record,
                           procurement_id=procurement_id)


@procurement.route('repair/all', methods=['GET', 'POST'])
def view_all_repair_online_history():
    return render_template('procurement/view_all_repair_online_history.html')


@procurement.route('api/repair_online_history/all')
def get_repair_online_history():
    query = ProcurementRequire.query.filter_by(staff_id=current_user.id)
    search = request.args.get('search[value]')
    query = query.join(ProcurementDetail, aliased=True).filter(or_(
        ProcurementDetail.erp_code.ilike(u'%{}%'.format(search)),
        ProcurementDetail.procurement_no.ilike(u'%{}%'.format(search)),
        ProcurementDetail.name.ilike(u'%{}%'.format(search))
    ))
    start = request.args.get('start', type=int)
    length = request.args.get('length', type=int)
    total_filtered = query.count()
    query = query.offset(start).limit(length)
    data = []
    for item in query:
        item_data = item.to_dict()
        item_data['name'] = u'{}'.format(item.detail.name)
        item_data['erp_code'] = u'{}'.format(item.detail.erp_code)
        item_data['procurement_no'] = u'{}'.format(item.detail.procurement_no)
        item_data['notice_date'] = item_data['notice_date'].strftime('%d/%m/%Y') if item_data[
            'notice_date'] else ''
        item_data['status'] = u"รอดำเนินการ"
        data.append(item_data)
    return jsonify({'data': data,
                    'recordsFiltered': total_filtered,
                    'recordsTotal': ProcurementRequire.query.count(),
                    'draw': request.args.get('draw', type=int),
                    })


@procurement.route('repair/qrcode/scan')
@login_required
def scan_qrcode_to_repair_online():
    return render_template('procurement/scan_qrcode_to_repair_online.html')


@procurement.route('/<string:procurement_no>/sub-procurements')
@login_required
def view_sub_procurements(procurement_no):
    sub_procurement = ProcurementDetail.query.filter_by(procurement_no=procurement_no).all()
    next_view = request.args.get('next_view')
    return render_template('procurement/view_sub_procurements.html', next_view=next_view, sub_procurement=sub_procurement,
                           request_args=request.args, procurement_no=procurement_no)


@procurement.route('/scan-qrcode/info/repair')
@procurement.route('/scan-qrcode/info/repair/procurement_no/<string:procurement_no>')
def view_procurement_to_repair_online(procurement_no=None):
    procurement_id = request.args.get('procurement_id')
    if procurement_id:
        item = ProcurementDetail.query.get(procurement_id)
    if procurement_no:
        item_count = ProcurementDetail.query.filter_by(procurement_no=procurement_no).count()
        if item_count > 1:
            return redirect(url_for('procurement.view_sub_procurements', procurement_no=procurement_no,
                                    next_view="procurement.view_procurement_to_repair_online"))
        else:
            item = ProcurementDetail.query.filter_by(procurement_no=procurement_no).first()

    return render_template('procurement/view_procurement_info_to_repair_online.html', item=item,
                           procurement_no=item.procurement_no, url_callback=request.referrer)


@procurement.route('repair/for-information-technology-and-maintenance/all', methods=['GET', 'POST'])
def view_all_repair_online_history_by_it_and_maintenance():
    return render_template('procurement/view_all_repair_online_history_by_it_and_maintenance.html')


@procurement.route('api/repair_online_history/for-information-technology-and-maintenance/all')
def get_repair_online_history_by_it_and_maintenance():
    query = ProcurementRequire.query
    search = request.args.get('search[value]')
    query = query.join(ProcurementDetail, aliased=True).filter(or_(
        ProcurementDetail.erp_code.ilike(u'%{}%'.format(search)),
        ProcurementDetail.procurement_no.ilike(u'%{}%'.format(search)),
        ProcurementDetail.name.ilike(u'%{}%'.format(search))
    ))
    start = request.args.get('start', type=int)
    length = request.args.get('length', type=int)
    total_filtered = query.count()
    query = query.offset(start).limit(length)
    data = []
    for item in query:
        item_data = item.to_dict()
        item_data['name'] = u'{}'.format(item.detail.name)
        item_data['erp_code'] = u'{}'.format(item.detail.erp_code)
        item_data['procurement_no'] = u'{}'.format(item.detail.procurement_no)
        item_data['notice_date'] = item_data['notice_date'].strftime('%d/%m/%Y') if item_data[
            'notice_date'] else ''
        item_data['status'] = u"รอดำเนินการ"
        item_data['detail'] = '<a href="{}" class="button is-small is-rounded is-info is-outlined">รับทราบ</a>'.format(
            url_for('procurement.view_desc_procurement_to_check_instruments', procurement_id=item.id))
        data.append(item_data)
    return jsonify({'data': data,
                    'recordsFiltered': total_filtered,
                    'recordsTotal': ProcurementRequire.query.count(),
                    'draw': request.args.get('draw', type=int),
                    })


@procurement.route('/transfer/index', methods=['GET'])
@csrf.exempt
def transfer_index():
    return render_template('procurement/transfer_index.html')


@procurement.route('/transfer/search')
@login_required
def search_all_procurement():
    return render_template('procurement/search_all_procurement.html')


@procurement.route('/transfer/list', methods=['POST', 'GET'])
@login_required
def procurement_item():
    if request.method == 'GET':
        erp_code = request.args.get('erp_code', '').strip()
        return render_template('procurement/procurement_item.html', erp_code=erp_code)
    else:
        erp_code = request.form.get('erp_code', None)
        if len(erp_code) > 4:
            procurements = ProcurementDetail.query.filter(ProcurementDetail.erp_code.like('%{}%'.format(erp_code)))
        else:
            procurements = []
        if request.headers.get('HX-Request') == 'true':
            return render_template('procurement/partials/procurement_item.html', procurements=procurements)
    return render_template('procurement/procurement_item.html', erp_code=(erp_code or '').strip())


@procurement.route('/transfer/list/data')
@login_required
def procurement_item_data():
    draw = request.args.get('draw', type=int)
    start = request.args.get('start', type=int, default=0)
    length = request.args.get('length', type=int, default=10)
    search = (request.args.get('search[value]') or '').strip()
    erp_code = (request.args.get('erp_code') or '').strip()

    base_query = ProcurementDetail.query.options(
        load_only(
            ProcurementDetail.id,
            ProcurementDetail.erp_code,
            ProcurementDetail.procurement_no,
            ProcurementDetail.name,
            ProcurementDetail.received_date,
            ProcurementDetail.available,
            ProcurementDetail.image_url,
            ProcurementDetail.image_thumbnail_url
        )
    )
    query = base_query

    if erp_code:
        query = query.filter(ProcurementDetail.erp_code.ilike(f'%{erp_code}%'))

    if search:
        search_pattern = f'%{search}%'
        query = query.filter(db.or_(
            ProcurementDetail.erp_code.ilike(search_pattern),
            ProcurementDetail.procurement_no.ilike(search_pattern),
            ProcurementDetail.name.ilike(search_pattern),
            ProcurementDetail.available.ilike(search_pattern)
        ))

    direction = request.args.get('order[0][dir]', 'asc')
    col_idx = request.args.get('order[0][column]')
    col_name = request.args.get(f'columns[{col_idx}][data]')
    order_map = {
        'erp_code': ProcurementDetail.erp_code,
        'procurement_no': ProcurementDetail.procurement_no,
        'name': ProcurementDetail.name,
        'received_date': ProcurementDetail.received_date,
        'available': ProcurementDetail.available,
    }
    column = order_map.get(col_name, ProcurementDetail.received_date)
    query = query.order_by(column.desc() if direction == 'desc' else column.asc())

    records_total = base_query.order_by(None).count()
    if erp_code:
        records_total = base_query.filter(ProcurementDetail.erp_code.ilike(f'%{erp_code}%')).order_by(None).count()
    records_filtered = query.order_by(None).count() if search else records_total
    results = query.offset(start).limit(length).all()

    data = []
    for item in results:
        image_thumbnail_url = item.generate_thumbnail_presigned_url()
        if not image_thumbnail_url and item.image_url:
            image_thumbnail_url = item.generate_presigned_url()

        thumbnail = (
            '<div class="thumbnail-wrapper">'
            '<div class="thumbnail-loader"></div>'
            '<img class="thumbnail-image" style="display:block; width:56px; height:56px; object-fit:cover;" '
            'src="{}" alt="thumbnail">'
            '</div>'
        ).format(image_thumbnail_url) if image_thumbnail_url else ''

        data.append({
            'thumbnail': thumbnail,
            'erp_code': item.erp_code,
            'procurement_no': item.procurement_no,
            'name': item.name,
            'received_date': item.received_date.strftime('%d/%m/%Y') if item.received_date else '',
            'available': item.available,
            'edit': (
                '<a class="button is-rounded is-link is-light is-small" href="{}">'
                '<span class="icon"><i class="fas fa-pencil-alt"></i></span>'
                '<span>แก้ไขสถานที่</span>'
                '</a>'
            ).format(url_for('procurement.edit_location_procurement', procurement_id=item.id))
        })

    return jsonify({
        'data': data,
        'recordsFiltered': records_filtered,
        'recordsTotal': records_total,
        'draw': draw
    })


@procurement.route('/transfer/location/edit/<int:procurement_id>', methods=['POST', 'GET'])
@procurement.route('/transfer/location/scan/edit/<string:procurement_no>', methods=['POST', 'GET'])
@login_required
def edit_location_procurement(procurement_id=None, procurement_no=None):
    if procurement_id:
        record = ProcurementRecord.query.filter_by(item_id=procurement_id).first()
    if procurement_no:
        detail = ProcurementDetail.query.filter_by(procurement_no=procurement_no).first()
        record = ProcurementRecord.query.filter_by(item_id=detail.id).first()
    form = ProcurementLocationForm(obj=record)
    if form.validate_on_submit():
        form.populate_obj(record)
        record.updater_id = current_user.id
        record.updated_at = arrow.now('Asia/Bangkok').datetime
        db.session.add(record)
        db.session.commit()
        flash('แก้ไขสถานที่เรียบร้อย', 'success')
        msg = 'มีการเปลี่ยนแปลงสถานที่ของเลขครุภัณฑ์ {} ({}) เป็นสถานที่ {}'\
              '\nโดย {}'.format(record.item.procurement_no, record.item.name, record.location, record.updater.fullname)
        org = Org.query.filter_by(name='หน่วยพัสดุ').first()
        staff = StaffAccount.get_account_by_email(org.head)
        if not current_app.debug:
            try:
                line_bot_api.push_message(to=staff.line_id, messages=TextSendMessage(text=msg))
            except LineBotApiError:
                pass
        if procurement_id:
            return redirect(url_for('procurement.edit_location_procurement', procurement_id=procurement_id))
        if procurement_no:
            return redirect(url_for('procurement.edit_location_procurement', procurement_id=detail.id))
    else:
        for er in form.errors:
            flash("{} {}".format(er, form.errors[er]), 'danger')
    return render_template('procurement/edit_location_procurement.html', form=form, record=record)


@procurement.route('/transfer/scan')
@csrf.exempt
def scan_qr_code_procurement_transfer():
    return render_template('procurement/qr_code_scan_to_transfer.html')

@procurement.route('/guarantee/list')
@login_required
def guarantee_list():
    return render_template('procurement/guarantee_items.html')

@procurement.route('/procurement_no/info/<int:procurement_id>')
def view_procurement_info(procurement_id):
    item = ProcurementDetail.query.get(procurement_id)
    next_url = request.args.get('url_next', url_for('procurement.guarantee_list'))
    return render_template('procurement/view_data_procurement.html', item=item,
                           procurement_no=item.procurement_no, url_next=next_url)

@procurement.route('/api/data_guarantee')
def get_procurement_data_guarantee():
    # Subquery หาค่า max id ของแต่ละ item_id
    latest_record_subq = db.session.query(
        ProcurementRecord.item_id,
        func.max(ProcurementRecord.id).label('max_id')
    ).group_by(ProcurementRecord.item_id).subquery()

    RecordAlias = aliased(ProcurementRecord)

    query = ProcurementDetail.query \
        .outerjoin(latest_record_subq, ProcurementDetail.id == latest_record_subq.c.item_id) \
        .outerjoin(RecordAlias, RecordAlias.id == latest_record_subq.c.max_id) \
        .outerjoin(RoomResource, RoomResource.id == RecordAlias.location_id)

    # ค้นหาข้อมูลตาม search box ด้านบน (global search)


    # ค้นหาแยกแต่ละคอลัมน์ (column search)
    col_idx = 0
    while True:
        col_data = request.args.get(f'columns[{col_idx}][data]')
        col_search = request.args.get(f'columns[{col_idx}][search][value]')
        if col_data is None:
            break
        if col_search:
            if col_data == 'name':
                query = query.filter(ProcurementDetail.name.ilike(f"%{col_search}%"))
            elif col_data == 'procurement_no':
                query = query.filter(ProcurementDetail.procurement_no.ilike(f"%{col_search}%"))
            elif col_data == 'erp_code':
                query = query.filter(ProcurementDetail.erp_code.ilike(f"%{col_search}%"))
            elif col_data == 'budget_year':
                query = query.filter(cast(ProcurementDetail.budget_year, String).ilike(f"%{col_search}%"))
            elif col_data == 'received_date':
                try:
                    search_date = datetime.strptime(col_search, '%d/%m/%Y').date()
                    query = query.filter(func.date(ProcurementDetail.received_date) == search_date)
                except ValueError:
                    pass
            elif col_data == 'start_guarantee_date':
                try:
                    search_date = datetime.strptime(col_search, '%d/%m/%Y').date()
                    query = query.filter(func.date(ProcurementDetail.start_guarantee_date) == search_date)
                except ValueError:
                    pass
            elif col_data == 'end_guarantee_date':
                try:
                    search_date = datetime.strptime(col_search, '%d/%m/%Y').date()
                    query = query.filter(func.date(ProcurementDetail.end_guarantee_date) == search_date)
                except ValueError:
                    pass
            elif col_data == 'location':
                parts = col_search.strip().split(' ', 1)  # แยกแค่ 2 ส่วน (number กับ location)
                if len(parts) == 2:
                    number_part = parts[0]
                    location_part = parts[1]

                    query = query.filter(
                        RoomResource.number.ilike(f'%{number_part}%'),
                        RoomResource.location.ilike(f'%{location_part}%')
                    )
                else:
                    # กรณีพิมพ์แค่คำเดียว อาจจะค้นทั้งสองฟิลด์เลย
                    query = query.filter(or_(
                        RoomResource.number.ilike(f'%{col_search}%'),
                        RoomResource.location.ilike(f'%{col_search}%')
                    ))
        col_idx += 1

    # กรองข้อมูลตามสถานะประกัน (active/all)
    bangkok_tz = pytz.timezone('Asia/Bangkok')
    today = datetime.now(bangkok_tz).date()
    guarantee_status = request.args.get('guarantee_status', 'active')
    if guarantee_status == 'active':
        query = query.filter(ProcurementDetail.end_guarantee_date >= today)

    # จัดเรียงข้อมูล (order)
    direction = request.args.get('order[0][dir]')
    col_idx = request.args.get('order[0][column]')
    col_name = request.args.get(f'columns[{col_idx}][data]') if col_idx else None

    try:
        column = getattr(ProcurementDetail, col_name)
    except (AttributeError, TypeError):
        column = ProcurementDetail.received_date

    if direction == 'desc':
        column = column.desc()

    query = query.order_by(column)

    # Pagination
    start = request.args.get('start', type=int)
    length = request.args.get('length', type=int)
    total_filtered = query.count()
    query = query.offset(start).limit(length)

    items = query.all()

    data = []
    for item in items:
        current_record = item.records.order_by(ProcurementRecord.id.desc()).first()
        if current_record and current_record.location:
            loc = current_record.location
            location_name = f"{loc.number} {loc.location}" if loc.number else loc.location
        else:
            location_name = ''

        item_data = {
            'id': item.id,
            'procurement_no': item.procurement_no,
            'name': item.name,
            'erp_code': item.erp_code,
            'budget_year': item.budget_year,
            'received_date': item.received_date.strftime('%d/%m/%Y') if item.received_date else '',
            'start_guarantee_date': item.start_guarantee_date.strftime('%d/%m/%Y') if item.start_guarantee_date else '',
            'end_guarantee_date': item.end_guarantee_date.strftime('%d/%m/%Y') if item.end_guarantee_date else '',
            'image_thumbnail_url': item.generate_thumbnail_presigned_url() or (item.generate_presigned_url() if item.image_url else None),
            'location': location_name,
            'view': f'<a href="{url_for("procurement.view_procurement_info", procurement_id=item.id)}"><i class="fas fa-eye"></i></a>'
        }
        data.append(item_data)

    return jsonify({
        'data': data,
        'recordsFiltered': total_filtered,
        'recordsTotal': ProcurementDetail.query.count(),
    })
