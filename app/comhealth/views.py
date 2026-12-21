# -*- coding: utf-8 -*-
import csv
import base64
import datetime as dt_module
import hashlib
import io
import json
import os
import re
import secrets
import tempfile
import time
import threading
import unicodedata
import uuid
import zipfile
import xlsxwriter
from xlsxwriter.utility import cell_autofit_width
from functools import lru_cache
from types import SimpleNamespace
from collections import OrderedDict, defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from urllib.parse import urljoin, quote

import pandas as pd
import requests
import pytz
import jwt
from bahttext import bahttext
from flask import (render_template, flash, redirect,
                   url_for, session, request, send_file, stream_with_context,
                   send_from_directory, make_response, current_app)
from flask_admin import BaseView, expose
from flask_cors import cross_origin
from flask_login import login_required, current_user
from flask_principal import Permission
from flask_mail import Message
from flask_wtf.csrf import generate_csrf
from itsdangerous.url_safe import URLSafeTimedSerializer as TimedJSONWebSignatureSerializer
from markupsafe import escape
from pandas import read_excel, isna
from requests_oauthlib import OAuth2Session
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT, TA_CENTER
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import (SimpleDocTemplate, Table, Image,
                                Spacer, Paragraph, TableStyle, PageBreak, KeepTogether)
from sqlalchemy import or_, case, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.sql import and_

from app.main import mail, db
from app.roles import admin_permission, approve_lab_permission, comhealth_admin_permission
from .concern_engine import build_health_risk_report
from .health_risk_copy import get_health_risk_copy
from .health_risk_summary import build_health_risk_summary
from .online_result_security import (
    access_token_hash as _online_results_access_token_hash,
    normalize_pending_result as _normalize_pending_result,
)
from .apis import *
from .forms import (ServiceForm, TestProfileForm, TestListForm,
                    TestForm, TestGroupForm, CustomerForm, PasswordOfSignDigitalForm, SendMailToCustomerForm,
                    CustomerInfoForm)
from .forms import HealthEducationVideoForm
from .video_admin import (
    build_health_education_video_attributes,
    filter_health_education_videos,
    get_top_related_health_education_videos,
    order_health_education_videos,
    persist_health_education_video,
    visible_health_risk_issues,
)
from .models import *
from ..e_sign_api import e_sign

bangkok = pytz.timezone('Asia/Bangkok')
comhealth_finance_permission = Permission(('finance', None, None))

ALLOWED_EXTENSIONS = ['xlsx', 'xls']

GOOGLE_SCOPES = [
    'https://www.googleapis.com/auth/userinfo.email',
    'https://www.googleapis.com/auth/userinfo.profile',
    'openid',
]

SPECIMENS_SUMMARY_PAGE_SIZE_MAX = 100
SERVICE_CUSTOMERS_PAGE_SIZE_MAX = 100

# These limits apply only to ComHealth sessions established through the public
# email link or the Online Results Google flow. Main MUMT-MIS logins continue to
# use their normal Flask-Login session lifetime.
PUBLIC_RESULTS_IDLE_TIMEOUT = 30 * 60
PUBLIC_RESULTS_MAX_LIFETIME = 2 * 60 * 60
PUBLIC_RESULTS_ACCESS_TOKEN_MAX_AGE = 10 * 60
RESULT_NOTIFICATION_MAX_AGE = 7 * 24 * 60 * 60


def _is_google_verification_enabled():
    return bool(os.getenv('GOOGLE_CLIENT_ID') and os.getenv('GOOGLE_CLIENT_SECRET'))


def _google_online_results_redirect_uri():
    return os.getenv('GOOGLE_COMHEALTH_RESULTS_REDIRECT_URI') or urljoin(
        request.host_url, '/comhealth/online-results/mahidol/google/callback'
    )


def _google_online_results_oauth_session(state=None):
    return OAuth2Session(
        client_id=os.getenv('GOOGLE_CLIENT_ID'),
        redirect_uri=_google_online_results_redirect_uri(),
        scope=GOOGLE_SCOPES,
        state=state,
    )


def _has_online_results_access():
    return current_user.is_authenticated or bool(session.get('comhealth_online_results_email'))


def _set_online_results_session(email, display_name):
    now = time.time()
    session['comhealth_online_results_email'] = email
    session['comhealth_online_results_name'] = display_name
    session['comhealth_online_results_started_at'] = now
    session['comhealth_online_results_last_seen_at'] = now


def _clear_online_results_session():
    for key in (
        'comhealth_online_results_email',
        'comhealth_online_results_name',
        'comhealth_online_results_started_at',
        'comhealth_online_results_last_seen_at',
    ):
        session.pop(key, None)


def _online_results_identity_email():
    if current_user.is_authenticated:
        email = str(current_user.email or '').strip().lower()
        if email and '@' not in email:
            email = '{}@mahidol.ac.th'.format(email)
        return email
    return str(session.get('comhealth_online_results_email') or '').strip().lower()


def _redirect_after_online_results_access(email, pending_result=None):
    pending = _normalize_pending_result(pending_result, email)
    if pending is None:
        pending = _normalize_pending_result(
            session.get('comhealth_pending_result'),
            email,
        )
    session.pop('comhealth_pending_result', None)
    if pending:
        return redirect(url_for(
            'comhealth.customer_result',
            serviceNo=int(pending['serviceNo']),
            email=pending['email'],
            servicedate=pending['serviceDate'],
            **({'age': pending['age']} if pending['age'] else {}),
        ))
    return redirect(url_for('comhealth.customers_result_list'))


@comhealth.after_request
def _protect_online_results_token_urls(response):
    if request.endpoint in {
        'comhealth.open_approved_result_from_email',
        'comhealth.online_results_general_public_access',
    }:
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Cache-Control'] = 'no-store, max-age=0'
    return response


def _require_online_results_access():
    if current_user.is_authenticated:
        return None

    email = session.get('comhealth_online_results_email')
    if email:
        now = time.time()
        started_at = session.get('comhealth_online_results_started_at')
        last_seen_at = session.get('comhealth_online_results_last_seen_at')

        # Initialize timestamps for sessions created before timeout support was
        # deployed, instead of unexpectedly logging those users out.
        if not isinstance(started_at, (int, float)):
            started_at = now
            session['comhealth_online_results_started_at'] = started_at
        if not isinstance(last_seen_at, (int, float)):
            last_seen_at = now
            session['comhealth_online_results_last_seen_at'] = last_seen_at

        idle_expired = now - last_seen_at > PUBLIC_RESULTS_IDLE_TIMEOUT
        absolute_expired = now - started_at > PUBLIC_RESULTS_MAX_LIFETIME
        if not idle_expired and not absolute_expired:
            session['comhealth_online_results_last_seen_at'] = now
            session.modified = True
            return None

        _clear_online_results_session()
        flash(
            'Your online results session has expired. Please request a new access link. '
            '/ เซสชันดูผลตรวจออนไลน์หมดอายุแล้ว กรุณาขอลิงก์ใหม่',
            'warning'
        )
        return redirect(url_for('comhealth.landing'))

    flash(
        'Please verify your email access before viewing online results. / กรุณายืนยันสิทธิ์อีเมลก่อนดูผลตรวจออนไลน์',
        'warning'
    )
    return redirect(url_for('comhealth.landing'))


@comhealth.context_processor
def _inject_comhealth_admin_flags():
    return {
        'comhealth_admin_tools_visible': current_user.is_authenticated and admin_permission.can(),
        'comhealth_admin_menu_visible': current_user.is_authenticated and comhealth_admin_permission.can(),
        'comhealth_finance_visible': current_user.is_authenticated and comhealth_finance_permission.can(),
        'comhealth_approve_lab_visible': current_user.is_authenticated and approve_lab_permission.can(),
    }


@comhealth.route('/admin')
@login_required
@comhealth_admin_permission.require(http_exception=403)
def admin_menu():
    return render_template('comhealth/admin/comhealth_admin_menu.html')


@comhealth.route('/admin/<any(profiles,groups):kind>/<int:item_id>/name', methods=['POST'])
@login_required
@comhealth_admin_permission.require(http_exception=403)
def rename_test_set(kind, item_id):
    model = ComHealthTestProfile if kind == 'profiles' else ComHealthTestGroup
    item = model.query.get_or_404(item_id)
    name = request.form.get('name', item.name or '').strip()
    endpoint = 'comhealth.test_profile' if kind == 'profiles' else 'comhealth.test_group_index'
    params = {'profile_id': item.id} if kind == 'profiles' else {'group_id': item.id}
    if not name or len(name) > 64:
        flash('กรุณาระบุชื่อความยาวไม่เกิน 64 ตัวอักษร', 'warning')
    else:
        item.name = name
        if 'desc' in request.form:
            item.desc = request.form.get('desc', '').strip() or None
        db.session.commit()
        flash('บันทึกข้อมูลเรียบร้อยแล้ว', 'success')
    return redirect(url_for(endpoint, **params))


@comhealth.route('/admin/employment-types', methods=['GET', 'POST'])
@login_required
@comhealth_admin_permission.require(http_exception=403)
def admin_employment_types():
    message = ''
    if request.method == 'POST':
        try:
            # Serialize code changes and creation of the fallback type.
            db.session.execute(text('LOCK TABLE comhealth_customer_employment_types IN SHARE ROW EXCLUSIVE MODE'))
            action = request.form.get('action')
            employment_type = None
            if action in ('update', 'delete'):
                employment_type = ComHealthCustomerEmploymentType.query.filter_by(
                    id=request.form.get('id', type=int)
                ).with_for_update().first()
                if employment_type is None:
                    raise ValueError('ไม่พบประเภทการจ้าง กรุณาโหลดข้อมูลใหม่')
            if action == 'delete':
                if employment_type.emptype_id == '00':
                    raise ValueError('ไม่สามารถลบประเภทการจ้างรหัส 00 ซึ่งใช้รองรับข้อมูลเดิม')
                fallback = ComHealthCustomerEmploymentType.query.filter_by(emptype_id='00').order_by(
                    ComHealthCustomerEmploymentType.id
                ).with_for_update().first()
                if fallback is None:
                    fallback = ComHealthCustomerEmploymentType(emptype_id='00', name='ไม่ระบุ')
                    db.session.add(fallback)
                    db.session.flush()
                moved = ComHealthCustomer.query.filter_by(emptype_id=employment_type.id).update(
                    {ComHealthCustomer.emptype_id: fallback.id}, synchronize_session=False
                )
                db.session.delete(employment_type)
                message = 'ลบเรียบร้อยแล้ว ย้ายผู้รับบริการ {} รายไปยังประเภทการจ้างรหัส 00'.format(moved)
            elif action in ('create', 'update'):
                code = request.form.get('emptype_id', '').strip()
                name = request.form.get('name', '').strip()
                if not code or not name:
                    raise ValueError('กรุณาระบุรหัสและชื่อประเภทการจ้าง')
                if employment_type and employment_type.emptype_id == '00' and code != '00':
                    raise ValueError('ไม่สามารถเปลี่ยนรหัส 00 ซึ่งใช้รองรับข้อมูลเดิม')
                duplicate = ComHealthCustomerEmploymentType.query.filter_by(emptype_id=code)
                if employment_type:
                    duplicate = duplicate.filter(ComHealthCustomerEmploymentType.id != employment_type.id)
                if duplicate.first():
                    raise ValueError('รหัสประเภทการจ้างนี้มีอยู่แล้ว')
                if employment_type is None:
                    employment_type = ComHealthCustomerEmploymentType()
                employment_type.emptype_id = code
                employment_type.name = name
                employment_type.finance_comment = request.form.get('finance_comment', '').strip() or None
                db.session.add(employment_type)
                message = 'บันทึกประเภทการจ้างเรียบร้อยแล้ว'
            else:
                raise ValueError('คำขอไม่ถูกต้อง')
            db.session.commit()
        except ValueError as error:
            db.session.rollback()
            return jsonify(message=str(error)), 400
        except IntegrityError:
            db.session.rollback()
            return jsonify(message='บันทึกไม่สำเร็จ ข้อมูลมีการเปลี่ยนแปลง กรุณาลองใหม่'), 409
    types = ComHealthCustomerEmploymentType.query.order_by(
        ComHealthCustomerEmploymentType.name, ComHealthCustomerEmploymentType.id
    ).all()
    rows = [{'id': item.id, 'emptype_id': item.emptype_id, 'name': item.name,
             'finance_comment': item.finance_comment or ''}
            for item in types]
    if request.method == 'POST':
        return jsonify(message=message, rows=rows)
    return render_template('comhealth/admin/employment_types.html', rows=rows)


@comhealth.route('/admin/containers', methods=['GET', 'POST'])
@login_required
@comhealth_admin_permission.require(http_exception=403)
def admin_containers():
    if request.method == 'POST':
        action = request.form.get('action')
        ajax_edit = request.headers.get('X-Requested-With') == 'XMLHttpRequest' and action in ('update', 'assign')
        try:
            if action == 'assign':
                test = ComHealthTest.query.filter_by(id=request.form.get('test_id', type=int)).with_for_update().first_or_404()
                selected_id = request.form.get('container_id', '')
                container = None
                if selected_id:
                    container = ComHealthContainer.query.filter_by(
                        id=request.form.get('container_id', type=int)
                    ).with_for_update().first_or_404()
                test.container = container
            elif action in ('create', 'update', 'delete'):
                container = ComHealthContainer()
                if action != 'create':
                    container = ComHealthContainer.query.filter_by(
                        id=request.form.get('container_id', type=int)
                    ).with_for_update().first_or_404()
                if action == 'delete':
                    if ComHealthTest.query.filter_by(container_id=container.id).first():
                        flash('ลบไม่ได้ Container นี้ยังผูกกับ Test', 'warning')
                        return redirect(url_for('comhealth.admin_containers'))
                    if ComHealthSpecimensCheckinRecord.query.filter_by(container_id=container.id).first():
                        flash('ลบไม่ได้ Container นี้มีประวัติรับตัวอย่าง', 'warning')
                        return redirect(url_for('comhealth.admin_containers'))
                    db.session.delete(container)
                else:
                    name = request.form.get('name', '').strip()
                    detail = request.form.get('detail', '').strip()
                    volume = Decimal(request.form.get('volume', '').strip() or '0')
                    if not name or len(name) > 64 or len(detail) > 64:
                        raise ValueError('กรุณาระบุชื่อ Container และกรอกชื่อกับรายละเอียดเพิ่มเติมไม่เกิน 64 ตัวอักษร')
                    if not volume.is_finite() or volume < 0:
                        raise ValueError('กรุณาระบุปริมาตรเป็นตัวเลขตั้งแต่ 0 ขึ้นไป')
                    container.name = name
                    container.detail = detail or None
                    container.desc = request.form.get('desc', '').strip() or None
                    container.volume = volume
                    container.group = request.form.get('group', '').strip() or None
                    db.session.add(container)
            else:
                return jsonify(message='คำขอไม่ถูกต้อง'), 400
            db.session.commit()
            if ajax_edit:
                counts = dict(db.session.query(ComHealthTest.container_id, db.func.count(ComHealthTest.id))
                              .group_by(ComHealthTest.container_id).all())
                return jsonify(message='บันทึกข้อมูลเรียบร้อยแล้ว',
                               counts={str(key): value for key, value in counts.items() if key is not None},
                               container={'id': container.id, 'name': container.name,
                                          'detail': container.detail or ''} if container else None)
            flash('บันทึกข้อมูลเรียบร้อยแล้ว', 'success')
        except (ValueError, InvalidOperation) as error:
            db.session.rollback()
            message = str(error) if isinstance(error, ValueError) else 'กรุณาระบุปริมาตรให้ถูกต้อง'
            if ajax_edit:
                return jsonify(message=message), 400
            flash(message, 'danger')
        except IntegrityError:
            db.session.rollback()
            if ajax_edit:
                return jsonify(message='บันทึกไม่สำเร็จ ข้อมูลมีการเปลี่ยนแปลง กรุณาตรวจสอบอีกครั้ง'), 409
            flash('บันทึกไม่สำเร็จ ข้อมูลมีการเปลี่ยนแปลงหรือยังมีรายการอ้างอิง กรุณาตรวจสอบอีกครั้ง', 'danger')
        return redirect(url_for('comhealth.admin_containers'))
    containers = ComHealthContainer.query.order_by(ComHealthContainer.name, ComHealthContainer.id).all()
    tests = ComHealthTest.query.order_by(ComHealthTest.code, ComHealthTest.id).all()
    test_counts = dict(db.session.query(ComHealthTest.container_id, db.func.count(ComHealthTest.id))
                       .group_by(ComHealthTest.container_id).all())
    history_counts = dict(db.session.query(ComHealthSpecimensCheckinRecord.container_id,
                                           db.func.count(ComHealthSpecimensCheckinRecord.id))
                          .group_by(ComHealthSpecimensCheckinRecord.container_id).all())
    return render_template('comhealth/admin/containers.html', containers=containers, tests=tests,
                           test_counts=test_counts, history_counts=history_counts)


def _test_order_version(tests):
    values = sorted((test.id, test.display_order, test.code, test.name) for test in tests)
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode('utf-8')).hexdigest()


@comhealth.app_template_filter('sorttest_display_order')
def sort_test_items_by_display_order(items):
    return sorted(items, key=lambda item: (
        item.test.display_order == 0, item.test.display_order,
        item.test.code or '', item.test.id, item.id
    ))


@comhealth.app_template_filter('sort_comhealth_by_name')
def sort_comhealth_by_name(items):
    return sorted(items, key=lambda item: ((item.name or '').casefold(), item.id))


@comhealth.route('/admin/test-order', methods=['GET', 'POST'])
@login_required
@comhealth_admin_permission.require(http_exception=403)
def admin_test_order():
    if request.method == 'POST':
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify(message='ข้อมูลลำดับไม่ถูกต้อง'), 400
        ids = payload.get('ids')
        if not isinstance(ids, list) or any(type(value) is not int for value in ids):
            return jsonify(message='ข้อมูลลำดับไม่ถูกต้อง'), 400
        tests = ComHealthTest.query.order_by(ComHealthTest.id).with_for_update().all()
        if len(ids) != len(tests) or set(ids) != {test.id for test in tests}:
            return jsonify(message='รายการ Test เปลี่ยนแปลง กรุณาโหลดหน้าใหม่ก่อนจัดลำดับ'), 409
        if payload.get('version') != _test_order_version(tests):
            return jsonify(message='ข้อมูลถูกแก้ไขระหว่างจัดลำดับ กรุณาโหลดหน้าใหม่'), 409
        positions = {test_id: (index + 1) * 10 for index, test_id in enumerate(ids)}
        for test in tests:
            test.display_order = positions[test.id]
        db.session.commit()
        return jsonify(message='บันทึกลำดับเรียบร้อยแล้ว', version=_test_order_version(tests))
    tests = ComHealthTest.query.order_by(
        case((ComHealthTest.display_order == 0, 1), else_=0),
        ComHealthTest.display_order, ComHealthTest.code, ComHealthTest.id
    ).all()
    return render_template('comhealth/admin/test_order.html', tests=tests, version=_test_order_version(tests))


@comhealth.route('/admin/customers')
@login_required
@comhealth_admin_permission.require(http_exception=403)
def edit_del_comhealth_customer():
    organizations = ComHealthOrg.query.order_by(ComHealthOrg.name, ComHealthOrg.id).all()
    return render_template('comhealth/admin/edit_del_comhealth_customer.html', locations=[{
        'id': org.id, 'location': org.name or '',
        'url': url_for('comhealth.admin_customers', org_id=org.id),
    } for org in organizations])


@comhealth.route('/admin/organizations/<int:org_id>/customers', methods=['GET', 'POST'])
@login_required
@comhealth_admin_permission.require(http_exception=403)
def admin_customers(org_id):
    ComHealthOrg.query.get_or_404(org_id)
    members = ComHealthCustomer.org_id == org_id
    never_checked_in = ~ComHealthCustomer.records.any(ComHealthRecord.checkin_datetime.isnot(None))
    if request.method == 'GET':
        customers = ComHealthCustomer.query.filter(members, never_checked_in).order_by(ComHealthCustomer.id).all()
        return jsonify([{'id': c.id, 'hn': c.hn, 'title': c.title or '',
                         'firstname': c.firstname or '', 'lastname': c.lastname or ''} for c in customers])

    data = request.get_json(silent=True) or {}
    action = data.get('action')
    ids = data.get('ids')
    if action not in ('edit', 'delete') or not isinstance(ids, list) or not ids or any(type(i) is not int for i in ids):
        return jsonify({'message': 'คำขอไม่ถูกต้อง'}), 400
    ids = sorted(set(ids))
    if action == 'delete' and len(ids) > 20:
        return jsonify({'message': 'ลบได้ครั้งละไม่เกิน 20 คนต่อคำขอ กรุณาลบผ่านหน้าจัดการผู้รับบริการ'}), 400
    if action == 'edit' and len(ids) != 1:
        return jsonify({'message': 'กรุณาเลือกผู้รับบริการหนึ่งคน'}), 400
    try:
        customers = ComHealthCustomer.query.filter(members, ComHealthCustomer.id.in_(ids)).order_by(
            ComHealthCustomer.id).with_for_update().all()
        if len(customers) != len(ids):
            db.session.rollback()
            return jsonify({'message': 'ข้อมูลผู้รับบริการเปลี่ยนแปลง กรุณาเลือก Location ใหม่'}), 409
        # Check every visit, including visits at other locations, while holding row locks.
        records = ComHealthRecord.query.filter(ComHealthRecord.customer_id.in_(ids)).order_by(
            ComHealthRecord.id).with_for_update().all()
        if any(record.checkin_datetime is not None for record in records):
            db.session.rollback()
            return jsonify({'message': 'ไม่สามารถดำเนินการได้ มีผู้รับบริการที่มีประวัติ Checked In กรุณาเลือก Location ใหม่'}), 409
        if action == 'edit':
            values = {}
            for field, limit in [('title', 32), ('firstname', 255), ('lastname', 255)]:
                value = data.get(field, '')
                if not isinstance(value, str) or len(value.strip()) > limit or (field != 'title' and not value.strip()):
                    db.session.rollback()
                    return jsonify({'message': 'กรุณาระบุชื่อและนามสกุล และตรวจสอบความยาวข้อมูล'}), 400
                values[field] = value.strip()
            for field, value in values.items():
                setattr(customers[0], field, value)
            db.session.commit()
            return jsonify(dict(values, id=customers[0].id, message='บันทึกข้อมูลเรียบร้อยแล้ว'))
        for customer in customers:
            db.session.delete(customer)
        db.session.commit()
        return jsonify({'ids': ids, 'message': 'ลบผู้รับบริการ {} คนเรียบร้อยแล้ว'.format(len(ids))})
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Unable to manage ComHealth customers for organization %s', org_id)
        return jsonify({'message': 'ไม่สามารถดำเนินการได้ กรุณาลองใหม่อีกครั้ง'}), 500


@comhealth.route('/admin/schedules')
@login_required
@comhealth_admin_permission.require(http_exception=403)
def edit_comhealth_schedule():
    counts = db.session.query(
        ComHealthRecord.service_id,
        func.count(ComHealthRecord.id).label('registered')
    ).group_by(ComHealthRecord.service_id).subquery()
    rows = db.session.query(
        ComHealthService,
        func.coalesce(counts.c.registered, 0)
    ).outerjoin(counts, counts.c.service_id == ComHealthService.id).filter(
        ~ComHealthService.records.any(ComHealthRecord.checkin_datetime.isnot(None))
    ).order_by(
        ComHealthService.date.desc().nullslast(), ComHealthService.id.desc()
    ).all()
    services = [{
        'id': service.id,
        'date': service.date.isoformat() if service.date else None,
        'location': service.location,
        'registered': registered,
        'edit_url': url_for('comhealth.update_comhealth_schedule', service_id=service.id),
        'location_url': url_for('comhealth.update_comhealth_schedule_location', service_id=service.id),
        'delete_url': url_for('comhealth.delete_comhealth_schedule', service_id=service.id),
    } for service, registered in rows]
    return render_template('comhealth/admin/edit_del_comhealth_schedule.html', services=services)


@comhealth.route('/admin/schedules/<int:service_id>/date', methods=['POST'])
@login_required
@comhealth_admin_permission.require(http_exception=403)
def update_comhealth_schedule(service_id):
    service = ComHealthService.query.filter_by(id=service_id).with_for_update().first_or_404()
    value = request.form.get('date', '')
    try:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            raise ValueError
        new_date = dt_module.date.fromisoformat(value)
    except ValueError:
        db.session.rollback()
        return jsonify({'message': 'กรุณาระบุวันที่ให้ถูกต้อง'}), 400
    records = ComHealthRecord.query.filter_by(service_id=service.id).with_for_update().all()
    if any(record.checkin_datetime is not None for record in records):
        db.session.rollback()
        return jsonify({
            'message': 'ไม่สามารถแก้ไขวันออกตรวจได้ เนื่องจากมีผู้รับบริการ Checked In แล้ว',
            'checked_in': True,
        }), 409
    service.date = new_date
    db.session.commit()
    return jsonify({'id': service.id, 'date': new_date.isoformat()})


@comhealth.route('/admin/schedules/<int:service_id>/location', methods=['POST'])
@login_required
@comhealth_admin_permission.require(http_exception=403)
def update_comhealth_schedule_location(service_id):
    location = request.form.get('location', '').strip()
    if not location or len(location) > 255:
        return jsonify({'message': 'กรุณาระบุชื่อ Location ไม่เกิน 255 ตัวอักษร'}), 400
    service = ComHealthService.query.filter_by(id=service_id).with_for_update().first_or_404()
    records = ComHealthRecord.query.filter_by(service_id=service.id).with_for_update().all()
    if any(record.checkin_datetime is not None for record in records):
        db.session.rollback()
        return jsonify({'message': 'ไม่สามารถแก้ไข Location ได้ เนื่องจากมีผู้รับบริการ Checked In แล้ว',
                        'checked_in': True}), 409
    service.location = location
    db.session.commit()
    return jsonify({'id': service.id, 'location': service.location})


@comhealth.route('/admin/schedules/<int:service_id>/delete', methods=['POST'])
@login_required
@comhealth_admin_permission.require(http_exception=403)
def delete_comhealth_schedule(service_id):
    service = ComHealthService.query.filter_by(id=service_id).with_for_update().first_or_404()
    try:
        records = ComHealthRecord.query.filter_by(service_id=service.id).with_for_update().all()
        if any(record.checkin_datetime is not None for record in records):
            db.session.rollback()
            return jsonify({
                'message': 'ไม่สามารถลบวันออกตรวจได้ เนื่องจากมีผู้รับบริการ Checked In แล้ว',
                'checked_in': True,
            }), 409
        db.session.delete(service)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Unable to delete ComHealth schedule %s', service_id)
        return jsonify({'message': 'ไม่สามารถลบวันออกตรวจได้ กรุณาลองใหม่อีกครั้ง'}), 500
    return jsonify({'id': service_id, 'message': 'ลบวันออกตรวจเรียบร้อยแล้ว'})


def _health_education_video_lookup(youtube_video_id):
    return ComHealthEducationVideo.query.filter_by(youtube_video_id=youtube_video_id).first()


def _health_education_video_form_defaults(video=None):
    form = HealthEducationVideoForm(obj=video)
    if video is not None:
        form.health_topics.data = ', '.join(video.health_topics or [])
        form.keywords.data = ', '.join(video.keywords or [])
        form.is_active.data = bool(video.is_active)
        form.is_embeddable.data = bool(getattr(video, 'is_embeddable', True))
        form.thumbnail_url.data = getattr(video, 'thumbnail_url', None)
        form.duration_seconds.data = getattr(video, 'duration_seconds', None)
        form.display_order.data = getattr(video, 'display_order', None)
        form.notes_internal.data = getattr(video, 'notes_internal', None)
    return form


def _render_health_education_video_page(template_name, *, form, videos=None, filters=None, editing_video=None):
    return render_template(
        template_name,
        form=form,
        videos=videos or [],
        filters=filters or {},
        editing_video=editing_video,
    )


def _health_risk_video_concern_keys(report):
    return [issue.get('key') for issue in report.get('top_issues', []) if issue.get('key')]


def _recommended_health_education_videos(concern_keys, *, limit=3):
    videos = ComHealthEducationVideo.query.filter_by(is_active=True).all()
    return get_top_related_health_education_videos(videos, concern_keys=concern_keys, limit=limit)


def _related_health_education_videos_by_issue(issue_keys, *, limit=3):
    videos = ComHealthEducationVideo.query.filter_by(is_active=True).all()
    return {
        issue_key: get_top_related_health_education_videos(videos, concern_keys=[issue_key], limit=limit)
        for issue_key in issue_keys
        if issue_key
    }


def _health_education_videos_page_url(*, lang, report_url='', concern_key=''):
    params = {'lang': lang}
    if report_url:
        params['report_url'] = report_url
    if concern_key:
        params['concern'] = concern_key
    return url_for('comhealth.health_education_videos_page', **params)


def _all_health_education_videos(*, concern_keys=None):
    videos = ComHealthEducationVideo.query.all()
    return order_health_education_videos(videos, concern_keys=concern_keys)


@comhealth.route('/admin/health-education-videos', methods=['GET', 'POST'])
@login_required
@admin_permission.require(http_exception=403)
def health_education_videos():
    form = HealthEducationVideoForm()

    if request.method == 'POST' and form.validate_on_submit():
        try:
            attrs = build_health_education_video_attributes(request.form)
            persist_health_education_video(
                db.session,
                ComHealthEducationVideo,
                attrs,
                duplicate_lookup=_health_education_video_lookup,
            )
        except ValueError as exc:
            flash(str(exc), 'danger')
        else:
            flash('Health education video created successfully.', 'success')
            return redirect(url_for('comhealth.health_education_videos'))

    filters = {
        'topic': request.args.get('topic', ''),
        'keyword': request.args.get('keyword', ''),
        'language': request.args.get('language', ''),
        'is_active': request.args.get('is_active', ''),
    }
    videos = ComHealthEducationVideo.query.order_by(
        ComHealthEducationVideo.updated_at.desc(),
        ComHealthEducationVideo.created_at.desc(),
    ).all()
    videos = filter_health_education_videos(videos, **filters)

    return _render_health_education_video_page(
        'comhealth/admin/health_education_videos.html',
        form=form,
        videos=videos,
        filters=filters,
    )


@comhealth.route('/health-education-videos')
def health_education_videos_page():
    current_lang = (request.args.get('lang', 'th') or 'th').lower()
    current_lang = 'en' if current_lang.startswith('en') else 'th'
    ui = get_health_risk_copy(current_lang)
    concern_key = (request.args.get('concern') or '').strip()
    concern_keys = [concern_key] if concern_key else []
    selected_concern_label = ui['issue_name'].get(concern_key, '') if concern_key else ''

    recommended_videos = _recommended_health_education_videos(concern_keys, limit=3) if concern_keys else []

    return render_template(
        'comhealth/health_education_videos.html',
        current_lang=current_lang,
        ui=ui,
        concern_key=concern_key,
        selected_concern_label=selected_concern_label,
        recommended_videos=recommended_videos,
        report_url=request.args.get('report_url', ''),
    )


@comhealth.route('/admin/health-education-videos/<int:video_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_permission.require(http_exception=403)
def edit_health_education_video(video_id):
    video = ComHealthEducationVideo.query.get_or_404(video_id)
    form = HealthEducationVideoForm() if request.method == 'POST' else _health_education_video_form_defaults(video)

    if request.method == 'POST' and form.validate_on_submit():
        try:
            attrs = build_health_education_video_attributes(request.form)
            persist_health_education_video(
                db.session,
                ComHealthEducationVideo,
                attrs,
                existing_video=video,
                duplicate_lookup=_health_education_video_lookup,
            )
        except ValueError as exc:
            flash(str(exc), 'danger')
        else:
            flash('Health education video updated successfully.', 'success')
            return redirect(url_for('comhealth.health_education_videos'))

    return _render_health_education_video_page(
        'comhealth/admin/health_education_video_edit.html',
        form=form,
        editing_video=video,
    )


@comhealth.route('/admin/health-education-videos/<int:video_id>/toggle-active', methods=['POST'])
@login_required
@admin_permission.require(http_exception=403)
def toggle_health_education_video_status(video_id):
    video = ComHealthEducationVideo.query.get_or_404(video_id)
    video.is_active = not bool(video.is_active)
    db.session.add(video)
    db.session.commit()
    flash(
        f'Health education video {"activated" if video.is_active else "deactivated"} successfully.',
        'success',
    )
    return redirect(url_for('comhealth.health_education_videos'))


ONLINE_RESULTS_API_TOKEN_CACHE = {
    'access_token': None,
    'expires_at': 0,
}


def _online_results_api_base_url():
    return os.getenv('COMHEALTH_ONLINE_RESULTS_API_BASE_URL', 'https://webmt.mahidol.ac.th/api').rstrip('/')


def _online_results_api_key():
    for env_name in (
        'COMHEALTH_ONLINE_RESULTS_API_KEY',
        'COMHEALTH_RESULTS_API_KEY',
        'WEBMT_API_KEY',
    ):
        api_key = os.getenv(env_name)
        if api_key:
            return api_key
    return None


def _online_results_api_url(path):
    return f'{_online_results_api_base_url()}/{path.lstrip("/")}'


def _extract_online_results_token(payload):
    if isinstance(payload, str):
        return payload

    if not isinstance(payload, dict):
        return None

    for key in ('access_token', 'accessToken', 'token', 'bearerToken', 'bearer_token'):
        token = payload.get(key)
        if token:
            return token

    for nested_key in ('data', 'result'):
        token = _extract_online_results_token(payload.get(nested_key))
        if token:
            return token

    return None


def _extract_online_results_token_ttl(payload):
    if not isinstance(payload, dict):
        return 3300

    for key in ('expires_in', 'expiresIn', 'expires_seconds', 'expiresSeconds'):
        ttl = payload.get(key)
        if ttl:
            try:
                return int(ttl)
            except (TypeError, ValueError):
                return 3300

    for nested_key in ('data', 'result'):
        ttl = _extract_online_results_token_ttl(payload.get(nested_key))
        if ttl:
            return ttl

    return 3300


def _get_online_results_bearer_token():
    if (
        ONLINE_RESULTS_API_TOKEN_CACHE['access_token'] and
        ONLINE_RESULTS_API_TOKEN_CACHE['expires_at'] > time.time() + 30
    ):
        return ONLINE_RESULTS_API_TOKEN_CACHE['access_token']

    api_key = _online_results_api_key()
    if not api_key:
        current_app.logger.warning('COMHEALTH_ONLINE_RESULTS_API_KEY is not configured.')
        return None

    response = requests.post(
        _online_results_api_url('/apiclients/token'),
        json={'apiKey': api_key},
        timeout=10,
    )
    response.raise_for_status()
    payload = response.json()
    token = _extract_online_results_token(payload)
    if not token:
        raise RuntimeError('Online results API token response did not include a bearer token.')

    ONLINE_RESULTS_API_TOKEN_CACHE['access_token'] = token
    ONLINE_RESULTS_API_TOKEN_CACHE['expires_at'] = time.time() + _extract_online_results_token_ttl(payload)
    return token


def _online_results_api_request(method, path, **kwargs):
    headers = kwargs.pop('headers', {})
    timeout = kwargs.pop('timeout', 10)
    token = _get_online_results_bearer_token()

    if token:
        headers = {
            **headers,
            'Authorization': f'Bearer {token}',
        }

    response = requests.request(
        method,
        _online_results_api_url(path),
        headers=headers,
        timeout=timeout,
        **kwargs,
    )

    if response.status_code == 401 and token:
        ONLINE_RESULTS_API_TOKEN_CACHE['access_token'] = None
        ONLINE_RESULTS_API_TOKEN_CACHE['expires_at'] = 0
        retry_token = _get_online_results_bearer_token()
        if not retry_token:
            return response
        retry_headers = {
            **headers,
            'Authorization': f'Bearer {retry_token}',
        }
        response = requests.request(
            method,
            _online_results_api_url(path),
            headers=retry_headers,
            timeout=timeout,
            **kwargs,
        )

    return response


@comhealth.route('/api/v1/lineids/<lineid>')
@cross_origin()
def get_line_id(lineid):
    if (lineid):
        customer = ComHealthCustomer.query.filter_by(line_id=lineid).first()
        if customer:
            # serialization
            return jsonify({'status': True})
        else:
            return jsonify({'status': False})
    return 400


@comhealth.route('/')
def landing():
    return render_template('comhealth/landing.html')


@comhealth.route('/customer-portal')
def customer_landing():
    return render_template('comhealth/customer_landing.html')


@comhealth.route('/schedules-lab')
@login_required
@approve_lab_permission.require(http_exception=403)
def schedules_lab():
    return render_template('comhealth/schedules_lab.html')


@comhealth.route('/api/schedules-lab')
@login_required
@approve_lab_permission.require(http_exception=403)
def schedules_lab_api():
    page = request.args.get('page', 1, type=int)
    page_size = request.args.get('pageSize', 10, type=int)
    page = max(page, 1)
    page_size = min(max(page_size, 1), 150)

    response = _online_results_api_request(
        'GET',
        '/Schedules/with-customer',
        params={'page': page, 'pageSize': page_size},
    )
    return (
        response.content,
        response.status_code,
        {'Content-Type': response.headers.get('Content-Type', 'application/json')},
    )


@comhealth.route('/approved-labno')
@login_required
def approved_labno():
    start_date = request.args.get('startDate', '')
    cust_id = request.args.get('custId', '').strip()
    customer_name = request.args.get('cname', '').strip()
    customer_age = request.args.get('age', '').strip()
    matched_date = re.match(r'^(\d{4})-(\d{2})-(\d{2})', start_date)
    service_no_prefix = ''.join(matched_date.groups()) if matched_date else ''
    service_date_display = (
        f'{matched_date.group(3)}/{matched_date.group(2)}/{matched_date.group(1)}'
        if matched_date else ''
    )
    return render_template(
        'comhealth/approved_labno.html',
        service_no_prefix=service_no_prefix,
        cust_id=cust_id,
        customer_name=customer_name,
        customer_age=customer_age,
        service_date_display=service_date_display,
    )


@comhealth.route('/api/temporary-result-api-test', methods=['POST'])
@login_required
@comhealth_admin_permission.require(http_exception=403)
def temporary_result_api_test():
    # Temporary local-only diagnostic; remove after testing.
    if not current_app.debug or request.remote_addr not in ('127.0.0.1', '::1'):
        return {'error': 'Not found'}, 404
    payload = request.get_json(silent=True) or {}
    service_no = str(payload.get('serviceNo') or '').strip()
    email = str(payload.get('email') or '').strip()
    key = payload.get('test')
    if not re.fullmatch(r'\d{1,32}', service_no) or not re.fullmatch(r'[^\s/@]+@[^\s/@]+', email) or len(email) > 255:
        return {'error': 'Invalid service number or email'}, 400
    paths = {
        'employee': f'/Employees/email/{quote(email, safe="")}',
        'health_report': f'/HealthReports/approved/{service_no}',
        'conditions': '/Conditions',
        'interpretations': '/ConditionInterprets',
    }
    if not isinstance(key, str) or key not in paths:
        return {'error': 'Invalid test'}, 400
    started = time.perf_counter()
    try:
        response = _online_results_api_request('GET', paths[key])
        result = {'status': response.status_code, 'ok': response.ok,
                  'elapsedMs': round((time.perf_counter() - started) * 1000)}
        return result
    except requests.exceptions.SSLError:
        error = 'ตรวจสอบ SSL certificate ไม่สำเร็จ'
    except requests.exceptions.Timeout:
        error = 'หมดเวลารอ API'
    except Exception:
        current_app.logger.exception('Temporary result API test failed')
        error = 'เรียก API ไม่สำเร็จ ตรวจสอบ server log'
    return {'status': None, 'ok': False, 'error': error,
            'elapsedMs': round((time.perf_counter() - started) * 1000)}


@comhealth.route('/api/services-by-service-prefix-customer')
@login_required
def services_by_service_prefix_customer_api():
    service_no_prefix = request.args.get('serviceNoPrefix', '').strip()
    cust_id = request.args.get('custId', '').strip()
    if not re.fullmatch(r'\d{8}', service_no_prefix) or not cust_id:
        return {'error': 'Invalid serviceNoPrefix or custId'}, 400

    response = _online_results_api_request(
        'GET',
        '/Services/by-service-prefix-customer',
        params={'serviceNoPrefix': service_no_prefix, 'custId': cust_id},
    )
    if not response.ok:
        return (
            response.content,
            response.status_code,
            {'Content-Type': response.headers.get('Content-Type', 'application/json')},
        )

    try:
        payload = response.json()
    except ValueError:
        return (
            response.content,
            response.status_code,
            {'Content-Type': response.headers.get('Content-Type', 'application/json')},
        )

    if isinstance(payload, list):
        rows = payload
        rows_key = None
    elif isinstance(payload, dict):
        rows_key = next((key for key in ('data', 'items', 'results', 'services')
                         if isinstance(payload.get(key), list)), None)
        rows = payload.get(rows_key, []) if rows_key else []
    else:
        rows = []
        rows_key = None

    service_numbers = {
        str(row.get('serviceNo') or row.get('serviceno') or row.get('service_no') or '')
        for row in rows if isinstance(row, dict)
    }
    service_numbers.discard('')
    latest_notifications = {}
    if service_numbers:
        notifications = ComHealthResultEmailNotification.query.filter(
            ComHealthResultEmailNotification.service_no.in_(service_numbers),
            ComHealthResultEmailNotification.delivery_status == 'sent',
        ).order_by(
            ComHealthResultEmailNotification.service_no,
            ComHealthResultEmailNotification.sent_at.desc(),
            ComHealthResultEmailNotification.id.desc(),
        ).all()
        for notification in notifications:
            latest_notifications.setdefault(notification.service_no, notification)

    for row in rows:
        if not isinstance(row, dict):
            continue
        service_no = str(row.get('serviceNo') or row.get('serviceno') or row.get('service_no') or '')
        notification = latest_notifications.get(service_no)
        row['lastEmailStatus'] = notification.approval_status if notification else None
        row['lastEmailSentBy'] = notification.sent_by_fullname if notification else None
        row['lastEmailSentAt'] = notification.sent_at.isoformat() if notification and notification.sent_at else None

    if isinstance(payload, list):
        enriched_payload = rows
    elif rows_key:
        payload[rows_key] = rows
        enriched_payload = payload
    else:
        enriched_payload = payload
    return (
        json.dumps(enriched_payload, ensure_ascii=False, default=str),
        response.status_code,
        {'Content-Type': 'application/json'},
    )


@comhealth.route('/approved-labno-test')
@login_required
def approved_labno_test():
    service_no = request.args.get('serviceNo', '').strip()
    customer_age = request.args.get('age', '').strip()
    customer_email = request.args.get('email', '').strip().lower()
    service_date = request.args.get('serviceDate', '').strip()
    patient_name = ' '.join(filter(None, (
        request.args.get('prename', '').strip(),
        request.args.get('fname', '').strip(),
        request.args.get('lname', '').strip(),
    )))
    return render_template(
        'comhealth/approved_labno_test.html',
        service_no=service_no,
        customer_age=customer_age,
        customer_email=customer_email,
        service_date=service_date,
        patient_name=patient_name,
        staff_account={
            'id': current_user.id,
            'email': current_user.email,
            'fullname': current_user.fullname,
        },
    )


@comhealth.route('/api/lab-test-details')
@login_required
def lab_test_details_api():
    service_no = request.args.get('serviceNo', '').strip()
    if not service_no or not re.fullmatch(r'[A-Za-z0-9_-]+', service_no):
        return {'error': 'Invalid serviceNo'}, 400

    response = _online_results_api_request(
        'GET',
        f'/Labs/service/test-details/{service_no}',
    )
    response_headers = {
        'Content-Type': response.headers.get('Content-Type', 'application/json'),
    }
    for header_name in ('X-Request-ID', 'X-Correlation-ID', 'traceparent'):
        if response.headers.get(header_name):
            response_headers[header_name] = response.headers[header_name]
    return (
        response.content,
        response.status_code,
        response_headers,
    )


@comhealth.route('/api/physical-exams')
@login_required
def physical_exams_api():
    service_no = request.args.get('serviceNo', '').strip()
    if not service_no or not re.fullmatch(r'[A-Za-z0-9_-]+', service_no):
        return {'error': 'Invalid serviceNo'}, 400

    response = _online_results_api_request(
        'GET',
        f'/PhysicalExams/{service_no}',
    )
    return (
        response.content,
        response.status_code,
        {'Content-Type': response.headers.get('Content-Type', 'application/json')},
    )


@comhealth.route('/api/xrays')
@login_required
def xrays_api():
    service_no = request.args.get('serviceNo', '').strip()
    if not service_no or not re.fullmatch(r'[A-Za-z0-9_-]+', service_no):
        return {'error': 'Invalid serviceNo'}, 400

    response = _online_results_api_request(
        'GET',
        f'/XRays/{service_no}',
    )
    return (
        response.content,
        response.status_code,
        {'Content-Type': response.headers.get('Content-Type', 'application/json')},
    )


def _save_service_section_approval(api_path):
    payload = request.get_json(silent=True) or {}
    service_no = str(payload.get('serviceNo') or '').strip()
    if not service_no or not re.fullmatch(r'[A-Za-z0-9_-]+', service_no):
        return {'error': 'Invalid serviceNo'}, 400

    is_approved = payload.get('isApproved')
    if not isinstance(is_approved, bool):
        return {'error': 'isApproved must be a boolean'}, 400

    approval_payload = {
        'isApproved': is_approved,
        'approvedBy': str(current_user.fullname or '')[:50],
    }
    if 'approvedStatus' in payload:
        approved_status = payload.get('approvedStatus')
        if approved_status not in (None, 'some', 'complete'):
            return {'error': 'approvedStatus must be null, some, or complete'}, 400
        approval_payload['approvedStatus'] = approved_status
    response = _online_results_api_request(
        'POST',
        f'{api_path}/{service_no}',
        json=approval_payload,
    )
    return (
        response.content,
        response.status_code,
        {'Content-Type': response.headers.get('Content-Type', 'application/json')},
    )


@comhealth.route('/api/physical-exams/approval', methods=['POST'])
@login_required
def save_physical_exam_approval_api():
    return _save_service_section_approval('/PhysicalExams/approval')


@comhealth.route('/api/xrays/approval', methods=['POST'])
@login_required
def save_xray_approval_api():
    return _save_service_section_approval('/XRays/approval')


def _send_health_result_email(customer_email, service_no, service_date, customer_age='', approved_status='complete'):
    customer_email = str(customer_email or '').strip().lower()
    service_no = str(service_no or '').strip()
    service_date = str(service_date or '').strip()
    customer_age = str(customer_age or '').strip()
    if not customer_email or not service_no.isdigit() or not service_date:
        return {
            'sent': False,
            'error': 'Missing customer email, service number, or service date.',
        }

    try:
        serializer = TimedJSONWebSignatureSerializer(current_app.config.get('SECRET_KEY'))
        token = serializer.dumps({
            'email': customer_email,
            'serviceNo': service_no,
            'serviceDate': service_date,
            'age': customer_age,
        })
        result_url = url_for(
            'comhealth.open_approved_result_from_email',
            token=token,
            _external=True,
        )
        is_complete = str(approved_status or '').strip().lower() == 'complete'
        title = (
            'ผลตรวจสุขภาพออนไลน์พร้อมดูแล้ว / Online health results available'
            if is_complete else
            'ผลตรวจสุขภาพออนไลน์อนุมัติบางส่วน / Partial online health results available'
        )
        html_message = render_template(
            (
                'comhealth/emails/online_result_available.html'
                if is_complete else
                'comhealth/emails/online_result_partially_approved.html'
            ),
            subject=title,
            result_url=result_url,
        )
        availability_message_th = (
            'ผลตรวจสุขภาพออนไลน์ของท่านพร้อมเข้าดูแล้ว'
            if is_complete else
            'ผลการตรวจสุขภาพออนไลน์ของท่านได้รับการอนุมัติแล้วบางส่วน '
            'ท่านสามารถเข้าดูผลตรวจที่พร้อมแสดงได้'
        )
        availability_message_en = (
            'Your online health examination results are available at the link below:'
            if is_complete else
            'Some of your online health examination results are now available at the link below:'
        )
        message = (
            'เรียน ท่านผู้รับการตรวจสุขภาพ\n\n'
            f'{availability_message_th} กรุณาคลิกลิงก์ด้านล่าง:\n'
            f'{result_url}\n\n'
            'ลิงก์แจ้งเตือนนี้สามารถใช้งานได้ภายใน 7 วันนับจากเวลาที่ส่งอีเมลนี้\n'
            'ระบบจะขอให้ท่านยืนยันอีเมลก่อนเข้าดูผลตรวจ กรุณาอย่าส่งต่ออีเมลนี้ให้ผู้อื่น\n\n'
            'Dear customer,\n\n'
            f'{availability_message_en}\n'
            f'{result_url}\n\n'
            'This notification link is valid for 7 days from the time this email is sent.\n'
            'You will be asked to verify your email before viewing the report. Please do not share this email.\n\n'
            'อีเมลนี้ส่งโดยระบบอัตโนมัติ กรุณาอย่าตอบกลับ'
        )
        with current_app.open_resource(
            'static/img/LOGO_MT-Mahidol.png',
            mode='rb',
        ) as logo_file:
            logo_data = logo_file.read()
        send_mail(
            [customer_email],
            title,
            message,
            html=html_message,
            inline_images=[{
                'filename': 'LOGO_MT-Mahidol.png',
                'content_type': 'image/png',
                'data': logo_data,
                'content_id': 'comhealth-logo',
            }],
        )
        return {'sent': True, 'recipient': customer_email}
    except Exception:
        current_app.logger.exception(
            'Unable to send health result email for serviceNo=%s',
            service_no,
        )
        return {
            'sent': False,
            'recipient': customer_email,
            'error': 'Approval saved, but email could not be sent.',
        }


def _service_approved_status(service_no, customer_email):
    """Return the current Service approval state, preferring the Service record."""
    try:
        employee_response = _online_results_api_request(
            'GET',
            f'/Employees/email/{customer_email}',
        )
        employee = employee_response.json() if employee_response.ok else {}
    except Exception:
        employee = {}

    customer_id = next((
        employee.get(key) for key in ('custId', 'custID', 'customerId', 'customerID')
        if employee.get(key) not in (None, '')
    ), None) if isinstance(employee, dict) else None
    service_prefix = str(service_no)[:8]

    if customer_id and len(service_prefix) == 8:
        try:
            response = _online_results_api_request(
                'GET',
                '/Services/by-service-prefix-customer',
                params={'serviceNoPrefix': service_prefix, 'custId': customer_id},
            )
            payload = response.json() if response.ok else {}
            rows = payload if isinstance(payload, list) else (
                payload.get('data') or payload.get('items') or []
            )
            for row in rows:
                row_service_no = str(
                    row.get('serviceNo') or row.get('serviceno') or row.get('service_no') or ''
                )
                if row_service_no == str(service_no):
                    status = str(
                        row.get('approvedStatus') or row.get('approved_status') or ''
                    ).strip().lower()
                    return 'complete' if status == 'complete' else 'some'
        except Exception:
            current_app.logger.exception(
                'Unable to read Service approval status for serviceNo=%s', service_no
            )

    approval_values = []
    for path in (
            f'/Labs/service/test-details/{service_no}',
            f'/PhysicalExams/{service_no}',
            f'/XRays/{service_no}'):
        try:
            response = _online_results_api_request('GET', path)
            if not response.ok:
                continue
            payload = response.json()
        except Exception:
            continue

        def collect_approval_values(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key.lower() == 'isapproved' and isinstance(item, bool):
                        approval_values.append(item)
                    else:
                        collect_approval_values(item)
            elif isinstance(value, list):
                for item in value:
                    collect_approval_values(item)

        collect_approval_values(payload)

    if approval_values:
        return 'complete' if all(approval_values) else 'some'
    return None


def _record_health_result_email_notification(
        service_no, customer_email, approved_status, notification):
    """Persist the result of a manual email send without affecting delivery."""
    is_complete = approved_status == 'complete'
    record = ComHealthResultEmailNotification(
        service_no=service_no,
        recipient_email=customer_email,
        approval_status=approved_status,
        email_type='complete_result' if is_complete else 'partial_result',
        template_name=(
            'comhealth/emails/online_result_available.html'
            if is_complete else
            'comhealth/emails/online_result_partially_approved.html'
        ),
        delivery_status='sent' if notification.get('sent') else 'failed',
        sent_at=datetime.now(bangkok) if notification.get('sent') else None,
        sent_by_staff_id=current_user.id,
        sent_by_fullname=current_user.fullname,
        error_message=notification.get('error'),
    )
    db.session.add(record)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            'Unable to record health result email notification for serviceNo=%s',
            service_no,
        )


@comhealth.route('/api/health-result-notification', methods=['POST'])
@login_required
@approve_lab_permission.require(http_exception=403)
def send_health_result_notification_api():
    payload = request.get_json(silent=True) or {}
    customer_email = str(payload.get('customerEmail') or '').strip().lower()
    service_no = str(payload.get('serviceNo') or '').strip()
    service_date = str(payload.get('serviceDate') or '').strip()
    customer_age = str(payload.get('customerAge') or '').strip()
    approved_status = _service_approved_status(service_no, customer_email)
    if approved_status is None:
        return {
            'error': 'Unable to determine the current approval status. Email was not sent.'
        }, 409
    notification = _send_health_result_email(
        customer_email,
        service_no,
        service_date,
        customer_age,
        approved_status=approved_status,
    )
    _record_health_result_email_notification(
        service_no, customer_email, approved_status, notification,
    )
    return {'emailNotification': notification, 'approvedStatus': approved_status}


@comhealth.route('/api/health-result-email', methods=['POST'])
@login_required
@approve_lab_permission.require(http_exception=403)
def send_health_result_email_api():
    payload = request.get_json(silent=True) or {}
    customer_email = str(payload.get('customerEmail') or '').strip().lower()
    service_no = str(payload.get('serviceNo') or '').strip()
    service_date = str(payload.get('serviceDate') or '').strip()
    customer_age = str(payload.get('customerAge') or '').strip()
    if not customer_email or not service_no.isdigit() or not service_date:
        return {'error': 'Missing customer email, service number, or service date.'}, 400

    approved_status = _service_approved_status(service_no, customer_email)
    if approved_status is None:
        return {
            'error': 'Unable to determine the current approval status. Email was not sent.'
        }, 409

    notification = _send_health_result_email(
        customer_email,
        service_no,
        service_date,
        customer_age,
        approved_status=approved_status,
    )
    _record_health_result_email_notification(
        service_no, customer_email, approved_status, notification,
    )
    return {
        'emailNotification': notification,
        'approvedStatus': approved_status,
    }, (200 if notification.get('sent') else 502)


@comhealth.route('/api/lab-approvals', methods=['POST'])
@login_required
def save_lab_approvals_api():
    payload = request.get_json(silent=True) or {}
    items = payload.get('items')
    if not isinstance(items, list):
        return {'error': 'items must be an array'}, 400
    if not items and 'approvedStatus' not in payload:
        return {'error': 'items must not be empty when approvedStatus is omitted'}, 400

    payload['staffAccount'] = {
        'id': current_user.id,
        'email': current_user.email,
        'fullname': current_user.fullname,
    }
    approval_payload = dict(payload)
    for notification_field in (
            'customerEmail', 'serviceDate', 'customerAge', 'sendNotification'):
        approval_payload.pop(notification_field, None)
    response = _online_results_api_request(
        'POST',
        '/Approvals/lab',
        json=approval_payload,
    )

    email_notification = {
        'sent': False,
        'disabled': True,
        'message': 'Email is sent manually from the online result page.',
    }

    try:
        api_response = response.json()
    except ValueError:
        api_response = response.text
    return (
        {
            'apiResponse': api_response,
            'emailNotification': email_notification,
        },
        response.status_code,
    )


@comhealth.route('/online-results/email-link/<token>')
def open_approved_result_from_email(token):
    serializer = TimedJSONWebSignatureSerializer(current_app.config.get('SECRET_KEY'))
    try:
        token_data = serializer.loads(token, max_age=RESULT_NOTIFICATION_MAX_AGE)
        email = str(token_data.get('email') or '').strip().lower()
        service_no = str(token_data.get('serviceNo') or '').strip()
        service_date = str(token_data.get('serviceDate') or '').strip()
        age = str(token_data.get('age') or '').strip()
        if not email or not service_no.isdigit() or not service_date:
            raise ValueError('Invalid result link data')
    except Exception:
        flash('ลิงก์ดูผลตรวจไม่ถูกต้องหรือหมดอายุ กรุณาติดต่อเจ้าหน้าที่', 'danger')
        return redirect(url_for('comhealth.landing'))

    pending_result = {
        'email': email,
        'serviceNo': service_no,
        'serviceDate': service_date,
        'age': age if age.isdigit() else '',
    }
    session['comhealth_pending_result'] = pending_result

    if _has_online_results_access():
        access_response = _require_online_results_access()
        if access_response is None and _online_results_identity_email() == email:
            return _redirect_after_online_results_access(email, pending_result)

    flash(
        'Please verify your registered email before viewing this report. '
        '/ กรุณายืนยันอีเมลที่ลงทะเบียนไว้ก่อนดูผลตรวจ',
        'info',
    )
    return redirect(url_for('comhealth.online_results_general_public'))


@comhealth.route('/finance', methods=('GET', 'POST'))
@login_required
def finance_landing():
    if request.method == 'POST':
        venue = request.form.get('venue')
        session['receipt_venue'] = venue
        return redirect(url_for('comhealth.finance_index'))
    return render_template('comhealth/finance_landing.html')


@comhealth.route('/email-registration')
@login_required
def email_registration_landing():
    return render_template('comhealth/email_registration_landing.html')


@comhealth.route('/email-registration/mahidol-staff')
@login_required
def email_registration_mahidol_staff():
    return render_template('comhealth/email_registration_mahidol_staff.html')


@comhealth.route('/email-registration/general-public')
@login_required
def email_registration_general_public():
    return render_template('comhealth/email_registration_general_public.html')


@comhealth.route('/thaid/callback', methods=['GET'])
def thaid_callback():
    """Receive the browser redirect from MUIT JWT's ThaiD client flow."""
    return render_template('comhealth/thaid_callback.html')


@comhealth.route('/email-registration/customers/<int:customer_id>/thaid-login')
@login_required
def thaid_login_start(customer_id):
    customer = ComHealthCustomer.query.get_or_404(customer_id)
    gui_auth_key = (os.getenv('MUIT_JWT_GUI_AUTH_KEY') or '').strip()
    if not gui_auth_key:
        flash('MUIT ThaiD authentication is not configured on this server.', 'warning')
        return redirect(url_for('comhealth.email_registration_general_public'))

    # MUIT JWT documents correlationId as a UUID and echoes it in the callback.
    correlation_id = str(uuid.uuid4())
    now = dt_module.datetime.now(dt_module.timezone.utc)
    auth_request = ComHealthThaiDAuthRequest(
        correlation_id=correlation_id,
        customer_id=customer.id,
        expires_at=now + dt_module.timedelta(minutes=10),
    )
    db.session.add(auth_request)
    db.session.commit()
    correlation_fingerprint = hashlib.sha256(correlation_id.encode('utf-8')).hexdigest()[:12]
    current_app.logger.warning(
        'Started MUIT ThaiD auth request id=%s correlation_fingerprint=%s.',
        auth_request.id,
        correlation_fingerprint,
    )

    auth_url = 'https://jwt.mahidol.ac.th/thaid/v1/authen/{}'.format(quote(gui_auth_key, safe=''))
    return redirect(auth_url + '?correlationId=' + quote(correlation_id, safe=''))


@comhealth.route('/thaid/callback/complete', methods=['POST'])
@login_required
def thaid_callback_complete():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        current_app.logger.warning('MUIT ThaiD callback received an invalid JSON payload.')
        return {'ok': False, 'message': 'ThaiD callback payload is invalid. Please restart the login.'}, 400

    refresh_token = payload.get('token')
    correlation_id = payload.get('correlationId')
    refresh_token = refresh_token.strip() if isinstance(refresh_token, str) else ''
    correlation_id = correlation_id.strip() if isinstance(correlation_id, str) else ''
    if not refresh_token or len(refresh_token) > 8192 or not correlation_id:
        current_app.logger.warning(
            'MUIT ThaiD callback missing required fields (token_present=%s, correlation_present=%s, token_size_ok=%s).',
            bool(refresh_token), bool(correlation_id), len(refresh_token) <= 8192,
        )
        return {
            'ok': False,
            'message': 'ThaiD did not return a usable token or correlation ID. Please restart the login.',
        }, 400

    now = dt_module.datetime.now(dt_module.timezone.utc)
    auth_request = ComHealthThaiDAuthRequest.query.filter_by(
        correlation_id=correlation_id,
    ).first()
    if not auth_request:
        correlation_fingerprint = hashlib.sha256(correlation_id.encode('utf-8')).hexdigest()[:12]
        current_app.logger.warning(
            'MUIT ThaiD callback correlation was not found in persistent auth requests '
            '(correlation_fingerprint=%s).',
            correlation_fingerprint,
        )
        return {
            'ok': False,
            'message': 'ThaiD login request was not found. Please start ThaiD Login again.',
        }, 400

    customer_id = auth_request.customer_id
    consumed = ComHealthThaiDAuthRequest.query.filter(
        ComHealthThaiDAuthRequest.id == auth_request.id,
        ComHealthThaiDAuthRequest.used_at.is_(None),
        ComHealthThaiDAuthRequest.expires_at > now,
    ).update(
        {'used_at': now},
        synchronize_session=False,
    )
    if consumed != 1:
        db.session.rollback()
        return {
            'ok': False,
            'message': 'ThaiD login request expired or has already been used. Please start again.',
        }, 400
    db.session.commit()

    gui_auth_key = (os.getenv('MUIT_JWT_GUI_AUTH_KEY') or '').strip()
    if not gui_auth_key:
        return {
            'ok': False,
            'message': 'MUIT JWT authentication key is not configured.',
        }, 503

    package = base64.b64encode(
        '{}.{}'.format(refresh_token, gui_auth_key).encode('utf-8')
    ).decode('ascii')
    try:
        access_response = requests.get(
            'https://jwt.mahidol.ac.th/v2/access',
            headers={'package': package},
            timeout=15,
        )
        access_response.raise_for_status()
        access_data = access_response.json()
        current_app.logger.warning(
            'MUIT /v2/access response received (status=%s, content_type=%s, response_type=%s, response_keys=%s).',
            access_response.status_code,
            access_response.headers.get('Content-Type', 'unknown'),
            type(access_data).__name__,
            sorted(access_data.keys()) if isinstance(access_data, dict) else None,
        )
        claims = None
        access_token = None
        if isinstance(access_data, dict):
            access_token = next(
                (access_data.get(key) for key in ('tokenAccess', 'access_token', 'accessToken', 'token')
                 if isinstance(access_data.get(key), str) and access_data.get(key)),
                None,
            )
            profile_candidates = [access_data]
            profile_candidates.extend(
                access_data[key]
                for key in ('user', 'profile', 'claims', 'data', 'userInfo', 'user_info')
                if isinstance(access_data.get(key), dict)
            )
            claims = next(
                (profile for profile in profile_candidates
                 if re.fullmatch(r'\d{13}', str(profile.get('PID') or profile.get('pid') or '').strip())),
                None,
            )
            if claims and claims.get('Service') not in (None, 'ThaID', 'ADFS:ThaID'):
                raise ValueError('MUIT JWT response was not issued for ThaiD authentication')
        elif isinstance(access_data, str):
            access_token = access_data

        if claims is None:
            if not isinstance(access_token, str) or not access_token:
                raise ValueError('MUIT JWT did not return an access token or PID profile')

            header = jwt.get_unverified_header(access_token)
            unverified_claims = jwt.decode(
                access_token,
                options={'verify_signature': False, 'verify_aud': False},
            )
            unverified_uid = str(unverified_claims.get('UID') or unverified_claims.get('uid') or '').strip()
            unverified_pid = str(unverified_claims.get('PID') or unverified_claims.get('pid') or '').strip()
            decoded_uid_for_log = None
            try:
                decoded_uid_for_log = base64.b64decode(unverified_uid, validate=True).decode('utf-8').strip()
            except (ValueError, UnicodeDecodeError):
                pass
            uid_tail_candidate = decoded_uid_for_log[-13:][::-1] if decoded_uid_for_log else ''
            masked_uid = (
                '{}{}{}'.format(unverified_uid[:2], '*' * max(len(unverified_uid) - 4, 1), unverified_uid[-2:])
                if len(unverified_uid) > 4 else ('*' * len(unverified_uid) if unverified_uid else None)
            )
            masked_decoded_uid = (
                '{}{}{}'.format(
                    decoded_uid_for_log[:2],
                    '*' * max(len(decoded_uid_for_log) - 4, 1),
                    decoded_uid_for_log[-2:],
                )
                if decoded_uid_for_log and len(decoded_uid_for_log) > 4
                else ('*' * len(decoded_uid_for_log) if decoded_uid_for_log else None)
            )
            current_app.logger.warning(
                'MUIT access-token payload diagnostic (signature_not_checked=true, algorithm=%s, claim_names=%s, service=%s, '
                'access_type=%s, staff=%s, uid_masked=%s, uid_length=%s, uid_is_numeric=%s, '
                'decoded_uid_masked=%s, decoded_uid_length=%s, tail_candidate_is_13_digits=%s, '
                'uid_is_13_digits=%s, pid_is_13_digits=%s, email_count=%s).',
                header.get('alg'),
                sorted(unverified_claims.keys()),
                unverified_claims.get('Service'),
                unverified_claims.get('AccessType'),
                unverified_claims.get('Staff'),
                masked_uid,
                len(unverified_uid),
                unverified_uid.isdigit(),
                masked_decoded_uid,
                len(decoded_uid_for_log) if decoded_uid_for_log is not None else None,
                bool(re.fullmatch(r'\d{13}', uid_tail_candidate)),
                bool(re.fullmatch(r'\d{13}', unverified_uid)),
                bool(re.fullmatch(r'\d{13}', unverified_pid)),
                len(unverified_claims.get('Email', [])) if isinstance(unverified_claims.get('Email'), list) else None,
            )
            algorithm = header.get('alg')
            if algorithm not in ('ES512', 'RS512'):
                raise ValueError('Unexpected MUIT JWT signing algorithm')
            claims = unverified_claims
            if claims.get('Service') not in ('ThaID', 'ADFS:ThaID'):
                raise ValueError('MUIT JWT token was not issued for ThaiD authentication')
    except Exception:
        current_app.logger.exception('MUIT ThaiD authentication callback failed.')
        return {'ok': False, 'message': 'ThaiD authentication could not be verified.'}, 502

    pid = str(claims.get('PID') or claims.get('pid') or '').strip()
    if not re.fullmatch(r'\d{13}', pid):
        uid = str(claims.get('UID') or claims.get('uid') or '').strip()
        if uid:
            try:
                decoded_uid = base64.b64decode(uid, validate=True).decode('utf-8').strip()
                reversed_uid_tail = decoded_uid[-13:][::-1]
                if re.fullmatch(r'\d{13}', reversed_uid_tail):
                    pid = reversed_uid_tail
            except (ValueError, UnicodeDecodeError):
                pass
    if not re.fullmatch(r'\d{13}', pid):
        return {
            'ok': False,
            'message': 'MUIT access token did not provide a PID claim or UID that decodes to 13 digits.',
        }, 422

    customer = ComHealthCustomer.query.get_or_404(customer_id)
    existing = ComHealthCustomer.query.filter(
        ComHealthCustomer.pid == pid,
        ComHealthCustomer.id != customer.id,
    ).first()
    if existing:
        return {'ok': False, 'message': 'This PID is already linked to another customer.'}, 409
    if customer.pid and customer.pid != pid:
        return {'ok': False, 'message': 'This customer already has a different PID linked.'}, 409

    customer.pid = pid
    customer.verified_at = datetime.now(dt_module.timezone.utc)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return {'ok': False, 'message': 'Could not save the PID for this customer.'}, 409
    return {'ok': True, 'message': 'ThaiD identity linked to the customer.'}


@comhealth.route('/email-registration/customers/<int:customer_id>/thaid-revoke', methods=['POST'])
@login_required
def thaid_revoke_customer(customer_id):
    """Clear the shared verification status while preserving the customer's PID."""
    customer = ComHealthCustomer.query.get_or_404(customer_id)
    mode = request.args.get('mode', 'public')
    if not customer.verified_at:
        return 'This client is not currently verified.', 409

    customer.verified_at = None
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return 'Could not clear verification status.', 409

    return render_template(
        'comhealth/partials/email_registration_customer_row.html',
        customer=customer,
        mode=mode,
    )


@comhealth.route('/online-results/general-public', methods=('GET', 'POST'))
def online_results_general_public():
    """Request a short-lived email link for public online results access."""
    form = SendMailToCustomerForm()
    if request.method == 'POST' and form.validate_on_submit():
        email = form.email.data.strip().lower()
        customer = ComHealthCustomer.query.filter(
            db.func.lower(ComHealthCustomer.email) == email
        ).first()

        # Keep this response identical for known and unknown addresses to avoid
        # exposing which email addresses exist in the health database.
        if customer:
            serializer = TimedJSONWebSignatureSerializer(
                current_app.config.get('SECRET_KEY'),
                salt='comhealth-online-results-access'
            )
            pending_result = _normalize_pending_result(
                session.get('comhealth_pending_result'),
                email,
            )
            token_payload = {
                'email': email,
                'display_name': customer.fullname,
                'nonce': secrets.token_urlsafe(24),
            }
            if pending_result:
                token_payload['pending_result'] = pending_result
            token = serializer.dumps(token_payload)
            now = dt_module.datetime.now(dt_module.timezone.utc)
            ComHealthOnlineResultAccessToken.query.filter_by(
                email=email,
                used_at=None,
            ).update(
                {'used_at': now},
                synchronize_session=False,
            )
            db.session.add(ComHealthOnlineResultAccessToken(
                email=email,
                token_hash=_online_results_access_token_hash(token),
                expires_at=now + dt_module.timedelta(
                    seconds=PUBLIC_RESULTS_ACCESS_TOKEN_MAX_AGE,
                ),
            ))
            db.session.commit()
            access_url = url_for(
                'comhealth.online_results_general_public_access',
                token=token,
                _external=True
            )
            email_subject = 'Your online health results / ลิงก์เข้าดูผลตรวจออนไลน์'
            email_body = (
                'Open this link to view your online health results. '
                'The link expires in 10 minutes:\n{}\n\n'
                'เปิดลิงก์นี้เพื่อดูผลตรวจสุขภาพออนไลน์ของท่าน '
                'ลิงก์จะหมดอายุภายใน 10 นาที:\n{}'
            ).format(access_url, access_url)
            email_html = render_template(
                'comhealth/_online_results_access_email.html',
                access_url=access_url,
                customer_name=customer.fullname
            )
            mail.send(Message(
                subject=email_subject,
                body=email_body,
                html=email_html,
                recipients=[email]
            ))

        flash(
            'If this email is registered, we have sent a one-time access link. '
            '/ หากอีเมลนี้ลงทะเบียนไว้ ระบบได้ส่งลิงก์เข้าดูผลตรวจให้แล้ว',
            'success'
        )
        return redirect(url_for('comhealth.online_results_general_public'))

    return render_template('comhealth/online_results_general_public.html', form=form)


@comhealth.route('/online-results/general-public/access')
def online_results_general_public_access():
    token = request.args.get('token')
    serializer = TimedJSONWebSignatureSerializer(
        current_app.config.get('SECRET_KEY'),
        salt='comhealth-online-results-access'
    )
    try:
        token_data = serializer.loads(
            token,
            max_age=PUBLIC_RESULTS_ACCESS_TOKEN_MAX_AGE,
        )
        email = (token_data.get('email') or '').strip().lower()
        if not email:
            raise ValueError('Missing email in access token')
    except Exception:
        return render_template(
            'comhealth/email_registration_verification_result.html',
            status='danger',
            title='Access link expired / ลิงก์หมดอายุ',
            message=(
                'This access link is invalid or has expired. Please request a new link.\n'
                'ลิงก์นี้ไม่ถูกต้องหรือหมดอายุแล้ว กรุณาขอลิงก์ใหม่'
            )
        ), 400

    now = dt_module.datetime.now(dt_module.timezone.utc)
    consumed = ComHealthOnlineResultAccessToken.query.filter(
        ComHealthOnlineResultAccessToken.token_hash == _online_results_access_token_hash(token),
        ComHealthOnlineResultAccessToken.email == email,
        ComHealthOnlineResultAccessToken.used_at.is_(None),
        ComHealthOnlineResultAccessToken.expires_at >= now,
    ).update(
        {'used_at': now},
        synchronize_session=False,
    )
    if consumed != 1:
        db.session.rollback()
        return render_template(
            'comhealth/email_registration_verification_result.html',
            status='danger',
            title='Access link unavailable / ลิงก์ไม่สามารถใช้งานได้',
            message=(
                'This access link has expired or has already been used. Please request a new link.\n'
                'ลิงก์นี้หมดอายุหรือถูกใช้แล้ว กรุณาขอลิงก์ใหม่'
            )
        ), 400
    db.session.commit()

    customer = ComHealthCustomer.query.filter(
        db.func.lower(ComHealthCustomer.email) == email
    ).first()
    if not customer:
        return render_template(
            'comhealth/email_registration_verification_result.html',
            status='danger',
            title='Access link unavailable / ไม่สามารถเข้าดูผลตรวจได้',
            message=(
                'This access link is no longer available. Please request a new link.\n'
                'ไม่สามารถใช้ลิงก์นี้ได้แล้ว กรุณาขอลิงก์ใหม่'
            )
        ), 400

    _set_online_results_session(email, token_data.get('display_name') or customer.fullname)
    return _redirect_after_online_results_access(
        email,
        token_data.get('pending_result'),
    )


@comhealth.route('/email-registration/mahidol-staff/search')
@login_required
def search_email_registration_mahidol_staff():
    query_text = request.args.get('query', '').strip()
    customers = []
    if query_text:
        query = ComHealthCustomer.query
        name_parts = [part for part in query_text.split() if part]

        if len(name_parts) >= 2:
            firstname_part = name_parts[0]
            lastname_part = ' '.join(name_parts[1:])
            query = query.filter(or_(
                and_(
                    ComHealthCustomer.firstname.contains(firstname_part),
                    ComHealthCustomer.lastname.contains(lastname_part)
                ),
                and_(
                    ComHealthCustomer.firstname.contains(lastname_part),
                    ComHealthCustomer.lastname.contains(firstname_part)
                )
            ))
        else:
            query = query.filter(or_(
                ComHealthCustomer.firstname.contains(query_text),
                ComHealthCustomer.lastname.contains(query_text)
            ))

        customers = (
            query
            .order_by(ComHealthCustomer.firstname.asc(), ComHealthCustomer.lastname.asc())
            .limit(50)
            .all()
        )
    return render_template(
        'comhealth/partials/email_registration_customer_list.html',
        customers=customers,
        query_text=query_text,
        mode='mahidol'
    )


@comhealth.route('/email-registration/general-public/search')
@login_required
def search_email_registration_general_public():
    query_text = request.args.get('query', '').strip()
    customers = []
    if query_text:
        query = ComHealthCustomer.query
        name_parts = [part for part in query_text.split() if part]

        if len(name_parts) >= 2:
            firstname_part = name_parts[0]
            lastname_part = ' '.join(name_parts[1:])
            query = query.filter(or_(
                and_(
                    ComHealthCustomer.firstname.contains(firstname_part),
                    ComHealthCustomer.lastname.contains(lastname_part)
                ),
                and_(
                    ComHealthCustomer.firstname.contains(lastname_part),
                    ComHealthCustomer.lastname.contains(firstname_part)
                )
            ))
        else:
            query = query.filter(or_(
                ComHealthCustomer.firstname.contains(query_text),
                ComHealthCustomer.lastname.contains(query_text)
            ))

        customers = (
            query
            .order_by(ComHealthCustomer.firstname.asc(), ComHealthCustomer.lastname.asc())
            .limit(50)
            .all()
        )
    return render_template(
        'comhealth/partials/email_registration_customer_list.html',
        customers=customers,
        query_text=query_text,
        mode='public'
    )


@comhealth.route('/email-registration/customers/<int:customer_id>/edit-email-modal')
@login_required
def edit_email_registration_customer_modal(customer_id):
    customer = ComHealthCustomer.query.get_or_404(customer_id)
    form = SendMailToCustomerForm()
    form.email.data = customer.email
    mode = request.args.get('mode', 'public')
    return render_template(
        'comhealth/modals/edit_email_registration_customer_modal.html',
        form=form,
        customer=customer,
        mode=mode
    )


@comhealth.route('/email-registration/customers/<int:customer_id>/qr-access-modal')
@login_required
def email_registration_qr_access_modal(customer_id):
    customer = ComHealthCustomer.query.get_or_404(customer_id)
    mode = request.args.get('mode', 'public')
    serializer = TimedJSONWebSignatureSerializer(current_app.config.get('SECRET_KEY'))
    token = serializer.dumps({
        'customer_id': customer.id,
        'mode': mode,
    })
    access_url = url_for(
        'comhealth.email_registration_access_form',
        token=token,
        _external=True
    )
    return render_template(
        'comhealth/modals/email_registration_qr_modal.html',
        customer=customer,
        mode=mode,
        access_url=access_url
    )


@comhealth.route('/email-registration/access')
def email_registration_access_form():
    token = request.args.get('token')
    serializer = TimedJSONWebSignatureSerializer(current_app.config.get('SECRET_KEY'))
    try:
        token_data = serializer.loads(token, max_age=300)
        customer_id = token_data.get('customer_id')
        mode = token_data.get('mode', 'public')
        customer = ComHealthCustomer.query.get_or_404(customer_id)
    except Exception:
        return render_template(
            'comhealth/email_registration_verification_result.html',
            status='danger',
            title='QR link expired / ลิงก์ QR หมดอายุ',
            message=(
                'This QR link is invalid or has expired. Please ask staff to generate a new QR code.\n'
                'ลิงก์ QR นี้ไม่ถูกต้องหรือหมดอายุแล้ว กรุณาให้เจ้าหน้าที่สร้าง QR code ใหม่'
            )
        ), 400

    form = SendMailToCustomerForm()
    form.email.data = customer.email
    return render_template(
        'comhealth/email_registration_edit_form.html',
        form=form,
        customer=customer,
        mode=mode,
        access_token=token
    )

@comhealth.route('/online-results/mahidol/google')
def online_results_mahidol_google_start():
    if not _is_google_verification_enabled():
        flash('Google sign-in is not configured yet. / ยังไม่ได้ตั้งค่า Google sign-in', 'warning')
        return redirect(url_for('comhealth.landing'))

    oauth = _google_online_results_oauth_session()
    authorization_base_url = 'https://accounts.google.com/o/oauth2/v2/auth'
    state = secrets.token_urlsafe(16)
    session['comhealth_online_results_google_oauth_state'] = state
    authorization_url, _ = oauth.authorization_url(
        authorization_base_url,
        state=state,
        hd='mahidol.ac.th',
        prompt='select_account',
    )
    return redirect(authorization_url)


@comhealth.route('/online-results/mahidol/google/callback')
def online_results_mahidol_google_callback():
    if not _is_google_verification_enabled():
        flash('Google sign-in is not configured yet. / ยังไม่ได้ตั้งค่า Google sign-in', 'warning')
        return redirect(url_for('comhealth.landing'))

    expected_state = session.pop('comhealth_online_results_google_oauth_state', None)
    state = request.args.get('state')
    if not state or state != expected_state:
        flash(
            'Invalid Google verification state. Please try again. / สถานะการยืนยัน Google ไม่ถูกต้อง กรุณาลองใหม่',
            'danger'
        )
        return redirect(url_for('comhealth.landing'))

    oauth = _google_online_results_oauth_session(state=state)
    try:
        oauth.fetch_token(
            token_url='https://oauth2.googleapis.com/token',
            client_secret=os.getenv('GOOGLE_CLIENT_SECRET'),
            authorization_response=request.url,
        )
        resp = oauth.get('https://www.googleapis.com/oauth2/v3/userinfo')
        resp.raise_for_status()
        profile = resp.json()
    except Exception as exc:
        current_app.logger.exception('Online results Google verification failed during OAuth callback.')
        if current_app.debug:
            flash(
                'Google verification failed: {} / การยืนยันด้วย Google ล้มเหลว'.format(exc),
                'danger'
            )
        else:
            flash(
                'Google verification failed. Please try again. / การยืนยันด้วย Google ล้มเหลว กรุณาลองใหม่',
                'danger'
            )
        return redirect(url_for('comhealth.landing'))

    email = (profile.get('email') or '').strip().lower()
    display_name = (profile.get('name') or email).strip()
    email_verified = profile.get('email_verified')
    if not email or not email.endswith('@mahidol.ac.th') or not email_verified:
        flash(
            'Please use a verified Mahidol Google account (@mahidol.ac.th). / กรุณาใช้บัญชี Google มหิดลที่ยืนยันแล้ว (@mahidol.ac.th)',
            'danger'
        )
        return redirect(url_for('comhealth.landing'))

    registered_customer = ComHealthCustomer.query.filter_by(email=email).first()
    if not registered_customer:
        flash(
            'This email is not registered for any customer record. Please register your email first. / '
            'อีเมลนี้ยังไม่ได้ลงทะเบียนในข้อมูลผู้รับบริการ กรุณาลงทะเบียนอีเมลก่อน',
            'warning'
        )
        return redirect(url_for('comhealth.email_registration_landing'))

    _set_online_results_session(email, display_name)
    return _redirect_after_online_results_access(email)


@comhealth.route('/email-registration/customers/<int:customer_id>/send-verification', methods=['POST'])
def send_email_registration_verification(customer_id):
    customer = ComHealthCustomer.query.get_or_404(customer_id)
    form = SendMailToCustomerForm()
    mode = request.form.get('mode', 'public')
    access_token = request.form.get('access_token')
    serializer = TimedJSONWebSignatureSerializer(current_app.config.get('SECRET_KEY'))

    try:
        token_data = serializer.loads(access_token, max_age=300)
        if token_data.get('customer_id') != customer.id or token_data.get('mode', 'public') != mode:
            raise ValueError('Invalid token payload')
    except Exception:
        return render_template(
            'comhealth/email_registration_verification_result.html',
            status='danger',
            title='QR link expired / ลิงก์ QR หมดอายุ',
            message=(
                'This QR link is invalid or has expired. Please ask staff to generate a new QR code.\n'
                'ลิงก์ QR นี้ไม่ถูกต้องหรือหมดอายุแล้ว กรุณาให้เจ้าหน้าที่สร้าง QR code ใหม่'
            )
        ), 400

    if not form.validate_on_submit():
        return render_template(
            'comhealth/email_registration_edit_form.html',
            form=form,
            customer=customer,
            mode=mode,
            access_token=access_token
        ), 422

    email = form.email.data.strip().lower()
    if mode == 'mahidol' and not email.endswith('@mahidol.ac.th'):
        form.email.errors.append('Please use a Mahidol email address (@mahidol.ac.th) / กรุณาใช้อีเมลมหิดล (@mahidol.ac.th)')
        return render_template(
            'comhealth/email_registration_edit_form.html',
            form=form,
            customer=customer,
            mode=mode,
            access_token=access_token
        ), 422

    email_hash = hashlib.sha256(email.encode('utf-8')).hexdigest()
    token = serializer.dumps({
        'customer_id': customer.id,
        'email': email,
        'email_hash': email_hash,
        'verification_source': 'admin_qr_registration',
    })
    verify_url = url_for(
        'comhealth.verify_email_registration_email',
        token=token,
        _external=True
    )

    title = 'Email Verification / ยืนยันอีเมล'
    message = (
        'เรียน ท่านผู้รับการตรวจสุขภาพ\n'
        'ท่านได้ระบุที่อยู่อีเมลล์นี้เป็นการยืนยันตัวตน\n'
        '{}\n\n'
        'เพื่อรับผลการตรวจสุขภาพออนไลน์\n'
        'เมื่อรายการตรวจของท่านได้รับการตรวจสอบเรียบร้อยแล้ว\n'
        'ท่านจะสามารถเข้าดูผลการตรวจสุขภาพออนไลน์ของท่านได้ทันที\n'
        'โดยจะส่งผ่านที่อยู่อีเมลล์ที่ท่านได้ทำการยืนยันตัวตนไว้แล้วเท่านั้น\n'
        'หากต้องการเปลี่ยนที่อยู่อีเมลล์ กรุณาติดต่อเจ้าหน้าที่ '
        'เพื่อยืนยันตัวตนผ่านอีเมลล์ใหม่อีกครั้ง\n\n'
        'Dear Health Checkup Recipient\n'
        'You have provided this email address for identity verification\n'
        'to access your health check-up results online.\n'
        'Once your test results have been reviewed and verified,\n'
        'you will be able to view your health check-up results online immediately.\n'
        'Your results will be sent only to the email address\n'
        'that has been verified for identity confirmation.\n'
        'To change your email address, please contact our staff\n'
        'to verify your identity using the new email address.\n\n'
        'กรุณายืนยันอีเมลโดยคลิกลิงก์ด้านล่างภายใน 24 ชั่วโมง:\n'
        '{}\n\n'
        'This email was sent by an automated system. Please do not reply.\n'
        'อีเมลนี้ส่งโดยระบบอัตโนมัติ กรุณาอย่าตอบกลับ'
    ).format(email, verify_url)
    html_message = render_template(
        'comhealth/emails/email_verification.html',
        subject=title,
        email=email,
        verify_url=verify_url,
    )
    with current_app.open_resource(
        'static/img/LOGO_MT-Mahidol.png',
        mode='rb',
    ) as logo_file:
        logo_data = logo_file.read()
    send_mail(
        [email],
        title,
        message,
        html=html_message,
        inline_images=[{
            'filename': 'LOGO_MT-Mahidol.png',
            'content_type': 'image/png',
            'data': logo_data,
            'content_id': 'comhealth-logo',
        }],
    )

    return render_template('comhealth/email_registration_verification_result.html',
                           status='success',
                           title='Verification email sent / ส่งอีเมลยืนยันแล้ว',
                           message=(
                               'A verification link has been sent to {}. Please click the link within 24 hours to complete the email update.\n'
                               'ระบบได้ส่งลิงก์ยืนยันไปที่ {} แล้ว กรุณาคลิกลิงก์ภายใน 24 ชั่วโมงเพื่ออัปเดตอีเมลให้เสร็จสมบูรณ์'
                           ).format(email, email))


@comhealth.route('/email-registration/verify')
def verify_email_registration_email():
    token = request.args.get('token')
    serializer = TimedJSONWebSignatureSerializer(current_app.config.get('SECRET_KEY'))
    status = 'danger'
    title = 'Verification failed / การยืนยันไม่สำเร็จ'
    message = (
        'The verification link is invalid or has expired. '
        'Please request a new verification email.\n'
        'ลิงก์ยืนยันไม่ถูกต้องหรือหมดอายุแล้ว กรุณาส่งคำขอยืนยันอีเมลใหม่'
    )
    if token:
        try:
            token_data = serializer.loads(token, max_age=86400)
            email = token_data.get('email', '').strip().lower()
            email_hash = token_data.get('email_hash')
            customer_id = token_data.get('customer_id')
            expected_hash = hashlib.sha256(email.encode('utf-8')).hexdigest()
            customer = ComHealthCustomer.query.get(customer_id)
            if customer and email_hash == expected_hash:
                customer.email = email
                if token_data.get('verification_source') == 'admin_qr_registration':
                    customer.verified_at = datetime.now(dt_module.timezone.utc)
                db.session.add(customer)
                db.session.commit()
                status = 'success'
                title = 'Email verified / ยืนยันอีเมลสำเร็จ'
                message = (
                    'Your email has been verified and saved successfully.\n'
                    'ระบบได้ยืนยันและบันทึกอีเมลของท่านเรียบร้อยแล้ว'
                )
        except Exception:
            pass

    return render_template(
        'comhealth/email_registration_verification_result.html',
        status=status,
        title=title,
        message=message
    )


@comhealth.route('/services/finance')
@login_required
@comhealth_finance_permission.require(http_exception=403)
def finance_index():
    services = ComHealthService.query.all()
    services_data = []
    for sv in services:
        d = {
            'id': sv.id,
            'date': sv.date,
            'location': sv.location,
            'registered': sv.records.count(),
            'checkedin': sv.records.filter(ComHealthRecord.checkin_datetime != None).count()
        }
        services_data.append(d)
    services_data = sorted(services_data, key=lambda x: x['date'], reverse=True)
    return render_template('comhealth/finance_index.html', services=services_data)

@comhealth.route('/services/<int:service_id>/finance/download_receipts_all_summary/<summary_type>/<schedule_date_thaiform>')
@login_required
def download_receipts_all_summary(service_id,summary_type,schedule_date_thaiform):
    service = ComHealthService.query.get(service_id)
    receipts = []

    for rec in service.records:
        for receipt in rec.receipts:
            create_date = receipt.created_datetime.astimezone(bangkok).strftime("%Y-%m-%d")
            if summary_type == 'all' and create_date == schedule_date_thaiform:
                receipts.append({
                    "หมายเลข": receipt.code,
                    "วันที่ได้รับ": receipt.created_datetime.astimezone(bangkok).strftime("%Y-%m-%d %H:%M:%S"),
                    "ประเภทเงินที่จ่าย": receipt.payment_method,
                    "LabNo.": rec.labno,
                    "คำนำหน้า": rec.customer.title,
                    "ชื่อ": rec.customer.firstname,
                    "นามสกุล": rec.customer.lastname,
                    "ประเภทบุคลากร": rec.customer.emptype.name,
                    "เงินที่ได้": int(receipt.paid_amount),
                    "จ่ายเงิน": "จ่าย" if receipt.paid else "ยังไม่จ่าย",
                    "สถานะใบเสร็จ": "ปกติ" if not receipt.cancelled else "ยกเลิก",
                    "ผู้ออกใบเสร็จ": receipt.issuer.staff.fullname,
                    "หน่วยงาน": service.location,
                })
            elif summary_type == 'income':
                if receipt.cancelled == False and create_date == schedule_date_thaiform:
                    receipts.append({
                        "หมายเลข": receipt.code,
                        "วันที่ได้รับ": receipt.created_datetime.astimezone(bangkok).strftime("%Y-%m-%d %H:%M:%S"),
                        "ประเภทเงินที่จ่าย": receipt.payment_method,
                        "LabNo.": rec.labno,
                        "คำนำหน้า": rec.customer.title,
                        "ชื่อ": rec.customer.firstname,
                        "นามสกุล": rec.customer.lastname,
                        "ประเภทบุคลากร": rec.customer.emptype.name,
                        "เงินที่ได้": int(receipt.paid_amount),
                        "จ่ายเงิน": "จ่าย" if receipt.paid else "ยังไม่จ่าย",
                        "สถานะใบเสร็จ": "ปกติ" if not receipt.cancelled else "ยกเลิก",
                        "ผู้ออกใบเสร็จ": receipt.issuer.staff.fullname,
                        "หน่วยงาน": service.location,
                    })
            elif summary_type == 'cancel':
                if receipt.cancelled == True and create_date == schedule_date_thaiform:
                    receipts.append({
                        "หมายเลข": receipt.code,
                        "วันที่ได้รับ": receipt.created_datetime.astimezone(bangkok).strftime("%Y-%m-%d %H:%M:%S"),
                        "ประเภทเงินที่จ่าย": receipt.payment_method,
                        "LabNo.": rec.labno,
                        "คำนำหน้า": rec.customer.title,
                        "ชื่อ": rec.customer.firstname,
                        "นามสกุล": rec.customer.lastname,
                        "ประเภทบุคลากร": rec.customer.emptype.name,
                        "เงินที่ได้": int(receipt.paid_amount),
                        "จ่ายเงิน": "จ่าย" if receipt.paid else "ยังไม่จ่าย",
                        "สถานะใบเสร็จ": "ปกติ" if not receipt.cancelled else "ยกเลิก",
                        "ผู้ออกใบเสร็จ": receipt.issuer.staff.fullname,
                        "หน่วยงาน": service.location,
                    })
    receipts.sort(key=lambda k: (k['LabNo.'] is not None, k['LabNo.']))
    df = pd.DataFrame(receipts)
    output = io.BytesIO()
    df.to_excel(output,sheet_name='Sheet1', index=False)
    output.seek(0)
    return send_file(output,download_name='recepits_all.xlsx')


def _money(value):
    return float(value or 0)


def _parse_schedule_date_to_iso(schedule_date):
    if not schedule_date:
        return ''
    schedule_date = schedule_date.strip()
    for date_format in ('%d/%m/%Y', '%Y-%m-%d'):
        try:
            return dt_module.datetime.strptime(schedule_date, date_format).strftime('%Y-%m-%d')
        except ValueError:
            continue
    return ''


def _checkin_datetime_for_record(record):
    if not record.checkin_datetime:
        return ''
    return record.checkin_datetime.astimezone(bangkok).strftime("%Y-%m-%d %H:%M:%S")


def _customer_citizen_id(customer):
    if not customer or not customer.info or not customer.info.data:
        return ''
    for key in ('citizen_id', 'id_card', 'national_id', 'personal_id', 'บัตรประชาชน', 'เลขบัตรประชาชน'):
        value = customer.info.data.get(key)
        if value:
            return value
    return ''


def _test_column_name(test_item):
    if not test_item or not test_item.test:
        return ''
    return test_item.test.name or test_item.test.code or ''


def _receipt_codes_for_record(record):
    receipts = sorted(
        [receipt for receipt in record.receipts if receipt.code and not receipt.cancelled],
        key=lambda receipt: receipt.created_datetime or receipt.id
    )
    return ', '.join([receipt.code for receipt in receipts])


def _paid_amount_for_record(record):
    return sum([
        _money(receipt.paid_amount)
        for receipt in record.receipts
        if receipt.paid and not receipt.cancelled
    ])


def _comhealth_export_records_query(service_id, checked_in_only=False):
    return (
        ComHealthRecord.query
        .execution_options(stream_results=True)
        .options(
            joinedload(ComHealthRecord.customer).joinedload(ComHealthCustomer.dept),
            joinedload(ComHealthRecord.customer).joinedload(ComHealthCustomer.division),
            joinedload(ComHealthRecord.customer).joinedload(ComHealthCustomer.emptype),
            joinedload(ComHealthRecord.customer).joinedload(ComHealthCustomer.info),
            selectinload(ComHealthRecord.ordered_tests).joinedload(ComHealthTestItem.test),
            selectinload(ComHealthRecord.ordered_tests).joinedload(ComHealthTestItem.profile),
            selectinload(ComHealthRecord.ordered_tests).joinedload(ComHealthTestItem.group),
            selectinload(ComHealthRecord.receipts).selectinload(ComHealthReceipt.invoices),
        )
        .filter(
            ComHealthRecord.service_id == service_id,
            ComHealthRecord.checkin_datetime.isnot(None) if checked_in_only else ComHealthRecord.labno.isnot(None),
            True if checked_in_only else ComHealthRecord.labno != ''
        )
        .order_by(ComHealthRecord.labno.asc(), ComHealthRecord.id.asc())
    )


def _split_ordered_tests_for_export(record):
    profile_items = sorted(
        [item for item in record.ordered_tests if item.profile],
        key=lambda item: (item.profile.name if item.profile else '', item.test.name if item.test else '')
    )
    other_items = sorted(
        [item for item in record.ordered_tests if not item.profile],
        key=lambda item: (item.group.name if item.group else '', item.test.name if item.test else '')
    )
    return profile_items, other_items


def _freeze_service_prices(service, extra_items=()):
    """Called with the service row locked; preserve prices already recorded."""
    if service.prices_frozen_at is None:
        return
    existing_items = {p.test_item_id for p in service.frozen_test_prices}
    existing_profiles = {p.profile_id for p in service.frozen_profile_prices}
    for profile in service.profiles:
        if profile.id not in existing_profiles:
            service.frozen_profile_prices.append(ComHealthServiceProfilePrice(profile_id=profile.id, quote_price=profile.quote))
            existing_profiles.add(profile.id)
    items = list(extra_items)
    for collection in (service.profiles, service.groups):
        for parent in collection:
            items.extend(parent.test_items)
    for item in items:
        if item.id not in existing_items:
            service.frozen_test_prices.append(ComHealthServiceTestPrice(test_item_id=item.id, unit_price=item.price if item.price is not None else 0))
            existing_items.add(item.id)


def _detail_rows_from_record(record, location, prices=None):
    customer = record.customer
    patient_name = '{} {} {}'.format(
        customer.title or '',
        customer.firstname or '',
        customer.lastname or ''
    ).strip() if customer else ''
    hn = customer.hn if customer and customer.hn else ''
    checkin_datetime = _checkin_datetime_for_record(record)
    profile_items, other_items = _split_ordered_tests_for_export(record)
    rows = []
    for item in profile_items + other_items:
        test_type = 'Profile' if item.profile else 'Other'
        profile_or_group = item.profile.name if item.profile else (item.group.name if item.group else '')
        rows.append({
            'Location': location,
            'Checkin date': checkin_datetime,
            'Lab Number': record.labno,
            'HN': hn,
            'Patient': patient_name,
            'Test Type': test_type,
            'Profile/Group Name': profile_or_group,
            'Description': item.test.desc if item.test else '',
            'Test Code': item.test.code if item.test else '',
            'Test Name': item.test.name if item.test else '',
            'Unit Price': _money(prices[item.id] if prices is not None else item.price),
        })
    return rows


def _non_reimbursable_row_from_record(record, test_columns, row_number, prices=None):
    customer = record.customer
    profile_items, other_items = _split_ordered_tests_for_export(record)
    profile_names = sorted({item.profile.name for item in profile_items if item.profile})
    non_reimbursable_items = [
        item for item in other_items
        if item.test and not item.test.reimbursable
    ]
    row = {
        'ลำดับ': row_number,
        'LabNo': record.labno,
        'คำนำหน้า': customer.title if customer and customer.title else '',
        'ชื่อ': customer.firstname if customer and customer.firstname else '',
        'นามสกุล': customer.lastname if customer and customer.lastname else '',
        'อายุ': customer.age_years if customer and customer.age_years is not None else '',
        'บัตรประชาชน': _customer_citizen_id(customer),
        'รหัสพนักงาน': customer.emp_id if customer and customer.emp_id else '',
        'ฝ่าย': customer.dept.name if customer and customer.dept else '',
        'กอง': customer.division.name if customer and customer.division else '',
        'แผนก': customer.unit if customer and customer.unit else '',
        'ประเภทพนักงาน': customer.emptype.name if customer and customer.emptype else '',
        'Profile Names': ', '.join(profile_names),
        'Sum Other Test': sum([_money(prices[item.id] if prices is not None else item.price) for item in non_reimbursable_items]),
        'เลขที่ใบเสร็จ': _receipt_codes_for_record(record),
        'เงินที่ได้': _paid_amount_for_record(record),
        'note': record.note or '',
    }
    for column_name in test_columns:
        row[column_name] = ''
    for item in non_reimbursable_items:
        column_name = _test_column_name(item)
        if column_name in test_columns:
            current_value = row.get(column_name, '')
            if current_value in ('', None):
                current_value = 0
            row[column_name] = current_value + _money(prices[item.id] if prices is not None else item.price)
    return row


def _collect_non_reimbursable_test_columns(service_id):
    test_columns = OrderedDict()
    for record in _comhealth_export_records_query(service_id).yield_per(200):
        if not record.ordered_tests:
            continue
        _, other_items = _split_ordered_tests_for_export(record)
        for item in other_items:
            if item.test and not item.test.reimbursable:
                column_name = _test_column_name(item)
                if column_name:
                    test_columns[column_name] = None
    return list(test_columns.keys())


def _write_csv_file(file_path, fieldnames, row_iterable):
    with open(file_path, 'w', encoding='utf-8-sig', newline='') as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames, extrasaction='ignore')
        writer.writeheader()
        for row in row_iterable:
            writer.writerow(row)


@comhealth.route('/services/<int:service_id>/finance/export_tests/<schedule_date_thaiform>')
@login_required
def export_finance_test_items(service_id, schedule_date_thaiform):
    service = ComHealthService.query.get_or_404(service_id)
    prices = None
    if service.prices_frozen_at:
        prices = {entry.test_item_id: entry.unit_price for entry in service.frozen_test_prices}
        missing = set()
        for record in _comhealth_export_records_query(service_id).yield_per(200):
            missing.update(item.id for item in record.ordered_tests if item.id not in prices)
        if missing:
            flash('ไม่สามารถ Export ได้ เนื่องจากไม่มีราคาที่ตรึงไว้สำหรับรายการตรวจ ID: {}'.format(', '.join(map(str, sorted(missing)))), 'danger')
            return redirect(url_for('comhealth.finance_summary', service_id=service_id))
    else:
        flash('รอบนี้ไม่มีราคาตรึง CSV ใช้ราคาปัจจุบัน', 'warning')
    detail_columns = [
        'Location', 'Checkin date', 'Lab Number', 'HN', 'Patient',
        'Test Type', 'Profile/Group Name', 'Description', 'Test Code',
        'Test Name', 'Unit Price'
    ]
    non_reimbursable_columns = [
        'ลำดับ', 'LabNo', 'คำนำหน้า', 'ชื่อ', 'นามสกุล', 'อายุ',
        'บัตรประชาชน', 'รหัสพนักงาน', 'ฝ่าย', 'กอง', 'แผนก', 'ประเภทพนักงาน',
        'Profile Names'
    ]
    non_reimbursable_test_columns = _collect_non_reimbursable_test_columns(service_id)
    non_reimbursable_columns.extend(non_reimbursable_test_columns)
    non_reimbursable_columns.extend(['Sum Other Test', 'เลขที่ใบเสร็จ', 'เงินที่ได้', 'note'])

    def detail_rows_csv():
        for record in _comhealth_export_records_query(service_id).yield_per(200):
            if not record.ordered_tests:
                continue
            for row in _detail_rows_from_record(record, service.location, prices):
                yield row

    def non_reimbursable_rows_csv():
        row_number = 0
        for record in _comhealth_export_records_query(service_id).yield_per(200):
            if not record.ordered_tests:
                continue
            row_number += 1
            yield _non_reimbursable_row_from_record(record, non_reimbursable_test_columns, row_number, prices)

    with tempfile.TemporaryDirectory() as temp_dir:
        detail_path = os.path.join(temp_dir, 'Test_Detail.csv')
        non_reimbursable_path = os.path.join(temp_dir, 'เบิกไม่ได้.csv')

        _write_csv_file(detail_path, detail_columns, detail_rows_csv())
        _write_csv_file(non_reimbursable_path, non_reimbursable_columns, non_reimbursable_rows_csv())

        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as zip_file:
            zip_file.write(detail_path, arcname='Test_Detail.csv')
            zip_file.write(non_reimbursable_path, arcname='เบิกไม่ได้.csv')
            if prices is None:
                zip_file.writestr('หมายเหตุราคาย้อนหลัง.txt', 'รอบนี้ไม่มีราคาตรึงไว้ ไฟล์ใช้ราคาปัจจุบัน ไม่สามารถยืนยันราคา ณ วันออกตรวจได้'.encode('utf-8-sig'))

    output.seek(0)
    filename = 'comhealth_test_items_{}_{}.zip'.format(service_id, schedule_date_thaiform)
    return send_file(output, download_name=filename, as_attachment=True, mimetype='application/zip')


@comhealth.route('/services/<int:service_id>/finance/export_tests', methods=['POST'])
@login_required
def export_finance_test_items_from_form(service_id):
    return export_finance_test_items(service_id, 'all')


@comhealth.route('/services/<int:service_id>/finance/billing.xlsx', methods=['POST'])
@login_required
def export_billing_workbook(service_id):
    from .billing_export import build_billing_workbook
    service = ComHealthService.query.get_or_404(service_id)
    records = list(_comhealth_export_records_query(service_id, checked_in_only=True))
    prices = None
    if service.prices_frozen_at:
        prices = {entry.test_item_id: entry.unit_price for entry in service.frozen_test_prices}
        missing = {item.id for record in records for item in record.ordered_tests if item.test and item.id not in prices}
        if missing:
            flash('ไม่สามารถ Export ได้ เนื่องจากไม่มีราคาที่ตรึงไว้สำหรับรายการตรวจ ID: {}'.format(', '.join(map(str, sorted(missing)))), 'danger')
            return redirect(url_for('comhealth.finance_summary', service_id=service_id))
    def receipt_link(record):
        receipts = [receipt for receipt in record.receipts if receipt.code and not receipt.cancelled]
        if len(receipts) == 1:
            return url_for('comhealth.show_receipt_pdf', receipt_id=receipts[0].id, _external=True)
        if receipts:
            return url_for('comhealth.list_all_receipts', record_id=record.id, _external=True)
        return None
    output = build_billing_workbook(service, records, prices, _customer_citizen_id, _receipt_codes_for_record, receipt_link)
    return send_file(output, download_name='comhealth_billing_{}.xlsx'.format(service_id),
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', as_attachment=True)

@comhealth.route('/services/<int:service_id>/finance/summary',methods=('GET', 'POST'))
@login_required
def finance_summary(service_id):
    schedule_date_thaiform = ''
    scheduledate_value = ''
    if request.method == 'POST':
        scheduledate_value = request.form.get('scheduledate', '')
        schedule_date_thaiform = _parse_schedule_date_to_iso(scheduledate_value)

    service = ComHealthService.query.get(service_id)
    totals_paid_cash = 0
    totals_paid_QR =  0
    totals_paid_amount = 0
    totals_paid_card = 0
    count_receipts = 0
    for rec in service.records:
        for receipt in rec.receipts:
            if not receipt.created_datetime:
                continue
            created_date_string = receipt.created_datetime.astimezone(bangkok).strftime("%Y-%m-%d")
            if receipt.paid and receipt.cancelled == False and created_date_string == schedule_date_thaiform:
                totals_paid_amount += receipt.paid_amount
                count_receipts += 1
                if receipt.payment_method=='cash':
                    totals_paid_cash += receipt.paid_amount
                if receipt.payment_method=='QR':
                    totals_paid_QR += receipt.paid_amount
                if receipt.payment_method=='card':
                    totals_paid_card += receipt.paid_amount
    return render_template('comhealth/finance_summary.html', service=service,totals_paid_amount=totals_paid_amount,
                           totals_paid_cash=totals_paid_cash,totals_paid_QR=totals_paid_QR,totals_paid_card=totals_paid_card,
                           count_receipts=count_receipts,schedule_date_thaiform=schedule_date_thaiform,
                           scheduledate_value=scheduledate_value)


@comhealth.route('/api/services/<int:service_id>/records')
@login_required
def api_finance_record(service_id):
    service = ComHealthService.query.get(service_id)
    query = service.records.filter(ComHealthRecord.is_checked_in != None)
    query = query.filter(ComHealthRecord.checkin_datetime != None)
    #print(request.form.get('search'))
    records = [rec for rec in query if len(rec.receipts) > 0 or rec.finance_contact is not None]
    record_schema = ComHealthRecordSchema(many=True,
                                          only=('labno', 'customer', 'id',
                                                'checkin_datetime', 'finance_contact',
                                                'receipts', 'note'))
    return jsonify(record_schema.dump(records))

@comhealth.route('/api/records', methods=['GET'])
@login_required
def api_finance_record_tab():
    tab = request.args.get('tab')
    service_id = request.args.get('serviceid')
    service = ComHealthService.query.get(service_id)
    query = service.records.filter(ComHealthRecord.is_checked_in != None)
    query = query.filter(ComHealthRecord.checkin_datetime != None)
    if tab == 'pending':
        records = [rec for rec in query if rec.finance_contact_id == 1 or rec.finance_contact_id == 2]
    elif tab == 'paid':
        records = [rec for rec in query if len(rec.receipts) > 0 and rec.finance_contact is  None]
    elif tab == 'cancelled':
        #TODO แสดงใบเสร็จที่ถูกยกเลิก
        records = ComHealthRecord.query.filter_by(comment='ยกเลิก').all()
    else:
        records = []
    return jsonify([record.to_dict() for record in records])


@comhealth.route('/services/health-record')
@login_required
def health_record_landing():
    services = ComHealthService.query.all()
    services_data = []
    for sv in services:
        d = {
            'id': sv.id,
            'date': sv.date,
            'location': sv.location,
            'registered': sv.records.count(),
            'checkedin': len([r for r in sv.records if r.checkin_datetime is not None])
        }
        services_data.append(d)
    return render_template('comhealth/health_record_landing.html', services=services_data)


@comhealth.route('/services/<int:service_id>/health-record')
@login_required
def health_record_index(service_id):
    service = ComHealthService.query.get(service_id)
    employees = [r.customer for r in service.records]
    customer_schema = ComHealthCustomerSchema(many=True)
    if employees:
        org = employees[0].org
    else:
        org = None
    return render_template('comhealth/employees.html',
                           employees=customer_schema.dump(org.employees),
                           org=org)


@comhealth.route('/services/<int:service_id>/finance/records')
@login_required
def show_finance_records(service_id):
    service = ComHealthService.query.get(service_id)
    return render_template('comhealth/finance_records.html', service=service)


@comhealth.route('/customers')
@login_required
def index():
    registered_counts = db.session.query(
        ComHealthRecord.service_id,
        func.count(ComHealthRecord.id).label('registered')
    ).group_by(ComHealthRecord.service_id).subquery()
    checkedin_counts = db.session.query(
        ComHealthRecord.service_id,
        func.count(ComHealthRecord.id).label('checkedin')
    ).filter(ComHealthRecord.checkin_datetime != None) \
        .group_by(ComHealthRecord.service_id).subquery()
    services = db.session.query(
        ComHealthService.id,
        ComHealthService.date,
        ComHealthService.location,
        func.coalesce(registered_counts.c.registered, 0).label('registered'),
        func.coalesce(checkedin_counts.c.checkedin, 0).label('checkedin')
    ).outerjoin(registered_counts, registered_counts.c.service_id == ComHealthService.id) \
        .outerjoin(checkedin_counts, checkedin_counts.c.service_id == ComHealthService.id) \
        .order_by(ComHealthService.date.desc()) \
        .all()
    services_data = [{
        'id': sv.id,
        'date': sv.date,
        'location': sv.location,
        'registered': sv.registered,
        'checkedin': sv.checkedin
    } for sv in services]
    return render_template('comhealth/index.html', services=services_data)


@comhealth.route('/api/services/<int:service_id>/search')
def search_service_customer(service_id):
    # TODO: search should be done at the backend
    service = ComHealthService.query.get(service_id)
    record_schema = ComHealthRecordCustomerSchema(many=True,
                                                  only=("id", "labno", "checkin_datetime", "customer"))
    return jsonify(record_schema.dump(service.records))


@comhealth.route('/orgs/<int:org_id>/services/register')
@login_required
def register_service_to_org(org_id):
    services = ComHealthService.query.all()
    org = ComHealthOrg.query.get(org_id)
    service_schema = ComHealthServiceOnlySchema(many=True)
    return render_template('comhealth/service_register.html', services=service_schema.dump(services), org=org)


@comhealth.route('/orgs/<int:org_id>/services/<int:service_id>/register')
@login_required
def register_customer_to_service_org(service_id, org_id):
    org = ComHealthOrg.query.get(org_id)
    service = ComHealthService.query.get(service_id)
    num_customers = 0
    for employee in org.employees:
        previous_services = set([rec.service for rec in employee.records])
        if service not in previous_services:
            new_record = ComHealthRecord(date=service.date,
                                         service=service,
                                         customer=employee)
            db.session.add(new_record)
            num_customers += 1
        db.session.commit()
    flash('{} customers have been registered for this service.'.format(num_customers))
    return redirect(url_for('comhealth.index'))


@comhealth.route('/services/<int:service_id>')
@login_required
def display_service_customers(service_id):
    service = ComHealthService.query.get(service_id)
    first_org = db.session.query(ComHealthCustomer.org_id) \
        .join(ComHealthRecord, ComHealthRecord.customer_id == ComHealthCustomer.id) \
        .filter(ComHealthRecord.service_id == service_id,
                ComHealthCustomer.org_id != None) \
        .first()
    walkin_org_id = first_org[0] if first_org else None
    return render_template('comhealth/service_customers.html',
                           service_id=service_id,
                           service=service,
                           walkin_org_id=walkin_org_id)


@comhealth.route('api/services/<int:service_id>/customers')
@login_required
def get_services_customers(service_id):
    query = db.session.query(
        ComHealthRecord.id,
        ComHealthRecord.labno,
        ComHealthRecord.checkin_datetime,
        ComHealthRecord.customer_id,
        ComHealthRecord.note,
        ComHealthCustomer.firstname,
        ComHealthCustomer.lastname,
    ).join(ComHealthCustomer, ComHealthRecord.customer_id == ComHealthCustomer.id) \
        .filter(ComHealthRecord.service_id == service_id)
    records_total = ComHealthRecord.query.filter_by(service_id=service_id).count()
    search = request.args.get('search[value]')
    col_idx = request.args.get('order[0][column]')
    direction = request.args.get('order[0][dir]')
    col_name = request.args.get('columns[{}][data]'.format(col_idx))
    if search:
        query = query.filter(or_(
            ComHealthCustomer.firstname.contains(search),
            ComHealthCustomer.lastname.contains(search),
            ComHealthRecord.labno.contains(search)))

    order_columns = {
        'firstname': ComHealthCustomer.firstname,
        'lastname': ComHealthCustomer.lastname,
        'labno': ComHealthRecord.labno,
        'checkin_datetime': ComHealthRecord.checkin_datetime,
    }
    column = order_columns.get(col_name, ComHealthCustomer.firstname)
    if direction == 'desc':
        column = column.desc()
    query = query.order_by(column)
    start = request.args.get('start', 0, type=int)
    length = request.args.get('length', 10, type=int)
    if length < 0 or length > SERVICE_CUSTOMERS_PAGE_SIZE_MAX:
        length = SERVICE_CUSTOMERS_PAGE_SIZE_MAX
    total_filtered = query.count() if search else records_total
    query = query.offset(start).limit(length)
    data = []
    for item in query:
        item_data = {
            'id': item.id,
            'labno': item.labno,
            'firstname': item.firstname,
            'lastname': item.lastname,
            'checkin_datetime': item.checkin_datetime,
            'note': item.note
        }
        if item.checkin_datetime != None:
            item_data['checkin_datetime'] = item.checkin_datetime.astimezone(bangkok).strftime("%Y-%m-%d %H:%M")
            item_data[
                'check_in_time'] = '<a class="button is-rounded is-light" href="{}" <div><span class="icon"><i class="fas fa-user-check has-text-success"></i></span><span>Check in</span></div></a>'.format(
                url_for('comhealth.edit_record', record_id=item.id))
        else:
            item_data[
                'check_in_time'] = '<a class="button is-rounded is-light" href="{}" <div><span class="icon"><i class="fas fa-user"></i></span><span>Check in</span></div></a>'.format(
                url_for('comhealth.edit_record', record_id=item.id))
        item_data[
            'customer_info'] = '<a class="button is-rounded is-light" href="{}" <span class="icon"><i class="fas fa-pencil-alt"></i></span></a>'.format(
            url_for('comhealth.edit_customer_data', customer_id=item.customer_id, service_id=service_id))
        item_data[
            'note_info'] = '<a class="button is-rounded is-light" href="{}" <span class="icon"><i class="fas fa-book"></span></i></a>'.format(
            url_for('comhealth.edit_note_data', record_id=item.id))
        data.append(item_data)
    return jsonify({'data': data,
                    'recordsFiltered': total_filtered,
                    'recordsTotal': records_total,
                    'draw': request.args.get('draw', type=int),
                    })


@comhealth.route('/services/<int:service_id>/pre-register')
def pre_register(service_id):
    service = ComHealthService.query.get(service_id)
    return render_template('comhealth/pre_register.html', service=service)


@comhealth.route('/services/<int:service_id>/employees_list')
def employees_list(service_id):
    list_employees = request.args.get('employees_list')
    if list_employees:
        query = ComHealthRecord.query.filter_by(service_id=service_id)
        query = query.join(ComHealthCustomer, aliased=True).filter(or_(
            ComHealthCustomer.firstname.contains(list_employees),
            ComHealthCustomer.lastname.contains(list_employees)))
        #print(query)
        template = '<table class="table is-fullwidth">'
        template += '<thead><th></th><th></th></thead>'
        template += '<tbody>'
        for record in query:
            template += '<tr><td>'
            template += record.customer.firstname + ' ' + record.customer.lastname
            template += '</td><td><a class="button is-light is-link" href="{}" <span>ลงทะเบียน</span></a>'.format(
                url_for('comhealth.pre_register_login', service_id=service_id, record_id=record.id))
            template += '</td></tr>'
        template += '</tbody></table>'
        return template
    return ''


@comhealth.route('api/services/<int:service_id>/pre-register')
@login_required
def get_services_pre_register(service_id):
    query = ComHealthRecord.query.filter_by(service_id=service_id)
    records_total = query.count()
    search = request.args.get('search[value]')
    query = query.join(ComHealthCustomer, aliased=True).filter(or_(
        ComHealthCustomer.firstname.contains(search),
        ComHealthCustomer.lastname.contains(search)))
    start = request.args.get('start', type=int)
    length = request.args.get('length', type=int)
    total_filtered = query.count()
    query = query.offset(start).limit(length)
    data = []
    for item in query:
        item_data = item.to_dict()
        item_data[
            'customer_pre_register'] = '<a class="button is-light is-link" href="{}" <span>ลงทะเบียน</span></a>'.format(
            url_for('comhealth.pre_register_login', service_id=service_id, record_id=item.id))
        data.append(item_data)
    return jsonify({'data': data,
                    'recordsFiltered': total_filtered,
                    'recordsTotal': records_total,
                    'draw': request.args.get('draw', type=int),
                    })


@comhealth.route('/services/<int:service_id>/pre-register/<int:record_id>/login', methods=['GET', 'POST'])
def pre_register_login(service_id, record_id):
    service = ComHealthService.query.get(service_id)
    record = ComHealthRecord.query.get(record_id)
    if request.method == 'POST':
        dob = request.form.get('dob')
        if record.customer.check_login_dob(dob):
            return redirect(url_for('comhealth.pre_register_tests',
                                    record_id=record_id, service_id=service_id))
        else:
            flash(u'วันเดือนปีเกิดไม่ถูกต้องหรือไม่มีข้อมูล', 'danger')
    return render_template('comhealth/pre_register_login.html',
                           service=service, record=record)


@comhealth.route('/services/<int:service_id>/pre-register/<int:record_id>/tests', methods=['GET', 'POST'])
def pre_register_tests(service_id, record_id):
    service = ComHealthService.query.get(service_id)
    record = ComHealthRecord.query.get(record_id)

    if request.method == 'POST':
        record.ordered_tests = []
        for field in request.form:
            if field.startswith('test_'):
                _, test_id = field.split('_')  # name=test_34
                test_item = ComHealthTestItem.query.get(int(test_id))
                record.ordered_tests.append(test_item)

        record.updated_at = datetime.now(tz=bangkok)
        db.session.add(record)
        db.session.commit()

        special_item_cost = sum([item.price for item in set(record.ordered_tests)])
        return render_template('comhealth/pre_register_summary.html',
                               special_item_cost=special_item_cost, record=record)

    return render_template('comhealth/pre_register_edit_record.html', service=service, record=record)


@comhealth.route('/checkin/<int:record_id>', methods=['GET', 'POST'])
@login_required
def edit_record(record_id):
    record = ComHealthRecord.query.get(record_id)
    total_paid_already = 0
    for r in record.receipts:
        if r.paid and not r.cancelled:
            total_paid_already += r.paid_amount
    finance_contact_reasons = ComHealthFinanceContactReason.query.all()
    if not record.service.profiles and not record.service.groups:
        return redirect(url_for('comhealth.edit_service', service_id=record.service.id))

    #emptypes = ComHealthCustomerEmploymentType.query.order_by(ComHealthCustomerEmploymentType.name.asc()).all()

    emptypes = (
        ComHealthCustomerEmploymentType.query
            .order_by(
            case(
                (ComHealthCustomerEmploymentType.emptype_id == '00', 0),  # ถ้าเป็น 00 ให้เรียงก่อน
                else_=1
            ),
            ComHealthCustomerEmploymentType.name.asc()  # ที่เหลือเรียงตามชื่อ
        )
            .all()
    )

    if request.method == 'GET':
        if not record.checkin_datetime:
            group_preregister = []
            for group in record.service.groups:
                for item in group.test_items:
                    if item in record.ordered_tests:
                        is_preregister = True
                        break
                    else:
                        is_preregister = False
                if is_preregister:
                    group_preregister.append(group.id)
            return render_template('comhealth/edit_record.html',
                                   finance_contact_reasons=finance_contact_reasons,
                                   record=record,
                                   emptypes=emptypes,
                                   group_preregister=group_preregister)
    containers = set()
    group_item_cost = Decimal(0.0)
    if request.method == 'POST':
        if not record.labno:
            labno = request.form.get('service_code', '')
            if len(labno) != 10 or not labno.isdigit():
                flash(u'กรุณาระบุหมายเลข lab number ให้ถูกต้องหรือสแกนบาร์โค้ด', 'warning')
                return redirect(request.referrer)
            else:
                existing_rec = ComHealthRecord.query.filter_by(labno=labno).first()
                if existing_rec:
                    flash(u'หมายเลข lab number นี้มีการลงทะเบียนแล้ว ไม่สามารถใช้ซ้ำได้', 'warning')
                    return redirect(request.referrer)

            record.labno = labno  # assign a valid and unique lab number

        firstname = request.form.get('firstname')
        lastname = request.form.get('lastname')
        title = request.form.get('title')
        finance_contact_reason_id = request.form.get('finance_contact', '0')

        if finance_contact_reason_id != '0':
            record.finance_contact_id = int(finance_contact_reason_id)

        if firstname:
            record.customer.firstname = firstname
        if lastname:
            record.customer.lastname = lastname
        if title:
            record.customer.title = title
        if request.form.get('phone'):
            record.customer.phone = request.form.get('phone')
        if request.form.get('dob'):
            try:
                day, month, year = request.form.get('dob', '').split('/')
                year = int(year) - 543
                month = int(month)
                day = int(day)
            except:
                flash(u'วันเดือนปีเกิดไม่ถูกต้อง', 'warning')
            else:
                record.customer.dob = date(year, month, day)

        if not record.checkin_datetime:
            with db.session.no_autoflush:
                service = ComHealthService.query.filter_by(id=record.service_id).with_for_update().one()
                had_checkins = ComHealthRecord.query.filter(ComHealthRecord.service_id == service.id, ComHealthRecord.checkin_datetime.isnot(None)).first() is not None
                if not had_checkins and service.prices_frozen_at is None:
                    service.prices_frozen_at = datetime.now(tz=bangkok)
                    _freeze_service_prices(service)
            record.checkin_datetime = datetime.now(tz=bangkok)

        if not record.labno:
            labno = request.form.get('service_code')
            existing_labno = ComHealthRecord.query.filter_by(labno=labno).first()
            if existing_labno:
                flash(u'หมายเลข Lab number มีในฐานข้อมูลแล้ว', 'warning')
                return redirect(url_for('comhealth.edit_record', record_id=record_id))
            if labno.isdigit() and len(labno) == 10:
                record.labno = labno
            else:
                flash(u'หมายเลข lab number ไม่ถูกต้อง', 'warning')
                return redirect(url_for('comhealth.edit_record', record_id=record_id))

        record.ordered_tests = []
        test_order_list = []
        for field in request.form:
            if field.startswith('test_'):
                _, test_id = field.split('_')
                test_item = ComHealthTestItem.query.get(int(test_id))
                if not test_item.test.code in test_order_list:
                    group_item_cost += test_item.price
                    containers.add(test_item.test.container)
                    record.ordered_tests.append(test_item)
                    test_order_list.append(test_item.test.code)
            elif field.startswith('profile_'):
                _, test_id, _ = field.split('_')
                test_item = ComHealthTestItem.query.get(int(test_id))
                if not test_item.test.code in test_order_list:
                    record.ordered_tests.append(test_item)
                    containers.add(test_item.test.container)
                    test_order_list.append(test_item.test.code)

        if len(record.ordered_tests) == 0:
            flash(u'กรุณาเลือกรายการทดสอบอย่างน้อยหนึ่งรายการ', 'warning')
            return redirect(request.referrer)

        if record.service.prices_frozen_at is not None:
            ComHealthService.query.filter_by(id=record.service_id).with_for_update().one()
            db.session.expire(record.service, ['frozen_test_prices', 'frozen_profile_prices'])
            _freeze_service_prices(record.service, record.ordered_tests)

        record.comment = request.form.get('comment')
        emptype_id = int(request.form.get('emptype_id', 0))
        department_id = int(request.form.get('department_id', 0))
        record.customer.emptype_id = emptype_id
        record.note = request.form.get('note')

        if department_id > 0:
            record.customer.dept_id = department_id

        if group_item_cost > 0:
            record.finance_contact_id = 1
        else:
            record.finance_contact_id = None
        # ถ้าเลือก เหมาจ่าย จะเป็นชำระเองทั้งหมด
        for profile in record.service.profiles:
            ordered_profile_tests = set(profile.test_items).intersection(record.ordered_tests)
            if ordered_profile_tests:
                if profile.quote > 0:
                    record.finance_contact_id = 2

        record.updated_at = datetime.now(tz=bangkok)
        db.session.add(record)
        db.session.commit()

    special_tests = set(record.ordered_tests)

    profile_item_cost = Decimal(0.0)

    for profile in record.service.profiles:
        ordered_profile_tests = set(profile.test_items).intersection(record.ordered_tests)
        if ordered_profile_tests:
            if profile.quote > 0:
                # Profile รวมราคาเหมาจ่าย
                profile_item_cost += profile.quote
            else:
                profile_item_cost += sum([test_item.price for test_item in ordered_profile_tests])
        special_tests.difference_update(set(profile.test_items))
    #Profile จะไม่คิดเงินนอกจากจะป็น ชำระเองทั้งหมด
    if record.finance_contact_id != 2:
        profile_item_cost = 0
    group_item_cost = sum([item.price for item in record.ordered_tests if item.group])
    special_item_cost = sum([item.price for item in special_tests])
    containers = set([item.test.container for item in record.ordered_tests])
    all_order_profile = set([item.profile for item in record.ordered_tests if item.profile])
    all_order_group = set([item.group for item in record.ordered_tests if item.group])
    dic_con = {}
    for item in sort_test_items_by_display_order(record.ordered_tests):
        dic_con[item.test.name] = item.test.container.id
    return render_template('comhealth/record_summary.html',
                           record=record,
                           containers=containers,
                           profile_item_cost=profile_item_cost,
                           group_item_cost=group_item_cost,
                           special_tests=special_tests,
                           finance_contact_reasons=finance_contact_reasons,
                           special_item_cost=special_item_cost,
                           total_paid_already=total_paid_already,
                           dic_con=dic_con,
                           all_order_profile=all_order_profile,
                           all_order_group=all_order_group)


@comhealth.route('/record/<int:record_id>/edit-info', methods=['GET', 'POST'])
@login_required
def edit_customer_info_modal(record_id):
    record = ComHealthRecord.query.get(record_id)
    form = CustomerInfoForm(obj=record.customer)
    if form.validate_on_submit():
        form.populate_obj(record.customer)
        db.session.add(record.customer)
        db.session.commit()
        resp = make_response()
        resp.headers['HX-Refresh'] = 'true'
        return resp
    else:
        print(form.errors)
    return render_template('comhealth/modals/edit_customer_info_modal.html',
                           form=form, record=record)


@comhealth.route('/record/update-finance-contact/', methods=['GET', 'POST'])
@login_required
def update_finance_contact():
    if request.method == 'POST':
        record_id = request.form.get('record_id')
        record = ComHealthRecord.query.get(int(record_id))
        contact_reason_id = request.form.get('finance_contact')
        if contact_reason_id == '0':
            record.finance_contact_id = None
        else:
            record.finance_contact_id = int(contact_reason_id)
        db.session.add(record)
        db.session.commit()
        flash(u'ข้อมูลการติดต่อการเงินได้รับการเปลี่ยนแปลงแล้ว', 'success')
    return redirect(request.referrer)


@comhealth.route('/record/order/add-comment', methods=['GET', 'POST'])
@login_required
def add_comment_to_order():
    if request.method == 'POST':
        record_id = request.form.get('record_id')
        record = ComHealthRecord.query.get(int(record_id))
        comment = request.form.get('comment')
        record.comment = comment
        db.session.add(record)
        db.session.commit()

        return redirect(url_for('comhealth.edit_record', record_id=record.id))


@comhealth.route('/record/<int:record_id>/order/add-test-item/<int:item_id>/<profile_item_cost>', methods=['POST'])
@login_required
def add_item_to_order(record_id, item_id, profile_item_cost):
    if record_id and item_id:
        record = ComHealthRecord.query.get(record_id)
        item = ComHealthTestItem.query.get(item_id)

        if item not in record.ordered_tests:
            if record.service.prices_frozen_at is not None:
                ComHealthService.query.filter_by(id=record.service_id).with_for_update().one()
                _freeze_service_prices(record.service, [item])
            total_price = float(record.total_group_item_cost) + float(profile_item_cost)
            record.ordered_tests.append(item)
            if total_price + float(item.price) <= 0:
                record.finance_contact_id = None
            record.updated_at = arrow.now('Asia/Bangkok').datetime
            db.session.add(record)
            db.session.commit()

            price = f'{item.price or item.test.default_price} บาท'
            total_paid_amount = 0

            for r in record.receipts:
                if r.paid and not r.cancelled:
                    total_paid_amount += r.paid_amount

            template = f'''
            <tr>
            <td class="has-text-info">{item.test.name} ({item.test.desc}) {price if item.group else ''}</td>
            <td>
            <a class="button is-rounded is-small is-danger"
                hx-target="closest tr"
                hx-confirm="คุณแน่ใจว่าจะยกเลิกรายการนี้"
                hx-swap="outerHTML"
                hx-headers='{{"X-CSRF-Token": "{ generate_csrf() }" }}'
                hx-delete="{ url_for('comhealth.remove_item_from_order', record_id = record.id, item_id = item.id, profile_item_cost=profile_item_cost)}">
                <span class="icon">
                    <i class="fa-solid fa-trash-can"></i>
                </span>
                <span>ยกเลิก</span>
            </a>
            </td>
            </tr>
            <td id="paid-total" hx-swap-oob="true">
                <h1 class="title has-text-success">{total_paid_amount:,.02f} บาท</h1>
            </td>
            <td id="grand-total" hx-swap-oob="true">
                <h1 class="title">{total_price + float(item.price):,.02f} บาท</h1>
            </td>
            '''
            if total_paid_amount < record.total_group_item_cost:
                template += f'''
                    <td id="unpaid-total" hx-swap-oob="true">
                        <h1 class="title has-text-danger">{(record.total_group_item_cost - total_paid_amount):,.02f} บาท</h1>
                    </td>
                '''
            else:
                template += f'''
                    <td id="unpaid-total" hx-swap-oob="true">
                        <h1 class="title has-text-success">ไม่มี</h1>
                    </td>
                '''
            return template


@comhealth.route('/record/<int:record_id>/order/remove-test-item/<int:item_id>/<profile_item_cost>', methods=['DELETE'])
@login_required
def remove_item_from_order(record_id, item_id, profile_item_cost):
    if record_id and item_id:
        record = ComHealthRecord.query.get(record_id)
        item = ComHealthTestItem.query.get(item_id)

        if item in record.ordered_tests:
            price = f'{item.price or item.test.default_price} บาท'
            total_paid_amount = 0
            for r in record.receipts:
                if r.paid and not r.cancelled:
                    total_paid_amount += r.paid_amount

            total_price = float(record.total_group_item_cost) + float(profile_item_cost)

            if total_price - float(item.price) <= 0:
                record.finance_contact_id = None

            record.ordered_tests.remove(item)
            record.updated_at = datetime.now(tz=bangkok)
            record.finance_contact_id = record.finance_contact_id if any(
                [item.group for item in record.ordered_tests]) else None
            db.session.add(record)
            db.session.commit()

            template = f'''
            <tr>
            <td><strong>{item.test.name} ({item.test.desc}) {price if item.group else ''}</strong></td>
            <td>
            <a class ="button is-rounded is-small is-success"
                hx-target="closest tr"
                hx-swap="outerHTML"
                hx-headers='{{"X-CSRF-Token": "{ generate_csrf() }" }}'
                hx-post="{ url_for('comhealth.add_item_to_order', record_id = record.id, item_id = item.id, profile_item_cost= profile_item_cost)}">
                <span class="icon">
                    <i class="fas fa-plus"></i>
                </span>
                <span>เพิ่ม</span>
            </a>
            </td>
            </tr>
            <td id="paid-total" hx-swap-oob="true">
                <h1 class="title has-text-success">{total_paid_amount:,} บาท</h1>
            </td>
            <td id="grand-total" hx-swap-oob="true">
                <h1 class="title">{total_price - float(item.price):,} บาท</h1>
            </td>
            '''
            if total_paid_amount < record.total_group_item_cost:
                template += f'''
                    <td id="unpaid-total" hx-swap-oob="true">
                        <h1 class="title has-text-danger">{record.total_group_item_cost - total_paid_amount:,} บาท</h1>
                    </td>
                '''
            else:
                template += f'''
                    <td id="unpaid-total" hx-swap-oob="true">
                        <h1 class="title has-text-success">ไม่มี</h1>
                    </td>
                '''
            return template


@comhealth.route('/record/<int:record_id>/update-delivery-status')
@login_required
def update_delivery_status(record_id):
    if record_id:
        record = ComHealthRecord.query.get(record_id)
        record.urgent = not record.urgent
        record.updated_at = datetime.now(tz=bangkok)
        db.session.add(record)
        db.session.commit()
        flash('Delivery request has been updated.')
        return redirect(url_for('comhealth.edit_record', record_id=record.id))


@comhealth.route('/record/<int:record_id>/cancel')
@login_required
def cancel_checkin_record(record_id):
    record = ComHealthRecord.query.get(record_id)
    if not record:
        flash('Record does not exist.', 'warning')
        return redirect(request.referrer)
    if request.args.get('confirm') == 'no':
        return render_template('comhealth/confirm_record_cancel.html',
                               next=request.referrer, record=record)
    elif request.args.get('confirm') == 'yes':
        service_id = record.service_id
        record.labno = None
        record.checkin_datetime = None
        record.ordered_tests = []
        record.updated_at = datetime.now(tz=bangkok)
        record.urgent = False
        record.comment = ''
        db.session.add(record)
        db.session.commit()
        flash('The record has been cancelled.', 'success')
        return redirect(url_for('comhealth.display_service_customers',
                                service_id=service_id))


@comhealth.route('/tests')
@login_required
@comhealth_admin_permission.require(http_exception=403)
def test_index():
    profiles = ComHealthTestProfile.query.all()
    pf_schema = ComHealthTestProfileSchema(many=True)
    counts = dict(db.session.query(ComHealthTestItem.profile_id, db.func.count(ComHealthTestItem.id))
                  .filter(ComHealthTestItem.profile_id.isnot(None))
                  .group_by(ComHealthTestItem.profile_id).all())
    data = pf_schema.dump(profiles)
    for profile in data:
        profile['test_count'] = counts.get(profile['id'], 0)
    return render_template('comhealth/test_profile.html',
                           profiles=data)


@comhealth.route('/test/groups')
@comhealth.route('/test/groups/<int:group_id>')
@login_required
def test_group_index(group_id=None):
    if group_id:
        group = ComHealthTestGroup.query.get(group_id)
        return render_template('comhealth/test_group_edit.html', group=group)

    groups = ComHealthTestGroup.query.all()
    gr_schema = ComHealthTestGroupSchema(many=True)
    counts = dict(db.session.query(ComHealthTestItem.group_id, db.func.count(ComHealthTestItem.id))
                  .filter(ComHealthTestItem.group_id.isnot(None))
                  .group_by(ComHealthTestItem.group_id).all())
    data = gr_schema.dump(groups)
    for group in data:
        group['test_count'] = counts.get(group['id'], 0)
    return render_template('comhealth/test_group.html',
                           groups=data)


@comhealth.route('/test/profiles/new', methods=['GET', 'POST'])
@login_required
def add_test_profile():
    form = TestProfileForm()
    if form.validate_on_submit():
        new_profile = ComHealthTestProfile(
            name=form.name.data,
            desc=form.desc.data,
            age_max=form.age_max.data,
            age_min=form.age_min.data,
            gender=form.gender.data,
            quote=form.quote.data,
        )
        db.session.add(new_profile)
        db.session.commit()
        flash('Profile {} has been added.')
        return redirect(url_for('comhealth.test_index'))
    else:
        for field_name, errors in form.errors.items():
            for error in errors:
                flash(u'{} {}'.format(field_name, error))

    return render_template('comhealth/new_profile.html', form=form)


@comhealth.route('/test/groups/new', methods=['GET', 'POST'])
@login_required
def add_test_group():
    form = TestGroupForm()
    if form.validate_on_submit():
        new_group = ComHealthTestGroup(
            name=form.name.data,
            desc=form.desc.data,
            age_max=form.age_max.data,
            age_min=form.age_min.data,
            gender=form.gender.data,
        )
        db.session.add(new_group)
        db.session.commit()
        flash('Group {} has been added.')
        return redirect(url_for('comhealth.test_index'))
    else:
        for field_name, errors in form.errors.items():
            for error in errors:
                flash(u'{} {}'.format(field_name, error))

    return render_template('comhealth/new_group.html', form=form)


@comhealth.route('/test/tests/profile/menu/<int:profile_id>')
@login_required
def profile_test_menu(profile_id=None):
    '''Shows a menu of tests to be added to the profile.

    :param profile_id:
    :return:
    '''
    if profile_id:
        tests = ComHealthTest.query.all()
        t_schema = ComHealthTestSchema(many=True)
        form = TestListForm()
        profile = ComHealthTestProfile.query.get(profile_id)
        action = url_for('comhealth.add_test_to_profile', profile_id=profile_id)
        return render_template('comhealth/test_menu.html',
                               tests=t_schema.dump(tests),
                               form=form,
                               action=action,
                               profile=profile)
    return redirect(url_for('comhealth.test_index'))


@comhealth.route('/test/profiles/<int:profile_id>/add-test', methods=['GET', 'POST'])
@login_required
def add_test_to_profile(profile_id):
    '''Add tests selected from the menu to be added to the profile.

    :param profile_id:
    :return:
    '''
    form = TestListForm()
    if form.validate_on_submit() and profile_id:
        data = form.test_list.data
        tests = json.loads(data)

        for test in tests:
            new_item = ComHealthTestItem(test_id=int(test['id']),
                                         price=float(test['default_price']), profile_id=profile_id)
            db.session.add(new_item)
        db.session.commit()
        flash('Test(s) have been added to the profile')
        return redirect(url_for('comhealth.test_profile', profile_id=profile_id))

    flash('Falied to add tests to the profile.')
    return redirect(url_for('comhealth.profile_test_menu', set_id=profile_id))


@comhealth.route('/test/profiles/<int:profile_id>')
@login_required
def test_profile(profile_id):
    '''Main Test Index with Profile, Group and Test tabs.

    :param profile_id:
    :return:
    '''
    profile = ComHealthTestProfile.query.get(profile_id)
    return render_template('comhealth/test_profile_edit.html', profile=profile)


@comhealth.route('/test/profiles/<int:profile_id>/save', methods=['GET', 'POST'])
@login_required
def save_test_profile(profile_id):
    '''Generates a form for editing the price of the test item.

    :param profile_id:
    :return:
    '''
    profile = ComHealthTestProfile.query.get(profile_id)
    if request.method == 'POST':
        for test in request.form:
            if test.startswith('test'):
                _, test_id = test.split('_')
                test_item = ComHealthTestItem.query.get(int(test_id))
                test_item.price = float(request.form.get(test))
                db.session.add(test_item)
                #print(test_item.test.name, test_item.price, request.form.get(test))
        if request.form.get('quote') == '':
            profile.quote = 0
        else:
            profile.quote = float(request.form.get('quote'))
        db.session.add(profile)
        db.session.commit()
    flash('Change has been saved.')
    return redirect(url_for('comhealth.test_profile', profile_id=profile_id))


@comhealth.route('/test/profiles/<int:profile_id>/tests/<int:item_id>/remove', methods=['GET', 'POST'])
@login_required
def remove_test_profile(profile_id, item_id):
    '''Delete the test item from the profile.

    :param profile_id:
    :return:
    '''
    profile = ComHealthTestProfile.query.get(profile_id)
    tests = [test for test in profile.test_items if test.id != item_id]
    profile.test_items = tests
    db.session.add(profile)
    db.session.commit()
    return redirect(url_for('comhealth.test_profile', profile_id=profile.id))


@comhealth.route('/test/tests/group/menu/<int:group_id>')
@login_required
def group_test_menu(group_id=None):
    '''Shows a menu of tests to be added to the profile.

    :param profile_id:
    :return:
    '''
    if group_id:
        tests = ComHealthTest.query.order_by(
            case((ComHealthTest.display_order == 0, 1), else_=0),
            ComHealthTest.display_order, ComHealthTest.code, ComHealthTest.id
        ).all()
        t_schema = ComHealthTestSchema(many=True)
        form = TestListForm()
        group = ComHealthTestGroup.query.get(group_id)
        action = url_for('comhealth.add_test_to_group', group_id=group_id)
        return render_template('comhealth/group_test_menu.html',
                               tests=t_schema.dump(tests),
                               form=form,
                               action=action,
                               group=group)
    return redirect(url_for('comhealth.test_index'))


@comhealth.route('/test/groups/<int:group_id>/add-test',
                 methods=['GET', 'POST'])
@login_required
def add_test_to_group(group_id):
    '''Add tests selected from the menu to be added to the group.

    :param group_id:
    :return:
    '''
    form = TestListForm()
    if form.validate_on_submit() and group_id:
        data = form.test_list.data
        tests = json.loads(data)

        for test in tests:
            new_item = ComHealthTestItem(test_id=int(test['id']),
                                         price=float(test['default_price']), group_id=group_id)
            db.session.add(new_item)
        db.session.commit()
        flash('Test(s) have been added to the group')
        return redirect(url_for('comhealth.test_group_index', group_id=group_id))

    flash('Falied to add tests to the group.')
    return redirect(url_for('comhealth.group_test_menu', set_id=group_id))


@comhealth.route('/test/groups/<int:group_id>/save', methods=['GET', 'POST'])
@login_required
def save_test_group(group_id):
    '''Generates a form for editing the price of the test item.

    :param group_id:
    :return:
    '''
    group = ComHealthTestProfile.query.get(group_id)
    for test in request.form:
        if test.startswith('test'):
            _, test_id = test.split('_')
            test_item = ComHealthTestItem.query.get(int(test_id))
            test_item.price = float(request.form.get(test))
            db.session.add(test_item)
    db.session.commit()
    flash('Change has been saved.')
    return redirect(url_for('comhealth.test_group_index', group_id=group_id))


@comhealth.route('/test/groups/<int:group_id>/tests/<int:item_id>/remove', methods=['GET', 'POST'])
@login_required
def remove_group_test_item(group_id, item_id):
    '''Delete the test item from the group.

    :param group_id:
    :return:
    '''
    group = ComHealthTestGroup.query.get(group_id)
    tests = [test for test in group.test_items if test.id != item_id]
    group.test_items = tests
    db.session.add(group)
    db.session.commit()
    return redirect(url_for('comhealth.test_group_index', group_id=group.id))


@comhealth.route('/test/tests')
@comhealth.route('/test/tests/<int:test_id>')
@login_required
def test_test_index(test_id=None):
    if test_id:
        test = ComHealthTest.query.get(test_id)
        # TODO: create the test_test_edit.html
        return render_template('comhealth/test_test_edit.html', test=test)

    tests = ComHealthTest.query.all()
    t_schema = ComHealthTestSchema(many=True)
    return render_template('comhealth/test_test.html',
                           tests=t_schema.dump(tests))


@comhealth.route('/test/tests/new', methods=['GET', 'POST'])
@login_required
def add_new_test():
    form = TestForm()
    containers = [(c.id, c.name) for c in ComHealthContainer.query.all()]
    form.container.choices = containers
    if form.validate_on_submit():
        new_test = ComHealthTest(
            code=form.code.data,
            name=form.name.data,
            desc=form.desc.data,
            default_price=form.default_price.data,
            container=form.container.data
        )
        db.session.add(new_test)
        db.session.commit()
        flash('New test added successfully.')
        return redirect(url_for('comhealth.test_test_index'))
    return render_template('comhealth/new_test.html',
                           form=form)


@comhealth.route('/test/tests/edit/<int:test_id>', methods=['GET', 'POST'])
@login_required
def edit_test(test_id):
    test = ComHealthTest.query.get(test_id)
    form = TestForm(obj=test)
    if form.validate_on_submit():
        form.populate_obj(test)
        db.session.add(test)
        db.session.commit()
        flash('แก้ไขข้อมูลเรียบร้อยแล้ว', 'success')
        return redirect(url_for('comhealth.test_test_index'))
    return render_template('comhealth/edit_test.html', form=form)


@comhealth.route('/services/new', methods=['GET', 'POST'])
@login_required
def add_service():
    form = ServiceForm()
    if form.validate_on_submit():
        new_service = ComHealthService(location=form.location.data, date=form.service_date.data)
        db.session.add(new_service)
        db.session.commit()
        flash('The schedule has been updated.')
        return redirect(url_for('comhealth.index'))

    return render_template('comhealth/new_schedule.html', form=form)


@comhealth.route('/services/edit/<int:service_id>', methods=['GET', 'POST'])
@login_required
def edit_service(service_id=None):
    if service_id:
        service = ComHealthService.query.get(service_id)
        return render_template('comhealth/edit_service.html', service=service)


@comhealth.route('/services/profiles/<int:service_id>')
@comhealth.route('/services/profiles/<int:service_id>/<int:profile_id>')
@login_required
def add_service_profile(service_id=None, profile_id=None):
    if not (service_id and profile_id):
        service = ComHealthService.query.get(service_id)
        profiles = [pf for pf in ComHealthTestProfile.query.all() if pf not in service.profiles]
        return render_template('comhealth/profile_list.html',
                               profiles=profiles,
                               service=service)

    service = ComHealthService.query.get(service_id)
    profile = ComHealthTestProfile.query.get(profile_id)
    service.profiles.append(profile)
    if service.prices_frozen_at is not None:
        ComHealthService.query.filter_by(id=service.id).with_for_update().one()
        _freeze_service_prices(service)
    db.session.add(service)
    db.session.commit()
    flash(u'Profile {} has been added to the service.'.format(profile.name))
    return redirect(url_for('comhealth.edit_service', service_id=service.id))


@comhealth.route('/services/profiles/delete/<int:service_id>/<int:profile_id>')
@login_required
def delete_service_profile(service_id=None, profile_id=None):
    if service_id and profile_id:
        service = ComHealthService.query.get(service_id)
        kept_profiles = []
        for profile in service.profiles:
            if profile.id != profile_id:
                kept_profiles.append(profile)
            else:
                flash(u'Profile {} has been removed from the service.'.format(profile.name))

        service.profiles = kept_profiles
        db.session.add(service)
        db.session.commit()

    return redirect(url_for('comhealth.edit_service', service_id=service.id))


@comhealth.route('/services/groups/<int:service_id>')
@comhealth.route('/services/groups/<int:service_id>/<int:group_id>')
@login_required
def add_service_group(service_id=None, group_id=None):
    if not (service_id and group_id):
        service = ComHealthService.query.get(service_id)
        groups = [gr for gr in ComHealthTestGroup.query.all() if gr not in service.groups]
        return render_template('comhealth/group_list.html',
                               groups=groups,
                               service=service)

    service = ComHealthService.query.get(service_id)
    group = ComHealthTestGroup.query.get(group_id)
    service.groups.append(group)
    if service.prices_frozen_at is not None:
        ComHealthService.query.filter_by(id=service.id).with_for_update().one()
        _freeze_service_prices(service)
    db.session.add(service)
    db.session.commit()
    flash(u'Group {} has been added to the service.'.format(group.name))
    return redirect(url_for('comhealth.edit_service', service_id=service.id))


@comhealth.route('/services/groups/<int:service_id>/add-multiple', methods=['POST'])
@login_required
def add_service_groups(service_id):
    service = ComHealthService.query.filter_by(id=service_id).with_for_update().first_or_404()
    raw_ids = request.form.getlist('group_ids')
    if not raw_ids:
        flash('กรุณาเลือก Group อย่างน้อยหนึ่งรายการ', 'warning')
        return redirect(url_for('comhealth.add_service_group', service_id=service_id))
    try:
        ids = {int(value) for value in raw_ids}
        if any(value <= 0 for value in ids):
            raise ValueError
    except ValueError:
        flash('ข้อมูล Group ไม่ถูกต้อง', 'danger')
        return redirect(url_for('comhealth.add_service_group', service_id=service_id))
    groups = ComHealthTestGroup.query.filter(ComHealthTestGroup.id.in_(ids)).all()
    if len(groups) != len(ids):
        flash('ไม่พบ Group ที่เลือกบางรายการ กรุณาลองใหม่', 'danger')
        return redirect(url_for('comhealth.add_service_group', service_id=service_id))
    existing_ids = {group.id for group in service.groups}
    added = [group for group in groups if group.id not in existing_ids]
    service.groups.extend(added)
    if added and service.prices_frozen_at is not None:
        _freeze_service_prices(service)
    db.session.commit()
    flash('เพิ่ม Group {} รายการเรียบร้อยแล้ว'.format(len(added)), 'success')
    return redirect(url_for('comhealth.edit_service', service_id=service_id))


@comhealth.route('/services/groups/delete/<int:service_id>/<int:group_id>')
@login_required
def delete_service_group(service_id=None, group_id=None):
    if service_id and group_id:
        service = ComHealthService.query.get(service_id)
        kept_groups = []
        for group in service.groups:
            if group.id != group_id:
                kept_groups.append(group)
            else:
                flash(u'Group {} has been removed to the service.'.format(group.name))
        service.groups = kept_groups
        db.session.add(service)
        db.session.commit()

    return redirect(url_for('comhealth.edit_service', service_id=service.id))


def _get_service_specimen_containers(service_id):
    return db.session.query(ComHealthContainer).select_from(ComHealthRecord) \
        .join(ComHealthRecord.ordered_tests) \
        .join(ComHealthTestItem.test) \
        .join(ComHealthContainer, ComHealthTest.container_id == ComHealthContainer.id) \
        .filter(ComHealthRecord.service_id == service_id, ComHealthRecord.labno != '') \
        .distinct().order_by(ComHealthContainer.name, ComHealthContainer.id).all()


@comhealth.route('/services/<int:service_id>/specimens-summary')
@login_required
def summarize_specimens(service_id):
    service = ComHealthService.query.get(service_id)

    columns = [{'data': 'labno', 'searchable': True}]
    headers = _get_service_specimen_containers(service_id)
    checkin = ComHealthSpecimensCheckinRecord
    required = db.session.query(
        ComHealthRecord.id.label('record_id'),
        ComHealthTest.container_id.label('container_id'),
    ).select_from(ComHealthRecord).join(ComHealthRecord.ordered_tests).join(
        ComHealthTestItem.test
    ).filter(ComHealthRecord.service_id == service_id, ComHealthRecord.labno != '').distinct().subquery()
    received = db.session.query(checkin.record_id, checkin.container_id).join(
        ComHealthRecord, ComHealthRecord.id == checkin.record_id
    ).filter(ComHealthRecord.service_id == service_id, checkin.checkin_datetime.isnot(None)).distinct().subquery()
    counts = db.session.query(
        required.c.container_id,
        db.func.count(required.c.record_id),
        db.func.count(received.c.record_id),
    ).outerjoin(
        received, and_(received.c.record_id == required.c.record_id,
                       received.c.container_id == required.c.container_id)
    ).group_by(
        required.c.container_id
    ).all()
    for ct in headers:
        columns.append({'data': str(ct.id), 'defaultContent': ''})

    return render_template('comhealth/specimens_checklist.html',
                           container_counts={ct_id: (required, received) for ct_id, required, received in counts},
                           summary_date=datetime.now(tz=bangkok),
                           columns=columns,
                           headers=headers,
                           service=service)


@comhealth.route('/api/services/<int:service_id>/specimens-summary', methods=['GET', 'POST'])
@login_required
def get_specimens_summary_data(service_id):
    start = request.values.get('start', 0, type=int)
    length = request.values.get('length', 10, type=int)
    if length < 0 or length > SPECIMENS_SUMMARY_PAGE_SIZE_MAX:
        length = SPECIMENS_SUMMARY_PAGE_SIZE_MAX

    query = ComHealthRecord.query.filter(
        ComHealthRecord.service_id == service_id,
        ComHealthRecord.labno != ''
    )
    total_count = query.count()
    search = request.values.get('search[value]')
    if search:
        query = query.filter(ComHealthRecord.labno.like('%{}%'.format(search)))
    filtered_count = query.count() if search else total_count

    containers = _get_service_specimen_containers(service_id)
    records = query.options(
        selectinload(ComHealthRecord.ordered_tests)
        .joinedload(ComHealthTestItem.test),
        selectinload(ComHealthRecord.container_checkins)
    ).order_by(ComHealthRecord.labno).offset(start).limit(length)

    data = []
    for rec in records:
        if rec.labno:
            d = {'labno': rec.labno}
            required_ids = {item.test.container_id for item in rec.ordered_tests if item.test}
            received_ids = {entry.container_id for entry in rec.container_checkins
                            if entry.checkin_datetime is not None}
            for ct in containers:
                if ct.id not in required_ids:
                    d[str(ct.id)] = ''
                    continue
                color, label = ('has-text-success', 'ส่งแล้ว') if ct.id in received_ids else ('has-text-grey', 'ยังไม่ส่ง')
                d[str(ct.id)] = (f'<span class="icon {color}" role="img" aria-label="{label}" title="{label}">'
                                 '<i class="fa-solid fa-circle-check" aria-hidden="true"></i></span>')
            data.append(d)
    return jsonify({'data': data,
                    'recordsFiltered': filtered_count,
                    'recordsTotal': total_count,
                    'draw': request.values.get('draw', type=int),
                    })


@comhealth.route('/services/<int:service_id>/specimens-summary.xlsx')
@login_required
def export_specimens_summary(service_id):
    service = ComHealthService.query.get_or_404(service_id)
    containers = _get_service_specimen_containers(service_id)
    records = ComHealthRecord.query.filter(
        ComHealthRecord.service_id == service_id,
        ComHealthRecord.labno != ''
    ).options(
        selectinload(ComHealthRecord.ordered_tests).joinedload(ComHealthTestItem.test),
        selectinload(ComHealthRecord.container_checkins)
    ).order_by(ComHealthRecord.labno).all()

    output = BytesIO()
    workbook = xlsxwriter.Workbook(output, {'in_memory': True, 'strings_to_formulas': False,
                                            'strings_to_urls': False})
    sheet = workbook.add_worksheet('Specimens')
    heading = workbook.add_format({'bold': True, 'bg_color': '#E8EEF5', 'text_wrap': True,
                                   'align': 'center', 'valign': 'vcenter', 'border': 1})
    vertical_heading = workbook.add_format({'bold': True, 'bg_color': '#E8EEF5',
                                            'rotation': 90, 'align': 'center',
                                            'valign': 'vcenter', 'border': 1})
    cell_style = {'border': 1, 'align': 'center', 'valign': 'vcenter'}
    cell_format = workbook.add_format(cell_style)
    received_format = workbook.add_format({**cell_style, 'font_color': '#18864B'})
    pending_format = workbook.add_format({**cell_style, 'font_color': '#000000'})
    pending_code_format = workbook.add_format({**cell_style, 'font_color': '#000000', 'text_wrap': True})
    received_code_format = workbook.add_format({**cell_style, 'font_color': '#18864B', 'text_wrap': True})
    status_container_ids = {7, 3, 1, 2, 11, 12}
    last_col = max(1, len(containers))
    title_format = workbook.add_format({'bold': True, 'text_wrap': True})
    legend_format = workbook.add_format({'text_wrap': True})
    sheet.merge_range(0, 0, 0, last_col, 'Location ' + str(service.location or ''), title_format)
    sheet.set_row(0, 30)
    service_date = service.date.strftime('%d/%m/%Y') if service.date else ''
    sheet.merge_range(1, 0, 1, last_col, 'Service Date ' + service_date, title_format)
    sheet.merge_range(2, 0, 2, last_col,
                      '✓ ส่งแล้ว    ○ ยังไม่ส่ง    ช่องว่าง = ไม่มีรายการตรวจที่ใช้ Container นี้',
                      legend_format)
    sheet.set_row(2, 30)
    header_row = 3
    sheet.write_string(header_row, 0, 'Lab No.', heading)
    widths = [cell_autofit_width('Lab No.')] + [0] * len(containers)
    header_height = max((
        cell_autofit_width(''.join(
            char for char in (container.name or '').strip()
            if unicodedata.category(char) not in ('Mn', 'Me')
        )) for container in containers
    ), default=0)
    sheet.set_row(header_row, min(max(header_height * 0.75 + 18, 35), 409))
    for col, container in enumerate(containers, 1):
        sheet.write_string(header_row, col, container.name or '', vertical_heading)
    for row, record in enumerate(records, header_row + 1):
        short_labno = record.labno[-4:]
        sheet.write_string(row, 0, short_labno, cell_format)
        widths[0] = max(widths[0], cell_autofit_width(short_labno))
        required = {item.test.container_id for item in record.ordered_tests if item.test}
        received = {entry.container_id for entry in record.container_checkins if entry.checkin_datetime}
        codes = defaultdict(set)
        for item in record.ordered_tests:
            if item.test and item.test.code:
                codes[item.test.container_id].add(item.test.code)
        for col, container in enumerate(containers, 1):
            if container.id in required:
                is_received = container.id in received
                symbol = '✓' if is_received else '○'
                if container.id not in status_container_ids:
                    text = '\n'.join(symbol + ' ' + code for code in sorted(codes[container.id])) or symbol
                    sheet.write_string(row, col, text,
                                       received_code_format if is_received else pending_code_format)
                else:
                    text = symbol
                    sheet.write_string(row, col, text,
                                       received_format if is_received else pending_format)
                widths[col] = max(widths[col], max(cell_autofit_width(line) for line in text.split('\n')))
            else:
                sheet.write_blank(row, col, None, cell_format)
    for col, width in enumerate(widths):
        sheet.set_column_pixels(col, col, min(max(width + 8, 35), 120))
    sheet.freeze_panes(header_row + 1, 1)
    sheet.autofilter(header_row, 0, header_row + len(records), len(containers))
    sheet.set_paper(9)
    sheet.set_landscape()
    sheet.set_margins(0.25, 0.25, 0.3, 0.3)
    sheet.fit_to_pages(1, 0)
    sheet.repeat_rows(0, header_row)
    sheet.print_area(0, 0, header_row + len(records), last_col)
    sheet.print_black_and_white()
    sheet.set_footer('หน้า &P / &N')
    workbook.close()
    output.seek(0)
    return send_file(output, download_name=f'specimens_{service_id}.xlsx', as_attachment=True,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@comhealth.route('/services/<int:service_id>/containers/<int:container_id>/check_multi_container', methods=['POST'])
@login_required
def check_multi_container(service_id, container_id):
    service = ComHealthService.query.get(service_id)
    labno_a = request.form.get('labno_a')
    labno_b = request.form.get('labno_b')
    if labno_a.isnumeric() and labno_b.isnumeric():
        if int(labno_a) < int(labno_b):
            for x in range(int(labno_a), int(labno_b) + 1):
                labno = u'{}{}{}2{}'.format(str(service.date.year)[-1], f'{int(service.date.month):02n}',
                                            f'{int(service.date.day):02n}', f'{x:04n}')
                record = ComHealthRecord.query.filter_by(labno=labno).first()
                if record:
                    containers = set([item.test.container for item in record.ordered_tests])
                    for cts in containers:
                        if cts.id == container_id:
                            checkin_record = ComHealthSpecimensCheckinRecord.query \
                                .filter_by(record_id=record.id, container_id=container_id).first()
                            if checkin_record:
                                checkin_record.checkin_datetime = datetime.now(tz=bangkok)
                                db.session.add(checkin_record)
                                db.session.commit()
                            else:
                                checkin_record = ComHealthSpecimensCheckinRecord(
                                    record.id, container_id, datetime.now(tz=bangkok))
                                record.container_checkins.append(checkin_record)
                                db.session.add(record)
                                db.session.commit()
    return redirect(url_for('comhealth.list_tests_in_container', service_id=service_id, container_id=container_id))


@comhealth.route('/services/<int:service_id>/containers/<int:container_id>',
                 methods=['GET', 'POST'])
@login_required
def list_tests_in_container(service_id, container_id):
    if request.method == 'POST':
        specimens_no = request.form.get('specimens_no')
        labno = u'{}{}'.format(str(datetime.today().year)[-1], specimens_no[3:])
        record = ComHealthRecord.query.filter_by(labno=labno).first()
        if record:
            checkin_record = ComHealthSpecimensCheckinRecord.query.filter_by(record_id=record.id,
                                                                             container_id=container_id).first()
            if checkin_record:
                checkin_record.checkin_datetime = datetime.now(tz=bangkok)
                db.session.add(checkin_record)
                db.session.commit()
                flash("The container's check in has been updated.", 'success')
            else:
                record.container_checkins.append(ComHealthSpecimensCheckinRecord(
                    record.id, container_id, datetime.now(tz=bangkok)))
                db.session.add(record)
                db.session.commit()
                flash('The container has been checked in.', 'success')
        else:
            flash('The lab number is not valid or it no longer exists.', 'danger')

    tests = defaultdict(list)
    service = ComHealthService.query.get(service_id)
    if service:
        # TODO: refactor the code to reduce load time
        container = ComHealthContainer.query.get(container_id)
        checked_in_records = ComHealthRecord.query.filter(
            and_(ComHealthRecord.service_id == service.id,
                 ComHealthRecord.checkin_datetime != None)).all()
        checked_in_records = set([c.id for c in checked_in_records])
        test_items = ComHealthTestItem.query.join(test_item_record_table) \
            .filter(and_(ComHealthTestItem.test.has(container_id=container_id),
                         test_item_record_table.c.record_id.in_(checked_in_records))).all()
        checkincount = 0
        for test_item in test_items:
            for rec in test_item.records:
                if rec.id in checked_in_records:
                    tests[rec].append(test_item.test.code)
        records = sorted(tests.keys(), key=lambda x: x.labno)
        for rec1 in records:
            if any(checkin.container_id == container.id and checkin.checkin_datetime
                   for checkin in rec1.container_checkins):
                checkincount += 1
    else:
        flash('The service no longer exists.', 'danger')
    return render_template('comhealth/container_tests.html',
                           records=records, tests=tests,
                           service=service, container=container, labnocount=len(records), checkincount=checkincount)


@comhealth.route('/services/<int:service_id>/records/<int:record_id>/containers/<int:container_id>/status', methods=['POST'])
@login_required
def set_container_status(service_id, record_id, container_id):
    record = ComHealthRecord.query.filter_by(id=record_id, service_id=service_id).with_for_update().first_or_404()
    if not record.checkin_datetime or not any(
        item.test and item.test.container_id == container_id for item in record.ordered_tests
    ):
        return jsonify({'message': 'ไม่พบรายการตรวจที่ใช้ Container นี้'}), 400
    status = request.form.get('received')
    if status not in ('yes', 'no'):
        return jsonify({'message': 'สถานะไม่ถูกต้อง'}), 400
    entries = ComHealthSpecimensCheckinRecord.query.filter_by(
        record_id=record.id, container_id=container_id
    ).all()
    checked_at = None
    if status == 'yes':
        checked_at = datetime.now(tz=bangkok)
        entry = entries.pop(0) if entries else ComHealthSpecimensCheckinRecord(record.id, container_id, checked_at)
        entry.checkin_datetime = checked_at
        db.session.add(entry)
    for entry in entries:
        db.session.delete(entry)
    db.session.commit()
    return jsonify({'received': status == 'yes',
                    'checked_at': checked_at.strftime('%d/%m/%Y %H:%M:%S') if checked_at else ''})


@comhealth.route('/services/<int:service_id>/records/<int:record_id>/containers/<int:container_id>/check')
@login_required
def check_container(service_id, record_id, container_id):
    checkin_record = ComHealthSpecimensCheckinRecord.query \
        .filter_by(record_id=record_id, container_id=container_id).first()
    if checkin_record:
        checkin_record.checkin_datetime = datetime.now(tz=bangkok)
        db.session.add(checkin_record)
        db.session.commit()
    else:
        record = ComHealthRecord.query.get(record_id)
        if record:
            record.container_checkins.append(ComHealthSpecimensCheckinRecord(
                record.id, container_id, datetime.now(tz=bangkok)))
            db.session.add(record)
            db.session.commit()
            flash('The container has been checked in.', 'success')
        else:
            flash('The record no longer exists.', 'danger')
    return redirect(url_for('comhealth.list_tests_in_container',
                            service_id=service_id, container_id=container_id))


@comhealth.route('/services/<int:service_id>/records/<int:record_id>/containers/<int:container_id>/uncheck')
@login_required
def uncheck_container(service_id, record_id, container_id):
    checkin_record = ComHealthSpecimensCheckinRecord.query \
        .filter_by(record_id=record_id, container_id=container_id).first()
    if checkin_record:
        checkin_record.checkin_datetime = datetime.now(tz=bangkok)
        db.session.delete(checkin_record)
        db.session.commit()
        flash('The container has been unchecked.', 'success')
    else:
        flash('The record no longer exists.', 'warning')
    return redirect(url_for('comhealth.list_tests_in_container',
                            service_id=service_id, container_id=container_id))


@comhealth.route('/services/<int:service_id>/containers/<int:container_id>/scan', methods=['GET', 'POST'])
@login_required
def scan_container(service_id, container_id):
    container = ComHealthContainer.query.get(container_id)
    service = ComHealthService.query.get(service_id)
    recents = ComHealthSpecimensCheckinRecord.query \
        .filter(ComHealthSpecimensCheckinRecord.container.has(id=container_id)) \
        .filter(ComHealthSpecimensCheckinRecord.record.has(service_id=service_id)) \
        .order_by(ComHealthSpecimensCheckinRecord.checkin_datetime.desc())
    check_is_container = 0
    if request.method == 'POST':
        specimens_no = request.form.get('specimens_no')
        labno = u'{}{}'.format(str(datetime.today().year)[-1], specimens_no[-9:])
        record = ComHealthRecord.query.filter_by(labno=labno).first()
        if record:
            containers = set([item.test.container for item in record.ordered_tests])
            for cts in containers:
                if cts.id == container_id:
                    checkin_record = ComHealthSpecimensCheckinRecord.query \
                        .filter_by(record_id=record.id, container_id=container_id).first()
                    if checkin_record:
                        checkin_record.checkin_datetime = datetime.now(tz=bangkok)
                        db.session.add(checkin_record)
                        db.session.commit()
                    else:
                        checkin_record = ComHealthSpecimensCheckinRecord(
                            record.id, container_id, datetime.now(tz=bangkok))
                        record.container_checkins.append(checkin_record)
                        db.session.add(record)
                        db.session.commit()
                    return render_template('comhealth/scan_container.html', service=service,
                                           container=container, specimens_no=specimens_no,
                                           checkin_record=checkin_record, recents=recents[:5])
                    check_is_container = 1
                    break
            if check_is_container == 0:
                flash(specimens_no + ' The container no longer exists.', 'danger')
        else:
            flash(specimens_no + '  no register.', 'danger')

    return render_template('comhealth/scan_container.html', service=service, container=container, recents=recents[:5])


@comhealth.route('/organizations')
@login_required
@comhealth_admin_permission.require(http_exception=403)
def list_orgs():
    org_schema = ComHealthOrgSchema(many=True)
    orgs = ComHealthOrg.query.all()
    return render_template('comhealth/org_list.html',
                           orgs=org_schema.dump(orgs))


@comhealth.route('/services/add-to-org/<int:org_id>', methods=['GET', 'POST'])
@login_required
def add_service_to_org(org_id):
    form = ServiceForm()
    org = ComHealthOrg.query.get(org_id)
    if form.validate_on_submit():
        existing_service = ComHealthService.query \
            .filter_by(date=form.service_date.data, location=form.location.data).first()
        employee_ids_query = db.session.query(ComHealthCustomer.id) \
            .filter_by(org_id=org_id) \
            .yield_per(500)

        records_to_add = []
        if not existing_service:
            new_service = ComHealthService(date=form.service_date.data,
                                           location=form.location.data)
            db.session.add(new_service)
            db.session.flush()
            for (employee_id,) in employee_ids_query:
                records_to_add.append(ComHealthRecord(date=form.service_date.data,
                                                      service_id=new_service.id,
                                                      customer_id=employee_id))
        else:
            existing_customer_ids = set(
                cid for (cid,) in db.session.query(ComHealthRecord.customer_id)
                .filter_by(service_id=existing_service.id)
                .all()
            )
            for (employee_id,) in employee_ids_query:
                if employee_id not in existing_customer_ids:
                    records_to_add.append(ComHealthRecord(date=form.service_date.data,
                                                          service_id=existing_service.id,
                                                          customer_id=employee_id))

        if records_to_add:
            db.session.add_all(records_to_add)
        db.session.commit()

        flash('New service has been added to the organization.')
        return redirect(url_for('comhealth.index'))
    else:
        for field, errors in form.errors.items():
            for error in errors:
                flash('{} {}'.format(field, error))
    return render_template('comhealth/new_schedule.html',
                           form=form, org=org)


@comhealth.route('/services/<int:service_id>/add-new-customer/<int:org_id>', methods=['GET', 'POST'])
@login_required
def add_customer_to_service_org(service_id, org_id):
    form = CustomerForm()
    form.emptype.choices = [(e.id, e.name) for e in ComHealthCustomerEmploymentType.query.all()]
    if form.validate_on_submit():
        service_id = form.service_id.data
        org_id = form.org_id.data
        if form.dob.data:
            d, m, y = form.dob.data.split('/')
            dob = date(int(y) - 543, int(m), int(d))  # convert to Thai Buddhist year
        else:
            dob = None
        customer = ComHealthCustomer(title=form.title.data,
                                     firstname=form.firstname.data,
                                     lastname=form.lastname.data,
                                     gender=form.gender.data,
                                     emptype_id=form.emptype.data,
                                     phone=form.phone.data,
                                     dob=dob,
                                     emp_id=form.emp_id.data,
                                     email=form.email.data,
                                     dept=form.dept.data,
                                     division=form.division.data,
                                     unit=form.unit.data,
                                     org_id=org_id)
        new_record = ComHealthRecord(service_id=service_id, customer=customer)
        db.session.add(customer)
        db.session.add(new_record)
        db.session.commit()
        customer.generate_hn()
        db.session.add(customer)
        db.session.commit()
        flash('New customer has been added to the database and service.')
        return redirect(url_for('comhealth.display_service_customers', service_id=service_id))
    else:
        for field, errors in form.errors.items():
            for err in errors:
                flash('{} {}'.format(field, err))

    if service_id and org_id:
        form.service_id.default = service_id
        form.org_id.default = org_id
        form.process()
        return render_template('comhealth/new_customer_service_org.html', form=form)


@comhealth.route('/orgs/<int:org_id>/employees/add', methods=['GET', 'POST'])
@login_required
def add_employee(org_id):
    form = CustomerForm()
    form.emptype.choices = [(e.id, e.name) for e in ComHealthCustomerEmploymentType.query.all()]
    if request.method == 'POST':
        if form.validate_on_submit():
            customer = ComHealthCustomer()
            customer.org_id = org_id
            customer.firstname = form.firstname.data
            customer.lastname = form.lastname.data
            customer.title = form.title.data
            customer.phone = form.phone.data
            customer.emptype_id = form.emptype.data
            try:
                day, month, year = form.dob.data.split('/')
            except ValueError:
                flash(u'รูปแบบวันที่ไม่ถูกต้อง', 'warning')
                return render_template('comhealth/edit_customer_data.html', form=form)

            year = int(year) - 543
            month = int(month)
            day = int(day)
            try:
                customer.dob = datetime(year, month, day)
            except ValueError:
                flash(u'วันที่ไม่ถูกต้อง', 'warning')
                return render_template('comhealth/edit_customer_data.html', form=form)
            customer.emp_id = form.emp_id.data
            customer.gender = form.gender.data
            customer.email = form.email.data
            customer.dept = form.dept.data
            customer.division = form.division.data
            customer.unit = form.unit.data
            db.session.add(customer)
            db.session.commit()
            return redirect(request.args.get('next'))
        else:
            flash(form.errors, 'warning')
    return render_template('comhealth/new_customer_service_org.html', form=form)


@comhealth.route('/note/<int:record_id>/edit', methods=['GET', 'POST'])
def edit_note_data(record_id):
    record = ComHealthRecord.query.get(record_id)
    if request.method == 'POST':
        record.note = request.form.get('note')
        db.session.add(record)
        db.session.commit()
        return redirect(
            request.args.get('next', url_for('comhealth.get_services_customers', service_id=record.service_id)))
    return render_template('comhealth/edit_note.html', record=record)


@comhealth.route('/customers/<int:customer_id>/edit/<int:service_id>', methods=['GET', 'POST'])
@login_required
def edit_customer_data(customer_id, service_id):
    form = CustomerForm()
    customer = ComHealthCustomer.query.get(customer_id)
    emptypes = (
        ComHealthCustomerEmploymentType.query
            .order_by(
            case(
                (ComHealthCustomerEmploymentType.emptype_id == '00', 0),  # ให้ '00' ขึ้นก่อน
                else_=1
            ),
            ComHealthCustomerEmploymentType.name.asc()  # ที่เหลือเรียงตามชื่อ
        )
            .all()
    )
    form.emptype.choices = [(e.id, e.name) for e in emptypes]
    if customer:
        if request.method == 'POST':
            if form.validate_on_submit():
                customer.firstname = form.firstname.data
                customer.lastname = form.lastname.data
                customer.title = form.title.data
                customer.phone = form.phone.data
                customer.emptype_id = form.emptype.data
                try:
                    day, month, year = form.dob.data.split('/')
                except ValueError:
                    flash(u'รูปแบบวันที่ไม่ถูกต้อง', 'warning')
                    return render_template('comhealth/edit_customer_data.html', form=form)

                year = int(year) - 543
                month = int(month)
                day = int(day)
                try:
                    customer.dob = datetime(year, month, day)
                except ValueError:
                    flash(u'วันที่ไม่ถูกต้อง', 'warning')
                    return render_template('comhealth/edit_customer_data.html', form=form)
                customer.gender = form.gender.data
                customer.email = form.email.data
                customer.emp_id = form.emp_id.data

                customer.dept = form.dept.data
                customer.division = form.division.data
                customer.unit = form.unit.data
                db.session.add(customer)
                db.session.commit()
                return redirect(url_for('comhealth.display_service_customers', service_id=service_id))
        else:
            form.firstname.data = customer.firstname
            form.lastname.data = customer.lastname
            form.title.data = customer.title
            form.phone.data = customer.phone
            form.emptype.data = customer.emptype_id
            if customer.dob:
                buddhist_year = customer.dob.year + 543
                month = customer.dob.month
                day = customer.dob.day
                form.dob.data = datetime(buddhist_year, month, day).strftime('%d/%m/%Y')
            form.gender.data = customer.gender
            form.email.data = customer.email
            form.emp_id.data = customer.emp_id
            form.dept.data = customer.dept
            form.division.data = customer.division
            form.unit.data = customer.unit

    else:
        flash('Customer not found.', 'warning')
        return redirect(request.args.get('next'))
    return render_template('comhealth/edit_customer_data.html', form=form, customer=customer)


@comhealth.route('/services/<int:service_id>/export_record_excel')
@login_required
def export_csv_page(service_id):
    service = ComHealthService.query.get(service_id)
    return render_template('comhealth/export_record_excel.html',
                           service_id=service_id,
                           service=service)



# TODO: export the price of tests

@comhealth.route('/services/<int:service_id>/to-csv', methods=['POST'])
@comhealth.route('/services/<int:service_id>/checkin-results', methods=['GET', 'POST'], endpoint='checkin_results')
@login_required
def export_csv(service_id):
    # TODO: add employment types (number)
    # TODO: add organization + dept + unit
    service = ComHealthService.query.get_or_404(service_id)
    web_results = request.endpoint == 'comhealth.checkin_results'
    checkin_dates = []
    if web_results:
        local_date = db.func.date(db.func.timezone('Asia/Bangkok', ComHealthRecord.checkin_datetime))
        checkin_dates = [row[0] for row in db.session.query(local_date).filter(
            ComHealthRecord.service_id == service_id,
            ComHealthRecord.labno.isnot(None),
            ComHealthRecord.labno != '',
            ComHealthRecord.checkin_datetime.isnot(None)
        ).distinct().order_by(local_date.desc()).all()]
    if web_results and request.method == 'GET':
        return render_template('comhealth/checkin_results.html', service=service, rows=None,
                               checkin_dates=checkin_dates,
                               selected_date=checkin_dates[0].isoformat() if checkin_dates else '')
    export_date = request.form.get('export_date', '').strip()
    selected_date = None
    if export_date:
        for date_format in ('%d/%m/%Y', '%Y-%m-%d'):
            try:
                selected_date = datetime.strptime(export_date, date_format).date()
                break
            except ValueError:
                continue
        if selected_date is None:
            flash('รูปแบบวันที่ไม่ถูกต้อง', 'warning')
            return redirect(url_for('comhealth.checkin_results' if web_results else 'comhealth.export_csv_page',
                                    service_id=service_id))
    if web_results and selected_date is None:
        flash('กรุณาเลือกวันที่', 'warning')
        return redirect(url_for('comhealth.checkin_results', service_id=service_id))
    if web_results and selected_date not in checkin_dates:
        flash('ไม่พบข้อมูล check-in ในวันที่เลือก', 'warning')
        return redirect(url_for('comhealth.checkin_results', service_id=service_id))

    def _to_bangkok(dt):
        if not dt:
            return None
        if dt.tzinfo is None:
            dt = pytz.utc.localize(dt)
        return dt.astimezone(bangkok)

    query = (
        ComHealthRecord.query
        .execution_options(stream_results=True)
        .options(
            joinedload(ComHealthRecord.customer).joinedload(ComHealthCustomer.org),
            joinedload(ComHealthRecord.customer).joinedload(ComHealthCustomer.dept),
            joinedload(ComHealthRecord.customer).joinedload(ComHealthCustomer.division),
            joinedload(ComHealthRecord.customer).joinedload(ComHealthCustomer.emptype),
            joinedload(ComHealthRecord.finance_contact),
            selectinload(ComHealthRecord.ordered_tests).joinedload(ComHealthTestItem.test),
        )
        .filter(
            ComHealthRecord.service_id == service_id,
            ComHealthRecord.labno.isnot(None),
            ComHealthRecord.labno != ''
        )
        .order_by(ComHealthRecord.checkin_datetime.asc(), ComHealthRecord.id.asc())
    )

    if selected_date:
        start_local = bangkok.localize(datetime.combine(selected_date, datetime.min.time()))
        end_local = start_local + dt_module.timedelta(days=1)
        query = query.filter(
            ComHealthRecord.checkin_datetime >= start_local,
            ComHealthRecord.checkin_datetime < end_local
        )

    headers = [
        'labno',
        'hn',
        'title',
        'firstname',
        'lastname',
        'age',
        'dob',
        'gender',
        'phone',
        'organization',
        'department',
        'division',
        'unit',
        'employmentType',
        'emp_id',
        'tests',
        'urgent',
        'note_to_lab',
        'employment_note',
        'finance_contact',
        'checkin_datetime',
    ]

    def _serialize_row(record):
        local_checkin = _to_bangkok(record.checkin_datetime)
        customer = record.customer
        department = customer.dept.name if customer and customer.dept else ''
        emptype = customer.emptype.name if customer and customer.emptype else ''
        reason = record.finance_contact.reason if record.finance_contact else ''
        division = customer.division.name if customer and customer.division else ''
        organization = customer.org.name if customer and customer.org else ''
        hn_value = customer.hn if customer and customer.hn else ''
        tests = ','.join(
            item.test.code for item in record.ordered_tests
            if item.test and item.test.code
        )
        return [
            u'{}'.format(record.labno or ''),
            u'="{}"'.format(hn_value) if hn_value else '',
            u'{}'.format(customer.title if customer else ''),
            u'{}'.format(customer.firstname if customer else ''),
            u'{}'.format(customer.lastname if customer else ''),
            u'{}'.format(customer.age_years if customer and customer.age_years is not None else ''),
            u'{}'.format(customer.dob if customer and customer.dob else ''),
            u'{}'.format(customer.gender if customer and customer.gender is not None else ''),
            u'{}'.format(customer.phone if customer else ''),
            u'{}'.format(organization),
            u'{}'.format(department),
            u'{}'.format(division),
            u'{}'.format(customer.unit if customer and customer.unit else ''),
            u'{}'.format(emptype),
            u'{}'.format(customer.emp_id if customer and customer.emp_id else ''),
            u'{}'.format(tests),
            bool(record.urgent),
            u'{}'.format(record.comment or ''),
            u'{}'.format(record.note or ''),
            u'{}'.format(reason),
            u'{}'.format(local_checkin.strftime('%Y-%m-%d %H:%M:%S') if local_checkin else ''),
        ]

    if web_results:
        test_column = headers.index('tests')
        web_headers = [headers[0], 'Profile', 'Group'] + headers[1:test_column] + headers[test_column + 1:]
        rows = []
        for record in query.yield_per(1000):
            row = _serialize_row(record)
            row[1] = record.customer.hn or '' if record.customer else ''
            ordered_items = sorted(
                (item for item in record.ordered_tests if item.test),
                key=lambda item: (item.test.display_order == 0, item.test.display_order,
                                  item.test.code or '', item.test.id, item.id)
            )
            profile_codes = ','.join(item.test.code for item in ordered_items
                                     if item.profile_id is not None and item.test and item.test.code)
            group_codes = ','.join(item.test.code for item in ordered_items
                                   if item.group_id is not None and item.test and item.test.code)
            row = [row[0], profile_codes, group_codes] + row[1:test_column] + row[test_column + 1:]
            rows.append(row)
        if request.form.get('output') == 'csv':
            buffer = io.StringIO()
            buffer.write('\ufeff')
            writer = csv.writer(buffer, lineterminator='\n')
            writer.writerow(web_headers)
            writer.writerows(rows)
            filename = 'checkin_results_{}_{}.csv'.format(service_id, selected_date.strftime('%Y%m%d'))
            response = current_app.response_class(buffer.getvalue(), mimetype='text/csv; charset=utf-8')
            response.headers['Content-Disposition'] = 'attachment; filename="{}"'.format(filename)
            return response
        return render_template('comhealth/checkin_results.html', service=service,
                               headers=web_headers, rows=rows, checkin_dates=checkin_dates,
                               selected_date=selected_date.isoformat())

    def _stream_csv():
        rows_per_chunk = 500
        rows_in_chunk = 0
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator='\n')
        buffer.write(u'\ufeff')
        writer.writerow(headers)
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)

        for record in query.yield_per(1000):
            writer.writerow(_serialize_row(record))
            rows_in_chunk += 1
            if rows_in_chunk >= rows_per_chunk:
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)
                rows_in_chunk = 0

        if rows_in_chunk:
            yield buffer.getvalue()

    date_suffix = selected_date.strftime('%Y%m%d') if selected_date else 'all'
    filename = 'comhealth_export_{}_{}.csv'.format(service_id, date_suffix)
    response = current_app.response_class(
        stream_with_context(_stream_csv()),
        mimetype='text/csv; charset=utf-8'
    )
    response.headers['Content-Disposition'] = 'attachment; filename="{}"'.format(filename)
    return response


@comhealth.route('/organizations/add', methods=['GET', 'POST'])
@login_required
def add_org():
    name, error = _validate_org_name(request.form.get('name', ''))
    if error:
        flash(error, 'danger')
    else:
        db.session.add(ComHealthOrg(name=name))
        db.session.commit()
        flash('เพิ่มหน่วยงานเรียบร้อยแล้ว', 'success')
    return redirect(url_for('comhealth.list_orgs'))


def _validate_org_name(value, exclude_id=None):
    name = ' '.join(value.split())
    if not name:
        return name, 'กรุณาระบุชื่อหน่วยงาน'
    if len(name) > 255:
        return name, 'ชื่อหน่วยงานต้องไม่เกิน 255 ตัวอักษร'
    orgs = ComHealthOrg.query.with_entities(ComHealthOrg.id, ComHealthOrg.name).all()
    if any(org.id != exclude_id and ' '.join((org.name or '').split()).casefold() == name.casefold()
           for org in orgs):
        return name, 'ชื่อหน่วยงานนี้มีอยู่แล้ว กรุณาใช้ชื่ออื่น'
    return name, None


@comhealth.route('/organizations/<int:orgid>/edit', methods=['POST'])
@login_required
@comhealth_admin_permission.require(http_exception=403)
def edit_org(orgid):
    org = ComHealthOrg.query.get_or_404(orgid)
    name, error = _validate_org_name(request.form.get('name', ''), exclude_id=org.id)
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        if error:
            return jsonify({'message': error}), 400
        org.name = name
        db.session.commit()
        return jsonify({'id': org.id, 'name': org.name})
    if error:
        flash(error, 'danger')
    else:
        org.name = name
        db.session.commit()
        flash('แก้ไขชื่อหน่วยงานเรียบร้อยแล้ว', 'success')
    return redirect(url_for('comhealth.list_orgs'))


@comhealth.route('/organizations/<int:orgid>/delete', methods=['POST'])
@login_required
@comhealth_admin_permission.require(http_exception=403)
def delete_org(orgid):
    org = ComHealthOrg.query.filter_by(id=orgid).with_for_update().first_or_404()
    try:
        # Lock customers and records so a concurrent check-in cannot be lost.
        customers = ComHealthCustomer.query.filter_by(org_id=org.id).with_for_update().all()
        customer_ids = [customer.id for customer in customers]
        records = ComHealthRecord.query.filter(
            ComHealthRecord.customer_id.in_(customer_ids)
        ).with_for_update().all() if customer_ids else []
        if any(record.checkin_datetime is not None for record in records):
            db.session.rollback()
            return jsonify({'message': 'ไม่สามารถลบหน่วยงานได้ เนื่องจากมีข้อมูล Checked In แล้ว'}), 409
        db.session.delete(org)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Unable to delete ComHealth organization %s', orgid)
        return jsonify({'message': 'ไม่สามารถลบหน่วยงานได้ กรุณาลองใหม่อีกครั้ง'}), 500
    return jsonify({'id': orgid, 'message': 'ลบหน่วยงานเรียบร้อยแล้ว'})


@comhealth.route('/organizations/<int:orgid>/employees', methods=['GET', 'POST'])
@login_required
def list_employees(orgid):
    if orgid:
        org = ComHealthOrg.query.get(orgid)
        customer_schema = ComHealthCustomerSchema(many=True)
        return render_template('comhealth/employees.html',
                               employees=customer_schema.dump(org.employees),
                               org=org)


def allowed_file(filename):
    return '.' in filename and \
        filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


@comhealth.route('/organizations/<int:orgid>/employees/info', methods=['POST', 'GET'])
@login_required
def add_employee_info(orgid):
    """Add employees info from a file.
    """

    org = ComHealthOrg.query.get(orgid)
    info_items = ComHealthCustomerInfoItem.query.all()
    info_items = set([item.text for item in info_items])

    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file alert')
            return redirect(request.url)
        file = request.files['file']
        if file.filename == '':
            flash('No file selected')
            return redirect(request.url)
        if file and allowed_file(file.filename):
            df = read_excel(file)
            for idx, rec in df.iterrows():
                rec = rec.fillna('')
                data = {}
                for col in rec.keys():
                    if col in info_items:
                        data[col] = rec[col]

                customer = ComHealthCustomer.query \
                    .filter_by(firstname=rec['firstname'], lastname=rec['lastname']).first()
                if not customer:
                    dept = None
                    emptype = None
                    if rec['department']:
                        existing_dept = ComHealthDepartment.query.filter_by(name=rec['department']).first()
                        if existing_dept:
                            dept = existing_dept
                        else:
                            dept = ComHealthDepartment(name=rec['department'], parent_id=orgid)
                    if rec['employmentType']:
                        existing_emptype = ComHealthCustomerEmploymentType.query \
                            .filter_by(name=rec['employmentType']).first()
                        if existing_emptype:
                            emptype = existing_emptype
                        else:
                            emptype = ComHealthCustomerEmploymentType(name=rec['employmentType'])
                    customer = ComHealthCustomer(
                        title=rec['title'],
                        firstname=rec['firstname'],
                        lastname=rec['lastname'],
                        org_id=orgid,
                        dept=dept,
                        gender=rec['gender'],
                        phone=rec['phone'],
                        emptype=emptype,
                        unit=rec['unit'],
                    )
                    db.session.add(customer)
                    db.session.commit()
                    customer.generate_hn()

                if not customer.info:
                    info = ComHealthCustomerInfo(
                        customer=customer,
                        data=data,
                        updated_at=datetime.now(tz=bangkok)
                    )
                    db.session.add(info)
                else:
                    customer.info.data = data
                db.session.add(customer)
                db.session.commit()
        return redirect(url_for('comhealth.list_employees', orgid=org.id))

    return render_template('comhealth/employee_info_upload.html', org=org)


@comhealth.route('/organizations/employees/info/<int:custid>',
                 methods=["POST", "GET"])
@login_required
def show_employee_info(custid):
    info_items = ComHealthCustomerInfoItem.query.all()
    info_items = [(it.text, it) for it in info_items]
    info_items = OrderedDict(sorted(info_items, key=lambda x: x[1].order))

    if request.method == 'GET':
        if not custid:
            flash('No customer ID specified.')
            return redirect(request.referrer)

        customer = ComHealthCustomer.query.get(custid)
        if customer:
            if not customer.info:
                info = ComHealthCustomerInfo(customer=customer, data={})
                db.session.add(info)
                db.session.commit()
            return render_template('comhealth/employee_info_update.html',
                                   info_items=info_items,
                                   customer=customer)
        else:
            flash('Customer with ID={} does not exist.'.format(customer.id))
            return redirect(request.referrer)

    if request.method == 'POST':
        customer_id = request.form.get('customer_id')
        email = request.form.get('email')
        if customer_id:
            customer = ComHealthCustomer.query.get(int(customer_id))
            customer.email = email
            for k, item in info_items.items():
                if not item.multiple_selection:
                    customer.info.data[k] = request.form.get(k)
                else:
                    values = ' '.join(request.form.getlist(k))
                    customer.info.data[k] = values
            customer.info.updated_at = datetime.now(tz=bangkok)
            flag_modified(customer.info, "data")
            db.session.add(customer)
            db.session.commit()
        else:
            flash('Customer ID not found.')
        kiosk_mode = request.args.get('kiosk_mode', 'no')
        if kiosk_mode == 'yes':
            return redirect(url_for('comhealth.employee_kiosk_mode'))
        return redirect(url_for('comhealth.list_employees', orgid=customer.org.id))

def convert_date(date_data):
    if isna(date_data):
        return None

    # ขั้นตอนที่ 1: ดึงส่วนประกอบของวันที่ (วัน, เดือน, ปี) ออกมา ไม่ว่าจะเป็น datetime object หรือ string
    if isinstance(date_data, datetime):
        parsed_day = date_data.day
        parsed_month = date_data.month
        parsed_year = date_data.year
    else:
        try:
            parts = str(date_data).split('/')
            if len(parts) == 3:
                parsed_day, parsed_month, parsed_year = map(int, parts)
            else:
                return None
        except (ValueError, TypeError):
            return None

    # ถ้าไม่สามารถแยกส่วนประกอบของวันที่ได้ (เช่น parsed_day ยังคงเป็น None)
    if parsed_day is None or parsed_month is None or parsed_year is None:
        return None

    # ขั้นตอนที่ 2: ตรวจสอบและแปลงปีพุทธศักราชเป็นคริสต์ศักราช
    if parsed_year > 2300:
        year_gregorian = parsed_year - 543
    else:
        year_gregorian = parsed_year # ถือว่าเป็นปีคริสต์ศักราชอยู่แล้ว

    # ขั้นตอนที่ 3: (Optional) ตรวจสอบความสมเหตุสมผลของปีคริสต์ศักราชที่ได้
    current_year = datetime.now().year
    if not (1900 <= year_gregorian <= current_year + 10):
        return None

    try:
        return date(year_gregorian, parsed_month, parsed_day)
    except ValueError:
        # กรณีวันที่ไม่ถูกต้อง เช่น 31 ก.พ. หรือ เดือนที่ไม่มีอยู่
        return None

@comhealth.route('/organizations/<int:orgid>/employees/addmany', methods=['GET', 'POST'])
@login_required
def add_many_employees(orgid):
    # TODO: All new customer needs to have their HN generated.
    """Add employees from Excel file.

    Note that the birthdate is in Thai year and in dd/mm/yyyy.
    The columns are title, first name, last name, dob, and gender
    A record with no first name and last name is skipped.
    :type orgid: int
    """
    org = ComHealthOrg.query.get(orgid)

    if request.method == 'POST':
        labno_included = request.form.get('labno_included')
        if 'file' not in request.files:
            flash('No file alert')
            return redirect(request.url)
        file = request.files['file']
        if file.filename == '':
            flash('No file selected')
            return redirect(request.url)

        messages = []  # สำหรับเก็บข้อความแจ้งเตือนทั้งหมด
        new_customer_count = 0
        updated_customer_count = 0
        skipped_row_count = 0

        if file and allowed_file(file.filename):
            df = read_excel(file, dtype='object')
            for idx, rec in df.iterrows():
                row_number = idx + 2  # แถวใน Excel (สมมติว่ามี Header)
                row_messages = []  # ข้อความสำหรับแถวปัจจุบัน

                try:
                    title, firstname, lastname, dob, gender, emp_id, department_name, division_name, unit, emptype_name, phone = rec
                except ValueError:
                    row_messages.append(f"แถวที่ {row_number}: จำนวนคอลัมน์ไม่ถูกต้อง (คาดว่ามี 11 คอลัมน์)")
                    messages.append({"type": "error", "message": "; ".join(row_messages)})
                    skipped_row_count += 1
                    continue

                if isna(firstname):
                    firstname = None
                if isna(lastname):
                    lastname = None
                if isna(firstname) and isna(lastname):
                    continue
                if isna(unit):
                    unit = None
                if isna(emp_id):
                    emp_id = None
                if isna(phone):
                    phone = None



                if not isna(department_name):
                    department = ComHealthDepartment.query.filter_by(parent_id=orgid, name=department_name).first()
                    if not department:
                        department = ComHealthDepartment(parent_id=orgid, name=department_name)
                        division = ComHealthDivision(parent=department, name=division_name)
                        db.session.add(department)
                        db.session.add(division)
                    else:
                        if not isna(division_name):
                            division = ComHealthDepartment.query.filter_by(parent=department,
                                                                           name=division_name).first()
                            if not division:
                                division = ComHealthDivision(parent_id=department.id, name=division_name)
                                db.session.add(division)
                        else:
                            division = None
                else:
                    department = None
                    division = None

                # emptype_name (ประเภทการจ้างงาน): ค้นหาเท่านั้น, แจ้งเตือนหากไม่พบ
                emptype = None
                if not isna(emptype_name) and str(emptype_name).strip():
                    emptype_name_str = str(emptype_name).strip()
                    emptype = ComHealthCustomerEmploymentType.query.filter_by(name=emptype_name_str).first()
                    if not emptype:
                        row_messages.append(f"ไม่พบประเภทการจ้างงาน '{emptype_name_str}' ในระบบ - จะไม่ถูกบันทึก")
                        # ไม่มีการ db.session.add(emptype) ที่นี่ตามคำขอ

                parsed_phone = None
                if not isna(phone):
                    parsed_phone = str(phone).strip()
                    if parsed_phone and not parsed_phone.startswith('0'):
                        parsed_phone = '0' + parsed_phone

                # dob (วันเกิด): แปลงและตรวจสอบรูปแบบ
                parsed_dob = convert_date(dob)
                if parsed_dob is None and not isna(dob):
                    row_messages.append(
                        f"วันเกิด '{dob}' มีรูปแบบไม่ถูกต้อง (คาดหวัง dd/mm/yyyy) - จะถูกตั้งค่าเป็นว่าง")

                parsed_gender = None
                if not isna(gender):
                    try:
                        parsed_gender = int(gender)
                    except ValueError:
                        row_messages.append(f"เพศ '{gender}' มีรูปแบบไม่ถูกต้อง (คาดหวังตัวเลข) - จะถูกตั้งค่าเป็นว่าง")


                customer_ = ComHealthCustomer.query.filter_by(firstname=firstname,
                                                              lastname=lastname,
                                                              org=org).first()

                if not customer_:
                    # สร้างผู้รับบริการใหม่
                    try:
                        new_customer = ComHealthCustomer(
                            title=title,
                            firstname=firstname,
                            lastname=lastname,
                            dob=parsed_dob,
                            org=org,
                            gender=parsed_gender,
                            emp_id=emp_id,
                            dept=department,
                            division=division,
                            unit=unit,
                            emptype=emptype,
                            phone=parsed_phone
                        )
                        db.session.add(new_customer)
                        db.session.commit()  # Commit ครั้งแรกเพื่อให้ได้ ID สำหรับ generate_hn
                        new_customer.generate_hn()  # สร้าง HN
                        db.session.add(new_customer)  # เพิ่มเข้า session อีกครั้งหลังจากแก้ไข HN
                        db.session.commit()
                        new_customer_count += 1
                        #row_messages.append(f"เพิ่มผู้รับบริการใหม่สำเร็จ")
                    except Exception as e:
                        db.session.rollback()  # หากเกิดข้อผิดพลาด ให้ Rollback การเปลี่ยนแปลง
                        row_messages.append(f"ไม่สามารถเพิ่มผู้รับบริการใหม่ได้: {e}")
                        skipped_row_count += 1
                else:
                    # อัปเดตผู้รับบริการที่มีอยู่
                    try:
                        print(parsed_phone)
                        customer_.title = title if title is not None else customer_.title
                        customer_.dob = parsed_dob if parsed_dob is not None else customer_.dob
                        customer_.gender = parsed_gender if parsed_gender is not None else customer_.gender
                        customer_.emp_id = emp_id if emp_id is not None else customer_.emp_id  # ใช้ emp_id ที่อ่านมาโดยไม่มีการตรวจสอบซ้ำซ้อน
                        customer_.dept = department if department is not None else customer_.dept
                        customer_.division = division if division is not None else customer_.division
                        customer_.unit = unit if unit is not None else customer_.unit
                        customer_.emptype = emptype if emptype is not None else customer_.emptype
                        customer_.phone = parsed_phone if parsed_phone is not None else customer_.phone
                        db.session.add(customer_)
                        db.session.commit()
                        updated_customer_count += 1
                        #row_messages.append(f"อัปเดตข้อมูลพนักงานที่มีอยู่สำเร็จ")
                    except Exception as e:
                        db.session.rollback()  # หากเกิดข้อผิดพลาด ให้ Rollback การเปลี่ยนแปลง
                        row_messages.append(f"ไม่สามารถอัปเดตข้อมูลผู้รับบริการได้: {e}")
                        skipped_row_count += 1

                # รวบรวมข้อความสำหรับแถวนี้
                if row_messages:
                    # กำหนด type ของ message หลักตามสถานะการประมวลผล
                    if any(msg_part in ";".join(row_messages) for msg_part in["ไม่สามารถบันทึก", "ไม่สามารถเพิ่ม", "ไม่สามารถอัปเดต"]):
                        msg_type = "error"
                    elif any(msg_part in ";".join(row_messages) for msg_part in["มีรูปแบบไม่ถูกต้อง", "ไม่พบประเภทการจ้างงาน", "จำนวนคอลัมน์ไม่ครบถ้วน"]):
                        msg_type = "warning"
                    elif "สร้าง" in ";".join(row_messages):
                        msg_type = "info"
                    else:
                        msg_type = "success"

                    messages.append({"type": msg_type, "message": f"แถวที่ {row_number}: {'; '.join(row_messages)}"})

                    # Flash ข้อความทั้งหมดหลังจากประมวลผลไฟล์เสร็จสิ้น
            for msg in messages:
                    flash(msg["message"], msg["type"])

            flash(f"--- สรุปผลการนำเข้าข้อมูล ---", 'info')
            flash(f"เพิ่มผู้รับบริการ: {new_customer_count} คน", 'success')
            flash(f"อัปเดตข้อมูลผู้รับบริการ: {updated_customer_count} คน", 'success')
            flash(f"ข้ามการประมวลผล: {skipped_row_count} แถว (โปรดดูรายละเอียดในข้อความแจ้งเตือนด้านบน)", 'warning')

            return render_template('comhealth/employee_upload.html', org=org)

    return render_template('comhealth/employee_upload.html', org=org)


@comhealth.route('/organizations/mudt/employees', methods=['GET', 'POST'])
@login_required
def search_employees():
    df = read_excel('app/static/data/mudt2019.xls')
    data = []
    for idx, rec in df.iterrows():
        item = {
            'id': idx,
            'no': rec[0],
            'firstname': rec.firstname,
            'lastname': rec.lastname,
            'dob': rec.dob
        }
        data.append(item)
    return render_template('comhealth/search_employees.html', employees=data, org=u'การเคหะแห่งชาติ')


@comhealth.route('/checkin/<int:record_id>/receipts', methods=['GET', 'POST'])
@login_required
def list_all_receipts(record_id):
    record = ComHealthRecord.query.get(record_id)
    return render_template('comhealth/receipts.html', record=record)


@comhealth.route('/checkin/records/<int:record_id>/receipts', methods=['POST', 'GET'])
@login_required
def create_receipt(record_id):
    if request.method == 'GET':
        record = ComHealthRecord.query.get(record_id)
        customer_age = record.customer.age.years if record.customer.age else 0

        ref_profile = ComHealthReferenceTestProfile.query. \
            filter(ComHealthReferenceTestProfile.profile. \
                   has(ComHealthTestProfile.age_min <= customer_age)).first()
        if ref_profile:
            ref_profile_test_ids = [ti.test.id for ti in ref_profile.profile.test_items]
        else:
            ref_profile_test_ids = []
        valid_receipts = [rcp for rcp in record.receipts if not rcp.cancelled]
        return render_template('comhealth/new_receipt.html', record=record,
                               valid_receipts=valid_receipts,
                               ref_profile=ref_profile,
                               ref_profile_test_ids=ref_profile_test_ids,
                               )
    if request.method == 'POST':
        record_id = request.form.get('record_id')
        record = ComHealthRecord.query.get(record_id)
        print_profile = request.form.get('print_profile', '')
        address = request.form.get('receipt_address', None)
        issued_for = request.form.get('issued_for', None)
        issuer = ComHealthCashier.query.filter_by(staff=current_user).first()
        reason_text = getattr(record.finance_contact, "reason", "") or ""
        if record.note:
            record.note = f"{record.note}:{reason_text}"
        else:
            # ถ้ายังไม่มี note เดิม ไม่ต้องขึ้นต้นด้วย :
            record.note = f"{reason_text}"

        if not issuer:
            issuer = ComHealthCashier(staff=current_user,
                                      position=current_user.personal_info.position)
            db.session.add(issuer)
            db.session.commit()

        # TODO: new receipt only includes unpaid tests
        receipt = ComHealthReceipt(
            created_datetime=arrow.now('Asia/Bangkok').datetime,
            record=record,
            print_profile_note=(True if print_profile == 'consolidated' else False),
            issued_at=session.get('receipt_venue', ''),
            issuer=issuer
        )
        if address:
            receipt.address = address
        if issued_for:
            receipt.issued_for = issued_for
        receipt.print_profile_note = True if print_profile else False
        receipt.print_profile_how = print_profile

        all_tests = record.get_all_tests()
        for test_item in record.ordered_tests:
            if test_item.test in all_tests:
                continue
            if test_item.profile and print_profile == '':
                continue
            visible = test_item.test.code + '_visible'
            billed = test_item.test.code + '_billed'
            reimbursable = test_item.test.code + '_reimbursable'
            billed = True if request.form.getlist(billed) else False
            visible = True if request.form.getlist(visible) else False
            reimbursable = True if request.form.getlist(reimbursable) else False
            invoice = ComHealthInvoice(test_item=test_item,
                                       receipt=receipt,
                                       billed=billed,
                                       reimbursable=reimbursable,
                                       visible=visible)
            db.session.add(invoice)
        if receipt.invoices:
            issued_at = arrow.now('Asia/Bangkok')
            receipt_code = ComHealthReceiptID.get_number('MTH', db, date=issued_at.date())
            receipt.code = receipt_code.number
            receipt_code.count += 1
            receipt_code.updated_datetime = issued_at.datetime
            receipt.created_datetime = issued_at.datetime
            record.finance_contact = None
            db.session.add(record)
            db.session.add(receipt)
            db.session.add(receipt_code)
            db.session.commit()
        return redirect(url_for('comhealth.list_all_receipts', record_id=record.id))


@comhealth.route('/checkin/records/<int:record_id>/receipts/preview', methods=['POST'])
@login_required
def preview_new_receipt(record_id):
    record = ComHealthRecord.query.get_or_404(record_id)
    print_profile = request.form.get('print_profile', '')
    if print_profile not in ('', 'individual', 'consolidated'):
        return 'รูปแบบรายการตรวจไม่ถูกต้อง', 400
    issued_tests = record.get_all_tests()
    invoices = []
    for item in record.ordered_tests:
        if not item.test or item.test in issued_tests or (item.profile and not print_profile):
            continue
        code = item.test.code
        invoices.append(SimpleNamespace(test_item=item,
            billed=bool(request.form.getlist(code + '_billed')),
            visible=bool(request.form.getlist(code + '_visible')),
            reimbursable=bool(request.form.getlist(code + '_reimbursable'))))
    personal_info = getattr(current_user, 'personal_info', None)
    staff = SimpleNamespace(fullname=escape(getattr(current_user, 'fullname', None) or '#รอข้อมูล#'),
                            personal_info=SimpleNamespace(position=escape(str(getattr(personal_info, 'position', None) or '#รอข้อมูล#'))))
    receipt = SimpleNamespace(code='#รอข้อมูล#', created_datetime=None, copy_number=1,
        issued_for=escape(request.form.get('issued_for', '').strip()) or None,
        address=escape(request.form.get('receipt_address', '').strip() or '#รอข้อมูล#'),
        issued_at='', record=record, print_profile_note=bool(print_profile),
        print_profile_how=print_profile, invoices=invoices, payment_method=None,
        card_number=None, issuer=SimpleNamespace(staff=staff))
    response = send_file(generate_receipt_pdf(receipt, draft=True), mimetype='application/pdf',
                         download_name='receipt-preview.pdf', as_attachment=False)
    response.headers['Cache-Control'] = 'no-store'
    return response


@comhealth.route('/checkin/receipts/cancel/confirm/<int:receipt_id>', methods=['GET', 'POST'])
@login_required
def confirm_cancel_receipt(receipt_id):
    receipt = ComHealthReceipt.query.get(receipt_id)
    if not receipt.cancelled:
        return render_template('/comhealth/confirm_cancel_receipt.html', receipt=receipt)


@comhealth.route('/checkin/receipts/cancel/<int:receipt_id>', methods=['POST'])
@login_required
def cancel_receipt(receipt_id):
    receipt = ComHealthReceipt.query.get(receipt_id)
    if receipt.pdf_file:
        buffer = generate_receipt_pdf(receipt, sign=True, cancel=True)
        try:
            sign_pdf = e_sign(buffer, request.form.get('password'),
                              include_image=False,
                              sig_field_name='cancel', message=f'ยกเลิก {receipt.code}')
        except (ValueError, AttributeError) as e:
            raise e
            flash("ไม่สามารถลงนามดิจิทัลได้ โปรดตรวจสอบรหัสผ่าน", "danger")
        else:
            receipt.pdf_file = sign_pdf.read()
            sign_pdf.seek(0)
            receipt.cancelled = True
            receipt.cancel_comment = request.form.get('comment')
    else:
        receipt.cancelled = True
        receipt.cancel_comment = request.form.get('comment')
    db.session.add(receipt)
    db.session.commit()
    return redirect(url_for('comhealth.list_all_receipts',
                            record_id=receipt.record.id))


@comhealth.route('/checkin/receipts/pay/<int:receipt_id>', methods=['POST'])
@login_required
def pay_receipt(receipt_id):
    pay_method = request.form.get('pay_method')
    if pay_method == 'card':
        card_number = request.form.get('card_number').replace(' ', '')
    paid_amount = request.form.get('totalcost_pay', 0.0)
    receipt = ComHealthReceipt.query.get(receipt_id)
    #print(receipt.paid)
    if not receipt.paid:
        receipt.paid = True
        receipt.payment_method = pay_method
        if pay_method == 'card':
            receipt.card_number = card_number
            receipt.paid_amount = paid_amount
        if pay_method == 'cash':
            receipt.paid_amount = paid_amount
        if pay_method == 'QR':
            receipt.paid_amount = paid_amount
        db.session.add(receipt)
        db.session.commit()
    return redirect(url_for('comhealth.show_receipt_detail',
                            receipt_id=receipt_id))


@comhealth.route('receipt/<int:receipt_id>/password/enter', methods=['GET', 'POST'])
@login_required
def enter_password_for_sign_digital(receipt_id):
    form = PasswordOfSignDigitalForm()
    return render_template('comhealth/password_modal.html', form=form, receipt_id=receipt_id)


def send_mail(
        recp, title, message, attached_file=None, filename=None, html=None,
        inline_images=None):
    message = Message(subject=title, body=message, recipients=recp)
    if html:
        message.html = html
    for image in inline_images or []:
        message.attach(
            filename=image['filename'],
            content_type=image['content_type'],
            data=image['data'],
            disposition='inline',
            headers=[('Content-ID', '<{}>'.format(image['content_id']))],
        )
    if attached_file:
        message.attach(filename=filename, data=attached_file, content_type='application/pdf')
    mail.send(message)


@comhealth.route('receipt/<int:receipt_id>/email-modal', methods=['GET', 'POST'])
@login_required
def send_email_modal(receipt_id):
    form = SendMailToCustomerForm()
    return render_template('comhealth/email_modal.html', form=form, receipt_id=receipt_id)


@comhealth.route('receipt/<int:receipt_id>/email/send/', methods=['POST'])
@login_required
def send_email_to_customer(receipt_id):
    form = SendMailToCustomerForm()
    receipt_detail = ComHealthReceipt.query.get(receipt_id)
    title = u'ใบเสร็จรับเงินคณะเทคนิคการแพทย์ มหาวิทยาลัยมหิดล'
    message = u'เรียนท่านผู้รับบริการ ตามที่ท่านได้ทำการชำระค่าบริการยังคณะเทคนิคการแพทย์ ม.มหิดล' \
              u'ท่านสามารถดาวน์โหลดใบเสร็จรับเงินตามลิงค์ที่แนบมาพร้อมนี้\n\n ขอแนบใบเสร็จเลขที่ {}' \
        .format(receipt_detail.code)
    message += u'\n\n======================================================'
    message += u'\nอีเมลนี้ส่งโดยระบบอัตโนมัติ กรุณาอย่าตอบกลับ ' \
               u'หากมีข้อสงสัยโปรดติดต่อกลับเจ้าหน้าที่ผู้และโครงการฯ ติดต่องานการเงิน mumtfinance@gmail.com, ติดต่อโครงการประเมินคุณภาพ eqamtmu@gmail.com'
    message += u'\nThis email was sent by an automated system. Please do not reply. If you have any questions, please contact the financial unit: mumtfinance@gmail.com, contact the quality assessment project: eqamtmu@gmail.com at Faculty of Medical Technology Mahidol University.'
    send_mail([form.email.data], title, message, receipt_detail.pdf_file, f'{receipt_detail.code}.pdf')
    flash(u'ส่งข้อมูลสำเร็จ.', 'success')
    return redirect(url_for('comhealth.show_receipt_detail', receipt_id=receipt_id, form=form))


@comhealth.route('/checkin/receipts/<int:receipt_id>', methods=['GET', 'POST'])
@login_required
def show_receipt_detail(receipt_id):
    receipt = ComHealthReceipt.query.get(receipt_id)
    action = request.args.get('action', None)
    if action == 'pay':
        receipt.paid = True
        db.session.add(receipt)
        db.session.commit()

    total_cost = sum([t.test_item.price for t in receipt.invoices if t.billed])
    total_cost_float = float(total_cost)
    total_special_cost = sum([t.test_item.price for t in receipt.invoices
                              if t.billed and t.test_item.group])

    total_special_cost_reimbursable = sum([t.test_item.price for t in receipt.invoices
                                           if t.billed and t.reimbursable and t.test_item.group])

    total_profile_cost = sum([t.test_item.price for t in receipt.invoices
                              if t.billed and t.test_item.profile])

    total_profile_cost_reimbursable = sum([t.test_item.price for t in receipt.invoices
                                           if t.billed and t.reimbursable and t.test_item.profile])
    profile_quote = 0
    for s in receipt.invoices:
        try:
            if s.test_item.profile.quote > 0:
                profile_quote = s.test_item.profile.quote
                break
        except:
            profile_quote = 0

    if profile_quote > 0 and receipt.print_profile_how == 'consolidated':
        total_profile_cost_reimbursable = profile_quote
        total_cost = total_profile_cost_reimbursable + total_special_cost
        total_cost_float = float(total_cost)
    if profile_quote == 0 and receipt.print_profile_how == 'consolidated':
        total_profile_cost_reimbursable = total_profile_cost

    total_profile_cost_not_reimbursable = total_profile_cost - total_profile_cost_reimbursable
    total_special_cost_not_reimbursable = total_special_cost - total_special_cost_reimbursable

    total_cost_thai = bahttext(total_cost)

    visible_special_tests = [t for t in receipt.invoices if t.visible and t.test_item.group]
    visible_profile_tests = [t for t in receipt.invoices if t.visible and t.test_item.profile]

    return render_template('comhealth/receipt_detail.html',
                           receipt=receipt,
                           total_cost=total_cost,
                           total_cost_float=total_cost_float,
                           total_profile_cost=total_profile_cost,
                           total_profile_cost_reimbursable=total_profile_cost_reimbursable,
                           total_profile_cost_not_reimbursable=total_profile_cost_not_reimbursable,
                           total_special_cost=total_special_cost,
                           total_cost_thai=total_cost_thai,
                           total_special_cost_not_reimbursable=total_special_cost_not_reimbursable,
                           total_special_cost_reimbursable=total_special_cost_reimbursable,
                           visible_special_tests=visible_special_tests,
                           visible_profile_tests=visible_profile_tests)


sarabun_font = TTFont('Sarabun', 'app/static/fonts/THSarabunNew.ttf')
pdfmetrics.registerFont(sarabun_font)
style_sheet = getSampleStyleSheet()
style_sheet.add(ParagraphStyle(name='ThaiStyle', fontName='Sarabun'))
style_sheet.add(ParagraphStyle(name='ThaiStyleNumber', fontName='Sarabun', alignment=TA_RIGHT))
style_sheet.add(ParagraphStyle(name='ThaiStyleCenter', fontName='Sarabun', alignment=TA_CENTER))


def _profile_consolidated_is_reimbursable(receipt):
    profile_invoices = [t for t in receipt.invoices if t.billed and t.test_item.profile]
    return bool(profile_invoices) and all(t.reimbursable for t in profile_invoices)


def generate_receipt_pdf(receipt, sign=False, cancel=False, draft=False):
    logo = Image('app/static/img/logo-MU_black-white-2-1.png', 60, 60)

    digi_name = Paragraph(
        '<font size=12>&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;(ลายมือชื่อดิจิทัล/Digital Signature)<br/></font>',
        style=style_sheet['ThaiStyle']) if sign else ""

    buffer = BytesIO()

    receipt_number = receipt.code
    data = []
    affiliation = '''<para align=center><font size=10>
            คณะเทคนิคการแพทย์ มหาวิทยาลัยมหิดล<br/>
            FACULTY OF MEDICAL TECHNOLOGY, MAHIDOL UNIVERSITY
            </font></para>
            '''
    address = '''<br/><br/><font size=11>
            999 ถ.พุทธมณฑลสาย 4 ต.ศาลายา<br/>
            อ.พุทธมณฑล จ.นครปฐม 73170<br/>
            999 Phutthamonthon 4 Road<br/>
            Salaya, Nakhon Pathom 73170<br/>
            เลขประจำตัวผู้เสียภาษี / Tax ID Number<br/>
            0994000158378
            </font>
            '''

    receipt_info = '''<br/><br/><font size=10>
            เลขที่/No. {receipt_number}<br/>
            วันที่/Date {issued_date}
            </font>
            '''
    issued_date = '#รอข้อมูล#' if draft else arrow.get(receipt.created_datetime.astimezone(bangkok)).format(fmt='DD MMMM YYYY', locale='th-th')
    receipt_info_ori = receipt_info.format(receipt_number=receipt_number,
                                           issued_date=issued_date,
                                           )

    header_content_ori = [[Paragraph(address, style=style_sheet['ThaiStyle']),
                           [logo, Paragraph(affiliation, style=style_sheet['ThaiStyle'])],
                           [],
                           Paragraph(receipt_info_ori, style=style_sheet['ThaiStyle'])]]

    header_styles = TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
    ])

    header_ori = Table(header_content_ori, colWidths=[150, 200, 50, 100])

    header_ori.hAlign = 'CENTER'
    header_ori.setStyle(header_styles)

    origin_or_copy = ''
    if draft:
        origin_or_copy = Paragraph('<para align=center><font size=18>ตัวอย่าง ไม่ใช่ใบเสร็จรับเงิน<br/><br/></font></para>', style=style_sheet['ThaiStyle'])
    elif receipt.copy_number == 1:
        origin_or_copy = Paragraph('<para align=center><font size=20>ต้นฉบับ(Original)<br/><br/></font></para>',
                               style=style_sheet['ThaiStyle'])
    else:
        origin_or_copy = Paragraph('<para align=center><font size=20>สำเนา(Copy)<br/><br/></font></para>',
                                   style=style_sheet['ThaiStyle'])
    if cancel:
        origin_or_copy = Paragraph('<para align=center><font size=20>ยกเลิก(Cancel)<br/><br/></font></para>',
                                   style=style_sheet['ThaiStyle'])
    customer_br = ''
    if receipt.issued_for:
        customer_name = '''
        <para><font size=12>
        ได้รับเงินจาก / RECEIVED FROM {issued_for}<br/>
        ที่อยู่ / ADDRESS {address}
        </font></para>
        '''.format(
            issued_for=receipt.issued_for,
            address=receipt.address
        )
    else:
        customer_br = '<br/>'
        customer_name = '''<para><font size=12><br/>
        ได้รับเงินจาก / RECEIVED FROM {customer_name}
        </font></para>
        '''.format(customer_name=receipt.record.customer.fullname,
                   )
    customer_labno = '''
    <para align=right><font size=11>{customer_br}
    หมายเลขรายการ / NUMBER {customer_labno}
    </font></para>
    '''.format(customer_labno=receipt.record.labno,
               venue=receipt.issued_at,customer_br=customer_br)
    customer = Table([[Paragraph(customer_name, style=style_sheet['ThaiStyle']),
                       Paragraph(customer_labno, style=style_sheet['ThaiStyle'])]],
                     colWidths=[360, 140]
                     )
    customer.setStyle(TableStyle([('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                                ('VALIGN', (0, 0), (-1, -1), 'TOP')]))

    w, h = customer.wrap(500, 100)
    top_margin = 180 + (h * 0.5)

    doc = SimpleDocTemplate(
        buffer,
        rightMargin=10,
        leftMargin=10,
        topMargin=top_margin,
        bottomMargin=10,
    )

    items = [[Paragraph('<font size=10>ลำดับ / No.</font>', style=style_sheet['ThaiStyleCenter']),
              Paragraph('<font size=10>รายการ / Description</font>', style=style_sheet['ThaiStyleCenter']),
              Paragraph('<font size=10>เบิกได้ (บาท)*<br/>Reimbursable (BAHT)</font>',
                        style=style_sheet['ThaiStyleCenter']),
              Paragraph('<font size=10>เบิกไม่ได้ (บาท)*<br/>Non-reimbursable (BAHT)</font>',
                        style=style_sheet['ThaiStyleCenter']),
              Paragraph('<font size=10>รวม / Total</font>', style=style_sheet['ThaiStyleCenter']),
              ]]
    total = 0
    number_test = 0
    total_profile_price = 0
    total_special_price = 0
    consolidated_profile_is_reimbursable = _profile_consolidated_is_reimbursable(receipt)
    if receipt.print_profile_note:
        profile_tests = [t for t in receipt.record.ordered_tests if t.profile]
        if profile_tests:
            if receipt.print_profile_how == 'consolidated':
                number_test += 1
                profile_price = profile_tests[0].profile.quote
                if profile_price > 0:
                    item = [Paragraph('<font size=12>{}</font>'.format(number_test), style=style_sheet['ThaiStyleCenter']),
                            Paragraph('<font size=12>การตรวจสุขภาพทางห้องปฏิบัติการ / Laboratory Tests</font>',
                                      style=style_sheet['ThaiStyle']),
                            Paragraph('<font size=12>-</font>', style=style_sheet['ThaiStyleCenter']),
                            Paragraph('<font size=12>{:,.2f}</font>'.format(profile_price),
                                      style=style_sheet['ThaiStyleNumber']),
                            Paragraph('<font size=12>{:,.2f}</font>'.format(profile_price),
                                      style=style_sheet['ThaiStyleNumber']),
                            ]
                    if consolidated_profile_is_reimbursable:
                        item[2], item[3] = item[3], item[2]
                    items.append(item)
                    total_special_price += profile_price
                    if consolidated_profile_is_reimbursable:
                        total_profile_price += profile_price
                        total_special_price -= profile_price
                    total += profile_price
                else:
                    for t in receipt.record.ordered_tests:
                        if t.profile:
                            total_special_price += t.price
                            total += t.price
                    item = [Paragraph('<font size=12>{}</font>'.format(number_test),
                                      style=style_sheet['ThaiStyleCenter']),
                            Paragraph('<font size=12>การตรวจสุขภาพทางห้องปฏิบัติการ / Laboratory Tests</font>',
                                      style=style_sheet['ThaiStyle']),
                            Paragraph('<font size=12>-</font>', style=style_sheet['ThaiStyleCenter']),
                            Paragraph('<font size=12>{:,.2f}</font>'.format(total_special_price),
                                      style=style_sheet['ThaiStyleNumber']),
                            Paragraph('<font size=12>{:,.2f}</font>'.format(total_special_price),
                                      style=style_sheet['ThaiStyleNumber']),
                            ]
                    if consolidated_profile_is_reimbursable:
                        item[2], item[3] = item[3], item[2]
                    items.append(item)
                    if consolidated_profile_is_reimbursable:
                        total_profile_price += total_special_price
                        total_special_price = 0
    for t in receipt.invoices:
        if t.visible:
            if t.billed:
                if t.test_item.profile and receipt.print_profile_how == 'consolidated':
                    continue
                if t.test_item.price is None:
                    price = t.test_item.test.default_price
                else:
                    price = t.test_item.price
                if price == 0:
                    continue
                total += price
                number_test += 1
                item = [Paragraph('<font size=12>{}</font>'.format(number_test), style=style_sheet['ThaiStyleCenter']),
                        Paragraph('<font size=12>{} ({})</font>'
                                  .format(t.test_item.test.name,
                                          t.test_item.test.gov_code or '-'),
                                  style=style_sheet['ThaiStyle'])
                        ]
                if t.reimbursable:
                    total_profile_price += price
                    item.append(
                        Paragraph('<font size=12>{:,.2f}</font>'.format(price), style=style_sheet['ThaiStyleNumber']))
                    item.append(Paragraph('<font size=12>-</font>', style=style_sheet['ThaiStyleCenter']))
                    item.append(
                        Paragraph('<font size=12>{:,.2f}</font>'.format(price), style=style_sheet['ThaiStyleNumber']))
                else:
                    total_special_price += price
                    item.append(Paragraph('<font size=12>-</font>', style=style_sheet['ThaiStyleCenter']))
                    item.append(
                        Paragraph('<font size=12>{:,.2f}</font>'.format(price), style=style_sheet['ThaiStyleNumber']))
                    item.append(
                        Paragraph('<font size=12>{:,.2f}</font>'.format(price), style=style_sheet['ThaiStyleNumber']))
                items.append(item)

    total_thai = bahttext(total)
    total_text = "รวมเงินทั้งสิ้น {}".format(total_thai)

    summary_rows = [
        [
            Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
            Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
            Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
            Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
            Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
        ],
        [
            Paragraph('<font size=12>{}</font>'.format(total_text), style=style_sheet['ThaiStyle']),
            Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
            Paragraph('<font size=12>{:,.2f}</font>'.format(total_profile_price), style=style_sheet['ThaiStyleNumber']),
            Paragraph('<font size=12>{:,.2f}</font>'.format(total_special_price), style=style_sheet['ThaiStyleNumber']),
            Paragraph('<font size=12>{:,.2f}</font>'.format(total), style=style_sheet['ThaiStyleNumber'])
        ]
    ]
    #table style หน้าสุดท้าย
    table_style = TableStyle([
        ('BOX', (0, 0), (-1, 0), 0.25, colors.black),
        ('BOX', (0, -1), (-1, -1), 0.25, colors.black),
        ('BOX', (0, 0), (0, -1), 0.25, colors.black),
        ('BOX', (1, 0), (1, -1), 0.25, colors.black),
        ('BOX', (2, 0), (2, -1), 0.25, colors.black),
        ('BOX', (3, 0), (3, -1), 0.25, colors.black),
        ('BOX', (4, 0), (4, -1), 0.25, colors.black),
        ('BOX', (0, 0), (4, 32), 0.25, colors.black),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 10),
        ('BOTTOMPADDING', (0, -1), (-1, -1), 10),
        ('BOTTOMPADDING', (0, -2), (-1, -2), 10),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('SPAN', (0, -1), (1, -1)),
    ])
    # table style หน้าอื่นๆ
    table_style2 = TableStyle([
        ('BOX', (0, 0), (-1, 0), 0.25, colors.black),
        ('BOX', (0, 0), (0, -1), 0.25, colors.black),
        ('BOX', (1, 0), (1, -1), 0.25, colors.black),
        ('BOX', (2, 0), (2, -1), 0.25, colors.black),
        ('BOX', (3, 0), (3, -1), 0.25, colors.black),
        ('BOX', (4, 0), (4, -1), 0.25, colors.black),
        ('BOX', (0, 0), (4, 32), 0.25, colors.black),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 10),
        ('BOTTOMPADDING', (0, -1), (-1, -1), 10),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ])

    MAX_ROWS_PER_PAGE = 24  # รวม header
    COL_WIDTHS = [40, 258, 70, 70, 70]

    item_tables = []

    header_row = items[0]
    data_rows = items[1:]
    total_rows = len(data_rows)

    for i in range(0, total_rows, MAX_ROWS_PER_PAGE - 1):

        if len(data_rows) < (MAX_ROWS_PER_PAGE - 1):
            empty_row = [
                Paragraph('<font size=12>&nbsp;</font>', style=style_sheet['ThaiStyle']),
                Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
                Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
                Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
                Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
            ]
            for _ in range((MAX_ROWS_PER_PAGE - 1) - len(data_rows)):
                data_rows.append(empty_row)

        page_data = data_rows[i:i + (MAX_ROWS_PER_PAGE - 1)]
        page_items = [header_row] + page_data

        # เช็คว่าหน้านี้เป็นหน้าสุดท้ายหรือไม่
        is_last_page = (i + (MAX_ROWS_PER_PAGE - 1) >= total_rows)

        if is_last_page:
            page_items += summary_rows

        table = Table(page_items, colWidths=COL_WIDTHS, repeatRows=1)
        table.setStyle(table_style if is_last_page else table_style2)

        item_tables.append(KeepTogether(table))

        if not is_last_page:
            item_tables.append(PageBreak())

    if draft:
        payment_info = Paragraph('<font size=11>ชำระเงินด้วย / PAYMENT METHOD #รอข้อมูล#</font>', style=style_sheet['ThaiStyle'])
    elif receipt.payment_method == 'cash':
        payment_info = Paragraph('<font size=14>ชำระเงินด้วย / PAYMENT METHOD เงินสด / CASH</font>',
                                 style=style_sheet['ThaiStyle'])
    elif receipt.payment_method == 'QR':
        payment_info = Paragraph('<font size=14>ชำระเงินด้วย / PAYMENT METHOD QR / QR</font>',
                                 style=style_sheet['ThaiStyle'])
    elif receipt.payment_method == 'card':
        payment_info = Paragraph(
            '<font size=14>ชำระเงินด้วย / PAYMENT METHOD บัตรเครดิต / CREDIT CARD หมายเลข / NUMBER {}-****-****-{}</font>'.format(
                receipt.card_number[:4], receipt.card_number[-4:]),
            style=style_sheet['ThaiStyle'])
    else:
        payment_info = Paragraph('<font size=11>ยังไม่ชำระเงิน / UNPAID</font>', style=style_sheet['ThaiStyle'])

    total_content = []
    total_content.append([
        payment_info,
        Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
        Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
    ])

    total_table = Table(total_content, colWidths=[300, 150, 50])

    sign_text = Paragraph(
        '<br/><font size=12>ผู้รับเงิน / Received by &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; {}<br/></font>'.format(
            receipt.issuer.staff.fullname),
        style=style_sheet['ThaiStyle'])

    receive = [[sign_text,
                Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle']),
                Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
    receive_officer = Table(receive, colWidths=[0, 80, 20])
    personal_info = [[digi_name,
                      Paragraph('<font size=12>&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;</font>',
                                style=style_sheet['ThaiStyle'])]]
    issuer_personal_info = Table(personal_info, colWidths=[0, 30, 20])

    position = Paragraph(
        '<font size=12>ตำแหน่ง / Position &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; {}</font>'.format(
            receipt.issuer.staff.personal_info.position),
        style=style_sheet['ThaiStyle'])
    position_info = [[position,
                      Paragraph('<font size=12></font>', style=style_sheet['ThaiStyle'])]]
    issuer_position = Table(position_info, colWidths=[0, 80, 20])

    def all_page_setup(canvas, doc):
        canvas.saveState()

        # Head
        header = header_ori
        w, h = header.wrap(doc.width, doc.topMargin)
        header.drawOn(canvas, doc.leftMargin + 28, doc.height + doc.topMargin - h)

        isoriginal = origin_or_copy
        w, h = isoriginal.wrap(doc.width, doc.topMargin)
        isoriginal.drawOn(canvas, doc.leftMargin + 200, doc.height + doc.topMargin - h * 4.5)

        subheader1 = Paragraph('<para align=center><font size=16>ใบเสร็จรับเงิน / RECEIPT<br/><br/></font></para>',
                               style=style_sheet['ThaiStyle'])
        w, h = subheader1.wrap(doc.width, doc.topMargin)
        subheader1.drawOn(canvas, doc.leftMargin, doc.height + doc.topMargin - h * 5)

        subheader2 = customer
        w, h = subheader2.wrap(doc.width, doc.topMargin)
        subheader2.drawOn(canvas, doc.leftMargin + 28, doc.height + doc.topMargin - h - 120)

        logo_image = ImageReader('app/static/img/mu-watermark.png')
        canvas.drawImage(logo_image, 140, 265, mask='auto')

        # --- Footer content ---
        footer_y = 20  # Y position for footer content
        current_y = footer_y

        footer_notice = Paragraph(
            '<para align="center">'
            'สิทธิตามระเบียบกระทรวงการคลัง / Reimbursement is in accordance with the regulation of the Ministry of Finance.'
            '<br/>เอกสารนี้จัดทำด้วยวิธีการทางอิเล็กทรอนิกส์'
            '</para>',
            style=style_sheet['ThaiStyle']
        )
        w, h = footer_notice.wrap(doc.width, doc.bottomMargin)
        footer_notice.drawOn(canvas, doc.leftMargin, current_y)
        current_y += h + 1  # เพิ่มระยะห่างแนวตั้งเล็กน้อย

        footer_qr = Paragraph(
            'สามารถสแกน QR Code ตรวจสอบสถานะใบเสร็จรับเงินได้ที่ '
            '<img src="app/static/img/receipt_comhealth_checking.jpg" width="30" height="30" />',
            style=style_sheet['ThaiStyle']
        )
        if not draft:
            w, h = footer_qr.wrap(doc.width, doc.bottomMargin)
            footer_qr.drawOn(canvas, doc.leftMargin + 32 , current_y)
            current_y += h + 1

        footer_time = Paragraph(
            'Time {} น.'.format('#รอข้อมูล#' if draft else receipt.created_datetime.astimezone(bangkok).strftime('%H:%M:%S')),
            style=style_sheet['ThaiStyle']
        )
        w, h = footer_time.wrap(doc.width, doc.bottomMargin)
        footer_time.drawOn(canvas, doc.leftMargin + 32, current_y)
        current_y += h + 1

        footer_docno = Paragraph(
            'เลขที่กำกับเอกสาร<br/>Regulatory Document No. {}'.format(receipt.code),
            style=style_sheet['ThaiStyle']
        )
        w, h = footer_docno.wrap(doc.width, doc.bottomMargin)
        footer_docno.drawOn(canvas, doc.leftMargin + 32, current_y)

        canvas.restoreState()

    data.extend(item_tables)
    data.append(KeepTogether(Spacer(1, 6)))
    data.append(KeepTogether(total_table))
    data.append(KeepTogether(receive_officer))
    data.append(KeepTogether(issuer_personal_info))
    data.append(KeepTogether(issuer_position))

    doc.build(data, onLaterPages=all_page_setup, onFirstPage=all_page_setup, canvasmaker=PageNumCanvas)
    buffer.seek(0)
    return buffer

class PageNumCanvas(canvas.Canvas):
    """
    http://code.activestate.com/recipes/546511-page-x-of-y-with-reportlab/
    http://code.activestate.com/recipes/576832/
    """

    # ----------------------------------------------------------------------
    def __init__(self, *args, **kwargs):
        """Constructor"""
        canvas.Canvas.__init__(self, *args, **kwargs)
        self.pages = []

    # ----------------------------------------------------------------------
    def showPage(self):
        """
        On a page break, add information to the list
        """
        self.pages.append(dict(self.__dict__))
        self._startPage()

    # ----------------------------------------------------------------------
    def save(self):
        """
        Add the page number to each page (page x of y)
        """
        page_count = len(self.pages)

        for page in self.pages:
            self.__dict__.update(page)
            self.draw_page_number(page_count)
            canvas.Canvas.showPage(self)

        canvas.Canvas.save(self)

    # ----------------------------------------------------------------------
    def draw_page_number(self, page_count):
        """
        Add the page number
        """
        page = "%s/%s" % (self._pageNumber, page_count)
        self.setFont("Sarabun", 12)
        self.drawRightString(195 * mm, 290 * mm, page)


@comhealth.route('/receipts/pdf/<int:receipt_id>/download')
@login_required
def download_receipt_pdf(receipt_id):
    if request.method == 'GET':
        receipt = ComHealthReceipt.query.get(receipt_id)
        if  receipt.pdf_file:
            receipt.copy_number += 1
            db.session.add(receipt)
            db.session.commit()
            return send_file(BytesIO(receipt.pdf_file), download_name=f'{receipt.code}.pdf', as_attachment=True)
        buffer = generate_receipt_pdf(receipt)
        return send_file(buffer, download_name=f'{receipt.code}.pdf', as_attachment=True)

@comhealth.route('/checkin/receipts/show_pdf/<int:receipt_id>', methods=['GET', 'POST'])
def show_receipt_pdf(receipt_id):
    receipt = ComHealthReceipt.query.get(receipt_id)
    return render_template('comhealth/preview_receipt_detail.html',
                           receipt=receipt)

@comhealth.route('/api/receipts/preview_pdf/<int:receipt_id>')
@login_required
def preview_pdf(receipt_id):
    receipt = ComHealthReceipt.query.get(receipt_id)
    if receipt.pdf_file:
        return send_file(BytesIO(receipt.pdf_file), download_name=f'{receipt.code}.pdf', as_attachment=True)
    buffer = generate_receipt_pdf(receipt)
    return send_file(buffer, download_name=f'{receipt.code}.pdf', as_attachment=True)

@comhealth.route('/receipts/pdf/<int:receipt_id>', methods=['POST', 'GET'])
@login_required
def export_receipt_pdf(receipt_id):
    if request.method == 'GET':
        receipt = ComHealthReceipt.query.get(receipt_id)
        download_url = url_for('comhealth.download_receipt_pdf',receipt_id=receipt_id)
        enter_password_url = url_for('comhealth.enter_password_for_sign_digital', receipt_id=receipt_id)
        if receipt.copy_number == 1:
            template = f'''
                        <button class="button is-primary" 
                        hx-get={enter_password_url}>
                        <span class="icon">
                        <i class="fas fa-download"></i>
                        </span>
                        <span>ขอสำเนา</span>
                        </button>
                        '''
            resp = make_response(template)
            resp.headers['HX-Trigger'] = json.dumps({'downloadReceiptEvent': download_url})
            return resp
        else:
            template = f'''
            <button class="button is-primary" 
            hx-get={download_url}>
            <span class="icon">
            <i class="fas fa-download"></i>
            </span>
            <span>Download Copy</span>
            </button>
            '''
            resp = make_response(template)
            resp.headers['HX-Trigger'] = json.dumps({'downloadReceiptEvent': download_url})
            return resp
    elif request.method == 'POST':
        password = request.form.get('password')
        receipt = ComHealthReceipt.query.get(receipt_id)
        if receipt.pdf_file is None:
            buffer = generate_receipt_pdf(receipt, sign=True)
            try:
                sign_pdf = e_sign(buffer, password, include_image=False, sig_field_name='original')
            except (ValueError, AttributeError):
                flash("ไม่สามารถลงนามดิจิทัลได้ โปรดตรวจสอบรหัสผ่าน", "danger")
            else:
                receipt.pdf_file = sign_pdf.read()
                sign_pdf.seek(0)
                db.session.add(receipt)
                db.session.commit()
        else:
            buffer = generate_receipt_pdf(receipt, sign=True)
            try:
                sign_pdf = e_sign(buffer, password,
                                  include_image=False,
                                  sig_field_name='copy')
            except (ValueError, AttributeError):
                flash("ไม่สามารถลงนามดิจิทัลได้ โปรดตรวจสอบรหัสผ่าน", "danger")
            else:
                receipt.pdf_file = sign_pdf.read()
                receipt.copy_number += 1
                sign_pdf.seek(0)
                db.session.add(receipt)
                db.session.commit()
        response = make_response()
        response.headers['HX-Refresh'] = 'true'
        return response


class CustomerEmploymentTypeUploadView(BaseView):
    @expose('/')
    def index(self):
        return self.render('comhealth/employment_type_upload.html')

    @expose('/upload', methods=('POST', 'GET'))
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
                for idx, row in df.iterrows():
                    rec = ComHealthCustomerEmploymentType.query \
                        .filter_by(emptype_id=row[0]).first()
                    if rec:
                        if not isna(row[1]):
                            rec.name = row[1]
                            db.session.add(rec)
                    else:
                        if not isna(row[1]) and not isna(row[0]):
                            rec = ComHealthCustomerEmploymentType(emptype_id=row[0], name=row[1])
                            db.session.add(rec)
                db.session.commit()
        return request.method


@comhealth.route('/services/<int:service_id>/all-tests')
@login_required
def list_all_tests(service_id):
    service = ComHealthService.query.get(service_id)
    return render_template('/comhealth/all_tests.html', service=service)


@comhealth.route('/health-record/kiosk', methods=['GET', 'POST'])
@login_required
def employee_kiosk_mode():
    if request.method == 'POST':
        labno = request.form['labno']
        record = ComHealthRecord.query.filter_by(labno=labno).first()
        if record:
            return redirect(url_for('comhealth.show_employee_info',
                                    custid=record.customer.id, kiosk_mode='yes'))
        else:
            flash(u'ไม่พบหมายเลขบริการ กรุณาตรวจสอบใหม่อีกครั้ง', 'danger')
    return render_template('comhealth/employee_kiosk_mode.html')


@comhealth.route('/consent-details/services/<int:service_id>')
@login_required
def list_consent_details(service_id):
    consent_details = ComHealthConsentDetail.query.all()
    return render_template('comhealth/consent_details.html', consent_details=consent_details, service_id=service_id)


@comhealth.route('/consent-records/services/<int:service_id>/consent-details/<int:consent_detail_id>',
                 methods=['GET', 'POST'])
@login_required
def add_consent_records(service_id, consent_detail_id):
    all_records = ComHealthRecord.query.filter_by(service_id=service_id).all()
    if request.method == 'POST':
        for record in all_records:
            if record.consent_record:
                continue
            consent = request.form.get('consent_{}'.format(record.id))
            if consent:
                consent_given = True if consent == "yes" else False
                consent_record = ComHealthConsentRecord(
                    detail_id=consent_detail_id,
                    is_consent_given=consent_given,
                    creator=current_user.id,
                    consent_date=datetime.today().date()
                )
                record.consent_record = consent_record
                db.session.add(consent_record)
        db.session.commit()
        return redirect(url_for('comhealth.index'))
    return render_template('comhealth/add_consent_records.html', all_records=all_records)


@comhealth.route('/receipt/search')
def search_receipt():
    return render_template('comhealth/search_receipt.html')


@comhealth.route('/receipt/search/list', methods=['POST', 'GET'])
def receipt_list():
    code = request.form.get('code', None)
    if code:
        receipt_detail = ComHealthReceipt.query.filter(ComHealthReceipt.code.ilike('%{}%'.format(code)))
    else:
        receipt_detail = []
    if request.headers.get('HX-Request') == 'true':
        return render_template('comhealth/receipt_list.html', receipt_detail=receipt_detail)
    return render_template('comhealth/receipt_list.html', receipt_detail=receipt_detail)


@comhealth.route('/list/servicedate')
def customers_result_list():
    access_response = _require_online_results_access()
    if access_response:
        return access_response

    if current_user.is_authenticated:
        email = current_user.email
        if email and '@' not in email:
            email = f'{email}@mahidol.ac.th'
        display_name = current_user.fullname
    else:
        email = session.get('comhealth_online_results_email')
        display_name = session.get('comhealth_online_results_name', email)

    return render_template('comhealth/customers_result_list.html', email=email, display_name=display_name)


@comhealth.route('/api/cmslis/<email>')
def cmslis_email(email):
    access_response = _require_online_results_access()
    if access_response:
        return access_response

    if not current_user.is_authenticated:
        session_email = session.get('comhealth_online_results_email', '').strip().lower()
        if email.strip().lower() != session_email:
            return '<tr><td colspan="2" class="has-text-centered">Unauthorized</td></tr>', 403

    try:
        response = _online_results_api_request(
            'GET', f'/Employees/email/{quote(email, safe="")}/services'
        )
        if response.status_code == 404:
            return '<tr><td colspan="2" class="has-text-centered">ไม่พบข้อมูล</td></tr>'
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get('services'), list):
            raise ValueError('Unexpected employee services response')
    except (requests.RequestException, ValueError):
        current_app.logger.exception('Unable to load online result service history')
        return '<tr><td colspan="2" class="has-text-centered has-text-danger">ไม่สามารถโหลดประวัติการตรวจได้ กรุณาลองใหม่อีกครั้ง</td></tr>'

    employee_dob = payload.get('birthDate')

    html = ""
    data = payload['services']

    if not data:
        return '<tr><td colspan="2" class="has-text-centered">ไม่พบข้อมูล</td></tr>'


    for row in data:
        servicedate = row.get("currentDate")
        dt = datetime.fromisoformat(servicedate)
        servicedate_thai = dt.strftime("%d/%m/") + str(dt.year + 543)

        serviceno = row.get("serviceNo")

        #อายุตามวันที่ตรวจ
        birth_date = parse_cmslis_birth_date(employee_dob)
        if birth_date:
            service_date = dt.date()
            age = service_date.year - birth_date.year - (
                    (service_date.month, service_date.day) < (birth_date.month, birth_date.day)
            )
        else:
            age = None

        result_params = {
            'serviceNo': serviceno,
            'email': email,
            'servicedate': servicedate,
        }
        if age is not None:
            result_params['age'] = age

        result_url = url_for('comhealth.customer_result', **result_params)

        html += f"""
        <tr>
            <td class="is-vcentered">
                <div class="has-text-weight-bold">{servicedate_thai}</div>
            </td>
            <td class="has-text-centered is-vcentered">
                <a href="{result_url}" class="button btn-view is-small is-rounded">
                    <span class="icon"><i class="fas fa-search"></i></span>
                    <span>ดูผลตรวจ</span>
                </a>
            </td>
        </tr>
        """

    return html


INTERPRET_CACHE = {}
def load_all_interpret():
    global INTERPRET_CACHE

    if INTERPRET_CACHE:
        return INTERPRET_CACHE  # ถ้าโหลดแล้ว ไม่ต้องโหลดซ้ำ

    response = _online_results_api_request('GET', '/ConditionInterprets')
    data = response.json()["data"]

    INTERPRET_CACHE = {
        item["condiInterpretId"]: item
        for item in data
    }

    return INTERPRET_CACHE

CONDITION_CACHE = {}
def load_all_conditions():
    global CONDITION_CACHE

    if CONDITION_CACHE:
        return CONDITION_CACHE  # โหลดแล้วไม่ต้องโหลดซ้ำ

    response = _online_results_api_request('GET', '/Conditions')
    data = response.json()

    grouped = defaultdict(list)

    for item in data:
        subject = item.get("subject")
        grouped[subject].append(item)

    CONDITION_CACHE = dict(grouped)
    return CONDITION_CACHE

mapping_color_inp = {
        "Nm": ("has-text-dark"),
        "AbH": ("has-text-danger")
    }


def parse_cmslis_birth_date(birth_date):
    if not birth_date or birth_date == "No birth date":
        return None

    try:
        return datetime.strptime(birth_date, "%Y-%m-%dT%H:%M:%S").date()
    except (TypeError, ValueError):
        return None


@comhealth.route('/result/<int:serviceNo>/<string:email>/<string:servicedate>')
@comhealth.route('/result/<int:serviceNo>/<string:email>/<string:servicedate>/<string:age>')
def customer_result(serviceNo, email, servicedate, age=None):
    access_response = _require_online_results_access()
    if access_response:
        return access_response

    if not current_user.is_authenticated:
        session_email = session.get('comhealth_online_results_email', '').strip().lower()
        if email.strip().lower() != session_email:
            flash(
                'Unauthorized online result access. / ไม่มีสิทธิ์เข้าถึงผลตรวจนี้',
                'danger'
            )
            return redirect(url_for('comhealth.customers_result_list'))
    response_employee = _online_results_api_request('GET', f'/Employees/email/{email}')
    employee = response_employee.json()

    current_lang = (request.args.get('lang', 'th') or 'th').lower()
    current_lang = 'en' if current_lang.startswith('en') else 'th'
    dt = datetime.fromisoformat(servicedate)
    servicedate_thai = (
        dt.strftime("%d/%m/%Y")
        if current_lang == 'en'
        else dt.strftime("%d/%m/") + str(dt.year + 543)
    )

    age_for_api = age if age and str(age).isdigit() else 0
    age_display = age if age and str(age).isdigit() else '-'
    ui = get_health_risk_copy(current_lang)
    employee_context = TimedJSONWebSignatureSerializer(
        current_app.config['SECRET_KEY'], salt='comhealth-result-employee-context'
    ).dumps({'serviceNo': str(serviceNo), 'email': email.lower(), 'sex': employee.get('sex')})

    return render_template(
        'comhealth/result.html',
        employee=employee,
        employee_context=employee_context,
        employee_email=email,
        servicedate_thai=servicedate_thai,
        servicedate_iso=servicedate,
        service_no=serviceNo,
        age=age_display,
        age_for_api=age_for_api,
        current_lang=current_lang,
        ui=ui,
        health_risk_url=url_for(
            'comhealth.health_risk_result',
            serviceNo=serviceNo,
            email=email,
            servicedate=servicedate,
            age=age_display,
            lang=current_lang
        ),
        switch_url_th=url_for(
            'comhealth.customer_result',
            serviceNo=serviceNo,
            email=email,
            servicedate=servicedate,
            age=age_display,
            lang='th',
        ),
        switch_url_en=url_for(
            'comhealth.customer_result',
            serviceNo=serviceNo,
            email=email,
            servicedate=servicedate,
            age=age_display,
            lang='en',
        ),
    )


@comhealth.route('/health-risk-result/<int:serviceNo>/<string:email>/<string:servicedate>')
@comhealth.route('/health-risk-result/<int:serviceNo>/<string:email>/<string:servicedate>/<string:age>')
def health_risk_result(serviceNo, email, servicedate, age=None):
    access_response = _require_online_results_access()
    if access_response:
        return access_response

    if not current_user.is_authenticated:
        session_email = session.get('comhealth_online_results_email', '').strip().lower()
        if email.strip().lower() != session_email:
            flash(
                'Unauthorized online result access. / ไม่มีสิทธิ์เข้าถึงผลตรวจนี้',
                'danger'
            )
            return redirect(url_for('comhealth.customers_result_list'))

    response_employee = _online_results_api_request('GET', f'/Employees/email/{email}')
    employee = response_employee.json()

    dt = datetime.fromisoformat(servicedate)
    servicedate_thai = dt.strftime("%d/%m/") + str(dt.year + 543)

    age_for_api = age if age and str(age).isdigit() else 0
    age_display = age if age and str(age).isdigit() else '-'
    current_lang = (request.args.get('lang', 'th') or 'th').lower()
    current_lang = 'en' if current_lang.startswith('en') else 'th'
    ui = get_health_risk_copy(current_lang)
    bundle = _load_health_risk_bundle(serviceNo, email, servicedate, age_display, current_lang)
    top_issues = bundle['report']['top_issues']
    issue_video_map = _related_health_education_videos_by_issue(
        [issue.get('key') for issue in top_issues if issue.get('key')],
        limit=3,
    )
    issue_videos_page_urls = {
        issue.get('key'): _health_education_videos_page_url(
            lang=current_lang,
            report_url=request.url,
            concern_key=issue.get('key', ''),
        )
        for issue in top_issues
        if issue.get('key')
    }

    return render_template(
        'comhealth/health_risk_result.html',
        employee=employee,
        employee_email=email,
        servicedate_thai=servicedate_thai,
        servicedate_iso=servicedate,
        service_no=serviceNo,
        age=age_display,
        age_for_api=age_for_api,
        current_lang=current_lang,
        ui=ui,
        top_issues=top_issues,
        health_summary=bundle["health_summary"],
        issue_video_map=issue_video_map,
        issue_videos_page_urls=issue_videos_page_urls,
        switch_url_th=url_for(
            'comhealth.health_risk_result',
            serviceNo=serviceNo,
            email=email,
            servicedate=servicedate,
            age=age_display,
            lang='th',
        ),
        switch_url_en=url_for(
            'comhealth.health_risk_result',
            serviceNo=serviceNo,
            email=email,
            servicedate=servicedate,
            age=age_display,
            lang='en',
        ),
        legacy_report_url=url_for(
            'comhealth.customer_result',
            serviceNo=serviceNo,
            email=email,
            servicedate=servicedate,
            age=age_display,
            lang=current_lang,
        ),
    )


_health_report_lock = threading.Lock()
_health_report_cache = {}


def _approved_health_report(service_no):
    """Share a short-lived approved report across simultaneous page requests."""
    cache_key = str(service_no)
    with _health_report_lock:
        now = time.monotonic()
        cached = _health_report_cache.get(cache_key)
        if cached and cached[0] > now:
            return cached[1]
        response = _online_results_api_request('GET', f'/HealthReports/approved/{cache_key}')
        response.raise_for_status()
        report = response.json()
        if not isinstance(report, dict) or not isinstance(report.get('labs'), list):
            raise ValueError('Unexpected approved health report format')
        if str(report.get('serviceNo', '')) != cache_key:
            raise ValueError('Approved health report service number mismatch')
        labs = []
        for item in report['labs']:
            if not isinstance(item, dict):
                raise ValueError('Unexpected approved lab result format')
            row = dict(item)
            if row.get('isApproved') is False:
                row['testResult'] = 'Pending approval'
                row['previousResult1'] = None
                row['previousResult2'] = None
            labs.append(row)
        physical = dict(report.get('physicalExam') or {})
        systolic, diastolic = physical.get('systolic'), physical.get('diastolic')
        if systolic is not None and diastolic is not None and '/' not in str(systolic):
            physical['systolic'] = f'{systolic}/{diastolic}'
        xray = dict(report.get('xray') or {})
        if xray.get('isApproved') is False:
            xray.update(status='Pending approval', chest='Pending approval')
        elif not xray:
            xray['status'] = 404
        elif not xray.get('status'):
            xray['status'] = xray.get('chest') or '-'
        normalized = {'labs': labs, 'physical': physical, 'xray': xray}
        _health_report_cache.clear()
        _health_report_cache[cache_key] = (time.monotonic() + 2, normalized)
        return normalized


def _load_health_risk_bundle(serviceNo, email, servicedate, age, current_lang):
    employee = None
    employee_context = request.args.get('employee_context')
    if employee_context:
        try:
            context = TimedJSONWebSignatureSerializer(
                current_app.config['SECRET_KEY'], salt='comhealth-result-employee-context'
            ).loads(employee_context, max_age=1800)
            if context.get('serviceNo') == str(serviceNo) and context.get('email') == email.lower():
                employee = {'sex': context.get('sex')}
        except Exception:
            current_app.logger.warning('Invalid online result employee context')
    if employee is None:
        response_employee = _online_results_api_request('GET', f'/Employees/email/{email}')
        employee = response_employee.json()

    age_for_api = age if age and str(age).isdigit() else 0

    health_report = _approved_health_report(serviceNo)
    physical = health_report['physical']
    if physical.get('isApproved') is False:
        physical = {}
    lab_rows = health_report['labs']
    report = build_health_risk_report(
        rows=lab_rows,
        physical=physical,
        question={'waistline': physical.get('waistline')},
        age=age_for_api,
        gender=employee.get("sex"),
        lang=current_lang,
    )
    health_summary = build_health_risk_summary(report, lang=current_lang)
    dt = datetime.fromisoformat(servicedate)
    servicedate_thai = dt.strftime("%d/%m/") + str(dt.year + 543)

    return {
        "employee": employee,
        "servicedate_thai": servicedate_thai,
        "age_display": age if age and str(age).isdigit() else '-',
        "age_for_api": age_for_api,
        "report": report,
        "health_summary": health_summary,
    }


@comhealth.route('/health-risk-result/<int:serviceNo>/<string:email>/<string:servicedate>/partials/top-concerns')
@comhealth.route('/health-risk-result/<int:serviceNo>/<string:email>/<string:servicedate>/<string:age>/partials/top-concerns')
def health_risk_top_concerns_partial(serviceNo, email, servicedate, age=None):
    current_lang = (request.args.get('lang', 'th') or 'th').lower()
    current_lang = 'en' if current_lang.startswith('en') else 'th'
    ui = get_health_risk_copy(current_lang)
    bundle = _load_health_risk_bundle(serviceNo, email, servicedate, age, current_lang)
    return render_template(
        'comhealth/partials/health_risk_top_concerns.html',
        ui=ui,
        top_issues=bundle["report"]["top_issues"],
    )


@comhealth.route('/health-risk-result/<int:serviceNo>/<string:email>/<string:servicedate>/partials/ai-summary')
@comhealth.route('/health-risk-result/<int:serviceNo>/<string:email>/<string:servicedate>/<string:age>/partials/ai-summary')
def health_risk_ai_summary_partial(serviceNo, email, servicedate, age=None):
    current_lang = (request.args.get('lang', 'th') or 'th').lower()
    current_lang = 'en' if current_lang.startswith('en') else 'th'
    ui = get_health_risk_copy(current_lang)
    bundle = _load_health_risk_bundle(serviceNo, email, servicedate, age, current_lang)
    return render_template(
        'comhealth/partials/health_risk_ai_summary.html',
        ui=ui,
        health_summary=bundle["health_summary"],
    )


@comhealth.route('/health-risk-result/<int:serviceNo>/<string:email>/<string:servicedate>/partials/issues')
@comhealth.route('/health-risk-result/<int:serviceNo>/<string:email>/<string:servicedate>/<string:age>/partials/issues')
def health_risk_issues_partial(serviceNo, email, servicedate, age=None):
    current_lang = (request.args.get('lang', 'th') or 'th').lower()
    current_lang = 'en' if current_lang.startswith('en') else 'th'
    ui = get_health_risk_copy(current_lang)
    bundle = _load_health_risk_bundle(serviceNo, email, servicedate, age, current_lang)
    issues = visible_health_risk_issues(bundle["report"]["issues"], request.args.get('min_score', 0))
    issue_video_map = _related_health_education_videos_by_issue(
        [issue.get('key') for issue in issues if issue.get('key')],
        limit=3,
    )
    report_url = url_for(
        'comhealth.customer_result',
        serviceNo=serviceNo,
        email=email,
        servicedate=servicedate,
        lang=current_lang,
        **({'age': age} if age and str(age).isdigit() else {}),
    )
    issue_videos_page_urls = {
        issue.get('key'): _health_education_videos_page_url(
            lang=current_lang,
            report_url=report_url,
            concern_key=issue.get('key', ''),
        )
        for issue in issues
        if issue.get('key')
    }
    return render_template(
        'comhealth/partials/health_risk_issues.html',
        ui=ui,
        issues=issues,
        issue_video_map=issue_video_map,
        issue_videos_page_urls=issue_videos_page_urls,
    )

@comhealth.route('/api/physical/<int:serviceNo>')
def employee_physical(serviceNo):
    access_response = _require_online_results_access()
    if access_response:
        return access_response
    'phyical น้ำหนัก ส่วนสูง'
    try:
        physical = _approved_health_report(serviceNo)['physical']
    except:
        return '<tr><td colspan="4">Error loading data</td></tr>'

    current_lang = (request.args.get('lang', 'th') or 'th').lower()
    approval_value = physical.get('isApproved', physical.get('IsApproved'))
    physical_values = [
        physical.get('weight'),
        physical.get('height'),
        physical.get('heartRate'),
        physical.get('systolic'),
        physical.get('waistline'),
    ]
    has_pending_value = any(
        str(value or '').strip().lower() == 'pending approval'
        for value in physical_values
    )
    is_not_approved = (
        approval_value is False
        or str(approval_value).strip().lower() in {'false', '0'}
    )
    if is_not_approved or has_pending_value:
        pending_html = render_lab_result_value('Pending approval', current_lang)
        return (
            f'<span id="weight" hx-swap-oob="true">{pending_html}</span>'
            f'<span id="height" hx-swap-oob="true">{pending_html}</span>'
            f'<span id="heartrate" hx-swap-oob="true">{pending_html}</span>'
            f'<span id="systolic" hx-swap-oob="true" class="has-text-dark">{pending_html}</span>'
            f'<span id="waistline" hx-swap-oob="true">{pending_html}</span>'
            f'<span id="bmi" hx-swap-oob="true" class="has-text-dark">{pending_html}</span>'
            f'<span id="bmi_inp" hx-swap-oob="true">{pending_html}</span>'
            f'<span id="comment" hx-swap-oob="true">{pending_html}</span>'
            f'<span id="bp_inp" hx-swap-oob="true">{pending_html}</span>'
        )

    weight = physical.get("weight","")
    height = physical.get("height","")
    heartrate = physical.get("heartRate","")
    systolic = physical.get("systolic","")
    comment = physical.get("comment","")
    waistline = physical.get("waistline", "")
    if not waistline:
        waistline = '-'

    interpret_cache = _localized_interpret_cache(load_all_interpret(), current_lang)
    condition_cache = load_all_conditions()

    def calculate_bmi(weight_kg, height_cm):
        try:
            weight_kg = float(weight_kg)
            height_cm = float(height_cm)

            if height_cm == 0:
                return None

            height_m = height_cm / 100
            bmi = weight_kg / (height_m ** 2)

            return round(bmi, 1)
        except (TypeError, ValueError):
            return None

    bmi = calculate_bmi(weight, height)

    if bmi is not None:
        bmi_condi = match_condition(bmi, 0, 0, condition_cache.get("BMI"))
        bmi_inp_id = _condition_interpret(interpret_cache, bmi_condi)
        bmi_adv = bmi_inp_id.get('advise',"")
        bmi_isnormal = bmi_inp_id.get('autoVal', "")
        color_bmi_inp = mapping_color_inp.get(bmi_isnormal, ("has-text-warning"))
        bmi_interpretation_text = ' '.join((
            str(bmi_inp_id.get('interpret') or ''),
            str(bmi_adv or ''),
        )).lower()
        if (
            'โรคอ้วน' in bmi_interpretation_text
            or 'obese' in bmi_interpretation_text
            or 'obesity' in bmi_interpretation_text
        ):
            color_bmi_inp = 'has-text-danger'
    else:
        bmi = '-'
        bmi_inp = ''
        bmi_adv = ''
        color_bmi_inp = 'has-text-dark'

    #systolic
    if systolic != '':
        bp_condi = get_bp_interpret_id(systolic, condition_cache.get('Systolic'))
        bp_inp_id = interpret_cache.get(bp_condi)
        bp_inp = bp_inp_id.get('interpret',"")
        bp_isnormal = bp_inp_id.get('autoVal',"")
        color_bp_inp = mapping_color_inp.get(bp_isnormal, ("has-text-warning"))
    else:
        color_bp_inp = 'has-text-dark'
        bp_inp = ''

    return (
        f'<span id="weight" hx-swap-oob="true">{weight}</span>'
        f'<span id="height" hx-swap-oob="true">{height}</span>'
        f'<span id="heartrate" hx-swap-oob="true">{heartrate}</span>'
        f'<span id="systolic" hx-swap-oob="true" class="{color_bp_inp}">{systolic}</span>'
        f'<span id="waistline" hx-swap-oob="true">{waistline}</span>'
        f'<span id="bmi" hx-swap-oob="true" class="{color_bmi_inp}">{bmi}</span>'
        f'<span id="bmi_inp" hx-swap-oob="true" class={color_bmi_inp}>{bmi_adv}</span>'
        f'<span id="comment" hx-swap-oob="true">{comment}</span>'
        f'<span id="bp_inp" hx-swap-oob="true" class="{color_bp_inp}">{bp_inp}</span>'
    )


@comhealth.route('/api/lab/<int:serviceNo>/<int:age>/<gender>')
def employee_lab(serviceNo, age, gender):
    access_response = _require_online_results_access()
    if access_response:
        return access_response

    try:
        health_report = _approved_health_report(serviceNo)
        lab = health_report['labs']
    except Exception:
        current_app.logger.exception('Unable to load approved lab results for serviceNo=%s', serviceNo)
        return '<tr><td colspan="4">Error loading data</td></tr>'

    html = ""
    current_lang = (request.args.get('lang', 'th') or 'th').lower()
    use_english_reference = current_lang.startswith('en')
    condition_cache = load_all_conditions()
    interpret_cache = load_all_interpret()
    results_dict = {}

    lab_rows = lab if isinstance(lab, list) else lab.get("data", [])
    for row in lab_rows:
        if row.get("testNormalBook", True) is True and row.get("isProfile", False) is False:
            tcode = row.get("tcode")
            testname = escape(row.get("testNamePrintResult") or row.get("test") or "-")
            value = escape(row.get("testResult"))
            ref_value = (
                row.get("refBookEng", row.get("RefBookEng"))
                if use_english_reference
                else row.get("refBookTh", row.get("RefBookTh"))
            )
            ref = escape(ref_value or "-")
            unit = row.get("unit")

            if tcode == "LDL2":
                tcode_oob = "LDL"
            elif tcode == "LDLD":
                tcode_oob = "LDL"
            else:
                tcode_oob = tcode

            result_flag = lab_result_flag_from_reference(value, ref_value, gender)
            try:
                condi = match_condition(value, age, gender, condition_cache.get(tcode))
                inp_id = _condition_interpret(interpret_cache, condi)
                isnormal = inp_id.get('autoVal', "")
                color_inp = mapping_color_inp.get(isnormal, ("has-text-warning"))
            except:
                condi = None
                color_inp = 'has-text-dark'

            # The current-result color follows the displayed reference range.
            # Normal values are black; only values marked High/Low are orange.
            color_inp = 'has-text-warning' if result_flag else 'has-text-dark'

            results_dict[tcode] = {
                "testname": testname,
                "value": value
            }

            html += render_lab_oob(
                tcode=tcode_oob,
                value=value,
                ref=ref,
                testname=testname,
                unit=unit,
                color=color_inp,
                result_flag=result_flag,
                previous_result1=escape(row.get("previousResult1") or "-"),
                previous_result2=escape(row.get("previousResult2") or "-"),
                previous_date1=format_service_no_date(row.get("previousServiceNo1")),
                previous_date2=format_service_no_date(row.get("previousServiceNo2")),
                current_lang=current_lang,
            )
    html += _render_xray_result(health_report['xray'], current_lang)
    html += f'<div id="loader-overlay" class="hidden" hx-swap-oob="true"></div>'

    return html


@comhealth.route('/api/lab-interpretation/<int:serviceNo>/<int:age>/<gender>')
def employee_lab_interpretation(serviceNo, age, gender):
    access_response = _require_online_results_access()
    if access_response:
        return access_response
    current_lang = (request.args.get('lang', 'th') or 'th').lower()
    try:
        lab = _approved_health_report(serviceNo)['labs']
    except Exception:
        current_app.logger.exception(
            'Unable to load lab interpretation for serviceNo=%s', serviceNo
        )
        message = 'Unable to load recommendations' if current_lang.startswith('en') else 'ไม่สามารถโหลดคำแนะนำได้'
        return f'<span class="has-text-danger">{message}</span>', 502
    return interpert_normaltest(lab, age, gender, current_lang)


def interpert_normaltest(lab, age, gender, current_lang='th'):
    TARGET_TCODES = [
        "GTT2","BUN","CRE","UA","CHO","HDLC","LDL2","TG","LDLD",
        "AST","ALT","ALK",
        "CBC10","CBC11","CBC08","CBC01","CBC02","CBC03","CBC04","CBC05","CBC06",
        "UA05","UA06","UA13","UA14","UA18","UA22",
        "SXM7","IFOBT"
    ]
    result = {}
    urine_other = None
    interpret_cache = _localized_interpret_cache(load_all_interpret(), current_lang)
    condition_cache = load_all_conditions()
    def localized_api_interpret(interpret_id):
        return _condition_interpret(
            interpret_cache,
            {'condiInterpretId': interpret_id},
        )

    lab_rows = lab if isinstance(lab, list) else lab.get("data", [])
    for row in lab_rows:
        if row.get("testNormalBook", True) is True:

            tcode = row.get("tcode")
            value = escape(row.get("testResult"))

            if tcode not in TARGET_TCODES:
                continue

            #urine wbc, urine rbc
            if tcode == 'UA13' or tcode == 'UA14':
                if "-" in value:
                    u_wbc_rbc_value = value.split("-", 1)[1].strip()
                    try:
                        float(u_wbc_rbc_value)
                        value = u_wbc_rbc_value
                    except ValueError:
                        continue
                else:
                    continue

            if tcode == 'UA05' or tcode == 'UA06':
                match = re.search(r"\d+", value)
                if match:
                    value = int(match.group())


            if tcode == 'UA18':
                try:
                    float(value)
                except ValueError:
                    continue

            if tcode == 'UA22':
                urine_other = value
                continue

            if tcode == 'CBC10':
                continue

            condi = match_condition(value, age, gender, condition_cache.get(tcode))

            if not condi:
                continue

            interpret_id = condi['condiInterpretId']

            interpret_data = interpret_cache.get(interpret_id)

            if interpret_data:
                result[tcode] = {
                    "condi_id": interpret_id,
                    "interpret": interpret_data.get("interpret"),
                    "advise": interpret_data.get("advise")
                }
            else:
                result[tcode] = {
                    "condi_id": "",
                    "interpret": "",
                    "advise": ""
                }

    def bun_cre_inpadv(bun_condi_inp_id, cre_condi_inp_id):
        # กรณีผิดปกติทั้งคู่ -> 004005
        abnormal_pairs = {
            ('004003', '004002'),
            ('004002', '004004'),
            ('004003', '004004'),
        }
        if (bun_condi_inp_id, cre_condi_inp_id) in abnormal_pairs:
            return localized_api_interpret('004005')

        # กรณีค่าตรงกันทั้งคู่
        if bun_condi_inp_id == cre_condi_inp_id:
            if bun_condi_inp_id in ['004001', '004002']:
                return localized_api_interpret(bun_condi_inp_id)

        # CRE เดี่ยว
        if cre_condi_inp_id in ['004001', '004002', '004004', '004006']:
            return localized_api_interpret(cre_condi_inp_id)

        # BUN เดี่ยว
        if bun_condi_inp_id == '004003':
            return localized_api_interpret(bun_condi_inp_id)

    bun_cre_inp = None
    bun_cre_adv = None
    if "BUN" in result and "CRE" in result:
        bun_cre_id = bun_cre_inpadv(
            result["BUN"]["condi_id"],
            result["CRE"]["condi_id"]
        )
        if bun_cre_id:
            bun_cre_inp = bun_cre_id.get("interpret")
            bun_cre_adv = bun_cre_id.get("advise")

    def cho_tg_hdl_ldl_inadv(cho_condi_inp_id, tg_condi_inp_id, ldl_condi_inp_id):
        # CHO และ LDL = 007003 (มี return ทันที)
        if cho_condi_inp_id == '007003' and ldl_condi_inp_id == '007003':
            return localized_api_interpret('007003')

        # CHO = 007004 และ LDL = 007006 (มี return ทันที)
        if cho_condi_inp_id == '007004' and ldl_condi_inp_id == '007006':
            return localized_api_interpret('007004')

        result = None

        # กลุ่มปกติ
        if '007002' in (cho_condi_inp_id, tg_condi_inp_id, ldl_condi_inp_id):
            result = localized_api_interpret('007002')

        # CHO ต่ำ
        if cho_condi_inp_id == '007001':
            result = localized_api_interpret('007001')

        # สูงกว่าเล็กน้อย
        if '007003' in (cho_condi_inp_id, tg_condi_inp_id, ldl_condi_inp_id):
            result = localized_api_interpret('007003')

        # สูง
        if (
                cho_condi_inp_id == '007004' or
                tg_condi_inp_id == '007005' or
                ldl_condi_inp_id == '007006'
        ):
            result = localized_api_interpret('007004')

        return result

    cho_tg_ldl_inp = None
    cho_tg_ldl_adv = None
    if "CHO" in result and "TG" in result:

        ldl_key = None

        if "LDLD" in result:
            ldl_key = "LDLD"
        elif "LDL2" in result:
            ldl_key = "LDL2"

        if ldl_key:
            cho_tg_ldl_id = cho_tg_hdl_ldl_inadv(
                result["CHO"]["condi_id"],
                result["TG"]["condi_id"],
                result[ldl_key]["condi_id"],
            )
        if cho_tg_ldl_id:
            cho_tg_ldl_inp = cho_tg_ldl_id.get("interpret")
            cho_tg_ldl_adv = cho_tg_ldl_id.get("advise")


    def liver_inadv(ast_inp_id, alt_inp_id, alk_inp_id):
        values = (ast_inp_id, alt_inp_id, alk_inp_id)

        # ระดับผิดปกติ
        if '008003' in values:
            return localized_api_interpret('008003')

        # ระดับกึ่ง
        if '008002' in values:
            return localized_api_interpret('008002')

        # ระดับปกติ
        if '008001' in values:
            return localized_api_interpret('008001')

        return None


    ast_alt_alk_inp = None
    ast_alt_alk_adv = None
    if "AST" in result and "ALT" in result and "ALK" in result:
        ast_alt_alk_id = liver_inadv(
            result["AST"]["condi_id"],
            result["ALT"]["condi_id"],
            result["ALK"]["condi_id"],
        )
        if ast_alt_alk_id:
            ast_alt_alk_inp = ast_alt_alk_id.get("interpret")
            ast_alt_alk_adv = ast_alt_alk_id.get("advise")


    def cbc_diff_interpret(n_id, l_id, m_id, e_id, b_id):
        result = None
        # ปกติทุกตัว
        if (
                n_id == "011001" and
                l_id == "012001" and
                m_id == "013001" and
                e_id == "014001" and
                b_id == "015001"
        ):
            data = localized_api_interpret(n_id)
            result = data.get("interpret")

        # ต่ำกว่าปกติ (ระดับแรก)
        if (
                n_id == "011002" or
                l_id == "012002" or
                m_id == "013002"
        ):
            data = localized_api_interpret("011002")
            result = data.get("interpret")

        # ต่ำกว่าปกติ (ระดับรุนแรงกว่า)
        if (
                n_id == "011003" or
                l_id == "012003" or
                m_id == "013003" or
                e_id == "014002" or
                b_id == "015002"
        ):
            data = localized_api_interpret("011003")
            result = data.get("interpret")

        return result

    cbc_diff_inp = None
    cbc_diff_adv = None

    if "CBC02" in result and "CBC03" in result and "CBC04" in result and "CBC05" in result and "CBC06" in result:
        adv_n = result["CBC02"]["advise"]
        adv_l = result["CBC03"]["advise"]
        adv_m = result["CBC04"]["advise"]
        adv_e = result["CBC05"]["advise"]
        adv_b = result["CBC06"]["advise"]
        cbc_diff_adv = text_br(adv_n, adv_l, adv_m, adv_e, adv_b)
        cbc_diff_inp = cbc_diff_interpret(
            result["CBC02"]["condi_id"],
            result["CBC03"]["condi_id"],
            result["CBC04"]["condi_id"],
            result["CBC05"]["condi_id"],
            result["CBC06"]["condi_id"],
        )


    def urine_protein_glucose_interpret(u1_p_id, u1_g_id):
        def localized_interpret(interpret_id):
            return _condition_interpret(
                interpret_cache,
                {'condiInterpretId': interpret_id},
            ).get('interpret')

        # พบแพทย์ (รุนแรงสุด)
        if u1_p_id in {"017007", "017006"}:
            return localized_interpret(u1_p_id)
        # ผิดปกติ
        if u1_p_id == "017005":
            return localized_interpret(u1_p_id)
        if u1_g_id == "017004":
            return localized_interpret(u1_g_id)
        # ระดับรองลงมา
        if u1_p_id == "017003":
            return localized_interpret(u1_p_id)
        if u1_g_id == "017002":
            return localized_interpret(u1_g_id)
        return None

    u_micro_adv = None
    u_micro_inp = None
    u_wbc_inp_id = None
    u_rbc_inp_id = None
    u_micro_keys = ["UA13", "UA14", "UA18"]
    if any(k in result for k in u_micro_keys):
        advises = [result.get(k, {}).get("advise", "") for k in u_micro_keys]
        u_micro_adv = text_br(*advises)

        u_wbc_inp_id = result.get("UA13", {}).get("interpret", "")
        u_rbc_inp_id = result.get("UA14", {}).get("interpret", "")
        u_crystal_id = result.get("UA18", {}).get("interpret", "")

    urine_p_g_inp = 'Not tested' if current_lang == 'en' else 'ไม่ตรวจ'
    urine_p_g_adv = None
    if "UA05" in result and "UA06" in result:
        urine_protein = result["UA05"]["advise"]
        urine_glu = result["UA06"]["advise"]
        urine_p_g_adv = text_br(urine_protein, urine_glu)
        urine_p_g_inp = urine_protein_glucose_interpret(
            result["UA05"]["condi_id"],
            result["UA06"]["condi_id"],
        )
        #u_other_ip = find_cast(urine_other)
        #u_micro_inp = api_interpert(u_other_ip).get("interpret")
        u_other_ip = ''
        u_micro_inp = ''

    return  (
        f'<span id="intp_glu" hx-swap-oob="true">{result.get("GTT2", {}).get("interpret", "")}</span>'
        f'<span id="adv_glu" hx-swap-oob="true">{result.get("GTT2", {}).get("advise", "")}</span>'
        f'<span id="intp_bun_cre" hx-swap-oob="true">{bun_cre_inp or ""}</span>'
        f'<span id="adv_bun_cre" hx-swap-oob="true">{bun_cre_adv or ""}</span>'
        f'<span id="intp_ua" hx-swap-oob="true">{result.get("UA", {}).get("interpret", "")}</span>'
        f'<span id="adv_ua" hx-swap-oob="true">{result.get("UA", {}).get("advise", "")}</span>'
        f'<span id="intp_cho_tg_ldl" hx-swap-oob="true">{cho_tg_ldl_inp or ""}</span>'
        f'<span id="adv_cho_tg_ldl" hx-swap-oob="true">{cho_tg_ldl_adv or ""}</span>'
        f'<span id="intp_ast_alt_alk" hx-swap-oob="true">{ast_alt_alk_inp or ""}</span>'
        f'<span id="adv_ast_alt_alk" hx-swap-oob="true">{ast_alt_alk_adv or ""}</span>'
        f'<span id="intp_cbc_hb_mcv" hx-swap-oob="true">{result.get("CBC11", {}).get("interpret", "")}</span>'
        f'<span id="adv_cbc_hb_mcv" hx-swap-oob="true">{result.get("CBC11", {}).get("advise", "")}</span>'
        f'<span id="intp_cbc_pl_count" hx-swap-oob="true">{result.get("CBC08", {}).get("interpret", "")}</span>'
        f'<span id="adv_cbc_pl_count" hx-swap-oob="true">{result.get("CBC08", {}).get("advise", "")}</span>'
        f'<span id="intp_cbc_wbc_count" hx-swap-oob="true">{result.get("CBC01", {}).get("interpret", "")}</span>'
        f'<span id="adv_cbc_wbc_count" hx-swap-oob="true">{result.get("CBC01", {}).get("advise", "")}</span>'
        f'<span id="intp_cbc_diff" hx-swap-oob="true">{cbc_diff_inp or ""}</span>'
        f'<span id="adv_cbc_diff" hx-swap-oob="true">{cbc_diff_adv or ""}</span>'
        f'<span id="intp_urine_p_g" hx-swap-oob="true">{urine_p_g_inp or ""}</span>'
        f'<span id="adv_urine_p_g" hx-swap-oob="true">{urine_p_g_adv or ""}</span>'
        f'<span id="adv_stool" hx-swap-oob="true">{result.get("SXM7", {}).get("advise", "")}</span>'
        f'<span id="intp_ifobt" hx-swap-oob="true">{result.get("IFOBT", {}).get("interpret", "")}</span>'
        f'<span id="adv_ifobt" hx-swap-oob="true">{result.get("IFOBT", {}).get("advise", "")}</span>'
        f'<span id="intp_urine_micro" hx-swap-oob="true">{u_micro_inp or ""}</span>'
        f'<span id="adv_urine_micro" hx-swap-oob="true">{u_micro_adv or ""}</span>'
    )


def text_br(*advises):
    clean_advises = [adv for adv in advises if adv]
    return "<br>".join(clean_advises)


@comhealth.route('/api/testspecial/<int:serviceNo>/<int:gender>/<int:age>')
def testspecial(serviceNo, gender, age):
    access_response = _require_online_results_access()
    if access_response:
        return access_response
    try:
        lab = _approved_health_report(serviceNo)['labs']
    except:
        return '<tr><td colspan="4">Error loading data</td></tr>'

    rows = ""
    current_lang = (request.args.get('lang', 'th') or 'th').lower()
    use_english_reference = current_lang.startswith('en')
    cre_value = None
    lab_rows = lab if isinstance(lab, list) else lab.get("data", [])
    lab_rows = sorted(
        lab_rows,
        key=lambda row: (
            row.get('printIndex') is None,
            int(row.get('printIndex')) if str(row.get('printIndex', '')).strip().isdigit() else float('inf'),
        ),
    )
    previous_date1 = '-'
    previous_date2 = '-'
    for row in lab_rows:
        if previous_date1 == '-':
            previous_date1 = format_service_no_date(row.get("previousServiceNo1"))
        if previous_date2 == '-':
            previous_date2 = format_service_no_date(row.get("previousServiceNo2"))
        tcode = escape(row.get("tcode", "-"))
        if tcode == 'CRE':
            cre_value = escape(row.get("testResult", "-"))
        if row.get("testNormalBook") is False and row.get("isProfile") is False:
            testname = escape(row.get("testNamePrintResult") or row.get("test") or "-")
            if tcode == 'eGFR':
                value = egfr(gender,cre_value,age)
            else:
                value = escape(row.get("testResult", "-"))
            ref_value = (
                row.get("refBookEng", row.get("RefBookEng"))
                if use_english_reference
                else row.get("refBookTh", row.get("RefBookTh"))
            )
            ref = escape(ref_value or "-")
            unit = row.get("unit", "")
            previous_result1 = escape(row.get("previousResult1") or "-")
            previous_result2 = escape(row.get("previousResult2") or "-")
            result_flag = lab_result_flag_from_reference(value, ref_value, gender)
            result_flag_html = render_lab_result_flag(result_flag)

            value_html = render_lab_result_value(value, current_lang)
            previous_result1_html = render_lab_result_value(previous_result1, current_lang)
            previous_result2_html = render_lab_result_value(previous_result2, current_lang)
            rows += f'''
                <tr>
                    <td>{testname}</td>
                    <td class="text-center">{value_html}{result_flag_html}</td>
                    <td class="text-center has-text-grey">{previous_result1_html}</td>
                    <td class="text-center has-text-grey">{previous_result2_html}</td>
                    <td>{ref}</td>
                    <td>{unit}</td>
                </tr>
            '''
    if not rows:
        empty_message = 'No special test data' if use_english_reference else 'ไม่มีข้อมูลรายการตรวจพิเศษ'
        rows = f'<tr><td colspan="6" class="text-muted text-center">{empty_message}</td></tr>'

    return f'''
            <tbody id="testspecial" data-previous-date1="{previous_date1}" data-previous-date2="{previous_date2}">
                {rows}
            </tbody>
        '''


@comhealth.route('/api/xray/<int:serviceNo>')
def xray_result(serviceNo, current_lang=None):
    access_response = _require_online_results_access()
    if access_response:
        return access_response
    xray = _approved_health_report(serviceNo)['xray']
    if current_lang is None:
        current_lang = (request.args.get('lang', 'th') or 'th').lower()
    return _render_xray_result(xray, current_lang)


def _render_xray_result(xray, current_lang):
    status = xray.get("status")
    chest = xray.get("chest")
    isnormal = xray.get("normal")

    status_is_pending = str(status or '').strip().lower() == 'pending approval'
    chest_is_pending = str(chest or '').strip().lower() == 'pending approval'
    if status == 404:
        status = 'No X-ray examination' if current_lang.startswith('en') else 'ไม่ X-ray'
        chest = ''
        status_is_pending = False
        chest_is_pending = False
        status_class = "has-text-black"
    elif status_is_pending:
        status_class = "has-text-dark"
    else:
        status_class = "has-text-warning" if str(isnormal).lower() == "false" else "has-text-success"

    status_html = (
        render_lab_result_value('Pending approval', current_lang)
        if status_is_pending
        else status
    )
    chest_html = (
        render_lab_result_value('Pending approval', current_lang)
        if chest_is_pending
        else chest
    )

    return (
        f'<span id="xray_status" hx-swap-oob="true" class="{status_class}">{status_html}</span>'
        f'<span id="xray_chest" hx-swap-oob="true">{chest_html}</span>'
    )


def format_service_no_date(service_no):
    """Return the YYYYMMDD prefix of a service number as DD/MM/YYYY."""
    value = str(service_no or '').strip()
    if len(value) < 8 or not value[:8].isdigit():
        return '-'
    return f'{value[6:8]}/{value[4:6]}/{value[:4]}'


def _condition_interpret(interpret_cache, condition):
    if not condition:
        return {}
    interpret_id = condition.get('condiInterpretId')
    interpretation = interpret_cache.get(interpret_id)
    if interpretation is not None:
        return interpretation
    interpret_id_text = str(interpret_id)
    for cache_id, cached_interpretation in interpret_cache.items():
        if str(cache_id) == interpret_id_text:
            return cached_interpretation
    return {}


def _localized_interpret_cache(interpret_cache, current_lang):
    if not str(current_lang or '').lower().startswith('en'):
        return interpret_cache

    localized_cache = {}
    for interpret_id, interpretation in interpret_cache.items():
        localized = dict(interpretation)
        localized['interpret'] = (
            interpretation.get('interpretEng')
            or interpretation.get('InterpretEng')
            or interpretation.get('interpret')
            or ''
        )
        localized['advise'] = (
            interpretation.get('adviseEng')
            or interpretation.get('AdviseEng')
            or interpretation.get('advise')
            or ''
        )
        localized_cache[interpret_id] = localized
    return localized_cache


def _gender_specific_reference(reference_text, sex):
    sex_value = str(sex if sex is not None else '').strip().lower()
    if sex_value in ('1', 'm', 'male', 'ชาย'):
        gender = 'male'
    elif sex_value in ('2', 'f', 'female', 'หญิง'):
        gender = 'female'
    else:
        gender = ''

    has_male = bool(re.search(r'ชาย|\bmale\b', reference_text, re.IGNORECASE))
    has_female = bool(re.search(r'หญิง|\bfemale\b', reference_text, re.IGNORECASE))
    if not (has_male and has_female):
        return reference_text
    if not gender:
        return ''

    if gender == 'male':
        matched = re.search(
            r'(?:ชาย|\bmale\b)\s*:?\s*(.*?)(?=(?:หญิง|\bfemale\b)|$)',
            reference_text,
            re.IGNORECASE,
        )
    else:
        matched = re.search(
            r'(?:หญิง|\bfemale\b)\s*:?\s*(.*?)(?=(?:ชาย|\bmale\b)|$)',
            reference_text,
            re.IGNORECASE,
        )
    return matched.group(1).strip(' ,;/') if matched else ''


def lab_result_flag_from_reference(test_result, reference, sex=None):
    """Compare a numeric result with the displayed Thai/English reference."""
    try:
        numeric_result = float(str(test_result).strip().replace(',', ''))
    except (TypeError, ValueError):
        return ''

    reference_text = str(reference or '').strip().replace(',', '')
    reference_text = _gender_specific_reference(reference_text, sex)
    numbers = [float(value) for value in re.findall(r'\d+(?:\.\d+)?', reference_text)]
    if not numbers:
        return ''
    lowered = reference_text.lower()
    threshold = numbers[0]

    # Check longer Thai phrases before their contained shorter phrases.
    if 'ไม่น้อยกว่า' in reference_text or 'อย่างน้อย' in reference_text:
        return 'low' if numeric_result < threshold else ''
    if 'ไม่เกิน' in reference_text:
        return 'high' if numeric_result > threshold else ''
    if 'น้อยกว่าหรือเท่ากับ' in reference_text:
        return 'high' if numeric_result > threshold else ''
    if 'มากกว่าหรือเท่ากับ' in reference_text:
        return 'low' if numeric_result < threshold else ''
    if 'น้อยกว่า' in reference_text:
        return 'high' if numeric_result >= threshold else ''
    if 'มากกว่า' in reference_text:
        return 'low' if numeric_result <= threshold else ''

    compact = re.sub(r'\s+', '', lowered)
    if compact.startswith('<='):
        return 'high' if numeric_result > threshold else ''
    if compact.startswith('<'):
        return 'high' if numeric_result >= threshold else ''
    if compact.startswith('>='):
        return 'low' if numeric_result < threshold else ''
    if compact.startswith('>'):
        return 'low' if numeric_result <= threshold else ''

    if len(numbers) >= 2 and re.search(r'\d\s*(?:-|–|—|to|ถึง)\s*\d', lowered):
        lower, upper = sorted(numbers[:2])
        if numeric_result < lower:
            return 'low'
        if numeric_result > upper:
            return 'high'
    return ''


def render_lab_result_flag(result_flag):
    if result_flag == 'high':
        return (
            ' <span class="lab-result-flag" title="High" aria-label="High">'
            '<i class="fa-solid fa-arrow-up" aria-hidden="true"></i></span>'
        )
    if result_flag == 'low':
        return (
            ' <span class="lab-result-flag" title="Low" aria-label="Low">'
            '<i class="fa-solid fa-arrow-down" aria-hidden="true"></i></span>'
        )
    return ''


def render_lab_result_value(value, current_lang='en'):
    """Render the API's pending marker as a compact neutral badge."""
    value_text = str(value or '')
    if value_text.strip().lower() == 'pending approval':
        pending_label = 'รอตรวจสอบ' if str(current_lang).lower().startswith('th') else 'Pending approval'
        return f'<span class="lab-pending-approval">{pending_label}</span>'
    return value_text


def render_lab_oob(tcode, value, ref, testname, unit, color,
                   result_flag='',
                   previous_result1='-', previous_result2='-',
                   previous_date1='-', previous_date2='-', current_lang='en'):
    result_flag_html = render_lab_result_flag(result_flag)
    value_html = render_lab_result_value(value, current_lang)
    previous_result1_html = render_lab_result_value(previous_result1, current_lang)
    previous_result2_html = render_lab_result_value(previous_result2, current_lang)
    return (
        f'<span id="{tcode}_name" hx-swap-oob="true">{testname}</span>'
        f'<span id="{tcode}_result" hx-swap-oob="true" class="{color}">{value_html}{result_flag_html}</span>'
        f'<span id="{tcode}_previous1" hx-swap-oob="true">{previous_result1_html}</span>'
        f'<span id="{tcode}_previous2" hx-swap-oob="true">{previous_result2_html}</span>'
        f'<span id="lab_previous_date1" hx-swap-oob="innerHTML">{previous_date1}</span>'
        f'<span id="lab_previous_date2" hx-swap-oob="innerHTML">{previous_date2}</span>'
        f'<span id="{tcode}_ref" hx-swap-oob="true">{ref}</span>'
        f'<span id="{tcode}_unit" hx-swap-oob="true">{unit}</span>'
    )


def api_interpert(condiinterpret_id):
    interpret_cache = load_all_interpret()
    return interpret_cache.get(condiinterpret_id)


def api_condition(tcode):
    return _online_results_api_request('GET', f'/Conditions/subject/{tcode}').json()["data"]


def match_condition(test_result, age, sex, conditions):
    for c in conditions:

        # ---------- เพศ ----------
        condition_sex = str(c.get("sex") if c.get("sex") is not None else "0").strip()
        requested_sex = str(sex if sex is not None else "0").strip()
        if condition_sex not in ("0", requested_sex):
            continue

        condi_type = c.get("condiType")
        # ---------- อายุ ----------
        condi_type_age = c.get("condiTypeAge")

        if condi_type == "=":
            if str(test_result).strip().lower() == str(c.get("result1")).strip().lower():
                return {
                    "condiId": c["condiId"],
                    "condiInterpretId": c["condiInterpretId"],
                    "groupCondiId": c["groupCondiId"],
                    "condiType": condi_type,
                }
            continue

        try:
            test_result = float(test_result)
        except (TypeError, ValueError):
            continue

        if condi_type_age == ">":
            if age <= int(c.get("age", 0)):
                continue

        elif condi_type_age == ">=":
            if age < int(c.get("age", 0)):
                continue

        elif condi_type_age == "<":
            if age >= int(c.get("age", 0)):
                continue

        elif condi_type_age == "<=":
            if age > int(c.get("age", 0)):
                continue

        elif condi_type_age == "between":
            age1 = int(c.get("age", 0))
            age2 = int(c.get("age2", 0))
            if not (age1 <= age <= age2):
                continue

        # ---------- ค่า Test_Result ----------
        condi_type = c.get("condiType")
        r1 = float(c.get("result1"))
        r2 = float(c.get("result2")) if c.get("result2") else None

        match = False

        if condi_type == ">":
            match = test_result > r1

        elif condi_type == ">=":
            match = test_result >= r1

        elif condi_type == "<":
            match = test_result < r1

        elif condi_type == "<=":
            match = test_result <= r1

        elif condi_type == "between":
            match = r1 <= test_result <= r2

        if match:
            return {
                "condiId": c.get("condiId"),
                "condiInterpretId": c.get("condiInterpretId"),
                "condiType": condi_type,
                "ref": c.get("refEng"),
                "unit": c.get("unit"),
            }

    return None


def parse_bp(bp_str):
    s, d = bp_str.split("/")
    return int(s), int(d)


def check_range(bp, r1, r2, cond):
    s, d = bp
    r1s, r1d = parse_bp(r1)

    if cond == "<":
        return (s < r1s) or (d < r1d)

    if cond == ">=":
        return (s >= r1s) or (d >= r1d)

    if cond == "between":
        r2s, r2d = parse_bp(r2)
        return (r1s <= s <= r2s) or (r1d <= d <= r2d)

    return False


def get_bp_interpret_id(result_bp, data):
    s, d = map(int, result_bp.split("/"))

    # ตรวจความดันต่ำก่อน
    if s < 90 or d < 60:
        return "001001"

    matches = []

    for row in data:
        r1s, r1d = map(int, row["result1"].split("/"))

        if row["condiType"] == "between":
            r2s, r2d = map(int, row["result2"].split("/"))

            if (r1s <= s <= r2s) or (r1d <= d <= r2d):
                matches.append(row)

        elif row["condiType"] == ">=":
            if s >= r1s or d >= r1d:
                matches.append(row)

    if matches:
        return max(matches, key=lambda x: int(x["condiId"]))["condiInterpretId"]

    return None

    return max(matches, key=lambda x: int(x["condiId"]))["condiInterpretId"]


def egfr(gender_code, cre, age):
    if age <= 0:
        return ""

    try:
        cre = float(cre)
        age = int(age)

        if gender_code == 2:  # หญิง
            g = 144
            if cre <= 0.7:
                gfr = g * (cre / 0.7) ** -0.329 * (0.993 ** age)
            else:
                gfr = g * (cre / 0.7) ** -1.209 * (0.993 ** age)

        elif gender_code == 1:  # ชาย
            g = 141
            if cre <= 0.9:
                gfr = g * (cre / 0.9) ** -0.411 * (0.993 ** age)
            else:
                gfr = g * (cre / 0.9) ** -1.209 * (0.993 ** age)
        else:
            return ""

        return f"{gfr:.2f}"

    except (TypeError, ValueError):
        return ""
