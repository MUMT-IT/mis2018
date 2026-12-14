import os
import mimetypes
import uuid
from calendar import monthrange
from io import BytesIO
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
from sqlalchemy import extract, inspect, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from functools import wraps
import re
from types import SimpleNamespace
from flask import (
    after_this_request,
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template as _render_template,
    request,
    session,
    send_file,
    send_from_directory,
    url_for,
)
from flask_login import current_user, login_required as flask_login_required
from flask_principal import PermissionDenied
from flask_wtf.csrf import CSRFError
from flask_mail import Message
from app.roles import (
    cash_management_coordinator_permission,
    finance_permission,
)
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import joinedload
from werkzeug.utils import secure_filename
from werkzeug.exceptions import Forbidden

from .borrowing_ticket_eligibility import (
    ACTIVE_BORROWING_MESSAGE,
    TEMPORARY_EMPLOYEE_MESSAGE,
    calculate_borrowing_ticket_eligibility,
)
from .categories import CATEGORY_CHOICES, parse_return_item_categories
from .forms import BorrowingTicketForm, FundRequestForm, BankAccountInfoForm
from .models import db, BankAccountInfo, BorrowingTicket, CashAdvanceImportBatch, FinanceReportLog, FinanceReportLogItem, CashAdvanceAccountManager, ParcelReturnDetail, PettyCashClaimDetail, PettyCashClaimItem, PettyCashClaimProofFile, ReturnDetail, ReturnReceiptItem, ReturnProofFile, StaffAccount, ClosingDocument, ClosingDocumentLink, PettyCashSetting, CashManagementFinanceState, PettyCashFiscalYearCarryover, FundRequest, FundRequestItem, document_petty_claim_association, document_return_association, return_borrowing_ticket_association, parcel_borrowing_ticket_association, PettyCashFiscalYearTopUpTransfer
from .models import status_code_for_record, status_name_for_record
from .status_codes import DEFAULT_STATUS_CODES
from .email_utils import (
    generate_finance_notification_email_content,
    generate_notification_email_content,
    latest_rejection_comment,
)
from . import advance_payment as bp
from .date_utils import (
    coerce_date as _coerce_date,
    normalize_reference_date,
    parse_date,
    parse_datetime,
)
from .legacy_xls import (
    check_legacy_contracts,
    legacy_borrower_name_key,
    LegacyXlsError,
    MAX_FILE_BYTES as LEGACY_XLS_MAX_FILE_BYTES,
    parse_legacy_cash_advance_xls,
)
from .receivables_report import (
    borrower_name_parts, build_receivable_row, generate_receivables_xls, generate_individual_debtors_xls,
    generate_outstanding_debt_xls, generate_borrowing_register_xls,
    _fund_register_rows, generate_fund_register_xls,
)
from app.main import mail
from app.models import CostCenter, IOCode, Org, ProductCode
from app.staff.models import StaffHeadPosition, StaffPersonalInfo
from app.staff.views import get_all_employees
from app.docs_query.models import DocsQueryDocument, DocsQueryTag


def _upload_root():
    return current_app.config.get(
        "UPLOAD_FOLDER",
        os.path.join(current_app.root_path, "static", "uploads"),
    )


def render_template(template_name, *args, **kwargs):
    """Render AdvancePayment templates without changing every route call."""
    if isinstance(template_name, str) and "/" not in template_name:
        template_name = f"advance_payment/{template_name}"
    kwargs.setdefault("advance_payment_user", current_user)
    kwargs.setdefault("advance_payment_role", _current_module_role())
    available_roles = set(_available_module_roles(current_user))
    custodian_settings = (
        _petty_cash_settings_for_custodian(current_user)
        if current_user.is_authenticated
        else []
    )
    managed_cash_advance_accounts = (
        _cash_advance_accounts_for_manager(current_user)
        if current_user.is_authenticated
        else []
    )
    is_custodian = bool(custodian_settings)
    is_cash_advance_manager = bool(managed_cash_advance_accounts)
    kwargs.setdefault(
        "advance_payment_can_switch_systems",
        current_user.is_authenticated
        and (
            FINANCE_SYSTEM not in available_roles
            or bool(custodian_settings)
            or is_cash_advance_manager
        ),
    )
    kwargs.setdefault(
        "advance_payment_can_use_finance",
        FINANCE_SYSTEM in available_roles,
    )
    kwargs.setdefault("petty_cash_settings", custodian_settings)
    kwargs.setdefault("advance_payment_is_custodian", is_custodian)
    kwargs.setdefault(
        "advance_payment_is_org_head",
        current_user.is_authenticated and _is_staff_org_head(current_user),
    )
    kwargs.setdefault(
        "advance_payment_is_cash_advance_manager",
        is_cash_advance_manager,
    )
    kwargs.setdefault(
        "selected_petty_cash_setting_id",
        session.get(PETTY_CASH_SETTING_SESSION_KEY),
    )
    kwargs.setdefault("cash_mng_finance_open", _is_cash_mng_finance_open())
    kwargs.setdefault("return_detail_is_cash", _return_detail_is_cash)
    kwargs.setdefault("can_download_return_detail", can_download_return_detail)
    return _render_template(template_name, *args, **kwargs)


def _store_uploaded_file(file_storage, folder):
    """Store an advance-payment attachment in S3, with a local fallback."""
    if not file_storage or not file_storage.filename:
        raise ValueError("missing_file")

    original_name = os.path.basename(file_storage.filename)
    safe_name = secure_filename(original_name) or "attachment"
    stored_name = f"{uuid.uuid4().hex}_{safe_name}"
    folder = folder.replace("\\", "/").strip("/")
    payload = file_storage.read()
    if not payload:
        raise ValueError("empty_file")

    try:
        from app.main import S3_BUCKET_NAME, s3

        if S3_BUCKET_NAME:
            key = f"advance_payment/{folder}/{stored_name}"
            s3.put_object(
                Bucket=S3_BUCKET_NAME,
                Key=key,
                Body=payload,
                ContentType=file_storage.mimetype or "application/octet-stream",
            )
            return key
    except Exception:
        current_app.logger.exception("Could not store advance-payment file in S3")

    local_folder = os.path.join(_upload_root(), folder)
    os.makedirs(local_folder, exist_ok=True)
    with open(os.path.join(local_folder, stored_name), "wb") as output:
        output.write(payload)
    return f"uploads/{folder}/{stored_name}"


@bp.app_template_filter("advance_payment_file_url")
def advance_payment_file_url(reference):
    """Build a usable URL for legacy local refs and new S3 refs."""
    if not reference:
        return ""
    if reference.startswith(("http://", "https://", "//")):
        return reference
    if reference.startswith("/static/"):
        return reference
    if reference.startswith("advance_payment/"):
        return url_for("s3_asset_proxy", key=reference)
    return url_for("static", filename=reference.lstrip("/"))


@bp.app_template_filter("latest_rejection_comment")
def latest_rejection_comment_filter(value):
    """Show the newest rejection while keeping the full database history."""
    return latest_rejection_comment(value)


def _validation_error_response(message, status_code=422):
    """Return a non-navigating validation response for AJAX form submissions."""
    return jsonify(ok=False, message=message), status_code


def _validation_redirect_response(message, location=None):
    """Return validation errors without navigating away from the submitted page."""
    return _validation_error_response(message)

COORDINATOR_ROLE = "cash_management_coordinator"
ADVANCE_PAYMENT_SYSTEM = "advance_payment"
PETTY_CASH_SYSTEM = "petty_cash"
FINANCE_SYSTEM = "finance"
ADVANCE_PAYMENT_READ_ONLY_MESSAGE = (
    "ไม่สามารถเพิ่ม แก้ไข หรือส่งข้อมูลได้เนื่องจากอยู่ในช่วงปิดปีงบประมาณ"
)
REVOLVING_FUND_TOTAL_BUDGET = Decimal("12000000.00")
AVAILABLE_SYSTEMS = (FINANCE_SYSTEM, PETTY_CASH_SYSTEM, ADVANCE_PAYMENT_SYSTEM)
PETTY_CASH_SETTING_SESSION_KEY = "advance_payment_petty_cash_setting_id"
FUND_REQUEST_FORM_PETTY_CASH = "petty_cash"
FUND_REQUEST_FORM_INTEREST = "interest"
FUND_REQUEST_FORM_BORROWING_TICKET = "borrowing"
FUND_REQUEST_FORM_REDUCTION = "reduction"
FUND_REQUEST_REDUCTION_PURPOSE = "เบิกเงินยืมเพื่อลดวงเงินตามปีงบประมาณ"
FUND_REQUEST_REDUCTION_ITEM_DESCRIPTION = "เบิกลดวงเงินจัดสรรเงินสดย่อย"
PETTY_CASH_TRANSFER_NONE = 0
PETTY_CASH_TRANSFER_TOP_UP = 1
PETTY_CASH_TRANSFER_REDUCTION = 2
MAX_RETURN_LINKED_TICKETS = 2


def _status_entry(status_group, code=None):
    cache = g.setdefault("advance_payment_status_entries", {})
    if status_group not in cache:
        rows = db.session.connection().execute(
            text("SELECT id, code, name FROM advance_payment_statuses WHERE status_group = :status_group"),
            {"status_group": status_group},
        ).all()
        cache[status_group] = {
            status_code: (status_id, status_name)
            for status_id, status_code, status_name in rows
        }
    codes = cache[status_group]
    code = code if code is not None else DEFAULT_STATUS_CODES[status_group]
    if code not in codes:
        raise LookupError(f"Status code {code!r} is missing for status_group {status_group}")
    return codes[code]


def _status_id(status_group, *, code=None):
    return _status_entry(status_group, code)[0]


def _status_name(status_group, code):
    return _status_entry(status_group, code)[1]


@bp.app_context_processor
def advance_payment_status_template_helpers():
    """Expose editable catalog labels without exposing them to workflow logic."""
    return {"advance_payment_status_name": _status_name}


_STATUS_GROUP_BY_MODEL = {
    BorrowingTicket: "borrowing_ticket",
    ReturnDetail: "return_detail",
    ParcelReturnDetail: "parcel_return",
    FundRequest: "fund_request",
    PettyCashClaimDetail: "petty_cash_claim",
}


def _status_group_for_record(record):
    for model, group in _STATUS_GROUP_BY_MODEL.items():
        if isinstance(record, model):
            return group
    raise TypeError(f"Unsupported status record: {type(record).__name__}")


def _status_id_for_record(record, code):
    return _status_id(_status_group_for_record(record), code=code)


def _status_ids(status_group, codes):
    return [_status_id(status_group, code=code) for code in codes]


def _status_ids_for_record(record, codes):
    return _status_ids(_status_group_for_record(record), codes)


FUND_REQUEST_STATUS_STEPS = ("PENDING", "APPROVED", "WITHDRAWN", "CLAIMS_SUBMITTED", "SETTLED")
RETURN_DETAIL_BOUNCED_CODE = "CLOSING_REJECTED"
CASH_TRANSFER_CODE = "CASH_TRANSFER_COMPLETED"
PARCEL_RETURN_CONFIRMED_CODE = "APPROVED"
ADVANCE_PAYMENT_EMAIL_RECIPIENT_ROLE = "advance_payment_email_recipient"
DIRECT_LEGACY_CLAIM_NOTE = "รายการย้อนหลังที่ฝ่ายการเงินบันทึกโดยตรง"
RETURN_DETAIL_EDITABLE_CODES = {
    "PENDING",
    "REJECTED",
    "EDIT_CONFIRMATION_REQUIRED",
    RETURN_DETAIL_BOUNCED_CODE,
}
PETTY_CASH_CLAIM_EDITABLE_CODES = {
    "PENDING",
    "REJECTED",
    "DRAFT",
    "EDIT_CONFIRMATION_REQUIRED",
    "CASH_RETURNED",
}
edit_window_days = 10


def _closed_fund_request_status(fund_request):
    return (
        "CLAIM_CANCELLED"
        if getattr(fund_request, "approved_at", None)
        else "REJECTED"
    )


def _append_rejection_comment(existing_comment, new_comment, actor_label, actor_name):
    """Append an auditable rejection entry without changing older entries."""
    existing_comment = str(existing_comment or "").strip()
    history_count = len(
        re.findall(r"(?m)^ครั้งที่\s+\d+\s*:", existing_comment)
    )
    if existing_comment and history_count == 0:
        # Treat a legacy plain-text reason as the first preserved history entry.
        history_count = 1
    formatted_comment = (
        f"ครั้งที่ {history_count + 1}: {new_comment} "
        f"{actor_label}: {actor_name} เมื่อ: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    )
    return (
        f"{existing_comment}\n{formatted_comment}"
        if existing_comment
        else formatted_comment
    )


def _fund_request_is_borrowing_passthrough(fund_request):
    """Return whether a fund request only transfers money to a loan contract."""
    return (
        str(getattr(fund_request, "form_type", "") or "").strip()
        == FUND_REQUEST_FORM_BORROWING_TICKET
    )


def _borrowing_passthrough_validation_message():
    return (
        "กรุณาส่งเอกสารส่งใช้เงินยืมที่สัญญาเงินยืมโดยตรง"
    )

from .pdf_utils import (
    generate_fnar02_pdf,
    generate_fnar02_docx,
    _get_leave_approver_signatures,
    build_reminder_letter,
    generate_overdue_reminders_pdf,
    generate_fund_request_pdf,
    generate_petty_claim,
    generate_petty_claim_docx,
    generate_ticket_return,
    generate_petty_cash_monthly_report_pdf,
    append_petty_cash_monthly_attachments,
    summarize_petty_cash_month,
)

INTEREST_PERIOD_MONTH_LABELS = {
    "06": "มิถุนายน",
    "12": "ธันวาคม",
}

BANK_ACCOUNT_TYPE_LABELS = {
    "petty_cash": "เงินสดย่อย",
    "cash_advance": "เงินยืม",
}

PARCEL_RETURN_TYPE_LABELS = {
    1: "ว-119",
    5: "ว-5763",
}

CIRCULAR_RETURN_REFERENCE_DRIVE_ID = "1ZhYI4pAD4sOSV0LlkaTAM--HnA4ugatE"

MODULE_ROLE_LABELS = {
    FINANCE_SYSTEM: "ฝ่ายการเงิน",
    PETTY_CASH_SYSTEM: "ระบบเงินสดย่อย",
    ADVANCE_PAYMENT_SYSTEM: "ระบบเงินยืมทดรองจ่าย",
}

def convert_to_fiscal_year(date):
    if date.month in [10, 11, 12]:
        return date.year + 1
    else:
        return date.year


def _get_fiscal_year_date_range(value):
    """Return the fiscal year number and its inclusive Gregorian date range."""
    fiscal_year = convert_to_fiscal_year(value)
    return (
        fiscal_year,
        date(fiscal_year - 1, 10, 1),
        date(fiscal_year, 9, 30),
    )


def _current_petty_cash_fiscal_year():
    return convert_to_fiscal_year(datetime.now(ZoneInfo("Asia/Bangkok")).date())


def _is_cash_mng_finance_open():
    """Default to open until the singleton state row is first created."""
    state = db.session.query(CashManagementFinanceState).filter_by(id=1).first()
    return state is None or bool(state.is_open)


def _petty_cash_budget_zero():
    return Decimal("0.00")

def _is_coordinator_role(role):
    return role == COORDINATOR_ROLE


def _is_petty_cash_role(role):
    return role == PETTY_CASH_SYSTEM


def _dashboard_endpoint_for_role(role):
    role = role or _current_module_role()
    if _selected_system() == PETTY_CASH_SYSTEM:
        return "advance_payment.staff_fund_request_history"
    if role == FINANCE_SYSTEM:
        return "advance_payment.finance_dashboard"
    return "advance_payment.coordinator_dashboard"


def _dashboard_party_label(role):
    if _is_coordinator_role(role):
        return "ผู้ประสานงาน"
    if _is_petty_cash_role(role):
        return "ผู้ดูแลเงินสดย่อย"
    return "ผู้ใช้งาน"


def _bank_account_type_label(record_type):
    return BANK_ACCOUNT_TYPE_LABELS.get((record_type or "").strip(), "ไม่พบข้อมูลประเภท")


def _normalize_lookup_value(value):
    return re.sub(r"\s+", "", str(value or "").strip()).lower()


def _normalize_interest_period_value(period_value):
    normalized = (period_value or "").strip()
    if not normalized:
        return ""

    short_match = re.fullmatch(r"(\d{2})/(\d{4})", normalized)
    if short_match:
        month_code, year_be = short_match.groups()
        if month_code in INTEREST_PERIOD_MONTH_LABELS:
            return f"{month_code}/{year_be}"
        return normalized

    long_match = re.search(r"(มิถุนายน|ธันวาคม)\s*พ\.?ศ\.?\s*(\d{4})", normalized)
    if long_match:
        month_name, year_be = long_match.groups()
        month_code = {label: code for code, label in INTEREST_PERIOD_MONTH_LABELS.items()}.get(month_name)
        if month_code:
            return f"{month_code}/{year_be}"

    return normalized


def _format_interest_period_label(period_value):
    normalized = _normalize_interest_period_value(period_value)
    short_match = re.fullmatch(r"(\d{2})/(\d{4})", normalized)
    if short_match:
        month_code, year_be = short_match.groups()
        month_name = INTEREST_PERIOD_MONTH_LABELS.get(month_code)
        if month_name:
            return f"{month_name} {year_be}"
    return normalized


def _interest_receipt_date(period_value):
    """Return the bank's fixed interest receipt date for an interest period."""
    normalized = _normalize_interest_period_value(period_value)
    period_match = re.fullmatch(r"(06|12)/(\d{4})", normalized)
    if not period_match:
        return None

    month_code, buddhist_year = period_match.groups()
    try:
        return date(int(buddhist_year) - 543, int(month_code), 25)
    except (TypeError, ValueError):
        return None


def _get_staff_org(staff):
    if not staff:
        return None

    personal_info = getattr(staff, "personal_info", None)
    org = getattr(personal_info, "org", None)
    return org


def _find_dean_name(org=None):
    """Return the current dean name from staff head-position records."""
    query = db.session.query(StaffHeadPosition).filter(
        func.replace(StaffHeadPosition.position, " ", "").contains("คณบดีคณะเทคนิคการแพทย์")
    )
    if org is not None and getattr(org, "id", None):
        scoped = query.filter(StaffHeadPosition.org_id == org.id).order_by(
            StaffHeadPosition.id.desc()
        ).first()
        if scoped is not None:
            dean = getattr(scoped, "staff", None)
            person = getattr(dean, "personal_info", None)
            return getattr(person, "fullname", None) if person is not None else None
    record = query.order_by(StaffHeadPosition.id.desc()).first()
    dean = getattr(record, "staff", None) if record is not None else None
    person = getattr(dean, "personal_info", None)
    return getattr(person, "fullname", None) if person is not None else None


def _is_staff_org_head(staff):
    org = _get_staff_org(staff)
    return bool(
        org
        and getattr(org, "head", None)
        and getattr(org, "head", None) == getattr(staff, "email", None)
    )

def _get_staff_department_name(staff, default=None):
    org = _get_staff_org(staff)
    if org and getattr(org, "name", None):
        return org.name
    return default or getattr(staff, "department", None) or default


def _fund_request_requester_name(fund_request, default=""):
    requester = _get_user_by_id(getattr(fund_request, "requester_id", None))
    ticket = getattr(fund_request, "borrowing_ticket", None)
    return (getattr(ticket, "borrower_name", None) if ticket else None) or getattr(requester, "name", None) or default


def _fund_request_requester_position(fund_request, default=""):
    requester = _get_user_by_id(getattr(fund_request, "requester_id", None))
    return getattr(requester, "position", None) or default


def _fund_request_department_name(fund_request, default="ไม่ระบุหน่วยงาน"):
    setting = getattr(fund_request, "petty_cash_setting", None)
    if setting:
        return getattr(setting, "department_name", None) or default
    org = getattr(fund_request, "org", None)
    if org is None:
        org = db.session.query(Org).get(getattr(fund_request, "org_id", None))
    return getattr(org, "name", None) or default


def _fund_request_account_number(fund_request, default=""):
    ticket = getattr(fund_request, "borrowing_ticket", None)
    if ticket and getattr(ticket, "account_number", None):
        return ticket.account_number
    setting = getattr(fund_request, "petty_cash_setting", None)
    if setting is None:
        request_date = _coerce_date(
            getattr(fund_request, "request_date", None)
            or getattr(fund_request, "created_at", None)
        )
        fiscal_year = convert_to_fiscal_year(request_date) if request_date else _current_petty_cash_fiscal_year()
        org_id = getattr(fund_request, "org_id", None)
        if org_id:
            setting = (
                db.session.query(PettyCashSetting)
                .filter_by(org_id=org_id, fiscal_year=fiscal_year)
                .order_by(PettyCashSetting.valid.desc(), PettyCashSetting.id.desc())
                .first()
            )
    return getattr(setting, "account_number", None) or default


def _bank_account_search_info(account):
    if not account:
        return "", ""

    account_name = getattr(account, "thai_name", None) or getattr(account, "name", None) or ""
    account_number = getattr(account, "account_number", None) or ""
    return account_name, account_number


def _org_search_info(org):
    if not org:
        return None, "", ""

    return getattr(org, "id", None), getattr(org, "name", None) or getattr(org, "en_name", None) or "", getattr(org, "display_name", None) or getattr(org, "name", None) or getattr(org, "en_name", None) or ""


def _resolve_org_by_department_name(dept_name):
    normalized = _normalize_lookup_value(dept_name)
    if not normalized:
        return None

    query = db.session.query(Org)
    raw_name = str(dept_name or "").strip()
    if raw_name.isdigit():
        org = query.filter_by(id=int(raw_name)).first()
        if org:
            return org

    for org in query.all():
        org_names = [
            _normalize_lookup_value(getattr(org, "name", None)),
            _normalize_lookup_value(getattr(org, "en_name", None)),
        ]
        if normalized in org_names:
            return org
        if any(candidate and (normalized in candidate or candidate in normalized) for candidate in org_names):
            return org

    return None


def _fund_request_org_filter(query, org, legacy_department_name=None):
    """Scope fund requests by their normalized organization foreign key."""
    if org and getattr(org, "id", None):
        return query.filter(FundRequest.org_id == org.id)
    return query.filter(False)


def _setting_org(setting):
    if not setting:
        return None
    org = getattr(setting, "org", None)
    return org or _resolve_org_by_department_name(getattr(setting, "department_name", None))


def _fund_request_setting_filter(query, setting, *, include_legacy=True):
    """Scope fund requests to one petty-cash setting, with a legacy fallback."""
    setting_id = getattr(setting, "id", None) if setting else None
    if not setting_id:
        return query.filter(False)

    scopes = [FundRequest.petty_cash_setting_id == setting_id]
    if include_legacy:
        org_id = getattr(setting, "org_id", None)
        fiscal_year = getattr(setting, "fiscal_year", None)
        if org_id and fiscal_year:
            year_start = date(fiscal_year - 1, 10, 1)
            year_end = date(fiscal_year, 9, 30)
            scopes.append(
                and_(
                    FundRequest.petty_cash_setting_id.is_(None),
                    FundRequest.org_id == org_id,
                    FundRequest.request_date >= year_start,
                    FundRequest.request_date <= year_end,
                )
            )
    return query.filter(or_(*scopes))


def _exclude_legacy_fund_request_claims(query):
    """Exclude prior-year claims that must not affect the current summary."""
    legacy_fund_request_ids = db.session.query(FundRequest.id).filter(
        FundRequest.is_legacy_import.is_(True),
    )
    return query.filter(
        or_(
            PettyCashClaimDetail.fund_request_id.is_(None),
            PettyCashClaimDetail.fund_request_id.notin_(legacy_fund_request_ids),
        ),
        or_(
            PettyCashClaimDetail.fund_request_id.isnot(None),
            func.trim(func.coalesce(PettyCashClaimDetail.note, ""))
            != DIRECT_LEGACY_CLAIM_NOTE,
        ),
    )


def _org_account_controller(org):
    if not org:
        return None

    # Use the staff_account_id explicitly selected in petty-cash settings.
    setting = (
        db.session.query(PettyCashSetting)
        .filter_by(org_id=org.id, fiscal_year=_current_petty_cash_fiscal_year(), valid=True)
        .first()
    )
    custodian_id = getattr(setting, "custodian_id", None) if setting else None
    controller = db.session.query(StaffAccount).filter_by(id=custodian_id).first() if custodian_id else None
    if controller:
        return {
            "name": getattr(controller, "name", "") or getattr(controller, "fullname", "") or getattr(controller, "email", ""),
            "position": getattr(controller, "position", "") or "ไม่พบข้อมูลตำแหน่ง",
            "email": getattr(controller, "email", ""),
        }

    return None


def _get_staff_accounts_from_directory():
    """Load active staff from the staff directory before any module filtering."""
    response = get_all_employees()
    payload = response.get_json(silent=True) or {}
    employee_ids = [
        employee.get("id")
        for employee in payload.get("results", [])
        if employee.get("id") is not None
    ]
    if not employee_ids:
        return []

    accounts = (
        db.session.query(StaffAccount)
        .filter(StaffAccount.personal_id.in_(employee_ids))
        .all()
    )
    accounts_by_personal_id = {account.personal_id: account for account in accounts}
    return [
        accounts_by_personal_id[personal_id]
        for personal_id in employee_ids
        if personal_id in accounts_by_personal_id
    ]


def _get_coordinator_dashboard_users(staff):
    """Return proxy borrower choices across every organization the staff manages."""
    users = _get_staff_accounts_from_directory()
    if _current_module_role() == COORDINATOR_ROLE:
        return users

    custodian_settings = _petty_cash_settings_for_custodian(staff)
    managed_org_ids = {
        getattr(setting, "org_id", None)
        or getattr(getattr(setting, "org", None), "id", None)
        for setting in custodian_settings
    }
    managed_org_ids.update(
        getattr(account, "org_id", None)
        or getattr(getattr(account, "org", None), "id", None)
        for account in _cash_advance_accounts_for_manager(staff)
    )
    managed_org_ids.discard(None)
    if not managed_org_ids:
        return [staff]

    return [
        user
        for user in users
        if getattr(getattr(user, "personal_info", None), "org_id", None) in managed_org_ids
    ]


def _fund_request_custodian_id(fund_request):
    setting = getattr(fund_request, "petty_cash_setting", None)
    if setting is None and getattr(fund_request, "petty_cash_setting_id", None):
        setting = db.session.query(PettyCashSetting).get(fund_request.petty_cash_setting_id)
    return getattr(setting, "custodian_id", None)


def _fund_request_org_head(fund_request):
    """Resolve the approving head from the request's petty-cash setting org."""
    setting = getattr(fund_request, "petty_cash_setting", None)
    if setting is None and getattr(fund_request, "petty_cash_setting_id", None):
        setting = db.session.query(PettyCashSetting).get(
            fund_request.petty_cash_setting_id
        )

    org = getattr(setting, "org", None)
    if org is None and getattr(setting, "org_id", None):
        org = db.session.query(Org).get(setting.org_id)
    if org is None:
        return None

    candidate_org_ids = []
    setting_org_id = getattr(org, "id", None)
    if setting_org_id is not None:
        candidate_org_ids.append(setting_org_id)

    for candidate_org_id in candidate_org_ids:
        candidate_org = (
            org
            if getattr(org, "id", None) == candidate_org_id
            else db.session.query(Org).get(candidate_org_id)
        )
        head_identifier = (getattr(candidate_org, "head", None) or "").strip()
        head_account = (
            db.session.query(StaffAccount)
            .filter(StaffAccount.email == head_identifier)
            .first()
            if head_identifier
            else None
        )

        head_position_query = db.session.query(StaffHeadPosition).filter(
            StaffHeadPosition.org_id == candidate_org_id
        )
        if head_account is not None:
            head_position_query = head_position_query.filter(
                StaffHeadPosition.staff_account_id == head_account.id
            )
        head_position = (
            head_position_query
            .order_by(StaffHeadPosition.id.desc())
            .first()
        )
        if head_position is None:
            continue

        resolved_account = getattr(head_position, "staff", None) or head_account
        personal_id = getattr(resolved_account, "personal_id", None)
        if personal_id is None:
            continue
        personal_info = getattr(resolved_account, "personal_info", None)
        if personal_info is None:
            personal_info = (
                db.session.query(StaffPersonalInfo)
                .filter(StaffPersonalInfo.id == personal_id)
                .first()
            )
        if personal_info is not None:
            return resolved_account

    # Match the PDF fallback: walk up the org hierarchy, resolve Org.head as
    # StaffAccount.email, then follow personal_id to StaffPersonalInfo.
    visited_org_ids = set()
    while org is not None:
        org_key = getattr(org, "id", None) or id(org)
        if org_key in visited_org_ids:
            break
        visited_org_ids.add(org_key)

        head_identifier = (getattr(org, "head", None) or "").strip()
        if head_identifier:
            head_account = (
                db.session.query(StaffAccount)
                .filter(StaffAccount.email == head_identifier)
                .first()
            )
            personal_id = getattr(head_account, "personal_id", None)
            personal_info = (
                db.session.query(StaffPersonalInfo)
                .filter(StaffPersonalInfo.id == personal_id)
                .first()
                if personal_id
                else None
            )
            if head_account is not None and personal_info is not None:
                return head_account

        parent_id = getattr(org, "parent_id", None)
        org = db.session.query(Org).get(parent_id) if parent_id else None
    return None


def _staff_accounts_match(left, right):
    """Match two login/account records that represent the same staff member."""
    if left is None or right is None:
        return False

    left_id = getattr(left, "id", None)
    right_id = getattr(right, "id", None)
    if left_id is not None and right_id is not None and left_id == right_id:
        return True

    left_personal_id = getattr(left, "personal_id", None)
    right_personal_id = getattr(right, "personal_id", None)
    if (
        left_personal_id is not None
        and right_personal_id is not None
        and left_personal_id == right_personal_id
    ):
        return True

    left_email = (getattr(left, "email", None) or "").strip().casefold()
    right_email = (getattr(right, "email", None) or "").strip().casefold()
    return bool(left_email and right_email and left_email == right_email)


def _is_fund_request_org_head(user, fund_request):
    return _staff_accounts_match(user, _fund_request_org_head(fund_request))


def _fund_request_signature_state(fund_request):
    """Return signature timestamps for the requester and custodian roles."""
    creator_id = getattr(fund_request, "creator_id", None)
    requester_id = getattr(fund_request, "requester_id", None)
    custodian_id = _fund_request_custodian_id(fund_request)
    confirmed_by_id = getattr(fund_request, "confirmed_by_id", None)

    requester_signed_at = (
        getattr(fund_request, "created_at", None)
        if creator_id == requester_id
        else (
            getattr(fund_request, "confirmed_at", None)
            if confirmed_by_id == requester_id
            else None
        )
    )
    custodian_signed_at = (
        getattr(fund_request, "created_at", None)
        if creator_id == custodian_id
        else (
            getattr(fund_request, "confirmed_at", None)
            if confirmed_by_id == custodian_id
            else None
        )
    )
    return {
        "requester_signed_at": requester_signed_at,
        "custodian_signed_at": custodian_signed_at,
        "requester_signed": requester_signed_at is not None,
        "custodian_signed": custodian_signed_at is not None,
    }


def _fund_request_can_be_edited(user, fund_request):
    """Allow creator edits before another actor, or custodian edits pre-approval."""
    user_id = getattr(user, "id", None)
    creator_id = getattr(fund_request, "creator_id", None)
    if (
        not user_id
        or getattr(fund_request, "is_legacy_import", False)
        or fund_request.status_id != _status_id("fund_request", code="PENDING")
    ):
        return False

    if user_id == _fund_request_custodian_id(fund_request):
        return getattr(fund_request, "approved_at", None) is None

    if creator_id != user_id:
        return False

    for timestamp_attr, actor_attr in (
        ("confirmed_at", "confirmed_by_id"),
        ("approved_at", "approved_by_id"),
    ):
        acted_at = getattr(fund_request, timestamp_attr, None)
        actor_id = getattr(fund_request, actor_attr, None)
        if actor_id not in {None, creator_id}:
            return False
        # A timestamp without an actor cannot be proven to belong to the creator.
        if acted_at and actor_id != creator_id:
            return False

    return True


def _fund_request_note_can_be_edited(user, fund_request):
    """Allow request participants and its org head to edit the note at any stage."""
    user_id = getattr(user, "id", None)
    return bool(
        user_id
        and fund_request
        and fund_request.form_type == FUND_REQUEST_FORM_PETTY_CASH
        and (
            user_id in {
                getattr(fund_request, "creator_id", None),
                getattr(fund_request, "requester_id", None),
                _fund_request_custodian_id(fund_request),
            }
            or _is_fund_request_org_head(user, fund_request)
        )
    )


def _can_download_fund_request_pdf(user, fund_request):
    """Allow the org head, custodian, creator, or requester to export PDF."""
    user_id = getattr(user, "id", None)
    if not user_id or fund_request is None:
        return False

    if user_id in {
        getattr(fund_request, "creator_id", None),
        getattr(fund_request, "requester_id", None),
    }:
        return True
    if _is_fund_request_org_head(user, fund_request):
        return True

    setting = getattr(fund_request, "petty_cash_setting", None)
    if setting is None and getattr(fund_request, "petty_cash_setting_id", None):
        setting = db.session.query(PettyCashSetting).get(
            fund_request.petty_cash_setting_id
        )
    return _is_petty_cash_custodian(user, setting)


def _fund_request_expected_confirmer_id(fund_request):
    signatures = _fund_request_signature_state(fund_request)
    if not signatures["requester_signed"]:
        return getattr(fund_request, "requester_id", None)
    if not signatures["custodian_signed"]:
        return _fund_request_custodian_id(fund_request)
    return None


def _fund_request_requires_separate_head_requester_confirmation(fund_request):
    """Require two head actions when the custodian creates for the head."""
    creator_id = getattr(fund_request, "creator_id", None)
    custodian_id = _fund_request_custodian_id(fund_request)
    requester = _get_user_by_id(getattr(fund_request, "requester_id", None))
    head = _fund_request_org_head(fund_request)
    return bool(
        creator_id
        and creator_id == custodian_id
        and _staff_accounts_match(requester, head)
    )


def _fund_request_is_fully_approved(fund_request):
    signatures = _fund_request_signature_state(fund_request)
    return bool(
        signatures["requester_signed"]
        and signatures["custodian_signed"]
        and getattr(fund_request, "approved_at", None)
        and getattr(fund_request, "approved_by_id", None)
    )


def _sync_fund_request_approval_status(fund_request):
    if (
        fund_request.status_id == _status_id("fund_request", code="PENDING")
        and _fund_request_is_fully_approved(fund_request)
    ):
        fund_request.status_id = _status_id_for_record(fund_request, "APPROVED")
    return fund_request.status_id


def _serialize_org_department(org, *, include_child_orgs=False):
    if not org:
        return None

    included_orgs = {}
    pending_orgs = [org]
    while pending_orgs:
        current_org = pending_orgs.pop()
        current_org_id = getattr(current_org, "id", None)
        if current_org_id is None or current_org_id in included_orgs:
            continue
        included_orgs[current_org_id] = current_org
        if include_child_orgs:
            pending_orgs.extend(getattr(current_org, "children", None) or [])

    staff_members = []
    for staff in _get_staff_accounts_from_directory():
        if not staff:
            continue
        personal_info = getattr(staff, "personal_info", None)
        staff_org = included_orgs.get(getattr(personal_info, "org_id", None))
        if staff_org is None:
            continue
        staff_members.append(
            {
                "id": getattr(staff, "id", None),
                "name": getattr(staff, "name", None) or getattr(staff, "fullname", None) or getattr(staff, "email", ""),
                "position": getattr(staff, "position", "") or "ไม่พบข้อมูลตำแหน่ง",
                "email": getattr(staff, "email", ""),
                "department": getattr(staff_org, "name", "") or "",
            }
        )

    controller = _org_account_controller(org)

    # Head-of-department data is maintained in staff_head_positions. Use the
    # latest position assigned to this organization as the source of truth.
    head_position_record = (
        StaffHeadPosition.query
        .filter_by(org_id=org.id)
        .order_by(StaffHeadPosition.id.desc())
        .first()
    )
    head_account = getattr(head_position_record, "staff", None) if head_position_record else None
    head_identifier = (getattr(org, "head", None) or "").strip()
    if head_account is None and head_identifier:
        head_account = StaffAccount.query.filter_by(email=head_identifier).first()

    head_name = (
        getattr(head_account, "name", None)
        or getattr(head_account, "fullname", None)
        or head_identifier
    )
    head_position = getattr(head_position_record, "position", None) or "ไม่พบข้อมูลตำแหน่ง"
    return {
        "org_id": org.id,
        "department_code": getattr(org, "en_name", None) or f"ORG-{org.id}",
        "department_name": org.name,
        "telephone_number": getattr(org, "phone_number", None) or "",
        "head_of_department": {
            "name": head_name or ".......................................................",
            "position": head_position,
            "email": "",
        },
        "account_controller": controller or {
            "name": ".......................................................",
            "position": "ไม่พบข้อมูลตำแหน่ง",
            "email": "",
        },
        "staff_members": staff_members,
    }


def _available_module_roles(staff):
    """Return the only roles that grant elevated access in this module."""
    if staff is None:
        return []

    role_names = {
        getattr(role, "role_need", None)
        for role in getattr(staff, "roles", []) or []
    }
    direct_role = getattr(staff, "role", None)
    if direct_role:
        role_names.add(direct_role)
    return [
        role
        for role in (COORDINATOR_ROLE, FINANCE_SYSTEM)
        if role in role_names
    ]


def _default_module_role(staff):
    roles = _available_module_roles(staff)
    if roles:
        return roles[0]
    return None


def _set_selected_system(system):
    if system is not None:
        session["advance_payment_system"] = system


def _petty_cash_settings_for_custodian(staff, fiscal_year=None):
    """Return active petty-cash settings assigned to a staff account."""
    staff_id = getattr(staff, "id", None)
    if not staff_id:
        return []

    current_fiscal_year = (
        fiscal_year
        if fiscal_year is not None
        else _current_petty_cash_fiscal_year()
    )
    return (
        db.session.query(PettyCashSetting)
        .filter(
            PettyCashSetting.custodian_id == staff_id,
            PettyCashSetting.fiscal_year == current_fiscal_year,
            PettyCashSetting.valid == True,
        )
        .order_by(PettyCashSetting.org_id.asc(), PettyCashSetting.id.asc())
        .all()
    )


def _cash_advance_accounts_for_manager(staff):
    """Return open cash-advance accounts assigned to a staff account."""
    staff_id = getattr(staff, "id", None)
    if not staff_id:
        return []

    return (
        db.session.query(BankAccountInfo)
        .join(
            CashAdvanceAccountManager,
            CashAdvanceAccountManager.bank_account_info_id == BankAccountInfo.id,
        )
        .filter(
            CashAdvanceAccountManager.staff_account_id == staff_id,
            BankAccountInfo.record_type == "cash_advance",
            BankAccountInfo.closed_at.is_(None),
        )
        .order_by(
            BankAccountInfo.org_id.asc(),
            BankAccountInfo.thai_name.asc(),
            BankAccountInfo.account_number.asc(),
        )
        .all()
    )


def _current_module_user():
    """Return the Flask-Login user; never authenticate from the session."""
    return current_user if current_user.is_authenticated else None


def _module_user_from_session():
    """Backward-compatible name; authentication still comes only from Flask-Login."""
    return _current_module_user()


def _ensure_module_role(staff, requested_role):
    if requested_role not in AVAILABLE_SYSTEMS:
        return None, "กรุณาเลือกระบบที่ต้องการใช้งาน"

    available_roles = set(_available_module_roles(staff))
    if requested_role == FINANCE_SYSTEM:
        role_names = {
            getattr(role, "role_need", None)
            for role in getattr(staff, "roles", []) or []
        }
        if getattr(staff, "role", None) != FINANCE_SYSTEM and FINANCE_SYSTEM not in role_names:
            return None, "บัญชีนี้ไม่มีสิทธิ์ใช้งานฝ่ายการเงิน"
        return requested_role, None

    return requested_role, None


def _selected_system():
    return session.get("advance_payment_system")


def _can_use_module_system(staff, system):
    if staff is None or getattr(staff, "is_authenticated", True) is False:
        return False
    if staff is not None and system in {PETTY_CASH_SYSTEM, ADVANCE_PAYMENT_SYSTEM}:
        return True
    available_roles = set(_available_module_roles(staff))
    if system == FINANCE_SYSTEM:
        return FINANCE_SYSTEM in available_roles
    return False


def _current_user_id():
    return current_user.id if current_user.is_authenticated else None


def _current_module_role():
    """Return the role selected for this Advance Payment session."""
    if not current_user.is_authenticated:
        return None

    selected_system = _selected_system()
    available_roles = set(_available_module_roles(current_user))
    if selected_system == FINANCE_SYSTEM:
        return FINANCE_SYSTEM if FINANCE_SYSTEM in available_roles else None
    if selected_system == PETTY_CASH_SYSTEM:
        setting = _resolve_petty_cash_setting(current_user)
        return PETTY_CASH_SYSTEM if _is_petty_cash_custodian(current_user, setting) else None
    if selected_system == ADVANCE_PAYMENT_SYSTEM and COORDINATOR_ROLE in available_roles:
        return COORDINATOR_ROLE
    return None


def module_role_required(permission, role, system):
    """Require both the selected module context and the user's permission."""
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(*args, **kwargs):
            if (
                request.method in {"GET", "HEAD", "OPTIONS"}
                and current_user.is_authenticated
                and _can_use_module_system(current_user, system)
            ):
                _set_selected_system(system)
            if _selected_system() != system:
                abort(403, description="ระบบงานที่เลือกไม่ตรงกับรายการนี้ กรุณากลับไปเลือกระบบงานให้ถูกต้อง แล้วเปิดรายการนี้ใหม่อีกครั้ง")
            if _current_module_role() != role:
                abort(403, description="บัญชีของคุณไม่มีสิทธิ์ดำเนินการรายการนี้ตามบทบาทที่ได้รับ")
            return view_func(*args, **kwargs)

        return flask_login_required(permission.require()(wrapped))

    return decorator


def module_system_required(systems):
    """Require login and access through one of the selected module systems."""
    allowed_systems = {systems} if isinstance(systems, str) else set(systems)

    def decorator(view_func):
        @wraps(view_func)
        def wrapped(*args, **kwargs):
            selected_system = _selected_system()
            if not (
                current_user.is_authenticated
                and selected_system in allowed_systems
                and _can_use_module_system(current_user, selected_system)
            ) and request.method in {"GET", "HEAD", "OPTIONS"}:
                selected_system = next(
                    (
                        system
                        for system in (
                            FINANCE_SYSTEM,
                            PETTY_CASH_SYSTEM,
                            ADVANCE_PAYMENT_SYSTEM,
                        )
                        if system in allowed_systems
                        and _can_use_module_system(current_user, system)
                    ),
                    None,
                )
                if selected_system:
                    _set_selected_system(selected_system)
            if selected_system not in allowed_systems:
                abort(403, description="ระบบงานที่เลือกไม่ตรงกับรายการนี้ กรุณากลับไปเลือกระบบงานให้ถูกต้อง แล้วเปิดรายการนี้ใหม่อีกครั้ง")
            if not _can_use_module_system(current_user, selected_system):
                abort(403, description="บัญชีของคุณไม่มีสิทธิ์ใช้งานระบบงานที่เลือก")
            if (
                selected_system == ADVANCE_PAYMENT_SYSTEM
                and request.method not in {"GET", "HEAD", "OPTIONS"}
                and not _is_cash_mng_finance_open()
            ):
                return _validation_error_response(
                    ADVANCE_PAYMENT_READ_ONLY_MESSAGE,
                    status_code=423,
                )
            return view_func(*args, **kwargs)

        return flask_login_required(wrapped)

    return decorator


def _is_current_coordinator():
    return (
        current_user.is_authenticated
        and _current_module_role() == COORDINATOR_ROLE
    )


def _can_use_coordinator_dashboard():
    if not current_user.is_authenticated or _selected_system() != ADVANCE_PAYMENT_SYSTEM:
        return False
    if _is_current_coordinator():
        return True

    return bool(
        _petty_cash_settings_for_custodian(current_user)
        or _cash_advance_accounts_for_manager(current_user)
    )


def _is_petty_cash_custodian(user, setting):
    """Return whether the user is the active custodian for this setting."""
    return bool(
        user
        and setting
        and getattr(setting, "id", None)
        and getattr(setting, "valid", False)
        and getattr(setting, "fiscal_year", None) == _current_petty_cash_fiscal_year()
        and getattr(user, "id", None) == getattr(setting, "custodian_id", None)
    )


def _can_access_petty_cash_setting(user, setting):
    """Allow staff to work within their organization or an assigned custodian account."""
    if not user or not setting or not getattr(setting, "id", None):
        return False
    if not getattr(setting, "valid", False):
        return False
    if getattr(setting, "fiscal_year", None) != _current_petty_cash_fiscal_year():
        return False
    if _is_petty_cash_custodian(user, setting):
        return True

    user_org = _get_staff_org(user)
    target_org_id = getattr(setting, "org_id", None)
    visited_org_ids = set()
    while user_org:
        org_id = getattr(user_org, "id", None)
        if org_id is None or org_id in visited_org_ids:
            break
        if org_id == target_org_id:
            return True
        visited_org_ids.add(org_id)
        parent_id = getattr(user_org, "parent_id", None)
        user_org = db.session.get(Org, parent_id) if parent_id else None
    return False


def _can_manage_petty_cash_claim(user, claim, setting):
    """Restrict claim mutations to its submitter, request creator, or custodian."""
    if not _can_access_petty_cash_setting(user, setting):
        return False
    if _is_petty_cash_custodian(user, setting):
        return True

    user_id = getattr(user, "id", None)
    fund_request_creator_id = getattr(
        getattr(claim, "fund_request", None),
        "creator_id",
        None,
    )
    return bool(
        user_id
        and (
            getattr(claim, "user_id", None) == user_id
            or fund_request_creator_id == user_id
        )
    )


def _can_view_petty_cash_claim(user, claim, setting):
    """Allow the claim submitter to view a claim within their petty-cash scope."""
    user_id = getattr(user, "id", None)
    return bool(
        user_id
        and claim
        and _can_access_petty_cash_setting(user, setting)
        and (
            getattr(claim, "user_id", None) == user_id
            or getattr(getattr(claim, "fund_request", None), "requester_id", None) == user_id
            or _is_petty_cash_custodian(user, setting)
        )
    )


def _can_download_petty_cash_claim_pdf(user, claim, setting):
    """Allow authorized users to export a non-cash claim before approval."""
    if not user or not claim or not setting or not getattr(setting, "id", None):
        return False
    if getattr(claim, "approved_at", None) is not None:
        return False
    if getattr(claim, "petty_cash_setting_id", None) != setting.id:
        return False
    claim_items = getattr(claim, "items", None) or []
    if any(int(getattr(item, "category_type", 0) or 0) == 6 for item in claim_items):
        return False

    user_id = getattr(user, "id", None)
    fund_request = getattr(claim, "fund_request", None)
    if user_id and user_id == getattr(fund_request, "requester_id", None):
        return True
    return _can_manage_petty_cash_claim(user, claim, setting)


def _get_user_by_id(user_id):
    if not user_id:
        return None
    return db.session.query(StaffAccount).get(user_id)


@bp.app_template_global()
def finance_last_edit(records):
    """Summarize only the displayed records, and only in the finance view."""
    if _current_module_role() != FINANCE_SYSTEM:
        return None
    latest = max(
        (record for record in records if getattr(record, "last_edited_at", None)),
        key=lambda record: (record.last_edited_at, record.last_edited_by_id or 0),
        default=None,
    )
    if latest is None:
        return {"edited_at": None}
    editor = _get_user_by_id(latest.last_edited_by_id)
    return {
        "edited_at": latest.last_edited_at,
        "editor_id": latest.last_edited_by_id,
        "editor_name": (
            (getattr(editor, "fullname", None) or getattr(editor, "email", None))
            if editor else None
        ),
    }


def _get_borrowing_ticket_by_id(ticket_id):
    if not ticket_id:
        return None
    return db.session.query(BorrowingTicket).get(ticket_id)


def _can_submit_return_detail(user_id, borrowing_ticket):
    """Allow ticket owners, same-org staff, and assigned account managers in ancestor orgs."""
    if not user_id or not borrowing_ticket:
        return False

    if user_id in {borrowing_ticket.creator_id, borrowing_ticket.borrower_id}:
        return True

    current_user = _get_user_by_id(user_id)
    borrower = _get_user_by_id(getattr(borrowing_ticket, "borrower_id", None))
    current_org = _get_staff_org(current_user)
    borrower_org = _get_staff_org(borrower)
    current_org_id = getattr(current_org, "id", None)
    borrower_org_id = getattr(
        getattr(borrower, "personal_info", None), "org_id", None
    ) or getattr(borrower_org, "id", None)
    if current_org_id is None or borrower_org_id is None:
        return False
    if current_org_id == borrower_org_id:
        return True

    # A cash-advance account manager may act for borrowers in sub-units of
    # the organization that owns their assigned account. Walk upward from the
    # borrower's organization and match those ancestors against assigned accounts.
    managed_org_ids = {
        getattr(account, "org_id", None)
        for account in _cash_advance_accounts_for_manager(current_user)
    }
    managed_org_ids.discard(None)
    if not managed_org_ids:
        return False

    org = borrower_org or db.session.get(Org, borrower_org_id)
    visited_org_ids = set()
    while org is not None:
        org_id = getattr(org, "id", None)
        if org_id is None or org_id in visited_org_ids:
            break
        visited_org_ids.add(org_id)
        if org_id in managed_org_ids:
            return True
        parent_id = getattr(org, "parent_id", None)
        org = db.session.get(Org, parent_id) if parent_id is not None else None

    return False


def _can_submit_return(user_id, borrowing_ticket):
    """Allow a new return only for an actionable ticket in Advance Payment."""
    return bool(
        _selected_system() == ADVANCE_PAYMENT_SYSTEM
        and borrowing_ticket
        and borrowing_ticket.status_id in _status_ids_for_record(
            borrowing_ticket, {"APPROVED", "PARTIAL_RETURN"}
        )
        and _can_submit_return_detail(user_id, borrowing_ticket)
    )


def _can_access_return_detail(user_id, return_detail, borrowing_ticket=None):
    """Allow the return creator or anyone who may submit for its ticket."""
    if not user_id or not return_detail:
        return False

    if user_id == getattr(return_detail, "creator_id", None):
        return True

    ticket = borrowing_ticket or _get_borrowing_ticket_by_id(
        getattr(return_detail, "ticket_id", None)
    )
    return _can_submit_return_detail(user_id, ticket)


def _can_edit_borrowing_ticket(user_id, borrowing_ticket):
    """Return whether the user may open the existing borrowing-ticket form."""
    return bool(
        _selected_system() == ADVANCE_PAYMENT_SYSTEM
        and borrowing_ticket
        and user_id in {
            borrowing_ticket.creator_id,
            borrowing_ticket.borrower_id,
        }
        and borrowing_ticket.approved_at is None
        and borrowing_ticket.rejection_comment is None
        and borrowing_ticket.status_id != _status_id_for_record(borrowing_ticket, "IN_PROGRESS")
    )


def _can_delete_borrowing_ticket(user_id, borrowing_ticket):
    """Allow the creator to delete a pending ticket in Advance Payment."""
    return bool(
        _selected_system() == ADVANCE_PAYMENT_SYSTEM
        and borrowing_ticket
        and user_id == borrowing_ticket.creator_id
        and borrowing_ticket.status_id == _status_id_for_record(borrowing_ticket, "PENDING")
    )


def _can_edit_parcel_return(user_id, parcel_return, borrowing_ticket=None):
    """Allow only the ticket creator to edit a pending or rejected parcel return."""
    if not user_id or not parcel_return:
        return False
    ticket = borrowing_ticket or _get_borrowing_ticket_by_id(
        getattr(parcel_return, "ticket_id", None)
    )
    return bool(
        ticket
        and ticket.creator_id == user_id
        and parcel_return.status_id in _status_ids("parcel_return", {"PENDING", "REJECTED"})
    )


def _can_edit_return_detail(user_id, return_detail, borrowing_ticket=None):
    """Use one authorization/status rule for inline and full-form edits."""
    if not _can_access_return_detail(user_id, return_detail, borrowing_ticket):
        return False
    return return_detail.status_id in _status_ids("return_detail", RETURN_DETAIL_EDITABLE_CODES)


def _can_edit_petty_cash_claim(user, claim, setting):
    """Use one authorization/status rule for inline and full-form edits."""
    if not _can_manage_petty_cash_claim(user, claim, setting):
        return False
    if (getattr(claim, "excess_return_fund_request_id", None)
            or _money_decimal(getattr(claim, "excess_withdrawn_amount", 0)) > 0):
        return False
    if claim.status_id not in _status_ids("petty_cash_claim", PETTY_CASH_CLAIM_EDITABLE_CODES):
        return False
    if claim.status_code == "CASH_RETURNED":
        return _within_edit_window(claim.settled_at)
    return True


def _within_edit_window(started_at):
    """Check the shared edit period in Bangkok time without discarding timezone data."""
    if started_at is None:
        return False
    bangkok = ZoneInfo("Asia/Bangkok")
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=bangkok)
    return datetime.now(bangkok) <= started_at + timedelta(days=edit_window_days)


def _get_fund_request_by_id(fund_request_id):
    if not fund_request_id:
        return None
    return db.session.query(FundRequest).get(fund_request_id)


def _attach_borrowing_ticket_people(ticket):
    if not ticket:
        return None

    ticket.creator_user = _get_user_by_id(getattr(ticket, "creator_id", None))
    ticket.borrower_user = _get_user_by_id(getattr(ticket, "borrower_id", None))
    return ticket


def _attach_return_draft_data(ticket, creator_id=None):
    if not ticket:
        return None

    parcel_drafts = (
        db.session.query(ParcelReturnDetail)
        .filter_by(ticket_id=ticket.id, status_id=_status_id("parcel_return", code="DRAFT"))
        .order_by(ParcelReturnDetail.id.desc())
        .all()
    )
    ticket.parcel_draft = next((item for item in parcel_drafts if item.type is None), None)
    ticket.circular_draft = next((item for item in parcel_drafts if item.type is not None), None)

    draft_query = db.session.query(ReturnDetail).filter_by(
        ticket_id=ticket.id,
        status_id=_status_id("return_detail", code="DRAFT"),
    )
    if creator_id is not None:
        draft_query = draft_query.filter(ReturnDetail.creator_id == creator_id)

    draft_details = draft_query.order_by(ReturnDetail.id.asc()).all()
    draft_detail = next(
        (
            detail for detail in draft_details
            if not any(
                getattr(item, "is_cash", False)
                or (
                    (item.store_name or "").strip() == "-"
                    and (item.description or "").strip() == "เงินเหลือส่งใช้เงินยืม"
                )
                for item in detail.receipt_items
            )
        ),
        None,
    )
    cash_draft_detail = next(
        (
            detail for detail in draft_details
            if any(
                getattr(item, "is_cash", False)
                or (
                    (item.store_name or "").strip() == "-"
                    and (item.description or "").strip() == "เงินเหลือส่งใช้เงินยืม"
                )
                for item in detail.receipt_items
            )
        ),
        None,
    )
    ticket.draft_detail = draft_detail
    ticket.cash_draft_detail = cash_draft_detail
    if draft_detail:
        ticket.draft_items = (
            db.session.query(ReturnReceiptItem)
            .filter_by(return_detail_id=draft_detail.id)
            .all()
        )
        for item in ticket.draft_items:
            item.proof_file = (
                db.session.query(ReturnProofFile)
                .filter_by(return_receipt_item_id=item.id)
                .first()
            )
        ticket.draft_announcements = _prepare_document_display_list(draft_detail.documents)
    else:
        ticket.draft_items = []
        ticket.draft_announcements = []
    ticket.cash_draft_item = (
        cash_draft_detail.receipt_items[0]
        if cash_draft_detail and cash_draft_detail.receipt_items
        else next((item for item in ticket.draft_items if getattr(item, "is_cash", False)), None)
    )
    return ticket


def _attach_return_edit_data(ticket, return_detail):
    """Expose an existing return through the same fields used by the create form."""
    items = list(getattr(return_detail, "receipt_items", None) or [])
    is_cash = _return_detail_is_cash(return_detail)
    ticket.draft_detail = None if is_cash else return_detail
    ticket.cash_draft_detail = return_detail if is_cash else None
    ticket.draft_items = [] if is_cash else items
    ticket.draft_announcements = _prepare_document_display_list(return_detail.documents)
    ticket.cash_draft_item = items[0] if is_cash and items else None
    return ticket


def _attach_fund_request_people(fund_request):
    if not fund_request:
        return None

    fund_request.requester_user = _get_user_by_id(getattr(fund_request, "requester_id", None))
    return fund_request


def _attach_petty_cash_setting_people(setting):
    if not setting:
        return None

    setting.custodian_user = _get_user_by_id(getattr(setting, "custodian_id", None))
    return setting


def _attach_fund_request_ticket(fund_request):
    if not fund_request:
        return None

    fund_request.borrowing_ticket = _get_borrowing_ticket_by_id(getattr(fund_request, "borrowing_ticket_id", None))
    return fund_request


def _attach_parcel_return_context(parcel_return):
    if not parcel_return:
        return None

    ticket = _get_borrowing_ticket_by_id(getattr(parcel_return, "ticket_id", None))
    fund_request = _get_fund_request_by_id(getattr(parcel_return, "fund_request_id", None))
    parcel_return.borrowing_ticket = ticket
    parcel_return.fund_request = fund_request
    parcel_return.type_label = PARCEL_RETURN_TYPE_LABELS.get(parcel_return.type)

    if ticket:
        borrower_user = _get_user_by_id(getattr(ticket, "borrower_id", None))
        parcel_return.display_ticket_number = ticket.number if ticket.number is not None else (ticket.aip_ref_no or "-")
        parcel_return.display_borrower_name = ticket.borrower_name or getattr(borrower_user, "name", "") or "-"
        parcel_return.display_ticket_id = ticket.id
        parcel_return.display_subject_name = ticket.borrowing_ticket_purpose or "-"
    elif fund_request:
        requester_user = _get_user_by_id(getattr(fund_request, "requester_id", None))
        parcel_return.display_ticket_number = fund_request.ticket_number or getattr(fund_request, "id", None) or "-"
        parcel_return.display_borrower_name = _fund_request_requester_name(fund_request, "-")
        parcel_return.display_ticket_id = getattr(fund_request, "borrowing_ticket_id", None)
        parcel_return.display_subject_name = fund_request.purpose or "-"
    else:
        parcel_return.display_ticket_number = "-"
        parcel_return.display_borrower_name = "-"
        parcel_return.display_ticket_id = None
        parcel_return.display_subject_name = "-"

    return parcel_return


def _parcel_return_is_cash_transfer(parcel_return):
    """Return whether this parcel return follows the petty-cash workflow."""
    return bool(getattr(parcel_return, "fund_request_id", None))


def _closing_document_category_totals(
    return_details,
    parcel_return_details,
    petty_cash_claims,
):
    """Split a closing document's total between petty cash and cash advances."""
    petty_cash_total = sum(
        (claim.total_amount or Decimal("0") for claim in petty_cash_claims),
        Decimal("0"),
    )
    petty_cash_total += sum(
        (
            parcel.amount_spent or Decimal("0")
            for parcel in parcel_return_details
            if parcel.fund_request_id is not None
        ),
        Decimal("0"),
    )

    loan_total = sum(
        (return_detail.closing_amount or Decimal("0") for return_detail in return_details),
        Decimal("0"),
    )
    loan_total += sum(
        (
            parcel.amount_spent or Decimal("0")
            for parcel in parcel_return_details
            if parcel.ticket_id is not None
        ),
        Decimal("0"),
    )

    return petty_cash_total, loan_total


def _parcel_return_uses_confirmation_status(parcel_return):
    """Return whether this parcel return uses the unified confirmation flow."""
    # All parcel-return types now share the same finance workflow.  ``type``
    # remains useful only for the label/email name (ว-119, ว-5763, or legacy).
    return True


def _parcel_return_status_after_review(parcel_return):
    """Return the first finance-approved status for the parcel-return type."""
    return (
        PARCEL_RETURN_CONFIRMED_CODE
        if _parcel_return_uses_confirmation_status(parcel_return)
        else "IN_PROCESS"
    )


def _parcel_return_status_before_cash_transfer(parcel_return):
    """Return the status required before recording a petty-cash transfer."""
    return PARCEL_RETURN_CONFIRMED_CODE


def _parcel_return_ready_for_closing(parcel_return):
    """Return whether a parcel return is at the correct pre-closing status."""
    if _parcel_return_is_cash_transfer(parcel_return):
        expected_status = CASH_TRANSFER_CODE
    elif _parcel_return_uses_confirmation_status(parcel_return):
        expected_status = PARCEL_RETURN_CONFIRMED_CODE
    else:
        expected_status = "DOCUMENT_RECEIVED"
    return parcel_return.status_id == _status_id("parcel_return", code=expected_status)


def _parcel_return_status_after_closing_cancel(parcel_return):
    """Restore the status that preceded closing-document creation."""
    if _parcel_return_uses_confirmation_status(parcel_return):
        return (
            CASH_TRANSFER_CODE
            if _parcel_return_is_cash_transfer(parcel_return)
            else PARCEL_RETURN_CONFIRMED_CODE
        )
    if (
        _parcel_return_is_cash_transfer(parcel_return)
        and getattr(parcel_return, "transferred_at", None)
    ):
        return CASH_TRANSFER_CODE
    return "DOCUMENT_RECEIVED"


def _attach_petty_cash_claim_context(claim):
    if not claim:
        return None

    claim.user = _get_user_by_id(getattr(claim, "user_id", None))
    claim.setting = db.session.query(PettyCashSetting).get(getattr(claim, "petty_cash_setting_id", None))
    claim.fund_request = db.session.query(FundRequest).get(getattr(claim, "fund_request_id", None))

    if claim.setting:
        _attach_petty_cash_setting_people(claim.setting)
    if claim.fund_request:
        _attach_fund_request_people(claim.fund_request)
        _attach_fund_request_ticket(claim.fund_request)

    _prepare_document_display_list(claim.documents)
    return claim


def _claim_has_only_category_six(claim):
    """Return true for claims that contain only the internal transfer category."""
    items = getattr(claim, "items", [])
    return bool(items) and all(int(item.category_type or 0) == 6 for item in items)


def _category_six_excess(claim):
    """Allocate the amount above a request to its category-six returns in ID order."""
    if (not _claim_has_only_category_six(claim) or not claim.fund_request_id
            or claim.status_code in {"DRAFT", "REJECTED", "CLAIM_CANCELLED"}):
        return Decimal("0.00")
    fund_request = claim.fund_request
    if not fund_request or fund_request.form_type != FUND_REQUEST_FORM_PETTY_CASH:
        return Decimal("0.00")
    claims = db.session.query(PettyCashClaimDetail).filter_by(fund_request_id=fund_request.id).all()
    ordinary_total = Decimal("0.00")
    cash_returns = []
    for linked in claims:
        if linked.status_code in {"DRAFT", "REJECTED", "CLAIM_CANCELLED"}:
            continue
        ordinary_total += sum(
            (_money_decimal(item.amount) for item in linked.items if int(item.category_type or 0) != 6),
            Decimal("0.00"),
        )
        if _claim_has_only_category_six(linked):
            cash_returns.append(linked)
    ordinary_total += sum(
        (_money_decimal(parcel.amount_spent) for parcel in fund_request.parcel_returns
         if parcel.status_code not in {"DRAFT", "REJECTED"}),
        Decimal("0.00"),
    )
    available = max(_money_decimal(fund_request.amount) - ordinary_total, Decimal("0.00"))
    for linked in sorted(cash_returns, key=lambda row: row.id):
        returned = sum((_money_decimal(item.amount) for item in linked.items), Decimal("0.00"))
        excess = max(returned - available, Decimal("0.00"))
        if linked.id == claim.id:
            return excess
        available = max(available - returned, Decimal("0.00"))
    return Decimal("0.00")


def _petty_cash_category_groups_are_mixed(category_types):
    """Return true when category 6 and ordinary categories share one claim."""
    groups = {int(category_type or 0) == 6 for category_type in category_types}
    return len(groups) > 1


def _get_finance_visible_claim(claim_id):
    """Load a claim that finance is allowed to process."""
    claim = db.session.query(PettyCashClaimDetail).get(claim_id)
    if not claim or claim.status_id == _status_id_for_record(claim, "DRAFT") or _claim_has_only_category_six(claim):
        abort(404)
    return claim


def _get_finance_visible_return(return_id):
    detail = db.session.query(ReturnDetail).get(return_id)
    if not detail or detail.status_id == _status_id_for_record(detail, "DRAFT"):
        abort(404)
    return detail


def _get_finance_visible_parcel_return(parcel_return_id):
    detail = db.session.query(ParcelReturnDetail).get(parcel_return_id)
    if not detail or detail.status_id == _status_id_for_record(detail, "DRAFT"):
        abort(404)
    return detail


def _get_bank_account_dropdown_options(bank_accounts=None, include_org=False):
    if bank_accounts is None:
        bank_accounts = (
            db.session.query(BankAccountInfo)
            .filter(BankAccountInfo.closed_at.is_(None))
            .order_by(
                BankAccountInfo.thai_name.asc(),
                BankAccountInfo.account_number.asc(),
            )
            .all()
        )

    options = []
    for account in bank_accounts:
        account_number = (account.account_number or "").strip()
        thai_name = (account.thai_name or "").strip()
        if not account_number:
            continue

        label = account_number
        if thai_name:
            label = f"{account_number} - {thai_name}"
        org_name = getattr(getattr(account, "org", None), "name", "") or ""
        if include_org and org_name:
            label = f"{label} ({org_name})"

        options.append(
            {
                "id": account.id,
                "value": account_number,
                "label": label,
                "org_id": account.org_id,
                "org_name": org_name,
            }
        )

    return options


def _get_bank_account_info(*, bank_account_info_id=None, account_number=None):
    query = db.session.query(BankAccountInfo).filter(BankAccountInfo.closed_at.is_(None))

    if bank_account_info_id:
        try:
            bank_account_info_id = int(bank_account_info_id)
        except (TypeError, ValueError):
            bank_account_info_id = None
        if bank_account_info_id:
            record = query.filter_by(id=bank_account_info_id).first()
            if record:
                return record

    normalized_account_number = (account_number or "").strip()
    if normalized_account_number:
        return query.filter_by(account_number=normalized_account_number).first()

    return None


def _resolve_petty_cash_setting(user, fiscal_year=None):
    if not user:
        return None

    current_fiscal_year = fiscal_year if fiscal_year is not None else _current_petty_cash_fiscal_year()
    user_id = getattr(user, "id", None)
    query = db.session.query(PettyCashSetting).filter(
        PettyCashSetting.valid == True,
        PettyCashSetting.fiscal_year == current_fiscal_year,
    )

    # A custodian may be assigned to multiple organizations. Once the user has
    # selected one, that choice must override any legacy one-to-one relationship.
    if user_id:
        selected_setting_id = session.get(PETTY_CASH_SETTING_SESSION_KEY)
        if selected_setting_id:
            selected_setting = query.filter(
                PettyCashSetting.id == selected_setting_id,
                PettyCashSetting.custodian_id == user_id,
            ).first()
            if selected_setting:
                return selected_setting

            # Keep the selected organization when the ledger is opened for a
            # different fiscal year, e.g. the October ledger before the new
            # year's setting has become the current session default.
            selected_org_setting = (
                db.session.query(PettyCashSetting)
                .filter(
                    PettyCashSetting.id == selected_setting_id,
                    PettyCashSetting.custodian_id == user_id,
                    PettyCashSetting.valid.is_(True),
                )
                .first()
            )
            if selected_org_setting:
                target_year_setting = query.filter(
                    PettyCashSetting.org_id == selected_org_setting.org_id,
                ).first()
                if target_year_setting:
                    return target_year_setting
            session.pop(PETTY_CASH_SETTING_SESSION_KEY, None)

    setting = getattr(user, "petty_cash_setting", None)
    if setting and getattr(setting, "valid", False) and getattr(setting, "fiscal_year", None) == current_fiscal_year:
        return setting

    user_name_candidates = {
        _normalize_lookup_value(getattr(user, "name", None)),
        _normalize_lookup_value(getattr(user, "fullname", None)),
        _normalize_lookup_value(getattr(user, "email", None)),
    }
    user_name_candidates.discard("")

    org = _get_staff_org(user)
    org_names = []
    if org:
        org_name = (getattr(org, "name", "") or "").strip()
        if org_name:
            org_names.append(org_name)

    if user_id:
        setting = query.filter(PettyCashSetting.custodian_id == user_id).first()
        if setting:
            return setting

    for setting in query.all():
        custodian_name = _normalize_lookup_value(getattr(setting, "custodian_name", None))
        if custodian_name and custodian_name in user_name_candidates:
            return setting

    if org:
        current_org = org
        visited_org_ids = set()
        while current_org:
            current_org_id = getattr(current_org, "id", None)
            if current_org_id is None or current_org_id in visited_org_ids:
                break
            visited_org_ids.add(current_org_id)

            setting = query.filter_by(org_id=current_org_id).first()
            if setting:
                return setting

            current_org = getattr(current_org, "parent", None)

    department_name = (getattr(user, "department", "") or "").strip()
    if department_name:
        department_org = _resolve_org_by_department_name(department_name)
        if department_org:
            setting = query.filter_by(org_id=department_org.id).first()
            if setting:
                return setting

    normalized_candidates = [*org_names, department_name]
    normalized_candidates = [value for value in normalized_candidates if value]
    if normalized_candidates:
        settings = query.all()
        for setting in settings:
            setting_department = _normalize_lookup_value(getattr(setting, "department_name", None))
            if not setting_department:
                continue
            for candidate in normalized_candidates:
                normalized_candidate = _normalize_lookup_value(candidate)
                if not normalized_candidate:
                    continue
                if (
                    setting_department == normalized_candidate
                    or setting_department in normalized_candidate
                    or normalized_candidate in setting_department
                ):
                    return setting

    return SimpleNamespace(
        id=None,
        fiscal_year=current_fiscal_year,
        budget=_petty_cash_budget_zero(),
        department_name="ไม่พบข้อมูลเงินสดย่อยของหน่วยงาน",
        account_number="",
        custodian_name=getattr(user, "name", "") or "",
        staff=user,
        valid=False,
    )


def _resolve_petty_cash_carryover_context(user):
    """Resolve carryover through the target year's petty-cash setting.

    A carryover does not own a custodian. The custodian is the one assigned
    to the valid PettyCashSetting for the carryover's target fiscal year.
    """
    user_id = getattr(user, "id", None)
    if not user_id:
        return None, None

    selected_setting_id = session.get(PETTY_CASH_SETTING_SESSION_KEY)
    selected_setting = None
    if selected_setting_id:
        selected_setting = (
            db.session.query(PettyCashSetting)
            .filter(
                PettyCashSetting.id == selected_setting_id,
                PettyCashSetting.custodian_id == user_id,
                PettyCashSetting.valid.is_(True),
            )
            .first()
        )

    query = (
        db.session.query(PettyCashSetting, PettyCashFiscalYearCarryover)
        .join(
            PettyCashFiscalYearCarryover,
            and_(
                PettyCashSetting.org_id == PettyCashFiscalYearCarryover.org_id,
                PettyCashSetting.fiscal_year == PettyCashFiscalYearCarryover.target_fiscal_year,
            ),
        )
        .filter(
            PettyCashSetting.valid.is_(True),
            PettyCashSetting.custodian_id == user_id,
        )
    )

    # If the custodian selected a setting explicitly, keep that organization
    # and target fiscal year even when it is not the system's current year.
    if selected_setting is not None:
        context = query.filter(PettyCashSetting.id == selected_setting_id).first()
        if context:
            return context
        return selected_setting, None

    current_fiscal_year = _current_petty_cash_fiscal_year()
    contexts = query.order_by(
        PettyCashSetting.fiscal_year.asc(),
        PettyCashFiscalYearCarryover.id.desc(),
    ).all()
    if contexts:
        # Prefer the active target fiscal year, then the nearest upcoming
        # carryover. This keeps the lookup deterministic when a custodian has
        # more than one organization or fiscal-year setting.
        contexts.sort(
            key=lambda pair: (
                0 if pair[0].fiscal_year == current_fiscal_year else 1,
                abs(pair[0].fiscal_year - current_fiscal_year),
                -pair[0].fiscal_year,
            )
        )
        return contexts[0]

    setting = _resolve_petty_cash_setting(user)
    return setting, None


def _resolve_petty_cash_setting_for_fund_request(user, fund_request=None):
    """Use the setting stored on a FundRequest when opening its claim flow."""
    setting_id = getattr(fund_request, "petty_cash_setting_id", None) if fund_request else None
    if setting_id:
        setting = db.session.query(PettyCashSetting).filter_by(id=setting_id).first()
        is_request_head = bool(
            fund_request and _is_fund_request_org_head(user, fund_request)
        )
        if _can_access_petty_cash_setting(user, setting) or is_request_head:
            return setting
        return None
    return _resolve_petty_cash_setting(user)


def _calculate_petty_cash_balance_summary(setting, *, user_id=None):
    current_fiscal_year = _current_petty_cash_fiscal_year()
    setting_budget = getattr(setting, "budget", 0) or 0
    setting_valid = bool(getattr(setting, "valid", False))
    setting_year = getattr(setting, "fiscal_year", None)
    if not setting_valid or setting_year != current_fiscal_year:
        return {
            "total_claims": 0,
            "total_fund_requests": 0,
            "total_amount": Decimal("0.00"),
            "total_spent": Decimal("0.00"),
            "remaining_budget": Decimal("0.00"),
            "initial_budget": Decimal("0.00"),
        }

    initial_budget = _money_decimal(setting_budget)
    setting_org = _setting_org(setting)
    department_name = (getattr(setting_org, "name", "") or getattr(setting, "department_name", "") or "").strip()
    setting_id = getattr(setting, "id", None)

    approved_fund_requests = []
    if getattr(setting, "id", None):
        approved_fund_requests = _fund_request_setting_filter(
            db.session.query(FundRequest), setting
        ).all()
        approved_fund_requests = [
            fund_request
            for fund_request in approved_fund_requests
            if not getattr(fund_request, "is_legacy_import", False)
            if fund_request.status_id not in _status_ids_for_record(fund_request, {
                "PENDING",
                "APPROVED",
                "CLAIM_CANCELLED",
                "REJECTED",
            })
            and getattr(fund_request, "form_type", None) == FUND_REQUEST_FORM_PETTY_CASH
            and getattr(fund_request, "request_date", None)
            and convert_to_fiscal_year(fund_request.request_date) == current_fiscal_year
        ]

    total_fund_expenses = sum(
        (_money_decimal(fund_request.amount) for fund_request in approved_fund_requests),
        Decimal("0.00"),
    )

    approved_claims = []
    if setting_id:
        approved_claims = _exclude_legacy_fund_request_claims(
            db.session.query(PettyCashClaimDetail).filter(
                PettyCashClaimDetail.petty_cash_setting_id == setting_id,
            )
        ).all()
    elif user_id:
        approved_claims = _exclude_legacy_fund_request_claims(
            db.session.query(PettyCashClaimDetail).filter(
                PettyCashClaimDetail.user_id == user_id,
            )
        ).all()

    approved_claims = [
        claim
        for claim in approved_claims
        if claim.status_id not in _status_ids_for_record(claim, {"DRAFT", "REJECTED"})
        and getattr(claim, "created_at", None)
        and convert_to_fiscal_year(claim.created_at.date()) == current_fiscal_year
    ]

    total_claim_incomes = Decimal("0.00")
    for claim in approved_claims:
        claim_status_id = claim.status_id
        # Replenish expenses only after transfer, retaining the credit when
        # a transferred claim is subsequently marked complete.
        is_transferred = claim_status_id in _status_ids("petty_cash_claim", {"CASH_RETURNED", "CASH_TRANSFER_COMPLETED"}) or (
            claim_status_id == _status_id("petty_cash_claim", code="SETTLED")
            and bool(getattr(claim, "transferred_at", None))
        )
        for item in claim.items:
            # cat_6 is money returned directly to the unit on submission.
            if is_transferred or int(item.category_type or 0) == 6:
                total_claim_incomes += _money_decimal(item.amount)

        if claim.excess_withdrawn_at and convert_to_fiscal_year(claim.excess_withdrawn_at) == current_fiscal_year:
            total_claim_incomes -= _money_decimal(claim.excess_withdrawn_amount)

    running_balance = initial_budget - total_fund_expenses + total_claim_incomes
    remaining_budget = max(Decimal("0.00"), running_balance)

    return {
        "total_claims": len(approved_claims),
        "total_fund_requests": len(approved_fund_requests),
        "total_amount": running_balance,
        "total_spent": total_fund_expenses,
        "remaining_budget": remaining_budget,
        "initial_budget": initial_budget,
    }


def _get_approved_borrowing_tickets_for_setting(setting, *, exclude_fund_request_id=None):
    if not setting or not getattr(setting, "account_number", None):
        return []

    used_by_another_request = db.session.query(FundRequest.id).filter(
        FundRequest.borrowing_ticket_id == BorrowingTicket.id,
    )
    if exclude_fund_request_id is not None:
        used_by_another_request = used_by_another_request.filter(
            FundRequest.id != exclude_fund_request_id,
        )

    return (
        db.session.query(BorrowingTicket)
        .filter(
            BorrowingTicket.account_number == setting.account_number,
            BorrowingTicket.approved_at.isnot(None),
            BorrowingTicket.settled_at.is_(None),
            ~used_by_another_request.exists(),
        )
        .order_by(BorrowingTicket.approved_at.asc(), BorrowingTicket.created_at.asc())
        .all()
    )


def _finance_revolving_borrowing_ticket_query():
    """Financially active contracts; closed_date remains borrower-side only."""
    return db.session.query(BorrowingTicket).filter(
        BorrowingTicket.approved_at.isnot(None),
        BorrowingTicket.settled_at.is_(None),
    )


def _fund_request_number_base_date(fund_request, reference_date=None):
    for candidate in (reference_date, getattr(fund_request, "request_date", None), getattr(fund_request, "created_at", None)):
        coerced = _coerce_date(candidate)
        if coerced:
            return coerced
    return datetime.now().date()


def _assign_fund_request_ticket_number(fund_request, reference_date=None):
    org_id = getattr(fund_request, "org_id", None)
    if not org_id:
        legacy_department_name = (getattr(fund_request, "department_name", "") or "").strip()
        legacy_org = _resolve_org_by_department_name(legacy_department_name)
        org_id = getattr(legacy_org, "id", None)
        if org_id:
            fund_request.org_id = org_id
    if not org_id:
        return None

    base_date = _fund_request_number_base_date(fund_request, reference_date=reference_date)
    fiscal_year, year_start, year_end = _get_fiscal_year_date_range(base_date)
    buddhist_year = fiscal_year + 543
    created_start = datetime.combine(year_start, datetime.min.time())
    created_end = datetime.combine(year_end + timedelta(days=1), datetime.min.time())

    # Cancelled requests release their ticket number. Find the first unused
    # sequence number so a cancelled middle number can be reused.
    issued_query = db.session.query(FundRequest.ticket_number).filter(
        FundRequest.org_id == org_id,
        or_(
            and_(
                FundRequest.request_date >= year_start,
                FundRequest.request_date <= year_end,
            ),
            and_(
                FundRequest.request_date.is_(None),
                FundRequest.created_at >= created_start,
                FundRequest.created_at < created_end,
            ),
        ),
        FundRequest.status_id.notin_(_status_ids("fund_request", [
            "CLAIM_CANCELLED",
            "REJECTED",
        ])),
        func.trim(func.coalesce(FundRequest.ticket_number, "")) != "",
    )
    if getattr(fund_request, "id", None):
        issued_query = issued_query.filter(FundRequest.id != fund_request.id)
    used_numbers = set()
    for (number,) in issued_query.all():
        match = re.match(r"^(\d+)/", number or "")
        if match:
            used_numbers.add(int(match.group(1)))
    next_number = 1
    while next_number in used_numbers:
        next_number += 1

    ticket_number = f"{next_number}/{buddhist_year}"
    fund_request.ticket_number = ticket_number
    return ticket_number

@bp.before_request
def recheck_overdue_and_upcoming_statuses():
    g.advance_payment_finance_actor_id = None
    if not current_user.is_authenticated:
        return

    user_id = current_user.id
    if _current_module_role() == FINANCE_SYSTEM and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        g.advance_payment_finance_actor_id = current_user.id

    today = datetime.now().date()

    query = db.session.query(BorrowingTicket).filter(
        BorrowingTicket.status_id != _status_id("borrowing_ticket", code="REJECTED"),
        BorrowingTicket.status_id != _status_id("borrowing_ticket", code="PENDING"),
        BorrowingTicket.status_id != _status_id("borrowing_ticket", code="IN_PROGRESS"),
        BorrowingTicket.status_id != _status_id("borrowing_ticket", code="CLOSED")
    )

    if _current_module_role() == COORDINATOR_ROLE:
        query = query.filter(BorrowingTicket.creator_id == user_id)

    tickets = query.all()

    for ticket in tickets:
        if ticket.last_notified_date == today:
            continue

        days_remaining = (ticket.due_date - today).days

        notification_type = None

        if days_remaining < 0:
            if ticket.last_notified_type != "overdue":
                notification_type = "overdue"

        elif 0 <= days_remaining <= 15:
            if ticket.last_notified_type not in {"upcoming", "15"}:
                notification_type = "upcoming"

        if notification_type:
            return_summary = _calculate_ticket_deadline_notification_summary(ticket)
            if not _should_send_ticket_deadline_notification(return_summary):
                current_app.logger.info(
                    "ยกเลิกการส่งอีเมลติดตาม ticket id=%s "
                    "เนื่องจากยอดคืนและยอดรอตรวจสอบครอบคลุมวงเงินแล้ว",
                    ticket.id,
                )
                continue

            is_overdue = notification_type == "overdue"
            is_upcoming = not is_overdue

            notification_ctx = {
                "is_overdue": is_overdue,
                "is_upcoming": is_upcoming,
                "days_remaining": days_remaining,
                "return_summary": return_summary,
            }
            finance_email_sent = False
            if is_overdue:
                finance_email_sent = _send_finance_ticket_deadline_email(
                    ticket,
                    notification_type="overdue",
                    return_summary=return_summary,
                )
            borrower_email_sent = _send_notification_email(
                ticket,
                extra_ctx=notification_ctx,
            )
            if (
                not _advance_payment_email_enabled()
                or finance_email_sent
                or borrower_email_sent
            ):
                # In local log-only mode, both messages have been rendered and
                # logged, so mark this notification as handled as well. Without
                # this, every request logs the same reminder again.
                ticket.last_notified_type = notification_type
                ticket.last_notified_date = today

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()

def _normalize_ledger_row_dates(receipt_date, created_at):
    """Return comparable dates for a ledger row, or None when it is undated."""
    if isinstance(receipt_date, datetime):
        normalized_receipt_date = receipt_date.date()
    else:
        normalized_receipt_date = _coerce_date(receipt_date)

    # An approved request does not have a withdrawal date yet and must not be
    # recorded as a bank transaction until that date is supplied.
    if normalized_receipt_date is None:
        return None

    if isinstance(created_at, datetime):
        normalized_created_at = created_at
    else:
        created_date = _coerce_date(created_at) or normalized_receipt_date
        if isinstance(created_date, datetime):
            normalized_created_at = created_date
        else:
            normalized_created_at = datetime.combine(
                created_date,
                datetime.min.time(),
            )

    return normalized_receipt_date, normalized_created_at


def _receipt_requires_additional_document(receipt_date):
    if not receipt_date:
        return False
    return (datetime.now().date() - receipt_date).days > 10


def _calculate_due_date(end_date):
    project_end_date = _coerce_date(end_date)
    if project_end_date is None:
        return None
    return project_end_date + timedelta(days=15)


def _docs_query_view_url(file_id):
    if not file_id:
        return None
    if file_id.startswith("/"):
        return file_id
    return f"https://drive.google.com/file/d/{file_id}/view"


def _docs_query_document_tag_names(document):
    return [
        tag.name
        for tag in getattr(document, "tags", []) or []
        if getattr(tag, "name", "").strip()
    ]


def _docs_query_document_status_label(document):
    status = (getattr(document, "status", "") or "").strip()
    if status == "processed":
        label = "พร้อมใช้งาน"
        if getattr(document, "is_expired", False):
            return f"{label} / หมดอายุ"
        return label
    if status == "processing":
        return "กำลังประมวลผล"
    if status == "failed":
        return "ประมวลผลล้มเหลว"
    return "รอประมวลผล"


def _docs_query_document_status_class(document):
    status = (getattr(document, "status", "") or "").strip()
    if status == "processed":
        return "bg-success text-white" if not getattr(document, "is_expired", False) else "bg-danger text-white"
    if status == "processing":
        return "bg-info text-white"
    if status == "failed":
        return "bg-danger text-white"
    return "bg-secondary text-white"


def _resolve_docs_query_document(identifier=None, title=None):
    candidates = []
    for value in (identifier, title):
        cleaned_value = (str(value).strip() if value is not None else "")
        if cleaned_value:
            candidates.append(cleaned_value)

    if not candidates:
        return None

    query = db.session.query(DocsQueryDocument).options(joinedload(DocsQueryDocument.tags))

    for candidate in candidates:
        document = query.filter(DocsQueryDocument.drive_file_id == candidate).first()
        if document is not None:
            return document

    for candidate in candidates:
        normalized_candidate = candidate.lower()
        document = query.filter(func.lower(func.trim(DocsQueryDocument.document_title)) == normalized_candidate).first()
        if document is not None:
            return document
        document = query.filter(func.lower(func.trim(DocsQueryDocument.filename)) == normalized_candidate).first()
        if document is not None:
            return document

    return None


def _get_circular_return_reference_document():
    document = (
        db.session.query(DocsQueryDocument)
        .filter(
            DocsQueryDocument.drive_file_id
            == CIRCULAR_RETURN_REFERENCE_DRIVE_ID
        )
        .first()
    )
    if document is not None:
        return document

    # Keep the reference visible even when this environment has not imported
    # the document metadata yet. The URL still comes from drive_view_url.
    return DocsQueryDocument(
        drive_file_id=CIRCULAR_RETURN_REFERENCE_DRIVE_ID,
        document_title="เอกสารอ้างอิง ว-119 / ว-5763",
    )


def _attach_document_source_context(document):
    if not document:
        return None

    document.title = document.document_title or document.filename or document.drive_file_id
    document.file_id = document.drive_file_id
    document.download_url = _docs_query_view_url(document.drive_file_id)
    document.view_url = _docs_query_view_url(document.drive_file_id)
    document.url = document.view_url
    document.file_path = document.view_url
    document.status_label = _docs_query_document_status_label(document)
    document.status_class = _docs_query_document_status_class(document)
    return document


def _prepare_document_display_list(documents):
    prepared_documents = []
    for document in documents or []:
        prepared_documents.append(_attach_document_source_context(document))
    return prepared_documents


def _resolve_document_reference(reference=None, title=None):
    reference_id = None
    reference_title = title

    if isinstance(reference, dict):
        reference_id = reference.get("id") or reference.get("file_id") or reference.get("drive_file_id")
        reference_title = reference.get("title") or reference.get("document_title") or reference.get("name") or reference_title
    elif reference is not None:
        reference_title = str(reference).strip() or reference_title

    source_document = _resolve_docs_query_document(reference_id, reference_title)
    resolved_title = (
        getattr(source_document, "document_title", None)
        or getattr(source_document, "filename", None)
        or (reference_title or "").strip()
    )
    return source_document, resolved_title


def _replace_documents_from_references(association_table, association_key, target_id, references):
    db.session.execute(
        association_table.delete().where(
            getattr(association_table.c, association_key) == target_id
        )
    )

    seen_document_ids = set()
    for reference in references or []:
        source_document, _ = _resolve_document_reference(reference)
        document = source_document
        if document is None or document.id in seen_document_ids:
            continue
        seen_document_ids.add(document.id)
        db.session.execute(
            association_table.insert().values(
                document_id=document.id,
                **{association_key: target_id},
            )
        )


def _replace_return_detail_documents(return_detail, references):
    _replace_documents_from_references(
        document_return_association,
        "return_id",
        return_detail.id,
        references,
    )


def _replace_claim_detail_documents(claim_detail, references):
    _replace_documents_from_references(
        document_petty_claim_association,
        "claim_id",
        claim_detail.id,
        references,
    )


def _list_cash_mng_documents(search_query=None, limit=None):
    query = (
        db.session.query(DocsQueryDocument)
        .options(joinedload(DocsQueryDocument.tags))
    )

    cleaned_query = (search_query or "").strip()
    if cleaned_query:
        pattern = f"%{cleaned_query.lower()}%"
        query = query.filter(
            or_(
                func.lower(func.coalesce(DocsQueryDocument.document_title, "")).like(pattern),
                func.lower(func.coalesce(DocsQueryDocument.filename, "")).like(pattern),
                func.lower(func.coalesce(DocsQueryDocument.document_type, "")).like(pattern),
                func.lower(func.coalesce(DocsQueryDocument.note, "")).like(pattern),
                func.lower(func.coalesce(DocsQueryDocument.summary, "")).like(pattern),
                DocsQueryDocument.tags.any(func.lower(DocsQueryTag.name).like(pattern)),
            )
        )

    query = query.order_by(
        DocsQueryDocument.updated_at.desc(),
        DocsQueryDocument.created_at.desc(),
        DocsQueryDocument.id.desc(),
    )
    if limit:
        query = query.limit(limit)

    documents = []
    for source_document in query.all():
        documents.append({
            "id": source_document.drive_file_id,
            "file_id": source_document.drive_file_id,
            "title": source_document.document_title or source_document.filename or source_document.drive_file_id,
            "document_type": source_document.document_type or "",
            "note": source_document.note or "",
            "summary": source_document.summary or "",
            "tags": _docs_query_document_tag_names(source_document),
            "status": source_document.status or "pending",
            "status_label": _docs_query_document_status_label(source_document),
            "status_class": _docs_query_document_status_class(source_document),
            "is_expired": bool(source_document.is_expired),
            "file_path": _docs_query_view_url(source_document.drive_file_id),
            "download_url": _docs_query_view_url(source_document.drive_file_id),
            "view_url": _docs_query_view_url(source_document.drive_file_id),
            "url": _docs_query_view_url(source_document.drive_file_id),
            "document_title": source_document.document_title or source_document.filename or source_document.drive_file_id,
            "filename": source_document.filename or "",
        })
    return documents


def _download_cash_mng_document(file_id):
    source_document = _resolve_docs_query_document(file_id)
    if source_document is None:
        abort(404)
    return redirect(_docs_query_view_url(source_document.drive_file_id))


def _advance_payment_email_enabled():
    value = os.environ.get("ADVANCE_PAYMENT_EMAIL_ENABLED")
    if value is None:
        return True
    return value.strip().lower() in {
        "1", "true", "yes", "on"
    }


def _deliver_advance_payment_email(email_data):
    def _log_email_content():
        current_app.logger.warning(
            f"ผู้รับ: {', '.join(email_data['to_emails']) or 'ไม่พบอีเมลผู้รับ'}\n"
            f"หัวข้ออีเมล: {email_data['subject']}\n"
            f"เนื้อหาอีเมล:\n{email_data['body']}"
        )

    if not _advance_payment_email_enabled():
        _log_email_content()
        return False

    try:
        recipients = email_data["to_emails"]
        current_app.logger.info(
            f"ส่งข้อความไปยัง: {', '.join(recipients) or 'ไม่พบอีเมลผู้รับ'}"
        )
        current_app.logger.info(f"หัวข้ออีเมล: {email_data['subject']}")
        current_app.logger.info(f"เนื้อหากล่องข้อความ:\n{email_data['body']}")

        if not recipients:
            _log_email_content()
            current_app.logger.warning(
                "ยกเลิกการส่งอีเมลแจ้งเตือน เนื่องจากไม่พบอีเมลผู้รับ"
            )
            return False

        message = Message(
            subject=email_data["subject"],
            body=email_data["body"],
            recipients=list(recipients),
        )
        mail.send(message)
        current_app.logger.info(
            "ส่งอีเมลแจ้งเตือนสำเร็จไปยัง: %s", ", ".join(recipients)
        )
        return True
    except Exception as error:
        current_app.logger.exception(
            "ไม่สามารถจัดส่งอีเมลแจ้งเตือนได้เนื่องจาก: %s", error
        )
        _log_email_content()
        return False


def _advance_payment_email_recipient_emails():
    """Return active staff emails assigned to the system notification role."""
    return tuple(dict.fromkeys(
        email
        for email in (
            (getattr(staff, "email", None) or "").strip()
            for staff in StaffAccount.get_role(ADVANCE_PAYMENT_EMAIL_RECIPIENT_ROLE).all()
        )
        if email
    ))


def _send_finance_ticket_deadline_email(
    ticket,
    notification_type,
    return_summary=None,
):
    if notification_type != "overdue":
        return False

    borrower = db.session.query(StaffAccount).filter_by(
        email=ticket.borrower_email
    ).first()
    return_summary = (
        return_summary
        or _calculate_ticket_deadline_notification_summary(ticket)
    )
    if not _should_send_ticket_deadline_notification(return_summary):
        return False
    email_data = generate_finance_notification_email_content(
        ticket,
        notification_type=notification_type,
        extra_ctx={
            "recipient_emails": _advance_payment_email_recipient_emails(),
            "borrower_name": (
                ticket.borrower_name
                or (borrower.name if borrower else None)
                or ticket.borrower_email
                or "-"
            ),
            "remaining_amount": return_summary["unsubmitted_amount"],
            "action_url": url_for(
                "advance_payment.verification_view",
                ticket_id=ticket.id,
                _external=True,
            ),
        },
    )
    return _deliver_advance_payment_email(email_data)


def _send_notification_email(target_object, object_type="ticket", extra_ctx=None):
    if extra_ctx is None:
        extra_ctx = {}

    status_id = target_object.status_id
    skip_status_email = {
        "return": {"IN_PROGRESS"},
        "petty_claim": {"IN_PROCESS", "SETTLED"},
    }
    if status_id in _status_ids_for_record(target_object, skip_status_email.get(object_type, set())):
        current_app.logger.info(
            f"ยกเลิกการส่งอีเมลแจ้งเตือน object_type={object_type}, status_id={status_id}"
        )
        return False

    # มียอดคงค้างยกเลิกเฉพาะอีเมลแจ้งสถานะ แต่ยังอนุญาตให้ส่ง
    # อีเมลทวงถามกำหนดส่งคืน/เกินกำหนดได้ตามรอบแจ้งเตือน
    if (
        object_type == "ticket"
        and status_id == _status_id_for_record(target_object, "PARTIAL_RETURN")
        and not (extra_ctx.get("is_overdue") or extra_ctx.get("is_upcoming"))
    ):
        current_app.logger.info(
            "ยกเลิกการส่งอีเมลแจ้งสถานะ ticket ที่มีสถานะมียอดคงค้าง"
        )
        return False

    if object_type == "ticket":
        borrower = db.session.query(StaffAccount).filter_by(email=target_object.borrower_email).first()
        creator = db.session.query(StaffAccount).filter_by(id=target_object.creator_id).first()
        extra_ctx["recipient_emails"] = [
            target_object.borrower_email,
            creator.email if creator else None,
        ]
        extra_ctx["borrower_name"] = (
            target_object.borrower_name
            or (borrower.name if borrower else None)
            or target_object.borrower_email
            or "ผู้รับบริการ"
        )

        if extra_ctx.get("is_overdue") or extra_ctx.get("is_upcoming"):
            return_summary = (
                extra_ctx.get("return_summary")
                or _calculate_ticket_deadline_notification_summary(target_object)
            )
            if not _should_send_ticket_deadline_notification(return_summary):
                return False
            extra_ctx["remaining_amount"] = return_summary["unsubmitted_amount"]
        else:
            totals = _calculate_ticket_return_totals(target_object.id)
            extra_ctx["remaining_amount"] = totals["remaining_amount"]
        extra_ctx["is_overdue"] = target_object.due_date < datetime.now().date() if target_object.due_date else False

    elif object_type == "return":
        ticket = db.session.query(BorrowingTicket).filter_by(id=target_object.ticket_id).first()
        extra_ctx["ticket"] = ticket
        if ticket:
            totals = _calculate_ticket_return_totals_with_parcel(ticket.id)
            extra_ctx["remaining_amount"] = totals["remaining_amount"]
            borrower = db.session.query(StaffAccount).filter_by(email=ticket.borrower_email).first()
            creator = db.session.query(StaffAccount).filter_by(id=ticket.creator_id).first()
            extra_ctx["recipient_emails"] = [
                ticket.borrower_email,
                creator.email if creator else None,
            ]
            extra_ctx["borrower_name"] = (
                ticket.borrower_name
                or (borrower.name if borrower else None)
                or ticket.borrower_email
                or "ผู้รับบริการ"
            )
    elif object_type == "petty_claim":
        requester = db.session.query(StaffAccount).filter_by(id=getattr(target_object, "user_id", None)).first()
        setting = db.session.query(PettyCashSetting).get(getattr(target_object, "petty_cash_setting_id", None))
        custodian = db.session.query(StaffAccount).filter_by(id=getattr(setting, "custodian_id", None)).first() if setting else None

        extra_ctx["recipient_emails"] = [
            requester.email if requester else None,
            custodian.email if custodian else None,
        ]
        extra_ctx["requester_name"] = (
            (requester.name if requester else None)
            or getattr(target_object, "requester_name", None)
            or "ผู้ขอเบิก"
        )
        extra_ctx["fund_request"] = getattr(target_object, "fund_request", None)
        fund_request = extra_ctx["fund_request"]
        if fund_request:
            borrowing_ticket_id = getattr(fund_request, "borrowing_ticket_id", None)
            if borrowing_ticket_id:
                totals = _calculate_ticket_return_totals_with_parcel(borrowing_ticket_id)
                extra_ctx["remaining_amount"] = totals["remaining_amount"]
            else:
                totals = _calculate_fund_request_totals(getattr(fund_request, "id", None))
                extra_ctx["remaining_amount"] = totals["remaining_amount"]
        extra_ctx["claim_name"] = (
            getattr(target_object.fund_request, "purpose", None)
            if getattr(target_object, "fund_request", None)
            else None
        ) or (setting.department_name if setting else None) or "รายการเบิกเงินสดย่อย"
    elif object_type == "fund_request":
        requester = _get_user_by_id(getattr(target_object, "requester_id", None))
        extra_ctx.setdefault(
            "recipient_emails",
            [getattr(requester, "email", None)],
        )
        extra_ctx["requester_name"] = _fund_request_requester_name(
            target_object,
            "ผู้ขอเบิก",
        )
    elif object_type == "parcel_return":
        ticket = db.session.query(BorrowingTicket).filter_by(id=target_object.ticket_id).first() if getattr(target_object, "ticket_id", None) else None
        fund_request = db.session.query(FundRequest).filter_by(id=getattr(target_object, "fund_request_id", None)).first() if getattr(target_object, "fund_request_id", None) else None
        extra_ctx["ticket"] = ticket
        extra_ctx["fund_request"] = fund_request
        if fund_request:
            borrowing_ticket_id = getattr(fund_request, "borrowing_ticket_id", None)
            if borrowing_ticket_id:
                totals = _calculate_ticket_return_totals_with_parcel(borrowing_ticket_id)
                extra_ctx["remaining_amount"] = totals["remaining_amount"]
            else:
                totals = _calculate_fund_request_totals(getattr(fund_request, "id", None))
                extra_ctx["remaining_amount"] = totals["remaining_amount"]
        if ticket:
            borrower = db.session.query(StaffAccount).filter_by(email=ticket.borrower_email).first()
            creator = db.session.query(StaffAccount).filter_by(id=ticket.creator_id).first()
            extra_ctx["recipient_emails"] = [
                ticket.borrower_email,
                creator.email if creator else None,
            ]
            extra_ctx["borrower_name"] = (
                ticket.borrower_name
                or (borrower.name if borrower else None)
                or ticket.borrower_email
                or "ผู้รับบริการ"
            )
        elif fund_request:
            requester = db.session.query(StaffAccount).filter_by(id=fund_request.requester_id).first()
            extra_ctx["recipient_emails"] = [
                requester.email if requester else None,
            ]
            extra_ctx["borrower_name"] = _fund_request_requester_name(fund_request, "ผู้ขอเบิก")

    email_data = generate_notification_email_content(
        target_object,
        object_type=object_type,
        extra_ctx=extra_ctx,
    )
    if not current_app.debug:
        recipient_email_sent = _deliver_advance_payment_email(email_data)
    else:
        print(
            email_data["to_emails"],
            email_data["subject"],
            email_data["body"],
        )
        recipient_email_sent = False

    return recipient_email_sent


def _notify_next_fund_request_actor(fund_request):
    if fund_request.status_id != _status_id("fund_request", code="PENDING"):
        return False

    expected_confirmer_id = _fund_request_expected_confirmer_id(fund_request)
    head = _fund_request_org_head(fund_request)
    requires_separate_head_confirmation = (
        _fund_request_requires_separate_head_requester_confirmation(fund_request)
    )
    if expected_confirmer_id:
        recipient = _get_user_by_id(expected_confirmer_id)
        if (
            _staff_accounts_match(recipient, head)
            and not getattr(fund_request, "approved_at", None)
            and not requires_separate_head_confirmation
        ):
            action = "approve"
        elif expected_confirmer_id == getattr(fund_request, "requester_id", None):
            action = "confirm"
        elif expected_confirmer_id == _fund_request_custodian_id(fund_request):
            action = "confirm_custodian"
        else:
            action = "confirm"
    elif not getattr(fund_request, "approved_at", None):
        recipient = head
        action = "approve"
    else:
        return False

    recipient_email = getattr(recipient, "email", None)
    if not recipient_email:
        current_app.logger.warning(
            "ไม่พบอีเมลผู้ดำเนินการลำดับถัดไปสำหรับ fund request id=%s",
            getattr(fund_request, "id", None),
        )
        return False

    setting = getattr(fund_request, "petty_cash_setting", None)
    if setting is None and getattr(fund_request, "petty_cash_setting_id", None):
        setting = db.session.query(PettyCashSetting).get(
            fund_request.petty_cash_setting_id
        )
    bank_account = getattr(setting, "bank_account_info", None)
    if bank_account is None and getattr(setting, "account_number", None):
        bank_account = _get_bank_account_info(
            account_number=setting.account_number,
        )
    bank_account_name = (
        getattr(bank_account, "thai_name", None)
        or getattr(setting, "department_name", None)
        or "-"
    )
    return _send_notification_email(
        fund_request,
        object_type="fund_request",
        extra_ctx={
            "recipient_emails": [recipient_email],
            "action": action,
            "bank_account_name": bank_account_name,
            "action_url": url_for(
                "advance_payment.submit_petty_cash_claim",
                fund_request_id=fund_request.id,
                _external=True,
            ),
        },
    )


def _send_fund_request_approved_notification(fund_request):
    """Notify the requester, custodian, and actual approver once approved."""
    if (
        fund_request.status_id != _status_id("fund_request", code="APPROVED")
        or not _fund_request_is_fully_approved(fund_request)
    ):
        return False

    requester = _get_user_by_id(getattr(fund_request, "requester_id", None))
    custodian = _get_user_by_id(_fund_request_custodian_id(fund_request))
    approver = _get_user_by_id(getattr(fund_request, "approved_by_id", None))

    recipient_emails = [
        getattr(actor, "email", None)
        for actor in (requester, custodian, approver)
        if actor is not None
    ]
    if not any(recipient_emails):
        current_app.logger.warning(
            "ไม่พบอีเมลผู้เกี่ยวข้องสำหรับแจ้งผลอนุมัติ fund request id=%s",
            getattr(fund_request, "id", None),
        )
        return False

    approver_name = (
        getattr(approver, "name", None)
        or getattr(approver, "fullname", None)
        or getattr(approver, "email", None)
        or "-"
    )
    return _send_notification_email(
        fund_request,
        object_type="fund_request",
        extra_ctx={
            "recipient_emails": recipient_emails,
            "action": "approved",
            "approver_name": approver_name,
            "action_url": url_for(
                "advance_payment.submit_petty_cash_claim",
                fund_request_id=fund_request.id,
                _external=True,
            ),
        },
    )


def _send_fund_request_flow_notification(fund_request):
    """Send exactly one notification for the request's current flow state."""
    if (
        fund_request.status_id == _status_id("fund_request", code="APPROVED")
        and _fund_request_is_fully_approved(fund_request)
    ):
        return _send_fund_request_approved_notification(fund_request)
    return _notify_next_fund_request_actor(fund_request)


def _send_fund_request_edited_notification(fund_request, editor):
    """Notify the creator and requester when someone else edits a request."""
    creator = _get_user_by_id(getattr(fund_request, "creator_id", None))
    requester = _get_user_by_id(getattr(fund_request, "requester_id", None))
    editor_email = (getattr(editor, "email", None) or "").strip().casefold()
    recipient_emails = [
        email
        for email in (
            getattr(creator, "email", None),
            getattr(requester, "email", None),
        )
        if email and email.strip().casefold() != editor_email
    ]
    if not recipient_emails:
        return False

    editor_name = (
        getattr(editor, "name", None)
        or getattr(editor, "fullname", None)
        or getattr(editor, "email", None)
        or "ผู้เก็บรักษาเงินสดย่อย"
    )
    return _send_notification_email(
        fund_request,
        object_type="fund_request",
        extra_ctx={
            "recipient_emails": recipient_emails,
            "action": "edited",
            "editor_name": editor_name,
            "action_url": url_for(
                "advance_payment.submit_petty_cash_claim",
                fund_request_id=fund_request.id,
                _external=True,
            ),
        },
    )

@bp.route("/finance/returns/<int:return_id>/checking", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def mark_return_checking(return_id):
    return_detail = _get_finance_visible_return(return_id)

    if (
        _return_detail_has_over_limit_item(return_detail)
        and request.form.get("high_amount_acknowledged") != "1"
    ):
        return _validation_error_response(
            "กรุณายืนยันว่าได้รับทราบใบเสร็จยอดเกิน 100,000 บาทแล้ว"
        )

    return_detail.status_id = _status_id_for_record(return_detail, "IN_PROGRESS")
    db.session.commit()

    _recalculate_borrowing_ticket_status(return_detail.ticket_id)
    _send_notification_email(return_detail, object_type="return")
    flash("เปลี่ยนสถานะเป็น 'กำลังตรวจสอบ' เรียบร้อยแล้ว")
    return view_return_proof_detail(return_id)

@bp.route("/finance/returns/<int:return_id>/received", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def mark_return_received(return_id):
    return_detail = _get_finance_visible_return(return_id)

    closing_document = return_detail.closing_document
    if not closing_document or not closing_document.is_settled:
        return _validation_error_response("ต้องล้างลูกหนี้ผ่านฎีกาที่ปิดบัญชีแล้วก่อน")

    if return_detail.settled_at is None:
        return _validation_error_response("ไม่พบวันที่ล้างลูกหนี้ของรายการนี้")
    return_detail.status_id = _status_id_for_record(return_detail, "SETTLED")
    for ticket_id in _return_ticket_ids(return_detail):
        _recalculate_borrowing_ticket_status(
            ticket_id,
            commit=False,
            notify=False,
            recalculate_settlement=False,
        )
    _recalculate_borrowing_ticket_settlement(_return_ticket_ids(return_detail))
    db.session.commit()


    flash("เปลี่ยนสถานะเป็น 'ได้รับเงินแล้ว' และสิ้นสุดกระบวนการเรียบร้อย")
    return view_return_proof_detail(return_id)

@bp.route("/finance/returns/<int:return_id>/bounced", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def mark_return_bounced(return_id):
    return_detail = _get_finance_visible_return(return_id)

    if not return_detail.old_document_number:
        return _validation_error_response("ไม่พบเลขฎีกาเก่า จึงยังไม่สามารถตีกลับเอกสารนี้จากกองคลังได้")

    rejection_comment = request.form.get("rejection_comment", "").strip()
    if not rejection_comment:
        return _validation_error_response("กรุณาระบุเหตุผลที่ตีกลับเอกสาร")

    staff = current_user
    user_name = staff.name if staff else "ไม่ระบุชื่อ"
    return_detail.rejection_comment = _append_rejection_comment(
        return_detail.rejection_comment,
        rejection_comment,
        "ผู้บันทึกข้อมูล",
        user_name,
    )
    return_detail.reject_approved_at = datetime.now()
    return_detail.status_id = _status_id_for_record(return_detail, RETURN_DETAIL_BOUNCED_CODE)
    return_detail.settled_at = None
    borrowing_ticket = db.session.query(BorrowingTicket).get(return_detail.ticket_id)
    if borrowing_ticket:
        borrowing_ticket.reject_approved_at = datetime.now()
        borrowing_ticket.status_id = _status_id_for_record(borrowing_ticket, RETURN_DETAIL_BOUNCED_CODE)
        borrowing_ticket.closed_date = None

    for ticket_id in _return_ticket_ids(return_detail):
        _recalculate_borrowing_ticket_status(
            ticket_id,
            commit=False,
            notify=False,
            recalculate_settlement=False,
        )
    _recalculate_borrowing_ticket_settlement(_return_ticket_ids(return_detail))
    db.session.commit()
    flash("เปลี่ยนสถานะเป็น 'ฎีกาถูกตีกลับจากกองคลัง' เรียบร้อยแล้ว", "success")
    return view_return_proof_detail(return_id)

def _closing_record_has_settled_status(record):
    return record.status_id == _status_id_for_record(record, "SETTLED") and record.settled_at is not None


def _sync_closing_document_settled_at(closing_document, event_time):
    active_records = [
        link.record for link in closing_document.links if link.is_active
    ]
    all_active_records_settled = bool(active_records) and all(
        _closing_record_has_settled_status(record) for record in active_records
    )
    if all_active_records_settled:
        closing_document.settled_at = closing_document.settled_at or event_time
    else:
        closing_document.settled_at = None
    return all_active_records_settled


@bp.route("/finance/closing-documents/<int:closing_doc_id>/cancel", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def cancel_closing_doc(closing_doc_id):
    """Cancel selected records, retaining each association as history."""
    closing_doc = db.session.query(ClosingDocument).filter_by(id=closing_doc_id).with_for_update().first()
    if not closing_doc:
        abort(404)
    if not closing_doc.is_active:
        return _validation_error_response("ฎีกานี้ถูกยกเลิกแล้ว")

    selection_fields = (
        "selected_return_ids[]",
        "selected_parcel_return_ids[]",
        "selected_claim_ids[]",
    )
    has_selection = any(field in request.form for field in selection_fields)
    try:
        selected_ids = {
            field: {int(value) for value in request.form.getlist(field)}
            for field in selection_fields
        }
    except (TypeError, ValueError):
        return _validation_error_response("รายการที่เลือกไม่ถูกต้อง")

    active_links = [link for link in closing_doc.links if link.is_active]
    if has_selection:
        selected_links = [
            link for link in active_links
            if (
                link.ticket_return_id in selected_ids["selected_return_ids[]"]
                or link.parcel_return_id in selected_ids["selected_parcel_return_ids[]"]
                or link.claim_id in selected_ids["selected_claim_ids[]"]
            )
        ]
        selected_count = sum(len(values) for values in selected_ids.values())
        if len(selected_links) != selected_count:
            return _validation_error_response("มีรายการที่เลือกไม่ใช่รายการภายในฎีกานี้ หรือถูกดำเนินการไปแล้ว")
    else:
        # Backward-compatible behavior for callers that do not send selections.
        selected_links = active_links

    if not selected_links:
        return _validation_error_response("กรุณาเลือกรายการที่ต้องการยกเลิก")
    if any(link.record.status_id == _status_id_for_record(link.record, "SETTLED") for link in selected_links):
        return _validation_error_response("ไม่สามารถยกเลิกรายการที่ล้างลูกหนี้แล้วได้")

    doc_number = closing_doc.document_number
    event_time = datetime.now(ZoneInfo("Asia/Bangkok"))
    updated_tickets = set()
    updated_fund_request_ids = set()
    for link in selected_links:
        record = link.record
        link.is_active = False
        record.settled_at = None
        if link.ticket_return_id is not None:
            record.status_id = _status_id_for_record(record, "APPROVED")
            updated_tickets.update(_return_ticket_ids(record))
        elif link.parcel_return_id is not None:
            record.status_id = _status_id_for_record(record, _parcel_return_status_after_closing_cancel(record))
            updated_tickets.update(_parcel_return_ticket_ids(record))
            if record.fund_request_id:
                updated_fund_request_ids.add(record.fund_request_id)
        else:
            record.status_id = _status_id_for_record(record, CASH_TRANSFER_CODE)
    if not any(link.is_active for link in closing_doc.links):
        closing_doc.is_active = False
    _sync_closing_document_settled_at(closing_doc, event_time)

    for fund_request_id in updated_fund_request_ids:
        _recalculate_fund_request_submission_status(fund_request_id)

    # คำนวณสถานะตั๋วเงินยืมใหม่สำหรับทุกสัญญาที่เกี่ยวข้อง
    for ticket_id in updated_tickets:
        _recalculate_borrowing_ticket_status(
            ticket_id,
            commit=False,
            notify=False,
            recalculate_settlement=False,
        )
    _recalculate_borrowing_ticket_settlement(updated_tickets)

    db.session.commit()
    action_scope = "รายการที่เลือกในฎีกา" if has_selection and closing_doc.is_active else "ฎีกา"
    flash(f"ยกเลิก{action_scope}เลขที่ {doc_number} เรียบร้อยแล้ว (คงยอดเงินประวัติไว้)", "success")
    return closing_management(
        _render_after_post=True,
        _forced_search_closing_number=doc_number,
    )

@bp.route("/finance/closing-documents/<int:closing_doc_id>/bulk-receive", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def bulk_receive_closing_doc(closing_doc_id):
    """เปลี่ยนสถานะรายการที่เลือกในฎีกาเป็น ล้างลูกหนี้เงินยืม."""
    closing_doc = db.session.query(ClosingDocument).filter_by(id=closing_doc_id).with_for_update().first()
    if not closing_doc:
        abort(404)
    if not closing_doc.is_active:
        abort(400, description="Cannot settle a cancelled closing document")

    try:
        settlement_date = parse_date(request.form.get("settlement_date", ""))
    except ValueError:
        return _validation_error_response("กรุณาระบุวันที่ล้างลูกหนี้ให้ถูกต้อง")
    # Noon keeps the entered calendar day intact when a database stores UTC.
    settlement_time = datetime.combine(
        settlement_date, datetime.min.time()
    ).replace(hour=12, tzinfo=ZoneInfo("Asia/Bangkok"))

    selection_fields = (
        "selected_return_ids[]",
        "selected_parcel_return_ids[]",
        "selected_claim_ids[]",
    )
    has_selection = any(field in request.form for field in selection_fields)
    try:
        selected_ids = {
            field: {int(value) for value in request.form.getlist(field)}
            for field in selection_fields
        }
    except (TypeError, ValueError):
        return _validation_error_response("รายการที่เลือกไม่ถูกต้อง")

    active_links = [link for link in closing_doc.links if link.is_active]
    if has_selection:
        selected_links = [
            link for link in active_links
            if (
                link.ticket_return_id in selected_ids["selected_return_ids[]"]
                or link.parcel_return_id in selected_ids["selected_parcel_return_ids[]"]
                or link.claim_id in selected_ids["selected_claim_ids[]"]
            )
        ]
        selected_count = sum(len(values) for values in selected_ids.values())
        if len(selected_links) != selected_count:
            return _validation_error_response("มีรายการที่เลือกไม่ใช่รายการภายในฎีกานี้ หรือถูกดำเนินการไปแล้ว")
    else:
        selected_links = active_links

    returns_in_doc = [link.ticket_return for link in selected_links
                      if link.ticket_return is not None
                      and link.ticket_return.status_id != _status_id_for_record(link.ticket_return, "SETTLED")]
    parcel_in_doc = [link.parcel_return for link in selected_links
                    if link.parcel_return is not None
                    and link.parcel_return.status_id != _status_id_for_record(link.parcel_return, "SETTLED")]
    petty_in_doc = [link.claim for link in selected_links
                   if link.claim is not None
                   and link.claim.status_id != _status_id_for_record(link.claim, "SETTLED")]

    if not returns_in_doc and not petty_in_doc and not parcel_in_doc:
        return _validation_error_response(
            "ไม่มีรายการเอกสารส่งใช้เงินยืม พัสดุ หรือเงินสดย่อยที่ต้องล้างลูกหนี้ในฎีกานี้เพิ่มเติม"
        )

    updated_tickets = set()
    for ret in returns_in_doc:
        ret.status_id = _status_id_for_record(ret, "SETTLED")
        ret.settled_at = settlement_time
        updated_tickets.update(_return_ticket_ids(ret))

    for pr in parcel_in_doc:
        pr.status_id = _status_id_for_record(pr, "SETTLED")
        pr.settled_at = settlement_time
        updated_tickets.update(_parcel_return_ticket_ids(pr))

    for petty in petty_in_doc:
        petty.status_id = _status_id_for_record(petty, "SETTLED")
        petty.settled_at = settlement_time

    for pr in parcel_in_doc:
        if pr.fund_request_id:
            _recalculate_fund_request_submission_status(pr.fund_request_id)

    _sync_closing_document_settled_at(closing_doc, datetime.now(ZoneInfo("Asia/Bangkok")))
    for ticket_id in updated_tickets:
        _recalculate_borrowing_ticket_status(
            ticket_id,
            commit=False,
            notify=False,
            recalculate_settlement=False,
        )
    settlement_result = _recalculate_borrowing_ticket_settlement(updated_tickets)
    db.session.commit()
    scope = "รายการที่เลือก" if has_selection else "รายการทั้งหมด"
    flash(f"เปลี่ยน{scope}ในฎีกา {closing_doc.document_number} เป็น 'ล้างลูกหนี้เงินยืม' เรียบร้อยแล้ว", "success")
    if settlement_result["anomalies"]:
        flash(
            "พบยอดเงินที่ได้รับคืนสูงกว่ายอดตามสัญญา ระบบจึงไม่ปิด settlement ของสัญญาที่ผิดปกติโดยอัตโนมัติ",
            "warning",
        )
    return closing_management(
        _render_after_post=True,
        _forced_search_closing_number=closing_doc.document_number,
    )

def _return_ticket_ids(return_detail):
    """Return all borrowing-ticket ids linked to a return, legacy-safe."""
    ids = {return_detail.ticket_id} if return_detail.ticket_id else set()
    if return_detail.id:
        ids.update(
            ticket_id
            for (ticket_id,) in db.session.query(
                return_borrowing_ticket_association.c.ticket_id
            ).filter(
                return_borrowing_ticket_association.c.return_id == return_detail.id
            ).all()
        )
    return {ticket_id for ticket_id in ids if ticket_id}


def _parcel_return_ticket_ids(parcel_return):
    """Return all borrowing-ticket ids linked to a parcel return."""
    ids = {parcel_return.ticket_id} if parcel_return.ticket_id else set()
    if parcel_return.id:
        ids.update(
            ticket_id
            for (ticket_id,) in db.session.query(
                parcel_borrowing_ticket_association.c.ticket_id
            ).filter(
                parcel_borrowing_ticket_association.c.parcel_return_id
                == parcel_return.id
            ).all()
        )
    return {ticket_id for ticket_id in ids if ticket_id}


def _money_decimal(value):
    """Normalize monetary values to satang precision."""
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _revolving_fund_initial_budgets():
    """Divide the fund using this fiscal year's petty-cash allocations."""
    petty_cash_budget = _money_decimal(
        db.session.query(func.sum(PettyCashSetting.budget))
        .filter(PettyCashSetting.fiscal_year == _current_petty_cash_fiscal_year())
        .scalar()
    )
    return REVOLVING_FUND_TOTAL_BUDGET - petty_cash_budget, petty_cash_budget


def _ticket_opening_budget(ticket):
    """The amount that can be returned through this system."""
    opening = ticket.opening_balance_amount
    return _money_decimal(opening if opening is not None else ticket.required_budget)


def _ticket_accounting_opening_balance(ticket):
    """Use H as debt; pending requisitions are still awaiting settlement."""
    borrowed = _money_decimal(ticket.required_budget)
    historical_repaid, _ = _historical_ticket_amounts(ticket)
    return borrowed - historical_repaid


def _historical_ticket_amounts(ticket):
    """Read imported balances from the ticket, never from the archived XLS."""
    repaid = ticket.historical_repaid_amount
    pending = ticket.historical_pending_amount
    if ticket.import_batch_id is not None and (repaid is None or pending is None):
        raise ValueError(f"สัญญา {ticket.number} ยังไม่มียอดย้อนหลังในฐานข้อมูล")
    return _money_decimal(repaid), _money_decimal(pending)


def _ticket_has_imported_reduction(ticket):
    """The XLS opening balance is below the original borrowed amount."""
    if ticket is None or ticket.opening_balance_amount is None:
        return False
    return _money_decimal(ticket.opening_balance_amount) < _money_decimal(ticket.required_budget)


def _legacy_verification_display_summary(summary, ticket):
    """Combine imported history with confirmed and pending current returns."""
    display = dict(summary)
    historical_repaid, historical_pending = _historical_ticket_amounts(ticket)
    display["budget"] = _money_decimal(ticket.required_budget)
    display["cumulative_total"] = (
        historical_repaid
        + _money_decimal(summary.get("cumulative_total"))
    )
    display["pending_amount"] = (
        historical_pending
        + _money_decimal(summary.get("pending_amount"))
    )
    display["unsubmitted_amount"] = max(
        display["budget"] - display["cumulative_total"] - display["pending_amount"],
        Decimal("0.00"),
    )
    return display


def _parse_money_input(value):
    """Parse user-entered money without passing through binary floating point."""
    try:
        amount = Decimal(str(value or "0").replace(",", ""))
        if not amount.is_finite():
            raise ValueError("Amount must be finite")
        return amount.quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError) as exc:
        raise ValueError("Invalid amount") from exc


def _advance_payment_dashboard_amounts():
    """Calculate the five finance revolving-fund dashboard amounts."""
    initial_budget_amount, _ = _revolving_fund_initial_budgets()
    active_tickets = (
        _finance_revolving_borrowing_ticket_query()
        .all()
    )
    active_ticket_balances = [
        (ticket, _ticket_accounting_opening_balance(ticket))
        for ticket in active_tickets
    ]
    active_ticket_balances = [
        (ticket, balance) for ticket, balance in active_ticket_balances
        if balance > 0
    ]
    active_ticket_ids = [ticket.id for ticket, _ in active_ticket_balances]
    total_lent = sum(
        (_money_decimal(ticket.required_budget) for ticket, _ in active_ticket_balances),
        Decimal("0.00"),
    )
    opening_debit = sum(
        (balance for _, balance in active_ticket_balances),
        Decimal("0.00"),
    )
    # Column G of the imported report is already repaid through requisitions.
    # It has passed all three displayed stages, so its net effect is counted once.
    total_historical_repaid_amount = total_lent - opening_debit

    zero_amounts = {
        "initial_budget_amount": initial_budget_amount,
        "total_lent_amount": total_lent,
        "total_reimbursement_request_amount": Decimal("0.00"),
        "total_closing_document_amount": Decimal("0.00"),
        "total_received_amount": Decimal("0.00"),
        "total_cash_return_amount": Decimal("0.00"),
        "remaining_budget_amount": (
            initial_budget_amount
            - total_lent
        ),
    }
    if not active_ticket_ids:
        return zero_amounts

    linked_return_ids = db.session.query(
        return_borrowing_ticket_association.c.return_id
    ).filter(
        return_borrowing_ticket_association.c.ticket_id.in_(active_ticket_ids)
    )
    return_in_scope = or_(
        ReturnDetail.ticket_id.in_(active_ticket_ids),
        ReturnDetail.id.in_(linked_return_ids),
    )
    eligible_return_ids = db.session.query(ReturnDetail.id).filter(
        return_in_scope,
        ReturnDetail.approved_at.isnot(None),
    )

    linked_parcel_return_ids = db.session.query(
        parcel_borrowing_ticket_association.c.parcel_return_id
    ).filter(
        parcel_borrowing_ticket_association.c.ticket_id.in_(active_ticket_ids)
    )
    parcel_return_in_scope = or_(
        ParcelReturnDetail.ticket_id.in_(active_ticket_ids),
        ParcelReturnDetail.id.in_(linked_parcel_return_ids),
    )
    eligible_parcel_return_ids = db.session.query(ParcelReturnDetail.id).filter(
        parcel_return_in_scope,
        ParcelReturnDetail.ticket_id.isnot(None),
        ParcelReturnDetail.approved_at.isnot(None),
    )

    active_return_closing_ids = (
        db.session.query(ClosingDocumentLink.ticket_return_id)
        .join(
            ClosingDocument,
            ClosingDocument.id == ClosingDocumentLink.document_id,
        )
        .filter(
            ClosingDocumentLink.ticket_return_id.in_(eligible_return_ids),
            ClosingDocumentLink.is_active.is_(True),
            ClosingDocument.is_active.is_(True),
        )
    )
    active_parcel_closing_ids = (
        db.session.query(ClosingDocumentLink.parcel_return_id)
        .join(
            ClosingDocument,
            ClosingDocument.id == ClosingDocumentLink.document_id,
        )
        .filter(
            ClosingDocumentLink.parcel_return_id.in_(eligible_parcel_return_ids),
            ClosingDocumentLink.is_active.is_(True),
            ClosingDocument.is_active.is_(True),
        )
    )
    settled_return_closing_ids = db.session.query(ReturnDetail.id).filter(
        ReturnDetail.id.in_(active_return_closing_ids),
        ReturnDetail.settled_at.isnot(None),
    )
    settled_parcel_closing_ids = db.session.query(ParcelReturnDetail.id).filter(
        ParcelReturnDetail.id.in_(active_parcel_closing_ids),
        ParcelReturnDetail.settled_at.isnot(None),
    )

    def sum_return_items(return_ids, is_cash):
        return _money_decimal(
            db.session.query(func.sum(ReturnReceiptItem.amount))
            .filter(
                ReturnReceiptItem.return_detail_id.in_(return_ids),
                ReturnReceiptItem.is_cash.is_(is_cash),
            )
            .scalar()
        )

    def sum_parcel_returns(parcel_return_ids):
        return _money_decimal(
            db.session.query(func.sum(ParcelReturnDetail.amount_spent))
            .filter(ParcelReturnDetail.id.in_(parcel_return_ids))
            .scalar()
        )

    requested_return_amount = sum_return_items(eligible_return_ids, False)
    requested_parcel_amount = sum_parcel_returns(eligible_parcel_return_ids)
    closing_return_amount = sum_return_items(active_return_closing_ids, False)
    closing_parcel_amount = sum_parcel_returns(active_parcel_closing_ids)
    received_return_amount = sum_return_items(settled_return_closing_ids, False)
    received_parcel_amount = sum_parcel_returns(settled_parcel_closing_ids)

    settled_cash_return_ids = db.session.query(ReturnDetail.id).filter(
        return_in_scope,
        ReturnDetail.approved_at.isnot(None),
        ReturnDetail.settled_at.isnot(None),
    )

    total_received_amount = (
        total_historical_repaid_amount + received_return_amount + received_parcel_amount
    )
    total_cash_return_amount = sum_return_items(
        settled_cash_return_ids,
        True,
    )
    total_reimbursement_request_amount = (
        total_historical_repaid_amount + requested_return_amount + requested_parcel_amount
    )
    total_closing_document_amount = (
        total_historical_repaid_amount + closing_return_amount + closing_parcel_amount
    )

    return {
        "initial_budget_amount": initial_budget_amount,
        "total_lent_amount": total_lent,
        "total_reimbursement_request_amount": total_reimbursement_request_amount,
        "total_closing_document_amount": total_closing_document_amount,
        "total_received_amount": total_received_amount,
        "total_cash_return_amount": total_cash_return_amount,
        "remaining_budget_amount": (
            initial_budget_amount
            - total_lent
            + total_reimbursement_request_amount
            - total_closing_document_amount
            + total_received_amount
            + total_cash_return_amount
        ),
    }


def _advance_payment_dashboard_payload():
    return {
        key: format(_money_decimal(value), ".2f")
        for key, value in _advance_payment_dashboard_amounts().items()
    }


def _petty_cash_dashboard_source_ids():
    """Identify the claim and parcel sources shared by all petty-cash stages.

    Keep historical records in scope until the fiscal-year movement policy is
    decided; only the opening allocation is limited to the current year.
    """
    ordinary_claim_ids = db.session.query(PettyCashClaimItem.claim_id).filter(
        PettyCashClaimItem.category_type != 6
    )
    cash_return_claim_ids = db.session.query(PettyCashClaimItem.claim_id).filter(
        PettyCashClaimItem.category_type == 6
    )
    petty_cash_parcel_ids = db.session.query(ParcelReturnDetail.id).filter(
        ParcelReturnDetail.fund_request_id.isnot(None)
    )
    return ordinary_claim_ids, cash_return_claim_ids, petty_cash_parcel_ids


def _petty_cash_dashboard_amounts():
    """Calculate the petty-cash revolving-fund dashboard amounts."""
    _, initial_budget_amount = _revolving_fund_initial_budgets()
    ordinary_claim_ids, cash_return_claim_ids, petty_cash_parcel_ids = (
        _petty_cash_dashboard_source_ids()
    )
    transferred_claim_ids = db.session.query(PettyCashClaimDetail.id).filter(
        PettyCashClaimDetail.id.in_(ordinary_claim_ids),
        PettyCashClaimDetail.transferred_at.isnot(None),
    )
    transferred_parcel_return_ids = db.session.query(ParcelReturnDetail.id).filter(
        ParcelReturnDetail.id.in_(petty_cash_parcel_ids),
        ParcelReturnDetail.transferred_at.isnot(None),
    )

    active_claim_closing_ids = (
        db.session.query(ClosingDocumentLink.claim_id)
        .join(
            ClosingDocument,
            ClosingDocument.id == ClosingDocumentLink.document_id,
        )
        .filter(
            ClosingDocumentLink.claim_id.in_(transferred_claim_ids),
            ClosingDocumentLink.is_active.is_(True),
            ClosingDocument.is_active.is_(True),
        )
    )
    active_parcel_closing_ids = (
        db.session.query(ClosingDocumentLink.parcel_return_id)
        .join(
            ClosingDocument,
            ClosingDocument.id == ClosingDocumentLink.document_id,
        )
        .filter(
            ClosingDocumentLink.parcel_return_id.in_(
                transferred_parcel_return_ids
            ),
            ClosingDocumentLink.is_active.is_(True),
            ClosingDocument.is_active.is_(True),
        )
    )

    settled_claim_closing_ids = db.session.query(PettyCashClaimDetail.id).filter(
        PettyCashClaimDetail.id.in_(active_claim_closing_ids),
        PettyCashClaimDetail.settled_at.isnot(None),
    )
    settled_parcel_closing_ids = db.session.query(ParcelReturnDetail.id).filter(
        ParcelReturnDetail.id.in_(active_parcel_closing_ids),
        ParcelReturnDetail.settled_at.isnot(None),
    )

    def sum_claims(claim_ids):
        return _money_decimal(
            db.session.query(func.sum(PettyCashClaimDetail.total_amount))
            .filter(PettyCashClaimDetail.id.in_(claim_ids))
            .scalar()
        )

    def sum_parcel_returns(parcel_return_ids):
        return _money_decimal(
            db.session.query(func.sum(ParcelReturnDetail.amount_spent))
            .filter(ParcelReturnDetail.id.in_(parcel_return_ids))
            .scalar()
        )

    total_transferred_amount = (
        sum_claims(transferred_claim_ids)
        + sum_parcel_returns(transferred_parcel_return_ids)
    )
    total_closing_document_amount = (
        sum_claims(active_claim_closing_ids)
        + sum_parcel_returns(active_parcel_closing_ids)
    )
    total_received_from_closing_amount = (
        sum_claims(settled_claim_closing_ids)
        + sum_parcel_returns(settled_parcel_closing_ids)
    )
    settled_cash_return_claim_ids = db.session.query(PettyCashClaimDetail.id).filter(
        PettyCashClaimDetail.id.in_(cash_return_claim_ids),
        PettyCashClaimDetail.settled_at.isnot(None),
    )
    total_cash_return_amount = sum_claims(settled_cash_return_claim_ids)
    total_excess_withdrawn_amount = _money_decimal(
        db.session.query(func.sum(PettyCashClaimDetail.excess_withdrawn_amount))
        .filter(PettyCashClaimDetail.id.in_(settled_cash_return_claim_ids))
        .scalar()
    )

    return {
        "initial_budget_amount": initial_budget_amount,
        "total_transferred_amount": total_transferred_amount,
        "total_closing_document_amount": total_closing_document_amount,
        "total_received_from_closing_amount": total_received_from_closing_amount,
        "total_cash_return_amount": total_cash_return_amount,
        "remaining_budget_amount": (
            initial_budget_amount
            - total_transferred_amount
            + total_closing_document_amount
            - total_received_from_closing_amount
            + total_cash_return_amount
            - total_excess_withdrawn_amount
        ),
    }


def _petty_cash_dashboard_payload():
    return {
        key: format(_money_decimal(value), ".2f")
        for key, value in _petty_cash_dashboard_amounts().items()
    }


def _allocate_return_record(amount, linked_ids, ticket_ids, priority, remaining):
    """Allocate one return across linked tickets in the existing FIFO order."""
    unallocated = _money_decimal(amount)
    portions = []
    for ticket_id in sorted(linked_ids & ticket_ids, key=lambda value: priority.get(value, 10**9)):
        if unallocated <= 0:
            break
        portion = min(unallocated, max(remaining.get(ticket_id, Decimal("0.00")), Decimal("0.00")))
        if portion <= 0:
            continue
        remaining[ticket_id] -= portion
        unallocated -= portion
        portions.append((ticket_id, portion))
    return portions, unallocated


def _allocate_settled_records_to_tickets(ticket_budgets, settled_records):
    """FIFO-allocate each settled source record once across its linked tickets."""
    normalized_budgets = {
        int(ticket_id): _money_decimal(budget)
        for ticket_id, budget in ticket_budgets.items()
    }
    remaining = dict(normalized_budgets)
    ticket_ids = set(normalized_budgets)
    priority = {ticket_id: index for index, ticket_id in enumerate(normalized_budgets)}
    allocated = {
        ticket_id: Decimal("0.00") for ticket_id in normalized_budgets
    }
    latest_settled_at = {ticket_id: None for ticket_id in normalized_budgets}
    anomalies = []

    for record in settled_records:
        amount = _money_decimal(record.get("amount"))
        linked_ticket_ids = [
            ticket_id
            for ticket_id in normalized_budgets
            if ticket_id in set(record.get("ticket_ids") or ())
        ]
        if amount < 0:
            anomalies.append({
                "record_key": record.get("record_key"),
                "ticket_ids": linked_ticket_ids,
                "excess_amount": abs(amount),
                "reason": "negative_amount",
            })
            continue

        portions, unallocated = _allocate_return_record(
            amount, set(linked_ticket_ids), ticket_ids, priority, remaining,
        )
        for ticket_id, portion in portions:
            allocated[ticket_id] += portion
            latest_settled_at[ticket_id] = record.get("settled_at")

        if unallocated > 0:
            anomalies.append({
                "record_key": record.get("record_key"),
                "ticket_ids": linked_ticket_ids,
                "excess_amount": unallocated,
                "reason": "over_budget",
            })

    return {
        "allocated_by_ticket": allocated,
        "remaining_by_ticket": remaining,
        "latest_settled_at_by_ticket": latest_settled_at,
        "anomalies": anomalies,
    }


def _settlement_datetime_sort_key(value):
    if value is None:
        return datetime.min.replace(tzinfo=ZoneInfo("UTC"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo("Asia/Bangkok"))
    return value.astimezone(ZoneInfo("UTC"))


def _recalculate_borrowing_ticket_settlement(ticket_ids):
    """Synchronize BorrowingTicket.settled_at from money actually returned."""
    requested_ids = {int(ticket_id) for ticket_id in ticket_ids if ticket_id}
    if not requested_ids:
        return {
            "allocated_by_ticket": {},
            "remaining_by_ticket": {},
            "latest_settled_at_by_ticket": {},
            "anomalies": [],
        }

    grouped_ids = set()
    for ticket_id in requested_ids:
        grouped_ids.update(_ticket_group_ids(ticket_id))

    tickets = (
        db.session.query(BorrowingTicket)
        .filter(BorrowingTicket.id.in_(grouped_ids))
        .all()
    )
    tickets = sorted(
        tickets,
        key=lambda ticket: (
            ticket.approved_at is None,
            ticket.approved_at or datetime.max,
            ticket.id,
        ),
    )
    ticket_budgets = {
        ticket.id: _ticket_opening_budget(ticket) for ticket in tickets
    }

    return_rows = db.session.query(ReturnDetail).filter(
        ReturnDetail.settled_at.isnot(None),
        or_(
            ReturnDetail.ticket_id.in_(grouped_ids),
            ReturnDetail.id.in_(
                db.session.query(
                    return_borrowing_ticket_association.c.return_id
                ).filter(
                    return_borrowing_ticket_association.c.ticket_id.in_(grouped_ids)
                )
            ),
        ),
    ).all()
    parcel_rows = db.session.query(ParcelReturnDetail).filter(
        ParcelReturnDetail.settled_at.isnot(None),
        or_(
            ParcelReturnDetail.ticket_id.in_(grouped_ids),
            ParcelReturnDetail.id.in_(
                db.session.query(
                    parcel_borrowing_ticket_association.c.parcel_return_id
                ).filter(
                    parcel_borrowing_ticket_association.c.ticket_id.in_(grouped_ids)
                )
            ),
        ),
    ).all()

    settled_records = [
        {
            "record_key": ("return", record.id),
            "amount": record.amount_spent,
            "ticket_ids": _return_ticket_ids(record),
            "settled_at": record.settled_at,
        }
        for record in return_rows
    ]
    settled_records.extend(
        {
            "record_key": ("parcel", record.id),
            "amount": record.amount_spent,
            "ticket_ids": _parcel_return_ticket_ids(record),
            "settled_at": record.settled_at,
        }
        for record in parcel_rows
    )
    settled_records.sort(
        key=lambda record: (
            _settlement_datetime_sort_key(record["settled_at"]),
            record["record_key"],
        )
    )

    result = _allocate_settled_records_to_tickets(
        ticket_budgets,
        settled_records,
    )
    anomalous_ticket_ids = {
        ticket_id
        for anomaly in result["anomalies"]
        for ticket_id in anomaly["ticket_ids"]
    }
    for ticket in tickets:
        budget = ticket_budgets[ticket.id]
        allocated = result["allocated_by_ticket"][ticket.id]
        if (
            ticket.id not in anomalous_ticket_ids
            and ticket.approved_at is not None
            and budget > 0
            and allocated == budget
        ):
            ticket.settled_at = result["latest_settled_at_by_ticket"][ticket.id]
        else:
            ticket.settled_at = None

    if result["anomalies"]:
        current_app.logger.warning(
            "Borrowing-ticket settlement anomaly; automatic settlement withheld: %s",
            result["anomalies"],
        )
    return result


def _ticket_group_ids(ticket_id):
    """Find the group of tickets sharing a return ticket."""
    group = {int(ticket_id)}
    changed = True
    while changed:
        linked_return_ids = db.session.query(ReturnDetail.id).filter(
            or_(
                ReturnDetail.ticket_id.in_(group),
                ReturnDetail.id.in_(
                    db.session.query(return_borrowing_ticket_association.c.return_id).filter(
                        return_borrowing_ticket_association.c.ticket_id.in_(group)
                    )
                ),
            )
        ).all()
        related = set()
        for (return_id,) in linked_return_ids:
            detail = db.session.get(ReturnDetail, return_id)
            if detail:
                related.update(_return_ticket_ids(detail))
        parcel_ids = db.session.query(ParcelReturnDetail.id).filter(
            or_(
                ParcelReturnDetail.ticket_id.in_(group),
                ParcelReturnDetail.id.in_(
                    db.session.query(parcel_borrowing_ticket_association.c.parcel_return_id).filter(
                        parcel_borrowing_ticket_association.c.ticket_id.in_(group)
                    )
                ),
            )
        ).all()
        for (parcel_id,) in parcel_ids:
            related.update(
                ticket_id
                for (ticket_id,) in db.session.query(
                    parcel_borrowing_ticket_association.c.ticket_id
                ).filter(
                    parcel_borrowing_ticket_association.c.parcel_return_id == parcel_id
                ).all()
            )
            parcel = db.session.get(ParcelReturnDetail, parcel_id)
            if parcel and parcel.ticket_id:
                related.add(parcel.ticket_id)
        before = len(group)
        group.update(related)
        changed = len(group) != before
    return group


def _approved_ticket_return_queries(ticket_ids):
    """Use one approval rule for the verification table and debt totals."""
    excluded_return_statuses = {"PENDING", "IN_PROGRESS", "DRAFT", "REJECTED"}

    return_query = db.session.query(ReturnDetail).filter(
        ReturnDetail.approved_at.isnot(None),
        or_(
            ReturnDetail.reject_approved_at.is_(None),
            ReturnDetail.approved_at > ReturnDetail.reject_approved_at,
        ),
        ReturnDetail.status_id.notin_(_status_ids("return_detail", excluded_return_statuses)),
        or_(
            ReturnDetail.ticket_id.in_(ticket_ids),
            ReturnDetail.id.in_(
                db.session.query(return_borrowing_ticket_association.c.return_id).filter(
                    return_borrowing_ticket_association.c.ticket_id.in_(ticket_ids)
                )
            ),
        ),
    )
    parcel_query = db.session.query(ParcelReturnDetail).filter(
        ParcelReturnDetail.approved_at.isnot(None),
        ParcelReturnDetail.status_id.notin_(_status_ids("parcel_return", excluded_return_statuses)),
        or_(
            ParcelReturnDetail.ticket_id.in_(ticket_ids),
            ParcelReturnDetail.id.in_(
                db.session.query(parcel_borrowing_ticket_association.c.parcel_return_id).filter(
                    parcel_borrowing_ticket_association.c.ticket_id.in_(ticket_ids)
                )
            ),
        ),
    )
    return return_query, parcel_query


def _calculate_ticket_group_totals(ticket_ids, *, report_stage=None):
    """Allocate approved returns; report stages can require accounting settlement."""
    if report_stage not in (None, "settled", "documented_or_settled"):
        raise ValueError(f"Unknown report stage: {report_stage}")
    ticket_ids = {int(ticket_id) for ticket_id in ticket_ids if ticket_id}
    if not ticket_ids:
        return {"cumulative_total": Decimal("0.00"), "budget": Decimal("0.00"), "remaining_amount": Decimal("0.00")}

    tickets = db.session.query(BorrowingTicket).filter(BorrowingTicket.id.in_(ticket_ids)).all()
    ticket_order = sorted(
        tickets,
        key=lambda ticket: (ticket.approved_at is None, ticket.approved_at or datetime.max, ticket.id),
    )
    remaining = {ticket.id: _ticket_opening_budget(ticket) for ticket in ticket_order}
    allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    return_query, parcel_query = _approved_ticket_return_queries(ticket_ids)
    if report_stage == "settled":
        return_query = return_query.filter(ReturnDetail.settled_at.isnot(None))
        parcel_query = parcel_query.filter(ParcelReturnDetail.settled_at.isnot(None))
    elif report_stage == "documented_or_settled":
        active_return_docs = (
            db.session.query(ClosingDocumentLink.ticket_return_id)
            .join(ClosingDocument, ClosingDocument.id == ClosingDocumentLink.document_id)
            .filter(ClosingDocumentLink.is_active.is_(True), ClosingDocument.is_active.is_(True))
        )
        active_parcel_docs = (
            db.session.query(ClosingDocumentLink.parcel_return_id)
            .join(ClosingDocument, ClosingDocument.id == ClosingDocumentLink.document_id)
            .filter(ClosingDocumentLink.is_active.is_(True), ClosingDocument.is_active.is_(True))
        )
        return_query = return_query.filter(or_(
            ReturnDetail.settled_at.isnot(None),
            ReturnDetail.id.in_(active_return_docs),
        ))
        parcel_query = parcel_query.filter(or_(
            ParcelReturnDetail.settled_at.isnot(None),
            ParcelReturnDetail.id.in_(active_parcel_docs),
        ))
    return_rows = return_query.all()
    parcel_rows = parcel_query.all()
    cash_return_ids = {
        row.id for row in return_rows
        if row.receipt_items and all(item.is_cash for item in row.receipt_items)
    }
    records = [
        (row.created_at, row.id, _money_decimal(row.amount_spent),
         _return_ticket_ids(row), False, row.settled_at is not None,
         row.id in cash_return_ids)
        for row in return_rows
    ]
    for row in parcel_rows:
        linked_ids = {row.ticket_id} if row.ticket_id else set()
        linked_ids.update(
            ticket_id for (ticket_id,) in db.session.query(
                parcel_borrowing_ticket_association.c.ticket_id
            ).filter(parcel_borrowing_ticket_association.c.parcel_return_id == row.id).all()
        )
        records.append((
            row.created_at, row.id, _money_decimal(row.amount_spent),
            linked_ids, True, row.settled_at is not None, False,
        ))

    priority = {ticket.id: index for index, ticket in enumerate(ticket_order)}
    parcel_allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    normal_allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    cash_allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    receipt_allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    for _, _, amount, linked_ids, is_parcel, _, is_cash in sorted(
        records,
        key=lambda item: (
            0 if report_stage == "documented_or_settled" and item[5] else 1,
            item[0] or datetime.min,
            item[1],
        ),
    ):
        for linked_id in sorted(linked_ids & ticket_ids, key=lambda value: priority.get(value, 10**9)):
            if amount <= 0:
                break
            portion = min(amount, remaining.get(linked_id, Decimal("0.00")))
            allocated[linked_id] += portion
            if is_parcel:
                parcel_allocated[linked_id] += portion
            else:
                normal_allocated[linked_id] += portion
                if is_cash:
                    cash_allocated[linked_id] += portion
                else:
                    receipt_allocated[linked_id] += portion
            remaining[linked_id] -= portion
            amount -= portion
    cumulative_total = sum(allocated.values())
    budget = sum((_ticket_opening_budget(ticket) for ticket in ticket_order), Decimal("0.00"))
    return {
        "cumulative_total": cumulative_total,
        "budget": budget,
        "remaining_amount": budget - cumulative_total,
        "allocated_by_ticket": allocated,
        "parcel_allocated_by_ticket": parcel_allocated,
        "normal_allocated_by_ticket": normal_allocated,
        "cash_allocated_by_ticket": cash_allocated,
        "receipt_allocated_by_ticket": receipt_allocated,
    }


def _ticket_return_rows_as_of(ticket_ids, target_date, *, report_stage=None,
                              require_approval_by_target=True):
    """Find eligible returns, optionally requiring approval by the snapshot date."""
    if report_stage not in (None, "settled", "documented_or_settled"):
        raise ValueError(f"Unknown report stage: {report_stage}")
    cutoff = datetime.combine(target_date, datetime.max.time())
    excluded_return_statuses = {"PENDING", "IN_PROGRESS", "DRAFT", "REJECTED"}

    return_query = db.session.query(ReturnDetail).filter(
        ReturnDetail.approved_at.isnot(None),
        or_(
            ReturnDetail.reject_approved_at.is_(None),
            ReturnDetail.approved_at > ReturnDetail.reject_approved_at,
        ),
        ReturnDetail.status_id.notin_(_status_ids("return_detail", excluded_return_statuses)),
        or_(
            ReturnDetail.ticket_id.in_(ticket_ids),
            ReturnDetail.id.in_(
                db.session.query(return_borrowing_ticket_association.c.return_id).filter(
                    return_borrowing_ticket_association.c.ticket_id.in_(ticket_ids)
                )
            ),
        ),
    )
    parcel_query = db.session.query(ParcelReturnDetail).filter(
        ParcelReturnDetail.approved_at.isnot(None),
        ParcelReturnDetail.status_id.notin_(_status_ids("parcel_return", excluded_return_statuses)),
        or_(
            ParcelReturnDetail.ticket_id.in_(ticket_ids),
            ParcelReturnDetail.id.in_(
                db.session.query(parcel_borrowing_ticket_association.c.parcel_return_id).filter(
                    parcel_borrowing_ticket_association.c.ticket_id.in_(ticket_ids)
                )
            ),
        ),
    )
    if require_approval_by_target:
        return_query = return_query.filter(ReturnDetail.approved_at <= cutoff)
        parcel_query = parcel_query.filter(ParcelReturnDetail.approved_at <= cutoff)
    if report_stage == "settled":
        return_query = return_query.filter(ReturnDetail.settled_at.isnot(None))
        parcel_query = parcel_query.filter(ParcelReturnDetail.settled_at.isnot(None))
        return_query = return_query.filter(func.date(ReturnDetail.settled_at) <= target_date)
        parcel_query = parcel_query.filter(func.date(ParcelReturnDetail.settled_at) <= target_date)
    elif report_stage == "documented_or_settled":
        active_return_docs = (
            db.session.query(ClosingDocumentLink.ticket_return_id)
            .join(ClosingDocument, ClosingDocument.id == ClosingDocumentLink.document_id)
            .filter(ClosingDocumentLink.is_active.is_(True), ClosingDocument.is_active.is_(True))
        )
        active_parcel_docs = (
            db.session.query(ClosingDocumentLink.parcel_return_id)
            .join(ClosingDocument, ClosingDocument.id == ClosingDocumentLink.document_id)
            .filter(ClosingDocumentLink.is_active.is_(True), ClosingDocument.is_active.is_(True))
        )
        active_return_docs = active_return_docs.filter(ClosingDocument.created_at <= cutoff)
        active_parcel_docs = active_parcel_docs.filter(ClosingDocument.created_at <= cutoff)
        return_query = return_query.filter(or_(
            func.date(ReturnDetail.settled_at) <= target_date,
            ReturnDetail.id.in_(active_return_docs),
        ))
        parcel_query = parcel_query.filter(or_(
            func.date(ParcelReturnDetail.settled_at) <= target_date,
            ParcelReturnDetail.id.in_(active_parcel_docs),
        ))
    return return_query.all(), parcel_query.all()


def _calculate_ticket_group_totals_as_of(ticket_ids, target_date, *, report_stage=None):
    """Allocate returns approved through the receivables report date."""
    if report_stage not in (None, "settled", "documented_or_settled"):
        raise ValueError(f"Unknown report stage: {report_stage}")
    ticket_ids = {int(ticket_id) for ticket_id in ticket_ids if ticket_id}
    if not ticket_ids:
        return {"cumulative_total": Decimal("0.00"), "budget": Decimal("0.00"), "remaining_amount": Decimal("0.00")}

    cutoff = datetime.combine(target_date, datetime.max.time())
    tickets = db.session.query(BorrowingTicket).filter(
        BorrowingTicket.id.in_(ticket_ids),
        BorrowingTicket.approved_at <= cutoff,
    ).all()
    ticket_ids = {ticket.id for ticket in tickets}
    ticket_order = sorted(
        tickets,
        key=lambda ticket: (ticket.approved_at is None, ticket.approved_at or datetime.max, ticket.id),
    )
    remaining = {ticket.id: _ticket_opening_budget(ticket) for ticket in ticket_order}
    allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    return_rows, parcel_rows = _ticket_return_rows_as_of(
        ticket_ids, target_date, report_stage=report_stage,
    )
    cash_return_ids = {
        row.id for row in return_rows
        if _return_detail_is_cash(row)
    }
    records = [
        (row.created_at, row.id, _money_decimal(row.amount_spent),
         _return_ticket_ids(row), False,
         row.settled_at is not None and row.settled_at.date() <= target_date,
         row.id in cash_return_ids)
        for row in return_rows
    ]
    for row in parcel_rows:
        records.append((
            row.created_at, row.id, _money_decimal(row.amount_spent),
            _parcel_return_ticket_ids(row), True,
            row.settled_at is not None and row.settled_at.date() <= target_date,
            False,
        ))

    priority = {ticket.id: index for index, ticket in enumerate(ticket_order)}
    parcel_allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    normal_allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    cash_allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    receipt_allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    for _, _, amount, linked_ids, is_parcel, _, is_cash in sorted(
        records,
        key=lambda item: (
            0 if report_stage == "documented_or_settled" and item[5] else 1,
            item[0] or datetime.min,
            item[1],
        ),
    ):
        portions, _ = _allocate_return_record(amount, linked_ids, ticket_ids, priority, remaining)
        for linked_id, portion in portions:
            allocated[linked_id] += portion
            if is_parcel:
                parcel_allocated[linked_id] += portion
            else:
                normal_allocated[linked_id] += portion
                if is_cash:
                    cash_allocated[linked_id] += portion
                else:
                    receipt_allocated[linked_id] += portion
    cumulative_total = sum(allocated.values())
    budget = sum((_ticket_opening_budget(ticket) for ticket in ticket_order), Decimal("0.00"))
    return {
        "cumulative_total": cumulative_total,
        "budget": budget,
        "remaining_amount": budget - cumulative_total,
        "allocated_by_ticket": allocated,
        "parcel_allocated_by_ticket": parcel_allocated,
        "normal_allocated_by_ticket": normal_allocated,
        "cash_allocated_by_ticket": cash_allocated,
        "receipt_allocated_by_ticket": receipt_allocated,
    }


def _calculate_return_form_group_totals(
    ticket_ids,
    *,
    exclude_return_id=None,
    exclude_parcel_return_id=None,
):
    """ยอดตรวจวงเงิน: นับรายการที่ส่งแล้วตั้งแต่รอตรวจสอบเป็นต้นไป."""
    ticket_ids = {int(ticket_id) for ticket_id in ticket_ids if ticket_id}
    if not ticket_ids:
        return {
            "cumulative_total": Decimal("0.00"),
            "budget": Decimal("0.00"),
            "remaining_amount": Decimal("0.00"),
            "allocated_by_ticket": {},
            "parcel_allocated_by_ticket": {},
            "normal_allocated_by_ticket": {},
        }

    tickets = db.session.query(BorrowingTicket).filter(BorrowingTicket.id.in_(ticket_ids)).all()
    ticket_order = sorted(
        tickets,
        key=lambda ticket: (ticket.approved_at is None, ticket.approved_at or datetime.max, ticket.id),
    )
    remaining = {ticket.id: _ticket_opening_budget(ticket) for ticket in ticket_order}
    allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    excluded_statuses = {"DRAFT", "REJECTED"}

    return_query = db.session.query(ReturnDetail).filter(
        ReturnDetail.status_id.notin_(
            _status_ids("return_detail", excluded_statuses | {RETURN_DETAIL_BOUNCED_CODE})
        ),
        or_(
            ReturnDetail.ticket_id.in_(ticket_ids),
            ReturnDetail.id.in_(
                db.session.query(return_borrowing_ticket_association.c.return_id).filter(
                    return_borrowing_ticket_association.c.ticket_id.in_(ticket_ids)
                )
            ),
        ),
    )
    if exclude_return_id:
        return_query = return_query.filter(ReturnDetail.id != exclude_return_id)
    return_rows = return_query.all()

    parcel_query = db.session.query(ParcelReturnDetail).filter(
        ParcelReturnDetail.status_id.notin_(_status_ids("parcel_return", excluded_statuses)),
        or_(
            ParcelReturnDetail.ticket_id.in_(ticket_ids),
            ParcelReturnDetail.id.in_(
                db.session.query(parcel_borrowing_ticket_association.c.parcel_return_id).filter(
                    parcel_borrowing_ticket_association.c.ticket_id.in_(ticket_ids)
                )
            ),
        ),
    )
    if exclude_parcel_return_id:
        parcel_query = parcel_query.filter(
            ParcelReturnDetail.id != exclude_parcel_return_id
        )
    parcel_rows = parcel_query.all()

    records = [
        (
            row.created_at,
            row.id,
            _money_decimal(row.amount_spent),
            _return_ticket_ids(row),
            False,
        )
        for row in return_rows
    ]
    for row in parcel_rows:
        linked_ids = {row.ticket_id} if row.ticket_id else set()
        linked_ids.update(
            ticket_id for (ticket_id,) in db.session.query(
                parcel_borrowing_ticket_association.c.ticket_id
            ).filter(parcel_borrowing_ticket_association.c.parcel_return_id == row.id).all()
        )
        records.append(
            (row.created_at, row.id, _money_decimal(row.amount_spent), linked_ids, True)
        )

    priority = {ticket.id: index for index, ticket in enumerate(ticket_order)}
    parcel_allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    normal_allocated = {ticket.id: Decimal("0.00") for ticket in ticket_order}
    for _, _, amount, linked_ids, is_parcel in sorted(
        records,
        key=lambda item: (item[0] or datetime.min, item[1]),
    ):
        for linked_id in sorted(linked_ids & ticket_ids, key=lambda value: priority.get(value, 10**9)):
            if amount <= 0:
                break
            portion = min(amount, remaining.get(linked_id, Decimal("0.00")))
            allocated[linked_id] += portion
            if is_parcel:
                parcel_allocated[linked_id] += portion
            else:
                normal_allocated[linked_id] += portion
            remaining[linked_id] -= portion
            amount -= portion

    cumulative_total = sum(allocated.values())
    budget = sum((_ticket_opening_budget(ticket) for ticket in ticket_order), Decimal("0.00"))
    return {
        "cumulative_total": cumulative_total,
        "budget": budget,
        "remaining_amount": budget - cumulative_total,
        "allocated_by_ticket": allocated,
        "parcel_allocated_by_ticket": parcel_allocated,
        "normal_allocated_by_ticket": normal_allocated,
    }


def _calculate_return_submission_totals(selected_ticket_ids, *, exclude_return_id=None):
    """Use the complete linked-ticket group for return-form limit checks."""
    linked_ticket_ids = set()
    for ticket_id in selected_ticket_ids:
        linked_ticket_ids.update(_ticket_group_ids(ticket_id))
    if exclude_return_id is None:
        return _calculate_return_form_group_totals(linked_ticket_ids)
    return _calculate_return_form_group_totals(linked_ticket_ids, exclude_return_id=exclude_return_id)


def _ticket_allocation_rows(tickets, group_totals):
    """Build per-ticket totals from a FIFO group allocation result."""
    allocated_by_ticket = group_totals.get("allocated_by_ticket", {})
    ticket_order = sorted(
        tickets,
        key=lambda ticket: (
            ticket.approved_at is None,
            ticket.approved_at or datetime.max,
            ticket.id,
        ),
    )
    rows = []
    for ticket in ticket_order:
        budget = _ticket_opening_budget(ticket)
        cumulative_total = _money_decimal(allocated_by_ticket.get(ticket.id))
        rows.append({
            "ticket_id": ticket.id,
            "ticket_number": ticket.number or f"#{ticket.id}",
            "budget": budget,
            "cumulative_total": cumulative_total,
            "remaining_amount": budget - cumulative_total,
        })
    return rows


def _calculate_ticket_return_totals(ticket_id):
    group_totals = _calculate_ticket_group_totals(_ticket_group_ids(ticket_id))
    ticket = db.session.get(BorrowingTicket, ticket_id)
    budget = _ticket_opening_budget(ticket) if ticket else Decimal("0.00")
    cumulative_total = _money_decimal(group_totals.get("allocated_by_ticket", {}).get(ticket_id))
    return {
        "cumulative_total": cumulative_total,
        "budget": budget,
        "remaining_amount": budget - cumulative_total,
        "status": (
            "เคลียร์ยอดแล้ว" if cumulative_total >= budget
            else "มียอดคงค้าง" if cumulative_total > 0 or _ticket_has_imported_reduction(ticket)
            else "อนุมัติจ่ายเงิน"
        ),
    }
def _calculate_ticket_return_totals_with_parcel(ticket_id, *, exclude_return_id=None, exclude_parcel_return_id=None):
    group_totals = _calculate_ticket_group_totals(_ticket_group_ids(ticket_id))
    return_total = _money_decimal(group_totals.get("normal_allocated_by_ticket", {}).get(ticket_id))
    parcel_total = _money_decimal(group_totals.get("parcel_allocated_by_ticket", {}).get(ticket_id))
    ticket = db.session.get(BorrowingTicket, ticket_id)
    budget = _ticket_opening_budget(ticket) if ticket else Decimal("0.00")
    combined_total = return_total + parcel_total
    return {
        "return_total": return_total,
        "parcel_total": parcel_total,
        "cumulative_total": combined_total,
        "budget": budget,
        "remaining_amount": budget - combined_total,
    }


def _calculate_ticket_submission_totals_with_parcel(
    ticket_id,
    *,
    exclude_return_id=None,
    exclude_parcel_return_id=None,
):
    """Return pending-and-later totals used only for over-limit validation."""
    group_totals = _calculate_return_form_group_totals(
        _ticket_group_ids(ticket_id),
        exclude_return_id=exclude_return_id,
        exclude_parcel_return_id=exclude_parcel_return_id,
    )
    return_total = _money_decimal(
        group_totals.get("normal_allocated_by_ticket", {}).get(ticket_id)
    )
    parcel_total = _money_decimal(
        group_totals.get("parcel_allocated_by_ticket", {}).get(ticket_id)
    )
    ticket = db.session.get(BorrowingTicket, ticket_id)
    budget = _ticket_opening_budget(ticket) if ticket else Decimal("0.00")
    combined_total = return_total + parcel_total
    return {
        "return_total": return_total,
        "parcel_total": parcel_total,
        "cumulative_total": combined_total,
        "budget": budget,
        "remaining_amount": budget - combined_total,
    }


def _with_pending_return_amounts(summary, submitted_ticket_total):
    """Add the same pending/unsubmitted split used by the verification page."""
    summary = dict(summary)
    approved_ticket_total = _money_decimal(summary.get("cumulative_total"))
    submitted_ticket_total = _money_decimal(submitted_ticket_total)
    summary["pending_amount"] = max(
        submitted_ticket_total - approved_ticket_total,
        Decimal("0.00"),
    )
    summary["unsubmitted_amount"] = max(
        _money_decimal(summary.get("budget")) - submitted_ticket_total,
        Decimal("0.00"),
    )
    return summary


def _calculate_ticket_deadline_notification_summary(ticket):
    approved_summary = _calculate_ticket_return_totals(ticket.id)
    submitted_summary = _calculate_ticket_submission_totals_with_parcel(ticket.id)
    return _with_pending_return_amounts(
        approved_summary,
        submitted_summary["cumulative_total"],
    )


def _should_send_ticket_deadline_notification(summary):
    """Send reminders only while approved plus pending returns are incomplete."""
    returned_or_pending = (
        _money_decimal(summary.get("cumulative_total"))
        + _money_decimal(summary.get("pending_amount"))
    )
    return returned_or_pending < _money_decimal(summary.get("budget"))


def _calculate_fund_request_totals(fund_request_id, *, exclude_claim_id=None, exclude_parcel_return_id=None):
    claim_query = db.session.query(func.coalesce(func.sum(PettyCashClaimItem.amount), 0)).join(
        PettyCashClaimDetail,
        PettyCashClaimDetail.id == PettyCashClaimItem.claim_id,
    ).filter(
        PettyCashClaimDetail.fund_request_id == fund_request_id,
        PettyCashClaimDetail.status_id.notin_(_status_ids("petty_cash_claim", {"DRAFT", "REJECTED"})),
    )
    if exclude_claim_id:
        claim_query = claim_query.filter(PettyCashClaimDetail.id != exclude_claim_id)

    parcel_query = db.session.query(func.coalesce(func.sum(ParcelReturnDetail.amount_spent), 0)).filter(
        ParcelReturnDetail.fund_request_id == fund_request_id,
        ParcelReturnDetail.status_id.in_(_status_ids("parcel_return", [
            "PENDING",
            "IN_PROCESS",
            "DOCUMENT_RECEIVED",
            PARCEL_RETURN_CONFIRMED_CODE,
            CASH_TRANSFER_CODE,
            "CLOSING",
            "SETTLED",
        ])),
    )
    if exclude_parcel_return_id:
        parcel_query = parcel_query.filter(ParcelReturnDetail.id != exclude_parcel_return_id)

    claim_total = _money_decimal(claim_query.scalar())
    non_category6_claim_query = db.session.query(
        func.coalesce(func.sum(PettyCashClaimItem.amount), 0)
    ).join(
        PettyCashClaimDetail,
        PettyCashClaimDetail.id == PettyCashClaimItem.claim_id,
    ).filter(
        PettyCashClaimDetail.fund_request_id == fund_request_id,
        PettyCashClaimDetail.status_id.notin_(_status_ids("petty_cash_claim", {"DRAFT", "REJECTED"})),
        PettyCashClaimItem.category_type != 6,
    )
    if exclude_claim_id:
        non_category6_claim_query = non_category6_claim_query.filter(
            PettyCashClaimDetail.id != exclude_claim_id
        )
    non_category6_claim_total = _money_decimal(non_category6_claim_query.scalar())
    parcel_total = _money_decimal(parcel_query.scalar())
    request_amount = _money_decimal(
        db.session.query(FundRequest.amount)
        .filter(FundRequest.id == fund_request_id)
        .scalar()
        or 0
    )
    combined_total = claim_total + parcel_total
    return {
        "claim_total": claim_total,
        "non_category6_claim_total": non_category6_claim_total,
        "parcel_total": parcel_total,
        "cumulative_total": combined_total,
        "request_amount": request_amount,
        "remaining_amount": request_amount - combined_total,
    }


def _calculate_fund_request_display_summary(
    fund_request_id,
    *,
    exclude_claim_id=None,
    exclude_parcel_return_id=None,
):
    """Split active petty-cash submissions into reviewed and pending amounts."""
    summary = _calculate_fund_request_totals(
        fund_request_id,
        exclude_claim_id=exclude_claim_id,
        exclude_parcel_return_id=exclude_parcel_return_id,
    )
    excluded_statuses = {"DRAFT", "REJECTED"}
    claim_query = db.session.query(PettyCashClaimDetail).filter(
        PettyCashClaimDetail.fund_request_id == fund_request_id,
        PettyCashClaimDetail.status_id.notin_(_status_ids("petty_cash_claim", excluded_statuses)),
    )
    if exclude_claim_id:
        claim_query = claim_query.filter(PettyCashClaimDetail.id != exclude_claim_id)

    approved_total = Decimal("0.00")
    pending_total = Decimal("0.00")
    for claim in claim_query.all():
        claim_items = list(claim.items or [])
        amount = (
            sum((_money_decimal(item.amount) for item in claim_items), Decimal("0.00"))
            if claim_items
            else _money_decimal(claim.total_amount)
        )
        if claim.approved_at:
            approved_total += amount
        else:
            pending_total += amount

    parcel_query = db.session.query(ParcelReturnDetail).filter(
        ParcelReturnDetail.fund_request_id == fund_request_id,
        ParcelReturnDetail.status_id.notin_(_status_ids("parcel_return", excluded_statuses)),
    )
    if exclude_parcel_return_id:
        parcel_query = parcel_query.filter(
            ParcelReturnDetail.id != exclude_parcel_return_id
        )

    for parcel_return in parcel_query.all():
        amount = _money_decimal(parcel_return.amount_spent)
        if parcel_return.approved_at:
            approved_total += amount
        else:
            pending_total += amount

    summary.update({
        "approved_total": approved_total,
        "pending_total": pending_total,
        "unsubmitted_amount": max(
            summary["request_amount"] - approved_total - pending_total,
            Decimal("0.00"),
        ),
    })
    return summary


def _format_currency_amount(amount):
    return f"{_money_decimal(amount):,.2f}"


def _is_over_limit(projected_total, limit_total):
    return _money_decimal(projected_total) > _money_decimal(limit_total)


def _return_detail_has_over_limit_item(return_detail):
    """Whether a return contains a non-cash receipt item over 100,000 baht."""
    return any(
        _money_decimal(item.amount) > Decimal("100000.00")
        for item in (return_detail.receipt_items or [])
        if not getattr(item, "is_cash", False)
    )


def _return_detail_is_cash(return_detail):
    items = list(getattr(return_detail, "receipt_items", None) or [])
    return bool(items) and all(bool(item.is_cash) for item in items)


def can_download_return_detail(return_detail, role=None):
    """Allow a non-cash return PDF before approval in the advance-payment system."""
    role = _current_module_role() if role is None else role
    return bool(
        return_detail
        and role != FINANCE_SYSTEM
        and return_detail.approved_at is None
        and not _return_detail_is_cash(return_detail)
    )


def _redirect_with_limit_popup(location, message):
    """Return limit errors to the current page without a redirect."""
    return _validation_error_response(message)


def _is_return_amount_limit_exempt(is_cash):
    return is_cash is True


def _proof_file_validation_error(row_count, *, row_indices=None):
    """Validate the maximum number of proof files per receipt row."""
    legacy_files = request.files.getlist("proof_file[]")

    for index in row_indices if row_indices is not None else range(row_count):
        uploaded_files = request.files.getlist(f"proof_files_{index}[]")
        if not uploaded_files and index < len(legacy_files):
            uploaded_files = [legacy_files[index]]
        uploaded_files = [file for file in uploaded_files if file and file.filename]

        if len(uploaded_files) > 1:
            return f"แถวที่ {index + 1} แนบไฟล์หลักฐานได้ไม่เกิน 1 ไฟล์"

    return None

def _ticket_has_bounced_return(ticket_id):
    return db.session.query(ReturnDetail.id).filter(
        ReturnDetail.ticket_id == ticket_id,
        ReturnDetail.status_id == _status_id("return_detail", code=RETURN_DETAIL_BOUNCED_CODE),
    ).first() is not None

def _recalculate_borrowing_ticket_status(
    ticket_id,
    *,
    commit=True,
    notify=True,
    recalculate_settlement=True,
):
    borrowing_ticket = (
        db.session.query(BorrowingTicket).filter_by(id=ticket_id).first()
    )
    if borrowing_ticket is None:
        return None

    if _ticket_has_bounced_return(ticket_id):
        borrowing_ticket.status_id = _status_id_for_record(borrowing_ticket, RETURN_DETAIL_BOUNCED_CODE)
        borrowing_ticket.closed_date = None
        if recalculate_settlement:
            _recalculate_borrowing_ticket_settlement({ticket_id})
        if commit:
            db.session.commit()
        if notify:
            _send_notification_email(borrowing_ticket)
        return borrowing_ticket.status_id

    old_status_id = borrowing_ticket.status_id

    # เรียกใช้ฟังก์ชันคำนวณยอดรวมที่รวมพัสดุแล้ว
    totals = _calculate_ticket_return_totals(ticket_id)
    cumulative_total = totals["cumulative_total"]
    budget = totals["budget"]

    budget_covered = cumulative_total >= budget and budget > 0

    new_status_id = old_status_id

    if borrowing_ticket.opening_balance_amount is not None and budget == 0:
        # J=0 permits a new loan, including a finance-adjusted old contract.
        # Historical settlement has no known date; I may still be pending.
        new_status_id = _status_id("borrowing_ticket", code="CLOSED")
        borrowing_ticket.closed_date = None
    elif budget_covered:
        new_status_id = _status_id("borrowing_ticket", code="CLOSED")
        borrowing_ticket.closed_date = datetime.now().date()

    elif cumulative_total > 0 or _ticket_has_imported_reduction(borrowing_ticket):
        new_status_id = _status_id("borrowing_ticket", code="PARTIAL_RETURN")
        borrowing_ticket.closed_date = None

    else:
        if (
            borrowing_ticket.opening_balance_amount is not None
            and old_status_id in _status_ids("borrowing_ticket", {"CLOSED", "PARTIAL_RETURN"})
        ):
            new_status_id = _status_id("borrowing_ticket", code="APPROVED")
            borrowing_ticket.closed_date = None
        elif old_status_id in _status_ids("borrowing_ticket", {"PENDING", "IN_PROGRESS", "APPROVED", "REJECTED"}):
            new_status_id = old_status_id

    borrowing_ticket.status_id = new_status_id
    if recalculate_settlement:
        _recalculate_borrowing_ticket_settlement({ticket_id})
    if commit:
        db.session.commit()

    if notify:
        _send_notification_email(borrowing_ticket)

    return borrowing_ticket.status_id

def _render_role_selection(selected_role=None, error_message=None):
    staff = _current_module_user()
    if not staff:
        return redirect(url_for("auth.login", next=url_for("advance_payment.login")))

    if request.method == "POST":
        requested_system = (request.form.get("system") or request.form.get("role") or "").strip()
        requested_system, error_message = _ensure_module_role(staff, requested_system)
        if requested_system:
            if requested_system == PETTY_CASH_SYSTEM:
                petty_cash_settings = _petty_cash_settings_for_custodian(staff)
                if len(petty_cash_settings) > 1:
                    session.pop(PETTY_CASH_SETTING_SESSION_KEY, None)
                    _set_selected_system(PETTY_CASH_SYSTEM)
                    return redirect(url_for("advance_payment.petty_cash_setting_selection"))
                if petty_cash_settings:
                    session[PETTY_CASH_SETTING_SESSION_KEY] = petty_cash_settings[0].id
                else:
                    session.pop(PETTY_CASH_SETTING_SESSION_KEY, None)
            else:
                session.pop(PETTY_CASH_SETTING_SESSION_KEY, None)

            elevated_role = None
            if requested_system == ADVANCE_PAYMENT_SYSTEM and COORDINATOR_ROLE in _available_module_roles(staff):
                elevated_role = COORDINATOR_ROLE
            elif requested_system == PETTY_CASH_SYSTEM and _petty_cash_settings_for_custodian(staff):
                elevated_role = PETTY_CASH_SYSTEM
            elif requested_system == FINANCE_SYSTEM:
                elevated_role = FINANCE_SYSTEM
            _set_selected_system(requested_system)
            return redirect(url_for(_dashboard_endpoint_for_role(elevated_role)))

    return render_template(
        "index.html",
        available_roles=AVAILABLE_SYSTEMS,
        role_labels=MODULE_ROLE_LABELS,
        selected_role=selected_role,
        current_email=getattr(staff, "email", None),
        error_message=error_message,
    )


@bp.route("/petty-cash/select-setting", methods=["GET", "POST"])
def petty_cash_setting_selection():
    staff = _current_module_user()
    if not staff:
        return redirect(url_for("auth.login", next=request.url))

    _set_selected_system(PETTY_CASH_SYSTEM)
    petty_cash_settings = _petty_cash_settings_for_custodian(staff)
    if len(petty_cash_settings) <= 1:
        if petty_cash_settings:
            session[PETTY_CASH_SETTING_SESSION_KEY] = petty_cash_settings[0].id
        else:
            session.pop(PETTY_CASH_SETTING_SESSION_KEY, None)
        _set_selected_system(PETTY_CASH_SYSTEM)
        return redirect(url_for(_dashboard_endpoint_for_role(PETTY_CASH_SYSTEM)))

    error_message = None
    if request.method == "POST":
        selected_setting_id = request.form.get("setting_id", type=int)
        selected_setting = next(
            (setting for setting in petty_cash_settings if setting.id == selected_setting_id),
            None,
        )
        if selected_setting is None:
            error_message = "กรุณาเลือกหน่วยงานที่ต้องการเข้าใช้งาน"
        else:
            session[PETTY_CASH_SETTING_SESSION_KEY] = selected_setting.id
            _set_selected_system(PETTY_CASH_SYSTEM)
            return redirect(url_for(_dashboard_endpoint_for_role(PETTY_CASH_SYSTEM)))

    return render_template(
        "petty_cash_setting_selection.html",
        petty_cash_settings=petty_cash_settings,
        error_message=error_message,
        current_email=getattr(staff, "email", None),
    )


@bp.route("/", methods=["GET", "POST"])
@bp.route("/login", methods=["GET", "POST"])
def login(role=None):
    if not current_user.is_authenticated:
        return redirect(url_for("auth.login", next=request.url))

    requested_role = role or request.values.get("system") or request.values.get("role") or request.values.get("login_path")
    return _render_role_selection(selected_role=requested_role)


@bp.route("/staff/login", methods=["GET", "POST"])
def staff_login():
    return login(role=PETTY_CASH_SYSTEM)


@bp.route("/custodian/login", methods=["GET", "POST"])
def custodian_login():
    return login(role=PETTY_CASH_SYSTEM)


@bp.route("/finance/login", methods=["GET", "POST"])
def finance_login():
    return login(role=FINANCE_SYSTEM)


@bp.route("/logout")
def logout():
    # These pops are a one-time cleanup for legacy Advance Payment sessions;
    # authentication itself is managed by Flask-Login.
    session.pop("user_id", None)
    session.pop("user_email", None)
    session.pop("user_role", None)
    session.pop("advance_payment_system", None)
    session.pop(PETTY_CASH_SETTING_SESSION_KEY, None)
    flash("ออกจากระบบ Advance Payment เรียบร้อยแล้ว")
    if current_user.is_authenticated:
        return redirect(url_for("advance_payment.login"))
    return redirect(url_for("auth.login"))

@bp.route("/coordinator/dashboard", methods=["GET", "POST"], endpoint="coordinator_dashboard")
@bp.route("/borrower/dashboard", methods=["GET", "POST"], endpoint="borrower_dashboard")
@module_system_required(ADVANCE_PAYMENT_SYSTEM)
def coordinator_dashboard():
    user_id = current_user.id
    user_role = _current_module_role()
    is_custodian = bool(_petty_cash_settings_for_custodian(current_user))
    managed_cash_advance_accounts = _cash_advance_accounts_for_manager(current_user)
    is_cash_advance_manager = bool(managed_cash_advance_accounts)
    is_custodian_proxy = is_custodian and user_role != COORDINATOR_ROLE
    is_cash_advance_manager_proxy = (
        is_cash_advance_manager and user_role != COORDINATOR_ROLE
    )
    is_delegated_proxy = is_custodian_proxy or is_cash_advance_manager_proxy
    is_borrower_mode = (
        request.endpoint == "advance_payment.borrower_dashboard"
        or not _can_use_coordinator_dashboard()
    )
    dashboard_endpoint = (
        "advance_payment.borrower_dashboard"
        if is_borrower_mode
        else "advance_payment.coordinator_dashboard"
    )
    staff = current_user
    default_dashboard_scope = "mine" if is_borrower_mode else "department"
    dashboard_scope = (request.args.get("scope") or default_dashboard_scope).strip().lower()
    if dashboard_scope not in {"mine", "department"}:
        dashboard_scope = default_dashboard_scope

    # Borrower dashboards are department-scoped, but default to the current user.
    # Coordinators keep organization-wide choices; custodians are scoped to the
    # organization configured on their petty-cash setting.
    if is_borrower_mode:
        current_org = _get_staff_org(staff)
        current_org_id = getattr(current_org, "id", None)
        dept_org_ids = set()
        if current_org_id is not None:
            children_by_parent = {}
            for org_id, parent_id in db.session.query(Org.id, Org.parent_id).all():
                if parent_id is not None:
                    children_by_parent.setdefault(parent_id, []).append(org_id)
            pending_org_ids = [current_org_id]
            while pending_org_ids:
                org_id = pending_org_ids.pop()
                if org_id in dept_org_ids:
                    continue
                dept_org_ids.add(org_id)
                pending_org_ids.extend(children_by_parent.get(org_id, []))

        # Query by org directly here instead of relying on the staff directory
        # endpoint, which may omit valid borrower accounts from the picker.
        dept_users = (
            db.session.query(StaffAccount)
            .join(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
            .filter(
                StaffPersonalInfo.org_id.in_(dept_org_ids),
                StaffPersonalInfo.retirement_date.is_(None),
                StaffPersonalInfo.resignation_date.is_(None),
                or_(
                    StaffPersonalInfo.retired.is_(False),
                    StaffPersonalInfo.retired.is_(None),
                ),
            )
            .all()
            if dept_org_ids
            else []
        )

        if not any(getattr(user, "id", None) == staff.id for user in dept_users):
            dept_users.append(staff)
        dept_users.sort(key=lambda user: (getattr(user, "name", None) or getattr(user, "email", "")).lower())
    else:
        dept_users = _get_coordinator_dashboard_users(staff)
        dept_users.sort(key=lambda user: (user.email or "").lower())
    if not dept_users:
        dept_users = [staff]

    edit_ticket_id = (
        request.form.get("edit_ticket_id", type=int)
        if request.method == "POST"
        else request.args.get("edit_ticket_id", type=int)
    )
    editing_ticket = None
    if edit_ticket_id is not None:
        editing_ticket = db.session.get(BorrowingTicket, edit_ticket_id)
        if editing_ticket is None:
            abort(404)
        if current_user.id not in {
            editing_ticket.creator_id,
            editing_ticket.borrower_id,
        }:
            abort(403, description="คุณไม่ได้เป็นผู้สร้างหรือผู้ยืมของสัญญานี้")
        if not _can_edit_borrowing_ticket(current_user.id, editing_ticket):
            if request.method == "GET":
                abort(403)
            return _validation_error_response(
                "สัญญาเงินยืมที่กำลังดำเนินการหรืออนุมัติเบิกจ่ายแล้วไม่สามารถแก้ไขข้อมูลได้"
            )

    coordinator_user_ids = [user.id for user in dept_users if user.id]
    coordinator_tickets = (
        db.session.query(BorrowingTicket)
        .filter(BorrowingTicket.borrower_id.in_(coordinator_user_ids))
        .all()
        if coordinator_user_ids
        else []
    )
    tickets_by_email = {}
    for ticket in coordinator_tickets:
        tickets_by_email.setdefault((ticket.borrower_email or "").strip().lower(), []).append(ticket)

    eligibility_by_email = {}
    for user in dept_users:
        user_email = (user.email or "").strip().lower()
        employment = getattr(getattr(user, "personal_info", None), "employment", None)
        eligibility_by_email[user_email] = calculate_borrowing_ticket_eligibility(
            tickets_by_email.get(user_email, []),
            user.email,
            current_ticket_id=editing_ticket.id if editing_ticket else None,
            employment_title=(
                getattr(employment, "title", None)
                if editing_ticket is None
                else None
            ),
        )
        user.is_eligible = eligibility_by_email[user_email].is_eligible
        user.ineligible_reason = (
            TEMPORARY_EMPLOYEE_MESSAGE
            if eligibility_by_email[user_email].is_temporary_employee
            else ACTIVE_BORROWING_MESSAGE
            if eligibility_by_email[user_email].blocking_records
            else ""
        )

    if is_borrower_mode:
        # The borrower view can inspect and clear tickets belonging to staff in
        # the same organization, subject to the return endpoint's authorization.
        all_borrowing_ticket_history = (
            db.session.query(BorrowingTicket)
            .filter(BorrowingTicket.borrower_id.in_(coordinator_user_ids))
            .order_by(BorrowingTicket.id.desc())
            .all()
            if coordinator_user_ids
            else []
        )
    else:
        # Coordinators and custodians see the tickets they created, with
        # custodian organization scoping applied below.
        all_borrowing_ticket_history = (
            db.session.query(BorrowingTicket)
            .filter(BorrowingTicket.creator_id == current_user.id)
            .order_by(BorrowingTicket.id.desc())
            .all()
        )

    if not is_borrower_mode and is_delegated_proxy:
        allowed_borrower_ids = {user.id for user in dept_users if user.id}
        all_borrowing_ticket_history = [
            ticket
            for ticket in all_borrowing_ticket_history
            if ticket.borrower_id in allowed_borrower_ids
        ]

    if is_borrower_mode:
        borrower_options_by_id = {}
        for user in dept_users:
            if getattr(user, "id", None) == current_user.id:
                borrower_options_by_id[user.id] = (
                    getattr(user, "name", None)
                    or getattr(user, "fullname", None)
                    or getattr(user, "email", None)
                    or "ไม่ระบุชื่อ"
                )
        for ticket in all_borrowing_ticket_history:
            borrower_id = getattr(ticket, "borrower_id", None)
            if borrower_id and borrower_id not in borrower_options_by_id:
                borrower_options_by_id[borrower_id] = (
                    ticket.borrower_name
                    or ticket.borrower_email
                    or "ไม่ระบุชื่อ"
                )
        created_borrower_options = [
            {"id": borrower_id, "name": name}
            for borrower_id, name in borrower_options_by_id.items()
        ]
    else:
        created_borrower_options = []
        seen_borrower_ids = set()
        for ticket in all_borrowing_ticket_history:
            borrower_id = getattr(ticket, "borrower_id", None)
            if borrower_id in seen_borrower_ids:
                continue
            seen_borrower_ids.add(borrower_id)
            created_borrower_options.append({
                "id": borrower_id,
                "name": ticket.borrower_name or ticket.borrower_email or "ไม่ระบุชื่อ",
            })

    selected_borrower_id = request.args.get("borrower_id", type=int)
    valid_borrower_ids = {option["id"] for option in created_borrower_options}
    if is_borrower_mode and dashboard_scope == "mine":
        selected_borrower_id = current_user.id
    if is_borrower_mode and dashboard_scope == "department" and selected_borrower_id is None:
        selected_borrower_id = None
    if selected_borrower_id not in valid_borrower_ids and not (is_borrower_mode and dashboard_scope == "department" and selected_borrower_id is None):
        selected_borrower_id = current_user.id if is_borrower_mode and current_user.id in valid_borrower_ids else None

    borrowing_ticket_history = (
        [
            ticket
            for ticket in all_borrowing_ticket_history
            if ticket.borrower_id == selected_borrower_id
        ]
        if selected_borrower_id is not None
        else all_borrowing_ticket_history
    )

    actionable_tickets = []
    if is_borrower_mode:
        current_org_id = getattr(_get_staff_org(current_user), "id", None)
        if current_org_id:
            actionable_query = (
                db.session.query(BorrowingTicket)
                .join(StaffAccount, StaffAccount.id == BorrowingTicket.borrower_id)
                .join(StaffPersonalInfo, StaffPersonalInfo.id == StaffAccount.personal_id)
                .filter(
                    StaffPersonalInfo.org_id.in_(dept_org_ids),
                    BorrowingTicket.status_id.in_(_status_ids("borrowing_ticket", ["APPROVED", "PARTIAL_RETURN"])),
                )
            )
            if selected_borrower_id is not None:
                actionable_query = actionable_query.filter(BorrowingTicket.borrower_id == selected_borrower_id)
            actionable_tickets = actionable_query.order_by(
                BorrowingTicket.approved_at.asc().nullslast(),
                BorrowingTicket.id.asc(),
            ).all()
            actionable_tickets = [
                ticket for ticket in actionable_tickets
                if _can_submit_return(current_user.id, ticket)
            ]

    tickets_with_return_forms = list({
        ticket.id: ticket
        for ticket in borrowing_ticket_history + actionable_tickets
    }.values())
    for ticket in tickets_with_return_forms:
        _attach_return_draft_data(ticket)

    dashboard_ticket_ids = {
        ticket.id
        for ticket in tickets_with_return_forms
        if getattr(ticket, "id", None)
    }
    dashboard_fund_request_ids = {
        fund_request_id
        for (fund_request_id,) in (
            db.session.query(FundRequest.id)
            .filter(FundRequest.borrowing_ticket_id.in_(dashboard_ticket_ids))
            .all()
            if dashboard_ticket_ids
            else []
        )
        if fund_request_id is not None
    }
    parcel_return_filters = []
    if dashboard_ticket_ids:
        parcel_return_filters.append(ParcelReturnDetail.ticket_id.in_(dashboard_ticket_ids))
    if dashboard_fund_request_ids:
        parcel_return_filters.append(ParcelReturnDetail.fund_request_id.in_(dashboard_fund_request_ids))

    parcel_return_history = []
    if parcel_return_filters:
        parcel_return_history = (
            db.session.query(ParcelReturnDetail)
            .filter(or_(*parcel_return_filters))
            .order_by(ParcelReturnDetail.sent_date.desc(), ParcelReturnDetail.created_at.desc())
            .all()
        )
        for parcel_return in parcel_return_history:
            _attach_parcel_return_context(parcel_return)

    # ดึงรายการส่งใช้เงินยืม (ReturnDetail) ของสัญญาที่ผู้เข้าสู่ระบบเป็นผู้สร้าง
    ticket_ids = [t.id for t in borrowing_ticket_history]
    if ticket_ids:
        return_details = (
            db.session.query(ReturnDetail)
            .filter(
                or_(
                    ReturnDetail.ticket_id.in_(ticket_ids),
                    ReturnDetail.id.in_(
                        db.session.query(return_borrowing_ticket_association.c.return_id).filter(
                            return_borrowing_ticket_association.c.ticket_id.in_(ticket_ids)
                        )
                    ),
                ),
                ReturnDetail.status_id != _status_id("return_detail", code="DRAFT")
            )
            .order_by(ReturnDetail.id.desc())
            .all()
        )
    else:
        return_details = []

    # รายการแยกตามผู้สร้าง ReturnDetail โดยตรง ไม่ผูกกับผู้สร้างสัญญา/ผู้ยืม
    creator_return_details = (
        db.session.query(ReturnDetail)
        .filter(
            ReturnDetail.creator_id == current_user.id,
            ReturnDetail.status_id != _status_id("return_detail", code="DRAFT"),
        )
        .order_by(ReturnDetail.id.desc())
        .all()
    )
    if selected_borrower_id is not None:
        selected_ticket_ids = {ticket.id for ticket in borrowing_ticket_history}
        creator_return_details = [
            return_detail
            for return_detail in creator_return_details
            if _return_ticket_ids(return_detail) & selected_ticket_ids
        ]
    for return_detail in creator_return_details:
        numbered_descriptions = []
        for item in return_detail.receipt_items:
            desc = (item.description or "").strip()
            if desc:
                numbered_descriptions.append(desc)

        if numbered_descriptions:
            preview_items = numbered_descriptions[:3]
            if len(numbered_descriptions) > 3:
                preview_items.append("...")
            return_detail.description = ", ".join(preview_items)
        else:
            return_detail.description = return_detail.proof_reference or "-"

    rejected_followup_ticket_ids = {item.ticket_id for item in return_details if item.status_id == _status_id_for_record(item, "REJECTED")}
    if ticket_ids:
        rejected_followup_ticket_ids.update(
            ticket_id
            for (ticket_id,) in db.session.query(ParcelReturnDetail.ticket_id)
            .filter(
                ParcelReturnDetail.ticket_id.in_(ticket_ids),
                ParcelReturnDetail.status_id == _status_id("parcel_return", code="REJECTED"),
            )
            .all()
            if ticket_id is not None
        )
        rejected_followup_ticket_ids.update(
            ticket_id
            for (ticket_id,) in db.session.query(FundRequest.borrowing_ticket_id)
            .join(PettyCashClaimDetail, PettyCashClaimDetail.fund_request_id == FundRequest.id)
            .filter(
                FundRequest.borrowing_ticket_id.in_(ticket_ids),
                PettyCashClaimDetail.status_id == _status_id("petty_cash_claim", code="REJECTED"),
            )
            .all()
            if ticket_id is not None
        )

    today_date = datetime.now().date()
    shadow_sum_debt = Decimal("0.00")
    summary_days_remaining = None
    summary_overdue_days = None
    return_form_totals_by_ticket = {}

    for ticket in borrowing_ticket_history:
        ticket.summary_overdue_days = None
        ticket.summary_days_remaining = None
        totals = _calculate_ticket_return_totals(ticket.id)
        ticket_display_totals = _calculate_ticket_return_totals_with_parcel(
            ticket.id,
            exclude_return_id=ticket.draft_detail.id if ticket.draft_detail else None,
        )
        ticket.parcel_return_total = ticket_display_totals["parcel_total"]
        ticket.submitted_return_total = ticket_display_totals["cumulative_total"]
        ticket_remaining = totals["remaining_amount"]
        ticket.ticket_remaining = ticket_remaining
        return_form_totals = _calculate_return_form_group_totals(_ticket_group_ids(ticket.id))
        return_form_budget = _ticket_opening_budget(ticket)
        return_form_submitted_total = _money_decimal(
            return_form_totals.get("allocated_by_ticket", {}).get(ticket.id)
        )
        return_form_totals_by_ticket[ticket.id] = {
            "budget": return_form_budget,
            "submitted_total": return_form_submitted_total,
            "remaining": return_form_budget - return_form_submitted_total,
        }
        ticket.has_rejected_followup = ticket.id in rejected_followup_ticket_ids

        if ticket.status_id not in _status_ids_for_record(ticket, ["CLOSED", "REJECTED", "PENDING", "IN_PROGRESS"]):
            shadow_sum_debt += max(ticket_remaining, Decimal("0.00"))

            if ticket.due_date:
                if today_date > ticket.due_date:
                    overdue = (today_date - ticket.due_date).days
                    ticket.summary_overdue_days = overdue
                    if summary_overdue_days is None or overdue > summary_overdue_days:
                        summary_overdue_days = overdue
                else:
                    rem = (ticket.due_date - today_date).days
                    ticket.summary_days_remaining = rem
                    if summary_days_remaining is None or rem < summary_days_remaining:
                        summary_days_remaining = rem

    history_ticket_ids = {ticket.id for ticket in borrowing_ticket_history}
    for ticket in actionable_tickets:
        if ticket.id in history_ticket_ids:
            continue
        ticket_display_totals = _calculate_ticket_return_totals_with_parcel(
            ticket.id,
            exclude_return_id=ticket.draft_detail.id if ticket.draft_detail else None,
        )
        ticket.parcel_return_total = ticket_display_totals["parcel_total"]
        ticket.submitted_return_total = ticket_display_totals["cumulative_total"]
        ticket.ticket_remaining = _calculate_ticket_return_totals(ticket.id)["remaining_amount"]
        return_form_totals = _calculate_return_form_group_totals(_ticket_group_ids(ticket.id))
        return_form_budget = _ticket_opening_budget(ticket)
        return_form_submitted_total = _money_decimal(
            return_form_totals.get("allocated_by_ticket", {}).get(ticket.id)
        )
        return_form_totals_by_ticket[ticket.id] = {
            "budget": return_form_budget,
            "submitted_total": return_form_submitted_total,
            "remaining": return_form_budget - return_form_submitted_total,
        }

    if request.method == "POST":
        post_data = request.form.copy()
        if "required_budget" in post_data:
            post_data["required_budget"] = post_data["required_budget"].replace(",", "")
        form = BorrowingTicketForm(post_data)
    elif editing_ticket is not None:
        form = BorrowingTicketForm(obj=editing_ticket)
    else:
        form = BorrowingTicketForm(request.form)

    form.borrower_email.choices = [
        ("", f"โปรดเลือก{_dashboard_party_label(user_role)}")
    ] + [
        (user.email, user.email)
        for user in dept_users
        if user.email
    ]
    if editing_ticket is not None and request.method == "GET":
        form.borrower_email.data = editing_ticket.borrower_email

    current_user_email = (current_user.email or "").strip().lower()
    current_user_eligibility = eligibility_by_email.get(current_user_email)

    # ตรวจสอบสิทธิ์เบื้องต้นของผู้ใช้งานปัจจุบัน
    # Do not lock based on the creator; the selected borrower controls eligibility.
    form_locked = bool(
        editing_ticket is None
        and is_borrower_mode
        and current_user_eligibility is not None
        and not current_user_eligibility.is_eligible
    )

    if request.method == "POST":
        if is_borrower_mode and form_locked:
            return _validation_error_response(
                TEMPORARY_EMPLOYEE_MESSAGE
                if current_user_eligibility.is_temporary_employee
                else ACTIVE_BORROWING_MESSAGE
            )

        # ผู้ยืมสร้างได้เฉพาะของตัวเอง ส่วนผู้ประสานงานเลือกแทนได้
        selected_coordinator_email = (
            (
                editing_ticket.borrower_email
                if editing_ticket is not None
                and editing_ticket.borrower_id != current_user.id
                else current_user.email
            ) or ""
            if is_borrower_mode
            else request.form.get("borrower_email", "").strip().lower()
        )
        selected_coordinator_email = selected_coordinator_email.strip().lower()
        if not selected_coordinator_email:
            return _validation_error_response(
                f"กรุณาเลือก{_dashboard_party_label(user_role)}ก่อนสร้างสัญญาเงินยืม"
            )

        coordinator_user = (
            db.session.query(StaffAccount)
            .filter_by(email=selected_coordinator_email)
            .first()
        )

        if not coordinator_user:
            return _validation_error_response(
                f"ไม่พบข้อมูล{_dashboard_party_label(user_role)}ที่ระบุในระบบ"
            )

        allowed_coordinator_emails = {
            user.email.strip().lower()
            for user in dept_users
            if user.email
        }
        if coordinator_user.email.strip().lower() not in allowed_coordinator_emails:
            return _validation_error_response(
                f"ไม่พบ{_dashboard_party_label(user_role)}ที่ระบุในระบบ"
            )

        # ตรวจสอบสิทธิ์ความสามารถในการยืมเงินของผู้ยืมจริง (Borrower) ด้วย calculate_borrowing_ticket_eligibility
        coordinator_eligibility = eligibility_by_email.get(
            (coordinator_user.email or "").strip().lower()
        )

        if not coordinator_eligibility.is_eligible:
            # หากผู้ยืมไม่ผ่านเงื่อนไข ระบบจะแจ้งเตือนและไม่อนุญาตให้สร้างสัญญา
            return _validation_error_response(
                TEMPORARY_EMPLOYEE_MESSAGE
                if coordinator_eligibility.is_temporary_employee
                else ACTIVE_BORROWING_MESSAGE
            )

        if form.validate():
            # บันทึกผู้สร้างสัญญาและผู้ยืมจริงแยกกันด้วย creator_id / borrower_id
            selected_account_number = (form.account_number.data or "").strip()
            selected_bank_account = _get_bank_account_info(
                bank_account_info_id=request.form.get("bank_account_info_id"),
                account_number=selected_account_number,
            )
            if selected_bank_account:
                selected_account_number = selected_bank_account.account_number
            elif selected_account_number:
                return _validation_error_response(
                    "เลขที่บัญชีนี้ถูกปิดแล้วหรือไม่อยู่ในรายการที่เลือกได้"
                )

            if (
                selected_bank_account
                and is_cash_advance_manager_proxy
                and not is_borrower_mode
            ):
                managed_account_ids = {
                    account.id for account in managed_cash_advance_accounts
                }
                if selected_bank_account.id not in managed_account_ids:
                    return _validation_error_response(
                        "คุณไม่มีสิทธิ์สร้างสัญญาเงินยืมจากบัญชีธนาคารนี้"
                    )

                borrower_org_id = getattr(
                    getattr(coordinator_user, "personal_info", None),
                    "org_id",
                    None,
                )
                if (
                    not borrower_org_id
                    or selected_bank_account.org_id != borrower_org_id
                ):
                    return _validation_error_response(
                        "บัญชีธนาคารที่เลือกไม่ตรงกับหน่วยงานของผู้ยืมเงิน"
                    )

            if request.form.get("validation_only") == "1":
                return jsonify(ok=True)

            if selected_bank_account:
                if editing_ticket is not None:
                    editing_ticket.borrower_id = coordinator_user.id
                    editing_ticket.borrower_user = coordinator_user
                    editing_ticket.borrowing_ticket_purpose = form.borrowing_ticket_purpose.data.strip()
                    editing_ticket.required_budget = form.required_budget.data
                    editing_ticket.account_number = selected_account_number
                    editing_ticket.bank_account_info_id = selected_bank_account.id
                    editing_ticket.borrowing_ticket_start_date = form.borrowing_ticket_start_date.data
                    editing_ticket.borrowing_ticket_end_date = form.borrowing_ticket_end_date.data
                    editing_ticket.due_date = _calculate_due_date(form.borrowing_ticket_end_date.data)
                    editing_ticket.aip_ref_no = form.aip_ref_no.data
                    editing_ticket.aip_ref_date = form.aip_ref_date.data
                    saved_ticket = editing_ticket
                else:
                    saved_ticket = BorrowingTicket(
                        creator_id=current_user.id,
                        borrower_id=coordinator_user.id,
                        borrowing_ticket_purpose=form.borrowing_ticket_purpose.data.strip(),
                        required_budget=form.required_budget.data,
                        account_number=selected_account_number,
                        bank_account_info_id=selected_bank_account.id,
                        borrowing_ticket_start_date=form.borrowing_ticket_start_date.data,
                        borrowing_ticket_end_date=form.borrowing_ticket_end_date.data,
                        due_date=_calculate_due_date(form.borrowing_ticket_end_date.data),
                        aip_ref_no=form.aip_ref_no.data,
                        aip_ref_date=form.aip_ref_date.data,
                        status_id=_status_id("borrowing_ticket"),
                        created_at=datetime.utcnow()
                    )
                    saved_ticket.creator_user = current_user
                    saved_ticket.borrower_user = coordinator_user
                    db.session.add(saved_ticket)
                try:
                    db.session.flush()
                    db.session.commit()
                    db.session.refresh(saved_ticket)
                except IntegrityError:
                    db.session.rollback()
                    return _validation_error_response(
                        "ไม่สามารถบันทึกสัญญาเงินยืมได้ เนื่องจากข้อมูลซ้ำหรือไม่สอดคล้องกับข้อมูลในระบบ"
                    )

                if editing_ticket is None:
                    _send_notification_email(saved_ticket)
                else:
                    flash("แก้ไขข้อมูลสัญญาเงินยืมเรียบร้อยแล้ว")
                # Render the newly-created ticket immediately instead of leaving
                # the user on the dashboard with the old form still visible.
                return verification_view(saved_ticket.id)
        form_errors = "; ".join(
            f"{form[field_name].label.text}: {', '.join(errors)}"
            for field_name, errors in form.errors.items()
        )
        return _validation_error_response(form_errors or "ข้อมูลไม่ครบหรือไม่ถูกต้อง")

    dashboard_template = "borrower_dashboard.html" if is_borrower_mode else "coordinator_dashboard.html"
    restrict_bank_accounts_by_org = (
        is_cash_advance_manager_proxy and not is_borrower_mode
    )
    bank_account_options = _get_bank_account_dropdown_options(
        managed_cash_advance_accounts if restrict_bank_accounts_by_org else None,
        include_org=restrict_bank_accounts_by_org,
    )
    bank_account_values = [option["value"] for option in bank_account_options]
    dashboard_party_label = (
        "ผู้ประสานงาน"
        if not is_borrower_mode
        else _dashboard_party_label(user_role)
    )
    dashboard_party_scope = (
        "เฉพาะหน่วยงานที่ดูแล"
        if is_delegated_proxy and not is_borrower_mode
        else "เฉพาะหน่วยงาน (เริ่มต้นแสดงข้อมูลของตนเอง)" if is_borrower_mode else "บุคลากรทั้งองค์กร"
    )

    return render_template(
        dashboard_template,
        dashboard_title="แดชบอร์ดผู้ยืม" if is_borrower_mode else f"แดชบอร์ด{dashboard_party_label}",
        dashboard_role="Borrower" if is_borrower_mode else "Coordinator",
        dashboard_party_label=dashboard_party_label,
        dashboard_party_scope=dashboard_party_scope,
        dashboard_can_choose_proxy=not is_borrower_mode,
        dashboard_is_coordinator=_can_use_coordinator_dashboard(),
        borrowing_ticket_history=borrowing_ticket_history,
        created_borrower_options=created_borrower_options,
        selected_borrower_id=selected_borrower_id,
        parcel_return_history=parcel_return_history,
        return_details=return_details,
        creator_return_details=creator_return_details,
        borrowing_ticket_form=form,
        borrowing_ticket_form_locked=form_locked,
        borrowing_ticket_ineligible_reason=(
            TEMPORARY_EMPLOYEE_MESSAGE
            if current_user_eligibility and current_user_eligibility.is_temporary_employee
            else ACTIVE_BORROWING_MESSAGE
        ),
        editing_ticket=editing_ticket,
        bank_account_options=bank_account_options,
        bank_account_values=bank_account_values,
        dashboard_restrict_bank_accounts_by_org=restrict_bank_accounts_by_org,
        shadow_sum_debt=shadow_sum_debt,
        summary_days_remaining=summary_days_remaining,
        summary_overdue_days=summary_overdue_days,
        dept_users=dept_users,
        current_user=current_user,
        actionable_tickets=actionable_tickets,
        return_form_totals_by_ticket=return_form_totals_by_ticket,
        dashboard_scope=dashboard_scope,
        pdf_reference_options=_pdf_reference_options(),
        pdf_fiscal_year_default=convert_to_fiscal_year(datetime.now().date()),
        circular_return_reference_document=_get_circular_return_reference_document(),
    )

def _fnar02_approver_choices(ticket):
    """Provide active directory staff and any configured approver missing from it."""
    configured = _get_leave_approver_signatures(ticket, include_account_ids=True)
    staff_options = (
        db.session.query(StaffAccount)
        .join(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
        .filter(
            StaffPersonalInfo.retirement_date.is_(None),
            StaffPersonalInfo.resignation_date.is_(None),
            or_(StaffPersonalInfo.retired.is_(False), StaffPersonalInfo.retired.is_(None)),
        )
        .order_by(StaffPersonalInfo.th_firstname, StaffPersonalInfo.th_lastname)
        .all()
    )
    available_ids = {staff.id for staff in staff_options}
    for _, _, account_id in configured:
        if account_id not in available_ids:
            account = db.session.query(StaffAccount).get(account_id)
            if account is not None:
                staff_options.append(account)
                available_ids.add(account_id)
    return configured, staff_options


@bp.route("/coordinator/ticket/<int:ticket_id>/pdf", methods=["GET", "POST"], endpoint="coordinator_ticket_pdf")
@bp.route("/borrower/ticket/<int:ticket_id>/pdf", methods=["GET", "POST"], endpoint="borrower_ticket_pdf")
@bp.route("/coordinator/ticket/<int:ticket_id>/pdf", methods=["GET", "POST"], endpoint="export_ticket_pdf")
@module_system_required(ADVANCE_PAYMENT_SYSTEM)
def export_ticket_pdf(ticket_id):
    ticket = db.session.query(BorrowingTicket).get(ticket_id)
    if not ticket:
        abort(404)
    if ticket.import_batch_id is not None:
        abort(404)

    if (
            _selected_system() == ADVANCE_PAYMENT_SYSTEM
            and not _can_submit_return_detail(_current_user_id(), ticket)
    ):
        abort(403)

    approver_signatures = None
    if request.method == "POST":
        approver_ids = request.form.getlist("approver_account_id")
        if (not 1 <= len(approver_ids) <= 2
                or any(not account_id.isdigit() for account_id in approver_ids)
                or len(set(approver_ids)) != len(approver_ids)):
            abort(400, description="กรุณาระบุชื่อผู้อนุมัติอย่างน้อย 1 คน (สูงสุด 2 คน)")
        configured, staff_options = _fnar02_approver_choices(ticket)
        available_staff = {str(staff.id): staff for staff in staff_options}
        if any(account_id not in available_staff for account_id in approver_ids):
            abort(400, description="กรุณาเลือกผู้อนุมัติจากรายชื่อพนักงาน")
        configured_positions = {
            str(account_id): position for _, position, account_id in configured
        }
        approver_signatures = [
            (
                available_staff[account_id].fullname,
                configured_positions.get(account_id) or (getattr(
                    db.session.query(StaffHeadPosition)
                    .filter_by(staff_account_id=int(account_id)).first(),
                    "position", None,
                ) or ""),
            )
            for account_id in approver_ids
        ]

    if request.method == "POST" and request.form.get("document_format") == "docx":
        document_bytes = generate_fnar02_docx(ticket, approver_signatures=approver_signatures)
        response = current_app.response_class(
            document_bytes,
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        response.headers['Content-Disposition'] = f'attachment; filename=FNAR02_Ticket_{ticket_id}.docx'
        return response

    pdf_bytes = generate_fnar02_pdf(ticket, approver_signatures=approver_signatures)

    response = current_app.response_class(pdf_bytes, mimetype='application/pdf')
    response.headers['Content-Disposition'] = f'attachment; filename=FNAR02_Ticket_{ticket_id}.pdf'
    return response

@bp.route("/finance/dashboard")
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def finance_dashboard():
    borrower_org_loader = joinedload(BorrowingTicket.borrower_user).joinedload(
        StaffAccount.personal_info
    ).joinedload(StaffPersonalInfo.org)
    borrowing_tickets = (
        db.session.query(BorrowingTicket)
        .options(borrower_org_loader)
        .order_by(BorrowingTicket.id.desc())
        .all()
    )
    return_details = (
        db.session.query(ReturnDetail)
        .options(
            joinedload(ReturnDetail.borrowing_ticket)
            .joinedload(BorrowingTicket.borrower_user)
            .joinedload(StaffAccount.personal_info)
            .joinedload(StaffPersonalInfo.org)
        )
        .filter(ReturnDetail.status_id != _status_id("return_detail", code="DRAFT"))
        .order_by(ReturnDetail.id.desc())
        .all()
    )
    parcel_returns = (
        db.session.query(ParcelReturnDetail)
        .options(
            joinedload(ParcelReturnDetail.borrowing_ticket)
            .joinedload(BorrowingTicket.borrower_user)
            .joinedload(StaffAccount.personal_info)
            .joinedload(StaffPersonalInfo.org)
        )
        .filter(ParcelReturnDetail.status_id != _status_id("parcel_return", code="DRAFT"))
        .order_by(ParcelReturnDetail.id.desc())
        .all()
    )

    # -------------------------------------------------------------
    # เพิ่ม: ดึงข้อมูลรายการเบิกเงินสดย่อย (Petty Cash Claims)
    # -------------------------------------------------------------
    petty_cash_claims = (
        db.session.query(PettyCashClaimDetail)
        .filter(PettyCashClaimDetail.status_id != _status_id("petty_cash_claim", code="DRAFT"))
        .order_by(PettyCashClaimDetail.id.desc())
        .all()
    )
    petty_cash_claims = [
        claim for claim in petty_cash_claims
        if not _claim_has_only_category_six(claim)
    ]

    for parcel in parcel_returns:
        _attach_parcel_return_context(parcel)

    for claim in petty_cash_claims:
        _attach_petty_cash_claim_context(claim)
        fund_request = claim.fund_request
        setting = claim.setting

        claim.requester_name = _fund_request_requester_name(fund_request, getattr(claim.user, "name", "-")) if fund_request else (claim.user.name if claim.user else "-")
        claim.custodian_name = (
            setting.custodian_name
            if setting and setting.custodian_name
            else (setting.custodian_user.name if setting and getattr(setting, "custodian_user", None) else "-")
        )
        claim.claim_number = (
            claim.claim_number
            or (fund_request.ticket_number if fund_request and fund_request.ticket_number else None)
            or f"PC-{claim.id}"
        )

    return render_template(
        "finance_dashboard.html",
        dashboard_title="รายการรอตรวจสอบ",
        borrowing_tickets=borrowing_tickets,
        return_details=return_details,
        parcel_returns=parcel_returns,
        petty_cash_claims=petty_cash_claims,
    )


@bp.route("/finance/advance-payment-dashboard", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def advance_payment_dashboard():
    return render_template(
        "advance_payment_dashboard.html",
        dashboard_title="Dashboard เงินยืมทดรองจ่าย",
        amounts=_advance_payment_dashboard_payload(),
    )


@bp.route("/finance/advance-payment-dashboard/data", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def advance_payment_dashboard_data():
    return jsonify(_advance_payment_dashboard_payload())


@bp.route("/finance/petty-cash-dashboard", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def petty_cash_dashboard():
    return render_template(
        "petty_cash_dashboard.html",
        dashboard_title="Dashboard เงินสดย่อย",
        amounts=_petty_cash_dashboard_payload(),
    )


@bp.route("/finance/documents/<file_id>/download", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def cash_mng_document_download(file_id):
    return _download_cash_mng_document(file_id)


@bp.route("/finance/bank-accounts", methods=["GET", "POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def finance_bank_account_registry(_render_after_post=False):
    show_editor = request.method == "POST" and not _render_after_post
    form = BankAccountInfoForm()
    form.record_type.choices = list(BANK_ACCOUNT_TYPE_LABELS.items())

    def _parse_bank_account_closed_at(raw_value):
        value = (raw_value or "").strip()
        if not value:
            return None
        try:
            return parse_datetime(value[:10])
        except ValueError:
            return None


    if request.method == "POST" and not _render_after_post:
        if request.form.get("edit_mode") != "1":
            return _validation_error_response("กรุณากดแก้ไขข้อมูลบัญชีธนาคารก่อน")

        row_ids = request.form.getlist("record_id[]")
        row_types = request.form.getlist("record_type[]")
        row_org_ids = request.form.getlist("org_id[]")
        row_thai_names = request.form.getlist("thai_name[]")
        row_closed_ats = request.form.getlist("closed_at[]")
        row_account_numbers = request.form.getlist("account_number[]")

        errors = []
        processed = 0
        existing_accounts = db.session.query(BankAccountInfo).all()
        submitted_account_numbers = {}

        for index, (raw_id, raw_type, raw_org_id, raw_thai, raw_closed_at, raw_account) in enumerate(
            zip(row_ids, row_types, row_org_ids, row_thai_names, row_closed_ats, row_account_numbers),
            start=1,
        ):
            record_type = (raw_type or "").strip()
            org_id = int(raw_org_id) if (raw_org_id or "").strip().isdigit() else None
            thai_name = (raw_thai or "").strip()
            closed_at = _parse_bank_account_closed_at(raw_closed_at)
            account_number = (raw_account or "").strip()
            record_id = (raw_id or "").strip()
            account_digits = account_number

            if not any([record_type, org_id, thai_name, closed_at, account_number, record_id]):
                continue

            if raw_closed_at and closed_at is None:
                errors.append(f"แถวที่ {index} กรุณาระบุวันที่ปิดบัญชีให้ถูกต้อง")
                continue

            if not all([record_type, org_id, thai_name, account_number]):
                errors.append(f"แถวที่ {index} กรุณากรอกข้อมูลให้ครบทุกช่อง")
                continue

            if not re.fullmatch(r"[0-9]{10}", account_number):
                errors.append(f"แถวที่ {index} เลขที่บัญชีต้องเป็นตัวเลขติดกัน 10 หลักเท่านั้น เช่น 1234567890")
                continue

            duplicate_id = submitted_account_numbers.get(account_digits)
            if duplicate_id is not None and str(duplicate_id) != record_id:
                errors.append(f"แถวที่ {index} เลขที่บัญชีซ้ำกับข้อมูลในแบบฟอร์ม")
                continue

            duplicate_record = next(
                (
                    record for record in existing_accounts
                    if str(record.id) != record_id
                    and (record.account_number or "") == account_digits
                ),
                None,
            )
            # An unchanged row must not be reported as a duplicate of itself.
            # This also keeps legacy data (created before the unique constraint
            # was enforced) editable when another old row has the same number.
            current_record = next(
                (record for record in existing_accounts if str(record.id) == record_id),
                None,
            )
            unchanged_account_number = (
                current_record is not None
                and (current_record.account_number or "").strip() == account_digits
            )
            if duplicate_record and not unchanged_account_number:
                errors.append(f"แถวที่ {index} เลขที่บัญชีนี้มีอยู่ในระบบแล้ว")
                continue

            submitted_account_numbers[account_digits] = record_id or f"new-{index}"

            if record_id:
                record = db.session.query(BankAccountInfo).filter_by(id=int(record_id)).first()
                if record is None:
                    errors.append(f"แถวที่ {index} ไม่พบรายการเดิมสำหรับแก้ไข")
                    continue
                record.record_type = record_type
                record.org_id = org_id
                record.thai_name = thai_name
                record.closed_at = closed_at
                record.account_number = account_number
            else:
                db.session.add(
                    BankAccountInfo(
                        record_type=record_type,
                        org_id=org_id,
                        thai_name=thai_name,
                        closed_at=closed_at,
                        account_number=account_number,
                    )
                )
            processed += 1

        if errors:
            db.session.rollback()
            return _validation_error_response("; ".join(errors))
        elif processed > 0:
            db.session.commit()
            flash("บันทึกข้อมูลบัญชีธนาคารเรียบร้อยแล้ว", "success")
            return finance_bank_account_registry(_render_after_post=True)
        else:
            return _validation_error_response("ไม่มีข้อมูลที่ต้องบันทึก")

    records = (
        db.session.query(BankAccountInfo)
        .order_by(BankAccountInfo.record_type.asc(), BankAccountInfo.thai_name.asc())
        .all()
    )

    org_options = db.session.query(Org).filter(Org.name.isnot(None)).order_by(Org.name.asc()).all()

    if request.method == "POST":
        edit_rows = []
        for raw_id, raw_type, raw_org_id, raw_thai, raw_closed_at, raw_account in zip(
            request.form.getlist("record_id[]"),
            request.form.getlist("record_type[]"),
            request.form.getlist("org_id[]"),
            request.form.getlist("thai_name[]"),
            request.form.getlist("closed_at[]"),
            request.form.getlist("account_number[]"),
        ):
            edit_rows.append(
                {
                    "id": raw_id,
                    "record_type": raw_type,
                    "org_id": int(raw_org_id) if (raw_org_id or "").isdigit() else None,
                    "org_name": next(
                        (org.name for org in org_options if str(org.id) == str(raw_org_id)),
                        "",
                    ),
                    "thai_name": raw_thai,
                    "closed_at": raw_closed_at,
                    "account_number": raw_account,
                }
            )
    else:
        edit_rows = [
            {
                "id": record.id,
                "record_type": record.record_type,
                "org_id": record.org_id,
                "org_name": record.org.name if record.org else "",
                "thai_name": record.thai_name,
                "closed_at": record.closed_at,
                "account_number": record.account_number,
            }
            for record in records
        ]

    return render_template(
        "bank_account_registry.html",
        dashboard_title="เพิ่มข้อมูลบัญชีธนาคาร",
        dashboard_role="Finance",
        form=form,
        records=records,
        edit_rows=edit_rows,
        bank_account_type_labels=BANK_ACCOUNT_TYPE_LABELS,
        org_options=org_options,
        total_records=len(records),
        show_editor=show_editor,
    )


@bp.route("/finance/cash-advance-account-managers", methods=["GET", "POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def cash_advance_account_manager_settings(_render_after_post=False):
    cash_advance_accounts = (
        db.session.query(BankAccountInfo)
        .filter_by(record_type="cash_advance")
        .filter(BankAccountInfo.closed_at.is_(None))
        .order_by(BankAccountInfo.org_id.asc(), BankAccountInfo.thai_name.asc())
        .all()
    )
    account_by_id = {account.id: account for account in cash_advance_accounts}

    # Cash advance accounts belong to an organization and its sub-units.
    children_by_parent = {}
    for org in db.session.query(Org.id, Org.parent_id).all():
        if org.parent_id is not None:
            children_by_parent.setdefault(org.parent_id, []).append(org.id)

    def _org_and_children_ids(org_id):
        org_ids = set()
        pending = [org_id] if org_id is not None else []
        while pending:
            current_id = pending.pop()
            if current_id in org_ids:
                continue
            org_ids.add(current_id)
            pending.extend(children_by_parent.get(current_id, []))
        return org_ids

    account_org_ids = {
        account.id: _org_and_children_ids(account.org_id)
        for account in cash_advance_accounts
    }

    active_staff = (
        db.session.query(StaffAccount)
        .join(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
        .filter(
            StaffPersonalInfo.org_id.isnot(None),
            StaffPersonalInfo.resignation_date.is_(None),
            or_(
                StaffPersonalInfo.retired.is_(False),
                StaffPersonalInfo.retired.is_(None),
            ),
        )
        .order_by(
            StaffPersonalInfo.th_firstname.asc(),
            StaffPersonalInfo.th_lastname.asc(),
            StaffAccount.email.asc(),
        )
        .all()
    )
    staff_by_id = {staff.id: staff for staff in active_staff}

    def _load_account_rows():
        manager_links = (
            db.session.query(CashAdvanceAccountManager)
            .join(BankAccountInfo)
            .filter(
                BankAccountInfo.record_type == "cash_advance",
                BankAccountInfo.closed_at.is_(None),
            )
            .order_by(BankAccountInfo.org_id.asc(), BankAccountInfo.thai_name.asc())
            .all()
        )
        manager_ids_by_account = {}
        for link in manager_links:
            staff = staff_by_id.get(link.staff_account_id)
            account = account_by_id.get(link.bank_account_info_id)
            staff_org_id = getattr(
                getattr(staff, "personal_info", None), "org_id", None
            )
            if (
                account is not None
                and staff is not None
                and staff_org_id in account_org_ids.get(account.id, set())
            ):
                manager_ids_by_account.setdefault(link.bank_account_info_id, []).append(
                    link.staff_account_id
                )

        return [
            {
                "id": account.id,
                "org_id": account.org_id,
                "org_ids": sorted(account_org_ids.get(account.id, set())),
                "org_name": account.org.name if account.org else "ไม่ระบุหน่วยงาน",
                "thai_name": account.thai_name,
                "account_number": account.account_number,
                "manager_ids": manager_ids_by_account.get(account.id, []),
                "managers": [
                    {
                        "id": manager_id,
                        "name": staff_by_id[manager_id].fullname,
                        "position": staff_by_id[manager_id].position or "ไม่ระบุตำแหน่ง",
                    }
                    for manager_id in manager_ids_by_account.get(account.id, [])
                ],
            }
            for account in cash_advance_accounts
        ]

    if request.method == "POST" and not _render_after_post:
        raw_account_id = (request.form.get("bank_account_info_id") or "").strip()
        if not raw_account_id.isdigit():
            return _validation_error_response("ไม่พบบัญชีเงินยืมที่ต้องการตั้งค่า")

        account_id = int(raw_account_id)
        account = account_by_id.get(account_id)
        if account is None or account.closed_at is not None:
            return _validation_error_response("ไม่พบบัญชีเงินยืมที่เปิดใช้งาน")
        if account.org_id is None:
            return _validation_error_response("บัญชีเงินยืมนี้ยังไม่ได้ระบุหน่วยงาน")

        raw_manager_ids = []
        for raw_value in request.form.getlist("manager_ids[]"):
            raw_manager_ids.extend(raw_value.split(","))

        manager_ids = []
        for raw_manager_id in raw_manager_ids:
            raw_manager_id = raw_manager_id.strip()
            if not raw_manager_id:
                continue
            if not raw_manager_id.isdigit():
                return _validation_error_response("ข้อมูลผู้ดูแลบัญชีไม่ถูกต้อง")
            manager_id = int(raw_manager_id)
            manager = staff_by_id.get(manager_id)
            manager_org_id = getattr(
                getattr(manager, "personal_info", None), "org_id", None
            )
            if manager is None or manager_org_id not in account_org_ids.get(account.id, set()):
                return _validation_error_response(
                    "ผู้ดูแลบัญชีต้องเป็นบุคลากรที่ยังใช้งานและอยู่ในหน่วยงานเดียวกับบัญชี"
                )
            if manager_id not in manager_ids:
                manager_ids.append(manager_id)

        existing_links = (
            db.session.query(CashAdvanceAccountManager)
            .filter(CashAdvanceAccountManager.bank_account_info_id == account_id)
            .all()
        )
        existing_by_manager_id = {
            link.staff_account_id: link for link in existing_links
        }
        submitted_manager_ids = set(manager_ids)

        # This is deliberately scoped to one bank account. Saving one row must
        # never remove managers that belong to another cash-advance account.
        for manager_id, link in existing_by_manager_id.items():
            if manager_id not in submitted_manager_ids:
                db.session.delete(link)
        for manager_id in manager_ids:
            if manager_id not in existing_by_manager_id:
                db.session.add(
                    CashAdvanceAccountManager(
                        bank_account_info_id=account_id,
                        staff_account_id=manager_id,
                    )
                )

        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return _validation_error_response(
                "ไม่สามารถบันทึกการตั้งค่าได้ เนื่องจากมีข้อมูลผู้ดูแลบัญชีซ้ำกัน"
            )
        success_message = (
            "บันทึกข้อมูลผู้ดูแลบัญชีเงินยืมเรียบร้อยแล้ว"
            if manager_ids
            else "ยกเลิกผู้ดูแลบัญชีเงินยืมเรียบร้อยแล้ว"
        )
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            account_row = next(
                row for row in _load_account_rows() if row["id"] == account_id
            )
            return jsonify(
                ok=True,
                message=success_message,
                account=account_row,
            )

        flash(success_message, "success")
        # Render the freshly queried page in the same POST response. There is
        # intentionally no redirect in this flow.
        return cash_advance_account_manager_settings(_render_after_post=True)

    account_rows = _load_account_rows()
    staff_options = [
        {
            "id": staff.id,
            "org_id": staff.personal_info.org_id,
            "name": staff.fullname,
            "position": staff.position or "ไม่ระบุตำแหน่ง",
            "email": staff.email or staff.external_email or "",
        }
        for staff in active_staff
    ]

    return render_template(
        "cash_advance_account_manager_settings.html",
        dashboard_title="ตั้งค่าผู้จัดการบัญชีเงินยืม",
        dashboard_role="Finance",
        account_rows=account_rows,
        staff_options=staff_options,
    )

def _legacy_contract_checks(report):
    numbers = {row.ticket_number.strip() for row in report.rows if row.ticket_number.strip()}
    existing_numbers = {
        number.strip()
        for (number,) in db.session.query(BorrowingTicket.number)
        .filter(func.trim(BorrowingTicket.number).in_(numbers))
        .all()
    } if numbers else set()
    staff_rows = (
        db.session.query(
            StaffAccount.id,
            StaffPersonalInfo.th_firstname,
            StaffPersonalInfo.th_lastname,
        )
        .outerjoin(StaffPersonalInfo, StaffAccount.personal_id == StaffPersonalInfo.id)
        .all()
    )
    borrower_ids_by_name = {}
    for staff_id, first_name, last_name in staff_rows:
        if first_name and last_name:
            name_key = legacy_borrower_name_key(first_name, last_name)
            borrower_ids_by_name.setdefault(name_key, []).append(staff_id)
    _status_id("borrowing_ticket", code="APPROVED")
    return check_legacy_contracts(
        report,
        existing_numbers=existing_numbers,
        borrower_ids_by_name=borrower_ids_by_name,
        upload_date=datetime.now(ZoneInfo("Asia/Bangkok")).date(),
    )


def _legacy_import_schema_ready():
    inspector = inspect(db.engine)
    if not inspector.has_table("cash_advance_import_batches"):
        return False
    columns = {column["name"] for column in inspector.get_columns("cash_advance_borrowing_tickets")}
    return {"opening_balance_amount", "import_batch_id",
            "historical_repaid_amount", "historical_pending_amount"} <= columns


def _ticket_receivable_snapshot(ticket):
    """Current F/G/I/J, including the system's settled and documented returns."""
    historical_repaid, historical_pending = _historical_ticket_amounts(ticket)
    group_ids = _ticket_group_ids(ticket.id)
    settled = _calculate_ticket_group_totals(group_ids, report_stage="settled")
    documented = _calculate_ticket_group_totals(group_ids, report_stage="documented_or_settled")
    submitted = _calculate_return_form_group_totals(group_ids)
    system_settled = _money_decimal(settled.get("allocated_by_ticket", {}).get(ticket.id))
    system_documented = _money_decimal(documented.get("allocated_by_ticket", {}).get(ticket.id))
    system_pending = max(system_documented - system_settled, Decimal("0.00"))
    borrowed = _money_decimal(ticket.required_budget)
    repaid = historical_repaid + system_settled
    pending = historical_pending + system_pending
    return {
        "borrowed": borrowed,
        "repaid": repaid,
        "before_pending": borrowed - repaid,
        "pending": pending,
        "remaining": borrowed - repaid - pending,
        "system_settled": system_settled,
        "system_pending": system_pending,
        "system_submitted": _money_decimal(submitted.get("allocated_by_ticket", {}).get(ticket.id)),
    }


def _snapshot_json(snapshot):
    return {key: format(value, ".2f") for key, value in snapshot.items()}


def _receivables_report_rows(tickets, *, target_date, individual=False):
    group_cache = {}
    rows = []
    for ticket in tickets:
        group_ids = frozenset(_ticket_group_ids(ticket.id))
        if group_ids not in group_cache:
            group_cache[group_ids] = (
                (_calculate_ticket_group_totals_as_of(
                    group_ids, target_date, report_stage="settled",
                ), None)
                if individual else (
                    _calculate_ticket_group_totals_as_of(
                        group_ids, target_date, report_stage="settled",
                    ),
                    _calculate_ticket_group_totals_as_of(
                        group_ids, target_date, report_stage="documented_or_settled",
                    ),
                )
            )
        allocated_totals, documented = group_cache[group_ids]
        approved_amount = _money_decimal(
            allocated_totals.get("allocated_by_ticket", {}).get(ticket.id)
        )
        documented_amount = (
            _money_decimal(documented.get("allocated_by_ticket", {}).get(ticket.id))
            if documented is not None else approved_amount
        )
        historical_repaid, historical_pending = _historical_ticket_amounts(ticket)
        first_name_with_title, last_name = borrower_name_parts(ticket)
        report_row = build_receivable_row(
            ticket,
            approved_amount=approved_amount,
            pending_amount=max(documented_amount - approved_amount, Decimal("0.00")),
            historical_repaid=historical_repaid,
            historical_pending=historical_pending,
            first_name_with_title=first_name_with_title,
            last_name=last_name,
        )
        if individual:
            cash = _money_decimal(allocated_totals["cash_allocated_by_ticket"].get(ticket.id))
            receipts = _money_decimal(allocated_totals["receipt_allocated_by_ticket"].get(ticket.id))
            parcel = _money_decimal(allocated_totals["parcel_allocated_by_ticket"].get(ticket.id))
            report_row["cash"] = cash
            report_row["receipts"] = receipts + parcel + historical_repaid
        # A completely cleared loan is no longer a receivable. A J=0 source
        # row with I>0 remains here because the requisition is not settled.
        if report_row["before_pending"] > 0:
            report_row["ticket_id"] = ticket.id
            rows.append(report_row)
    return rows


def _receivables_export_target_date():
    try:
        return date.fromisoformat(request.args.get("target_date", "").strip())
    except ValueError:
        return None


def _receivables_export_tickets(target_date):
    cutoff = datetime.combine(target_date, datetime.max.time())
    return (
        db.session.query(BorrowingTicket)
        .filter(
            BorrowingTicket.approved_at.isnot(None),
            BorrowingTicket.approved_at <= cutoff,
            BorrowingTicket.status_id.notin_(_status_ids("borrowing_ticket", {"REJECTED"})),
        )
        .order_by(BorrowingTicket.approved_at.asc(), BorrowingTicket.id.asc())
        .all()
    )


def _borrowing_register_rows(target_date):
    """Build dated loan and settled-return movements for one calendar month."""
    from collections import defaultdict

    first_day = target_date.replace(day=1)
    tickets = _receivables_export_tickets(target_date)
    ticket_by_id = {ticket.id: ticket for ticket in tickets}
    if not tickets:
        return []
    ticket_ids = set(ticket_by_id)
    priority = {ticket.id: index for index, ticket in enumerate(tickets)}
    remaining = {ticket.id: _ticket_opening_budget(ticket) for ticket in tickets}
    movements = defaultdict(list)

    for ticket in tickets:
        transaction_day = ticket.approved_at.date()
        if first_day <= transaction_day <= target_date and ticket.import_batch_id is None:
            movements[transaction_day].append(("loan", ticket, _money_decimal(ticket.required_budget),
                                               (ticket.approved_at, ticket.id)))

    returns, parcels = _ticket_return_rows_as_of(
        ticket_ids, target_date, report_stage="settled",
        require_approval_by_target=False,
    )

    def local_day(value):
        return (value.astimezone(ZoneInfo("Asia/Bangkok")).date()
                if value.tzinfo else value.date())

    records = []
    for detail in returns:
        if local_day(detail.settled_at) > target_date:
            continue
        linked_ids = _return_ticket_ids(detail) & ticket_ids
        if _return_detail_is_cash(detail):
            cash_total = sum((_money_decimal(item.amount) for item in detail.receipt_items), Decimal("0.00"))
            if cash_total != _money_decimal(detail.amount_spent):
                raise ValueError(f"ยอดเงินสดของรายการคืน {detail.id} ไม่ตรงกับยอดส่งใช้")
            for item in detail.receipt_items:
                records.append((detail.created_at, 0, detail.id, item.id,
                                "cash", item.receipt_date, _money_decimal(item.amount), linked_ids))
        else:
            records.append((detail.created_at, 0, detail.id, 0, "noncash",
                            local_day(detail.settled_at), _money_decimal(detail.amount_spent), linked_ids))
    for parcel in parcels:
        if parcel.fund_request_id is not None or local_day(parcel.settled_at) > target_date:
            continue
        records.append((parcel.created_at, 1, parcel.id, 0, "noncash",
                        local_day(parcel.settled_at), _money_decimal(parcel.amount_spent),
                        _parcel_return_ticket_ids(parcel) & ticket_ids))

    for created_at, source_type, source_id, item_id, kind, transaction_day, total, linked_ids in sorted(
        records, key=lambda entry: (entry[0] or datetime.min, entry[2], entry[1], entry[3])
    ):
        if total < 0 or not linked_ids:
            raise ValueError(f"รายการคืน {source_type}/{source_id} มียอดหรือใบยืมไม่ถูกต้อง")
        portions, unallocated = _allocate_return_record(
            total, linked_ids, ticket_ids, priority, remaining,
        )
        for ticket_id, portion in portions:
            if first_day <= transaction_day <= target_date:
                movements[transaction_day].append((kind, ticket_by_id[ticket_id], portion,
                                                   (created_at, source_type, source_id, item_id, priority[ticket_id])))
        if unallocated:
            raise ValueError(f"ยอดรายการคืน {source_type}/{source_id} เกินยอดใบยืมที่เกี่ยวข้อง")

    rows = []
    for transaction_day in sorted(movements):
        entries = movements[transaction_day]
        for _, ticket, amount, _ in sorted((e for e in entries if e[0] == "loan"), key=lambda e: e[3]):
            first, last = borrower_name_parts(ticket)
            rows.extend((
                {"date": transaction_day, "description": "รับจากเงินทดรองจ่าย(งานคลัง)",
                 "f": amount, "i": amount, "ticket_id": ticket.id},
                {"due_date": ticket.due_date, "description": f"จ่ายเงินยืม{first or ''}",
                 "last_name": last, "ticket_number": ticket.number, "g": amount,
                 "ticket_id": ticket.id},
            ))
        noncash = sorted((e for e in entries if e[0] == "noncash"), key=lambda e: e[3])
        daily_total = Decimal("0.00")
        for index, (_, ticket, amount, _) in enumerate(noncash):
            first, last = borrower_name_parts(ticket)
            rows.append({"date": transaction_day if index == 0 else None,
                         "description": f"รับคืนเงินยืม{first or ''}", "last_name": last,
                         "ticket_number": ticket.number, "g": -amount, "h": amount,
                         "ticket_id": ticket.id})
            daily_total += amount
        if daily_total:
            rows.append({"description": "จ่ายคืนเงินทดรองจ่าย",
                         "f": -daily_total, "h": -daily_total})
        for _, ticket, amount, _ in sorted((e for e in entries if e[0] == "cash"), key=lambda e: e[3]):
            first, last = borrower_name_parts(ticket)
            rows.extend((
                {"date": transaction_day, "description": f"รับคืนเงินยืม{first or ''}",
                 "last_name": last, "ticket_number": ticket.number,
                 "g": -amount, "i": amount, "ticket_id": ticket.id},
                {"description": "จ่ายคืนเงินทดรองจ่าย", "f": -amount, "i": -amount},
            ))
    return rows


def _borrowing_register_month_end():
    selected_date = _receivables_export_target_date()
    if selected_date is None:
        return None
    return selected_date.replace(day=monthrange(selected_date.year, selected_date.month)[1])


def _log_receivables_export(report_type, target_date, rows):
    db.session.add(FinanceReportLog(
        report_type=report_type,
        creator_id=current_user.id,
        target_date=target_date,
        items=[FinanceReportLogItem(ticket_id=ticket_id)
               for ticket_id in sorted({row["ticket_id"] for row in rows if row.get("ticket_id")})],
    ))
    db.session.commit()


@bp.route("/finance/borrowing-register.xls", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def export_borrowing_register():
    """Download every borrowing-register movement in the selected month."""
    target_date = _borrowing_register_month_end()
    if target_date is None:
        flash("กรุณาเลือกวันที่สำหรับทะเบียนคุมการยืมเงิน", "warning")
        return redirect(url_for("advance_payment.tickets_view", filter="pending_debt"))
    try:
        rows = _borrowing_register_rows(target_date)
        workbook = generate_borrowing_register_xls(rows, report_date=target_date)
        response = send_file(
            BytesIO(workbook), mimetype="application/vnd.ms-excel", as_attachment=True,
            download_name=f"borrowing_register_{target_date.isoformat()}.xls",
        )
        _log_receivables_export("borrowing_register", target_date, rows)
        return response
    except (OSError, ValueError, SQLAlchemyError) as exc:
        db.session.rollback()
        current_app.logger.exception("Could not generate borrowing register")
        message = "สร้างทะเบียนคุมการยืมเงินไม่สำเร็จ"
        flash(message if isinstance(exc, SQLAlchemyError) else f"{message}: {exc}", "danger")
        return redirect(url_for("advance_payment.tickets_view", filter="pending_debt"))


@bp.route("/finance/fund-register.xls", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def export_fund_register():
    """Download and log the advance-fund register for the selected month."""
    target_date = _borrowing_register_month_end()
    if target_date is None:
        flash("กรุณาเลือกวันที่สำหรับทะเบียนคุมเงินทดรองจ่าย", "warning")
        return redirect(url_for("advance_payment.tickets_view", filter="pending_debt"))
    try:
        rows = _fund_register_rows(target_date)
        workbook = generate_fund_register_xls(rows, report_date=target_date)
        response = send_file(
            BytesIO(workbook), mimetype="application/vnd.ms-excel", as_attachment=True,
            download_name=f"fund_register_{target_date.isoformat()}.xls",
        )
        _log_receivables_export("fund_register", target_date, [
            {"ticket_id": ticket_id} for row in rows for ticket_id in row["ticket_ids"]
        ])
        return response
    except (OSError, ValueError, SQLAlchemyError) as exc:
        db.session.rollback()
        current_app.logger.exception("Could not generate fund register")
        message = "สร้างทะเบียนคุมเงินทดรองจ่ายไม่สำเร็จ"
        flash(message if isinstance(exc, SQLAlchemyError) else f"{message}: {exc}", "danger")
        return redirect(url_for("advance_payment.tickets_view", filter="pending_debt"))


@bp.route("/finance/receivables-report.xls", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def export_receivables_report():
    """Download a dated receivables snapshot and record its included tickets."""
    target_date = _receivables_export_target_date()
    if target_date is None:
        flash("กรุณาเลือกวันที่สำหรับรายงานลูกหนี้เงินยืม", "warning")
        return redirect(url_for("advance_payment.tickets_view", filter="pending_debt"))
    try:
        rows = _receivables_report_rows(_receivables_export_tickets(target_date), target_date=target_date)
        workbook = generate_receivables_xls(rows, report_date=target_date)
        response = send_file(
            BytesIO(workbook),
            mimetype="application/vnd.ms-excel",
            as_attachment=True,
            download_name=f"cash_advance_receivables_{target_date.isoformat()}.xls",
        )
        _log_receivables_export("receivables", target_date, rows)
        return response
    except (OSError, LegacyXlsError, ValueError, SQLAlchemyError) as exc:
        db.session.rollback()
        current_app.logger.exception("Could not generate cash advance receivables report")
        message = "สร้างรายงานลูกหนี้เงินยืมไม่สำเร็จ"
        flash(message if isinstance(exc, SQLAlchemyError) else f"{message}: {exc}", "danger")
        return redirect(url_for("advance_payment.finance_dashboard"))


@bp.route("/finance/individual-debtors-report.xls", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def export_individual_debtors_report():
    """Download the individual debtor register in the legacy A–J layout."""
    target_date = _receivables_export_target_date()
    if target_date is None:
        flash("กรุณาเลือกวันที่สำหรับทะเบียนคุมลูกหนี้รายตัว", "warning")
        return redirect(url_for("advance_payment.tickets_view", filter="pending_debt"))
    try:
        rows = _receivables_report_rows(
            _receivables_export_tickets(target_date), individual=True, target_date=target_date,
        )
        workbook = generate_individual_debtors_xls(rows, report_date=target_date)
        response = send_file(
            BytesIO(workbook), mimetype="application/vnd.ms-excel", as_attachment=True,
            download_name=f"individual_debtors_{target_date.isoformat()}.xls",
        )
        _log_receivables_export("individual_debtors", target_date, rows)
        return response
    except (OSError, LegacyXlsError, ValueError, SQLAlchemyError) as exc:
        db.session.rollback()
        current_app.logger.exception("Could not generate individual debtors report")
        message = "สร้างทะเบียนคุมลูกหนี้เงินยืมรายตัวไม่สำเร็จ"
        flash(message if isinstance(exc, SQLAlchemyError) else f"{message}: {exc}", "danger")
        return redirect(url_for("advance_payment.tickets_view", filter="pending_debt"))


@bp.route("/finance/outstanding-debt-report.xls", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def export_outstanding_debt_report():
    """Download a dated outstanding debtor aging report and log its tickets."""
    target_date = _receivables_export_target_date()
    if target_date is None:
        flash("กรุณาเลือกวันที่สำหรับรายงานยอดลูกหนี้คงค้าง", "warning")
        return redirect(url_for("advance_payment.tickets_view", filter="pending_debt"))
    try:
        rows = _receivables_report_rows(
            _receivables_export_tickets(target_date), individual=True, target_date=target_date,
        )
        workbook = generate_outstanding_debt_xls(rows, report_date=target_date)
        response = send_file(
            BytesIO(workbook), mimetype="application/vnd.ms-excel", as_attachment=True,
            download_name=f"outstanding_debt_{target_date.isoformat()}.xls",
        )
        _log_receivables_export("outstanding_debt", target_date, rows)
        return response
    except (OSError, LegacyXlsError, ValueError, SQLAlchemyError) as exc:
        db.session.rollback()
        current_app.logger.exception("Could not generate outstanding debtor report")
        message = "สร้างรายงานยอดลูกหนี้คงค้างไม่สำเร็จ"
        flash(message if isinstance(exc, SQLAlchemyError) else f"{message}: {exc}", "danger")
        return redirect(url_for("advance_payment.tickets_view", filter="pending_debt"))


@bp.route("/finance/legacy-import", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def legacy_import():
    """Import valid tickets and return only rejected rows for the finance modal."""
    report = None
    filename = None
    error = None
    contract_checks = None
    imported_count = None
    batch_id = None
    error_status = 400
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        error = "กรุณาเลือกไฟล์ .xls"
    elif not uploaded.filename.lower().endswith(".xls"):
        error = "รองรับเฉพาะไฟล์ .xls ของรายงานลูกหนี้เงินยืม"
    else:
        filename = uploaded.filename
        file_bytes = uploaded.read(LEGACY_XLS_MAX_FILE_BYTES + 1)
        try:
            report = parse_legacy_cash_advance_xls(file_bytes)
        except LegacyXlsError as exc:
            current_app.logger.info("Legacy XLS import rejected: %s", exc)
            error = "อ่านไฟล์ไม่ได้ กรุณาตรวจว่าเป็นไฟล์ .xls รายงานลูกหนี้เงินยืมที่ถูกต้อง และมีขนาดไม่เกิน 5 MB"
        if report is not None:
            final_path = None
            try:
                if not _legacy_import_schema_ready():
                    raise ValueError("ยังไม่ได้ปรับฐานข้อมูลสำหรับการนำเข้า กรุณารัน migration บนฐานทดสอบก่อน")
                contract_checks = _legacy_contract_checks(report)
                ready_checks = [check for check in contract_checks if check.ready_after_migration]
                duplicate_checks = [
                    check for check in contract_checks
                    if getattr(check, "duplicate_in_database", False)
                ]
                imported_count = 0
                if ready_checks or duplicate_checks:
                    private_dir = os.path.join(current_app.instance_path, "legacy_cash_advance_sources")
                    os.makedirs(private_dir, exist_ok=True)
                    final_path = os.path.join(private_dir, f"{uuid.uuid4().hex}.xls")
                    with open(final_path, "xb") as source_file:
                        source_file.write(file_bytes)
                    batch = CashAdvanceImportBatch(
                        source_file_path=final_path,
                        uploaded_by_id=current_user.id,
                        uploaded_on=datetime.now(ZoneInfo("Asia/Bangkok")).date(),
                    )
                    db.session.add(batch)
                    db.session.flush()
                    batch_id = batch.id
                    approved_status = _status_id("borrowing_ticket", code="APPROVED")
                    partial_status = _status_id("borrowing_ticket", code="PARTIAL_RETURN")
                    closed_status = _status_id("borrowing_ticket", code="CLOSED")
                    for check in ready_checks:
                        row = check.row
                        db.session.add(BorrowingTicket(
                            number=row.ticket_number.strip(),
                            creator_id=current_user.id,
                            borrower_id=check.borrower_ids[0],
                            status_id=(
                                closed_status if row.opening_balance_amount == 0
                                else partial_status if row.opening_balance_amount < row.borrowed_amount
                                else approved_status
                            ),
                            borrowing_ticket_purpose=row.purpose,
                            required_budget=row.borrowed_amount,
                            opening_balance_amount=row.opening_balance_amount,
                            historical_repaid_amount=row.repaid_amount,
                            historical_pending_amount=row.pending_documents_amount,
                            import_batch_id=batch.id,
                            account_number="",
                            borrowing_ticket_start_date=None,
                            borrowing_ticket_end_date=None,
                            due_date=row.due_date,
                            approved_at=datetime.combine(row.borrow_date, datetime.min.time()),
                            created_at=datetime.utcnow(),
                            aip_ref_no="",
                            aip_ref_date=None,
                            finance_verified=True,
                        ))
                    db.session.commit()
                    imported_count = len(ready_checks)
            except (ValueError, SQLAlchemyError, OSError, LookupError) as exc:
                db.session.rollback()
                if final_path and os.path.isfile(final_path):
                    os.remove(final_path)
                current_app.logger.exception("Legacy cash advance import failed")
                error = str(exc) if isinstance(exc, ValueError) else "บันทึกข้อมูลไม่สำเร็จ กรุณาตรวจเลขที่ยืมและลองอีกครั้ง"
                imported_count = None
                error_status = 500

    if error:
        return jsonify({"error": error}), error_status
    duplicate_numbers = {
        check.row.ticket_number.strip() for check in contract_checks
        if getattr(check, "duplicate_in_database", False)
    }
    duplicate_tickets = {
        ticket.number.strip(): ticket
        for ticket in db.session.query(BorrowingTicket)
        .filter(func.trim(BorrowingTicket.number).in_(duplicate_numbers)).all()
    } if duplicate_numbers else {}
    rejected = []
    for check in contract_checks:
        if check.ready_after_migration:
            continue
        item = {
            "source_row": check.row.source_row,
            "ticket_number": check.row.ticket_number,
            "borrower_name": check.row.borrower_name,
            "reasons": check.reasons,
        }
        existing = duplicate_tickets.get(check.row.ticket_number.strip())
        if existing:
            try:
                item["duplicate"] = {
                    "ticket_id": existing.id,
                    "borrower_name": existing.borrower_name,
                    "current": _snapshot_json(_ticket_receivable_snapshot(existing)),
                    "uploaded": {
                        key: format(_money_decimal(value), ".2f") if value is not None else None
                        for key, value in (
                            ("borrowed", check.row.borrowed_amount),
                            ("repaid", check.row.repaid_amount),
                            ("before_pending", check.row.balance_before_pending),
                            ("pending", check.row.pending_documents_amount),
                            ("remaining", check.row.opening_balance_amount),
                        )
                    },
                }
            except (OSError, LegacyXlsError, ValueError):
                item["reasons"].append("อ่านยอดปัจจุบันของสัญญาเดิมไม่ได้ กรุณาตรวจไฟล์ต้นฉบับ")
        rejected.append(item)
    return jsonify({
        "filename": filename,
        "batch_id": batch_id,
        "found_count": len(report.rows),
        "imported_count": imported_count,
        "rejected": rejected,
    })


@bp.route("/finance/legacy-import/adjust", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def legacy_import_adjust():
    """Overwrite an existing contract's balance using its reviewed upload batch."""
    try:
        batch_id = int(request.form.get("batch_id") or "")
        batch = db.session.get(CashAdvanceImportBatch, batch_id)
        if batch is None or batch.uploaded_by_id != current_user.id:
            raise ValueError("ไม่พบ batch ของไฟล์ที่อัปโหลด กรุณาอัปโหลดไฟล์อีกครั้ง")
        with open(batch.source_file_path, "rb") as source_file:
            file_bytes = source_file.read(LEGACY_XLS_MAX_FILE_BYTES + 1)
        report = parse_legacy_cash_advance_xls(file_bytes)
        if report.report_date is None:
            raise ValueError("อ่านวันที่รายงานจากไฟล์ไม่ได้")
        ticket_id = int(request.form.get("ticket_id") or "")
        source_row = int(request.form.get("source_row") or "")
        number = (request.form.get("ticket_number") or "").strip()
        source = next(
            (row for row in report.rows
             if row.source_row == source_row and row.ticket_number.strip() == number),
            None,
        )
        if source is None:
            raise ValueError("ไม่พบเลขที่ยืมและแถวที่เลือกในไฟล์ที่อัปโหลด")
        ticket = db.session.query(BorrowingTicket).filter(
            BorrowingTicket.id == ticket_id,
            func.trim(BorrowingTicket.number) == number,
        ).with_for_update().first()
        if ticket is None:
            raise ValueError("ไม่พบสัญญาเดิมตามเลขที่ยืม")
        current = _ticket_receivable_snapshot(ticket)
        for key in ("borrowed", "repaid", "pending"):
            if not (request.form.get("expected_" + key) or "").strip():
                raise ValueError("ข้อมูลยอดเดิมไม่ครบ กรุณาอัปโหลดไฟล์อีกครั้ง")
            if _parse_money_input(request.form.get("expected_" + key)) != current[key]:
                db.session.rollback()
                return jsonify({"error": "ยอดสัญญาเดิมเปลี่ยนไปแล้ว กรุณาอัปโหลดไฟล์อีกครั้งเพื่อตรวจยอดล่าสุด"}), 409
        for key in ("borrowed", "repaid", "pending"):
            if not (request.form.get(key) or "").strip():
                raise ValueError("กรุณากรอกยอด F, G และ I ให้ครบ")
        borrowed = _parse_money_input(request.form.get("borrowed"))
        repaid = _parse_money_input(request.form.get("repaid"))
        pending = _parse_money_input(request.form.get("pending"))
        if borrowed <= 0 or repaid < 0 or pending < 0 or repaid + pending > borrowed:
            raise ValueError("ยอดต้องเป็นบวกและเป็นไปตาม F − G − I ≥ 0")
        baseline_repaid = repaid - current["system_settled"]
        baseline_pending = pending - current["system_pending"]
        if baseline_repaid < 0 or baseline_pending < 0:
            raise ValueError("ยอดที่กรอกต่ำกว่ายอดคืนหรือยอดรอเบิกที่บันทึกในระบบแล้ว")
        opening_budget = borrowed - baseline_repaid - baseline_pending
        if opening_budget < current["system_submitted"]:
            raise ValueError("ยอดคงเหลือใหม่ต่ำกว่ารายการส่งใช้ที่บันทึกในระบบแล้ว")
        if (borrowed, repaid, pending) == (current["borrowed"], current["repaid"], current["pending"]):
            db.session.rollback()
            return jsonify({"updated": False, "current": _snapshot_json(current)})

        group_ids = _ticket_group_ids(ticket.id)
        other_ticket_ids = group_ids - {ticket.id}
        if other_ticket_ids:
            before_allocations = (
                _calculate_ticket_group_totals(group_ids, report_stage="settled"),
                _calculate_ticket_group_totals(group_ids, report_stage="documented_or_settled"),
                _calculate_return_form_group_totals(group_ids),
            )

        ticket.required_budget = borrowed
        ticket.historical_repaid_amount = baseline_repaid
        ticket.historical_pending_amount = baseline_pending
        ticket.opening_balance_amount = opening_budget
        ticket.balance_adjustment_batch_id = batch.id
        for linked_ticket_id in group_ids:
            _recalculate_borrowing_ticket_status(
                linked_ticket_id, commit=False, notify=False, recalculate_settlement=False
            )
        _recalculate_borrowing_ticket_settlement(group_ids)
        updated = _ticket_receivable_snapshot(ticket)
        if (updated["borrowed"], updated["repaid"], updated["pending"]) != (borrowed, repaid, pending):
            raise ValueError("ยอดนี้ทำให้การจัดสรรรายการคืนร่วมกับสัญญาอื่นเปลี่ยน กรุณาตรวจสอบรายการคืนก่อน")
        if other_ticket_ids:
            after_allocations = (
                _calculate_ticket_group_totals(group_ids, report_stage="settled"),
                _calculate_ticket_group_totals(group_ids, report_stage="documented_or_settled"),
                _calculate_return_form_group_totals(group_ids),
            )
            if any(
                _money_decimal(before.get("allocated_by_ticket", {}).get(other_id))
                != _money_decimal(after.get("allocated_by_ticket", {}).get(other_id))
                for before, after in zip(before_allocations, after_allocations)
                for other_id in other_ticket_ids
            ):
                raise ValueError("การแก้ยอดนี้จะเปลี่ยนยอดของสัญญาอื่นที่ใช้รายการคืนร่วมกัน กรุณาตรวจสอบก่อน")
        db.session.commit()
        return jsonify({"updated": True, "current": _snapshot_json(updated)})
    except (LegacyXlsError, ValueError, TypeError) as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    except (OSError, SQLAlchemyError):
        db.session.rollback()
        current_app.logger.exception("Could not adjust an existing cash advance contract")
        return jsonify({"error": "ปรับยอดสัญญาไม่สำเร็จ กรุณาลองใหม่"}), 500


@bp.route("/finance/overdue-reminders.pdf", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def export_overdue_reminders():
    """Print one reminder per ticket in the finance overdue list."""
    target_date_text = request.args.get("target_date", "").strip()
    try:
        target_date = date.fromisoformat(target_date_text)
    except ValueError:
        flash("กรุณาเลือกวันที่สำหรับหนังสือเร่งรัด", "warning")
        return redirect(url_for("advance_payment.tickets_view", filter="overdue"))
    excluded = _status_ids("borrowing_ticket", {"CLOSED", "REJECTED", "PENDING", "IN_PROGRESS"})
    tickets = (
        db.session.query(BorrowingTicket)
        .filter(
            BorrowingTicket.approved_at.isnot(None),
            BorrowingTicket.settled_at.is_(None),
            BorrowingTicket.due_date < target_date,
            BorrowingTicket.status_id.notin_(excluded),
        )
        .order_by(BorrowingTicket.due_date.asc(), BorrowingTicket.id.asc())
        .all()
    )
    creator_org = _get_staff_org(current_user)
    header_org = getattr(creator_org, "parent", None) or creator_org
    dean_name = _find_dean_name(header_org)
    header_department_name = getattr(header_org, "name", None)
    header_telephone = (
        getattr(creator_org, "phone_number", None)
        or getattr(header_org, "phone_number", None)
    )
    letters = []
    logged_ticket_ids = []
    try:
        for ticket in tickets:
            remaining = _money_decimal(_calculate_ticket_return_totals(ticket.id)["remaining_amount"])
            if remaining <= 0:
                continue
            letters.append(build_reminder_letter(
                ticket,
                target_date=target_date,
                remaining_amount=remaining,
                dean_name=dean_name,
                header_department_name=header_department_name,
                header_telephone=header_telephone,
            ))
            logged_ticket_ids.append(ticket.id)
        if not letters:
            flash("ไม่มีสัญญาเลยกำหนดที่ยังมียอดต้องส่งใช้", "info")
            return redirect(url_for("advance_payment.tickets_view", filter="overdue"))
        pdf_bytes = generate_overdue_reminders_pdf(letters)
        db.session.add(
            FinanceReportLog(
                report_type="overdue_reminder",
                creator_id=current_user.id,
                target_date=target_date,
                items=[FinanceReportLogItem(ticket_id=ticket_id) for ticket_id in logged_ticket_ids],
            )
        )
        db.session.commit()
    except ValueError as exc:
        current_app.logger.warning("Could not generate overdue reminders: %s", exc)
        flash("สร้างหนังสือเร่งรัดไม่ได้ กรุณาตรวจข้อมูลสัญญาที่เลยกำหนด", "warning")
        return redirect(url_for("advance_payment.tickets_view", filter="overdue"))
    return send_file(
        BytesIO(pdf_bytes), mimetype="application/pdf", as_attachment=True,
        download_name=f"overdue_borrowing_reminders_{target_date.isoformat()}.pdf",
    )


@bp.route("/finance/tickets", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def tickets_view():
    filter_type = request.args.get("filter", "").strip()
    today_date = datetime.now(ZoneInfo("Asia/Bangkok")).date()
    org_options = db.session.query(Org).order_by(Org.name.asc()).all()

    # Query ข้อมูลตั๋วเงินยืมทั้งหมด
    query = db.session.query(BorrowingTicket).order_by(BorrowingTicket.id.desc())
    all_tickets = query.all()
    unsettled_tickets = [
        ticket
        for ticket in all_tickets
        if ticket.approved_at is not None and ticket.settled_at is None
    ]

    ticket_ids = [ticket.id for ticket in all_tickets]
    rejected_followup_ticket_ids = set()
    if ticket_ids:
        rejected_followup_ticket_ids.update(
            ticket_id
            for (ticket_id,) in db.session.query(ReturnDetail.ticket_id)
            .filter(
                ReturnDetail.ticket_id.in_(ticket_ids),
                ReturnDetail.status_id == _status_id("return_detail", code="REJECTED"),
            )
            .all()
            if ticket_id is not None
        )
        rejected_followup_ticket_ids.update(
            ticket_id
            for (ticket_id,) in db.session.query(ParcelReturnDetail.ticket_id)
            .filter(
                ParcelReturnDetail.ticket_id.in_(ticket_ids),
                ParcelReturnDetail.status_id == _status_id("parcel_return", code="REJECTED"),
            )
            .all()
            if ticket_id is not None
        )
        rejected_followup_ticket_ids.update(
            ticket_id
            for (ticket_id,) in db.session.query(FundRequest.borrowing_ticket_id)
            .join(PettyCashClaimDetail, PettyCashClaimDetail.fund_request_id == FundRequest.id)
            .filter(
                FundRequest.borrowing_ticket_id.in_(ticket_ids),
                PettyCashClaimDetail.status_id == _status_id("petty_cash_claim", code="REJECTED"),
            )
            .all()
            if ticket_id is not None
        )

    for ticket in all_tickets:
        ticket.has_rejected_followup = ticket.id in rejected_followup_ticket_ids

    ticket_summary_excluded_statuses = {
        "CLOSED",
        "REJECTED",
        "PENDING",
        "IN_PROGRESS",
    }

    near_due_count = 0
    overdue_count = 0
    remaining_by_ticket = {
        ticket.id: max(_calculate_ticket_return_totals(ticket.id)["remaining_amount"], Decimal("0.00"))
        for ticket in unsettled_tickets
    }
    overdue_preview_tickets = [
        ticket for ticket in unsettled_tickets
        if ticket.due_date and ticket.due_date < today_date
        and ticket.status_id not in _status_ids("borrowing_ticket", ticket_summary_excluded_statuses)
        and remaining_by_ticket.get(ticket.id, Decimal("0.00")) > 0
    ]
    shadow_sum_debt = sum(
        (_money_decimal(ticket.required_budget) for ticket in unsettled_tickets),
        Decimal("0.00"),
    )

    for ticket in all_tickets:
        borrower_user = getattr(ticket, "borrower_user", None)
        ticket_org = _get_staff_org(borrower_user)
        ticket.search_org_id = getattr(ticket_org, "id", None)
        ticket.search_org_name = getattr(ticket_org, "name", None) or getattr(ticket_org, "en_name", None) or ""
        ticket.search_account_name, ticket.search_account_number = _bank_account_search_info(
            getattr(ticket, "bank_account_info", None)
        )
        if not ticket.search_account_number:
            ticket.search_account_number = ticket.account_number or ""
        raw_status_id = ticket.status_id
        if ticket.due_date and remaining_by_ticket.get(ticket.id, Decimal("0.00")) > 0:
            if today_date > ticket.due_date:
                if raw_status_id not in _status_ids("borrowing_ticket", ticket_summary_excluded_statuses):
                    overdue_count += 1
            else:
                days_remaining = (ticket.due_date - today_date).days
                if 0 <= days_remaining <= 15 and raw_status_id not in _status_ids("borrowing_ticket", ticket_summary_excluded_statuses):
                    near_due_count += 1

    # กรองข้อมูลตาม filter ที่ส่งมาจาก Dashboard
    if filter_type == "near_due":
        tickets = [
            t for t in all_tickets
            if t.status_id not in _status_ids_for_record(t, ticket_summary_excluded_statuses)
            and remaining_by_ticket.get(t.id, Decimal("0.00")) > 0
            and t.due_date
            and 0 <= (t.due_date - today_date).days <= 15
        ]
    elif filter_type == "overdue":
        tickets = [
            t for t in all_tickets
            if t.status_id not in _status_ids_for_record(t, ticket_summary_excluded_statuses)
            and remaining_by_ticket.get(t.id, Decimal("0.00")) > 0
            and t.due_date
            and today_date > t.due_date
        ]
    elif filter_type == "pending_debt":
        tickets = unsettled_tickets
    else:
        tickets = all_tickets

    # =========================================================================
    # เพิ่มส่วนนี้: คำนวณวันคงเหลือ / วันเกินกำหนด สำหรับทุก ticket ที่นำไปแสดงผล
    # =========================================================================
    for ticket in tickets:
        ticket.calculated_days_remaining = None
        ticket.calculated_overdue_days = None

        if ticket.due_date:
            if today_date > ticket.due_date:
                ticket.calculated_overdue_days = (today_date - ticket.due_date).days
            else:
                ticket.calculated_days_remaining = (ticket.due_date - today_date).days

    return render_template(
        "tickets_view.html",
        tickets=tickets,
        active_filter=filter_type,
        dashboard_role="Finance",
        near_due_count=near_due_count,
        overdue_count=overdue_count,
        shadow_sum_debt=shadow_sum_debt,
        remaining_by_ticket=remaining_by_ticket,
        overdue_preview_tickets=overdue_preview_tickets,
        org_options=org_options,
        today_date=today_date,
    )

@bp.route("/tickets/<int:ticket_id>/verification")
@module_system_required({ADVANCE_PAYMENT_SYSTEM, FINANCE_SYSTEM})
def verification_view(ticket_id):
    user_role = _current_module_role()
    if _selected_system() not in {ADVANCE_PAYMENT_SYSTEM, FINANCE_SYSTEM}:
        return redirect(url_for("advance_payment.login"))

    borrowing_ticket = (
        db.session.query(BorrowingTicket).filter_by(id=ticket_id).first()
    )
    if borrowing_ticket is None:
        abort(404)

    if _selected_system() == ADVANCE_PAYMENT_SYSTEM:
        is_custodian = bool(_petty_cash_settings_for_custodian(current_user))
        can_manage_as_coordinator = (
            _is_current_coordinator()
            or (
                is_custodian
                and borrowing_ticket.creator_id == _current_user_id()
            )
        )
        if not can_manage_as_coordinator and not _can_submit_return_detail(
            _current_user_id(), borrowing_ticket
        ):
            abort(403)

    can_edit_borrowing_ticket = _can_edit_borrowing_ticket(
        _current_user_id(), borrowing_ticket
    )
    can_delete_borrowing_ticket = _can_delete_borrowing_ticket(
        _current_user_id(), borrowing_ticket
    )
    borrowing_ticket_edit_endpoint = (
        "advance_payment.coordinator_dashboard"
        if _can_use_coordinator_dashboard()
        else "advance_payment.borrower_dashboard"
    )

    edit_return_detail = None
    edit_return_id = request.args.get("edit_return_id", type=int)
    if edit_return_id is not None:
        if _selected_system() != ADVANCE_PAYMENT_SYSTEM:
            abort(403)
        edit_return_detail = db.session.query(ReturnDetail).get(edit_return_id)
        if not edit_return_detail:
            abort(404)
        edit_ticket = _get_borrowing_ticket_by_id(edit_return_detail.ticket_id)
        if ticket_id not in _return_ticket_ids(edit_return_detail):
            abort(404)
        if not _can_edit_return_detail(
            _current_user_id(), edit_return_detail, edit_ticket
        ):
            if edit_return_detail.status_id not in _status_ids_for_record(edit_return_detail, RETURN_DETAIL_EDITABLE_CODES):
                return _validation_error_response(
                    "ไม่สามารถแก้ไขได้ เนื่องจากสถานะเอกสารถูกเปลี่ยนแปลงไปแล้ว"
                )
            abort(403)

    can_submit_return = _can_submit_return(_current_user_id(), borrowing_ticket)
    if can_submit_return or edit_return_detail is not None:
        if edit_return_detail is not None:
            _attach_return_edit_data(borrowing_ticket, edit_return_detail)
        else:
            _attach_return_draft_data(borrowing_ticket, creator_id=_current_user_id())

    ticket_group_ids = _ticket_group_ids(ticket_id)
    linked_return_ids = db.session.query(ReturnDetail.id).filter(
        or_(
            ReturnDetail.ticket_id.in_(ticket_group_ids),
            ReturnDetail.id.in_(
                db.session.query(return_borrowing_ticket_association.c.return_id).filter(
                    return_borrowing_ticket_association.c.ticket_id.in_(ticket_group_ids)
                )
            ),
        )
    )
    return_details = (
        db.session.query(ReturnDetail)
        .filter(ReturnDetail.id.in_(linked_return_ids), ReturnDetail.status_id != _status_id("return_detail", code="DRAFT"))
        .order_by(ReturnDetail.id.desc())
        .all()
    )
    approved_return_query, approved_parcel_query = _approved_ticket_return_queries(ticket_group_ids)
    approved_return_ids = {row.id for row in approved_return_query.all()}
    approved_parcel_ids = {row.id for row in approved_parcel_query.all()}
    approved_return_totals = _calculate_ticket_group_totals(ticket_group_ids)
    return_form_totals = _calculate_return_form_group_totals(
        ticket_group_ids,
        exclude_return_id=edit_return_detail.id if edit_return_detail else None,
    )
    parcel_returns = (
        db.session.query(ParcelReturnDetail)
        .filter(
            ParcelReturnDetail.ticket_id.in_(ticket_group_ids),
            ParcelReturnDetail.status_id != _status_id("parcel_return", code="DRAFT"),
        )
        .order_by(ParcelReturnDetail.id.desc())
        .all()
    )
    for parcel_return in parcel_returns:
        _attach_parcel_return_context(parcel_return)
        parcel_return.can_edit = (
            _selected_system() == ADVANCE_PAYMENT_SYSTEM
            and _can_edit_parcel_return(
                _current_user_id(), parcel_return, borrowing_ticket
            )
        )

    for return_detail in return_details:
        numbered_descriptions = []
        for item in return_detail.receipt_items:
            desc = (item.description or "").strip()
            if desc:
                numbered_descriptions.append(f"{desc}")

        if numbered_descriptions:
            preview_items = numbered_descriptions[:3]
            if len(numbered_descriptions) > 3:
                preview_items.append("...")
            return_detail.description = ", ".join(preview_items)
        else:
            return_detail.description = return_detail.proof_reference or "-"

    borrowing_ticket.parcel_returns = parcel_returns

    group_tickets = db.session.query(BorrowingTicket).filter(
        BorrowingTicket.id.in_(ticket_group_ids)
    ).all()
    ticket_allocation_rows = _ticket_allocation_rows(
        group_tickets,
        approved_return_totals,
    )
    summary = next(
        (row for row in ticket_allocation_rows if row["ticket_id"] == ticket_id),
        {
            "ticket_id": ticket_id,
            "ticket_number": borrowing_ticket.number or f"#{ticket_id}",
            "budget": _ticket_opening_budget(borrowing_ticket),
            "cumulative_total": Decimal("0.00"),
            "remaining_amount": _ticket_opening_budget(borrowing_ticket),
        },
    )
    summary = _with_pending_return_amounts(
        summary,
        return_form_totals.get("allocated_by_ticket", {}).get(ticket_id),
    )
    borrowing_ticket.submitted_return_total = summary["cumulative_total"]
    borrowing_ticket.ticket_remaining = summary["remaining_amount"]
    borrowing_ticket.verification_required_budget = return_form_totals["budget"]
    borrowing_ticket.verification_ticket_ids = sorted(ticket_group_ids)
    return_form_summary = {
        "budget": return_form_totals["budget"],
        "submitted_total": return_form_totals["cumulative_total"],
        "remaining": return_form_totals["remaining_amount"],
    }
    notifications = None

    proof_files = (
        db.session.query(ReturnProofFile)
        .join(ReturnDetail, ReturnDetail.id == ReturnProofFile.return_detail_id)
        .filter(ReturnDetail.id.in_(linked_return_ids))
        .order_by(ReturnProofFile.id.desc())
        .all()
    )
    proof_files_dict = {}
    for proof_file in proof_files:
        proof_files_dict.setdefault(proof_file.return_detail_id, []).append(proof_file)

    borrowing_org_id = db.session.query(StaffPersonalInfo.org_id).join(
        StaffAccount, StaffAccount.personal_id == StaffPersonalInfo.id
    ).filter(StaffAccount.id == borrowing_ticket.borrower_id).scalar()

    display_summary = _legacy_verification_display_summary(summary, borrowing_ticket)

    pdf_approver_signatures, pdf_staff_options = _fnar02_approver_choices(borrowing_ticket)

    return render_template(
        "verification.html",
        borrowing_ticket=borrowing_ticket,
        pdf_approver_signatures=pdf_approver_signatures,
        pdf_staff_options=pdf_staff_options,
        return_details=return_details,
        parcel_returns=parcel_returns,
        approved_return_ids=approved_return_ids,
        approved_parcel_ids=approved_parcel_ids,
        summary=summary,
        display_summary=display_summary,
        group_summary=approved_return_totals,
        ticket_allocation_rows=ticket_allocation_rows,
        notifications=notifications,
        proof_files_dict=proof_files_dict,
        today=datetime.now().date(),
        can_edit_borrowing_ticket=can_edit_borrowing_ticket,
        can_delete_borrowing_ticket=can_delete_borrowing_ticket,
        borrowing_ticket_edit_endpoint=borrowing_ticket_edit_endpoint,
        can_submit_return=can_submit_return,
        return_edit_detail=edit_return_detail,
        return_edit_is_cash=(
            _return_detail_is_cash(edit_return_detail)
            if edit_return_detail else False
        ),
        return_form_summary=return_form_summary,
        return_form_action=(
            url_for("advance_payment.coordinator_ticket_returns")
            if _is_current_coordinator()
            else url_for("advance_payment.submit_return_details")
        ),
        return_linkable_tickets=(
            db.session.query(BorrowingTicket)
            .join(StaffAccount, StaffAccount.id == BorrowingTicket.borrower_id)
            .join(StaffPersonalInfo, StaffPersonalInfo.id == StaffAccount.personal_id)
            .filter(
                StaffPersonalInfo.org_id == borrowing_org_id,
                BorrowingTicket.status_id.in_(_status_ids("borrowing_ticket", ["APPROVED", "PARTIAL_RETURN"])),
                BorrowingTicket.id != ticket_id,
            )
            .order_by(BorrowingTicket.id.asc())
            .all()
        ),
        pdf_reference_options=_pdf_reference_options(),
        pdf_fiscal_year_default=convert_to_fiscal_year(datetime.now().date()),
        circular_return_reference_document=_get_circular_return_reference_document(),
    )

def _create_parcel_return_record(
    *,
    ticket_id=None,
    ticket_ids=None,
    fund_request_id=None,
    amount,
    items_description,
    sent_date,
    parcel_type=None,
    status_id=None,
    reuse_draft=False,
):
    if parcel_type not in (None, *PARCEL_RETURN_TYPE_LABELS):
        raise ValueError("ประเภทการคืนพัสดุไม่ถูกต้อง")
    has_fund_request_parent = fund_request_id is not None
    if ticket_id is not None and has_fund_request_parent:
        raise ValueError(
            "รายการส่งคืนพัสดุต้องผูกกับสัญญาเงินยืมหรือใบเบิกเงินสดย่อยเพียงหนึ่งรายการ"
        )
    if has_fund_request_parent and ticket_ids:
        raise ValueError("รายการส่งคืนพัสดุของเงินสดย่อยต้องไม่เชื่อมสัญญาเงินยืม")
    if has_fund_request_parent:
        fund_request = db.session.get(FundRequest, fund_request_id)
        if fund_request is None:
            raise ValueError("ไม่พบคำขอเบิกเงินสดย่อยที่เลือก")
        if _fund_request_is_borrowing_passthrough(fund_request):
            raise ValueError(_borrowing_passthrough_validation_message())
    status_id = status_id if status_id is not None else _status_id("parcel_return")
    parcel_return = None
    if (ticket_id is not None or fund_request_id is not None) and (status_id == _status_id("parcel_return", code="DRAFT") or reuse_draft):
        draft_query = db.session.query(ParcelReturnDetail).filter_by(
            ticket_id=ticket_id,
            fund_request_id=fund_request_id,
            status_id=_status_id("parcel_return", code="DRAFT"),
        )
        draft_query = draft_query.filter(
            ParcelReturnDetail.type.is_(None)
            if parcel_type is None else ParcelReturnDetail.type.isnot(None)
        )
        parcel_return = draft_query.order_by(ParcelReturnDetail.id.desc()).first()
    if parcel_return is None:
        parcel_return = ParcelReturnDetail(
            ticket_id=ticket_id,
            fund_request_id=fund_request_id,
            status_id=status_id,
            created_at=datetime.now(),
        )
        db.session.add(parcel_return)
    parcel_return.amount_spent = amount
    parcel_return.items_description = items_description
    parcel_return.sent_date = sent_date
    parcel_return.type = parcel_type
    parcel_return.status_id = status_id
    db.session.flush()
    linked_ticket_ids = set(ticket_ids or [])
    if ticket_id is not None:
        linked_ticket_ids.add(ticket_id)
    if linked_ticket_ids:
        db.session.execute(
            parcel_borrowing_ticket_association.delete().where(
                parcel_borrowing_ticket_association.c.parcel_return_id == parcel_return.id
            )
        )
        db.session.execute(
            parcel_borrowing_ticket_association.insert(),
            [{"parcel_return_id": parcel_return.id, "ticket_id": linked_id} for linked_id in sorted(linked_ticket_ids)],
        )
    if status_id == _status_id("parcel_return", code="DRAFT"):
        return parcel_return
    db.session.commit()
    _send_notification_email(parcel_return, object_type="parcel_return")
    for linked_ticket_id in linked_ticket_ids:
        _recalculate_borrowing_ticket_status(linked_ticket_id)
    if fund_request_id:
        _recalculate_fund_request_submission_status(fund_request_id)
    return parcel_return


def _recalculate_fund_request_submission_status(fund_request_id):
    fund_request = db.session.query(FundRequest).get(fund_request_id)
    if not fund_request:
        return None

    if db.session.query(PettyCashClaimDetail.id).filter_by(
        excess_return_fund_request_id=fund_request_id
    ).first():
        fund_request.status_id = _status_id_for_record(fund_request, "SETTLED")
        db.session.commit()
        return fund_request.status_id

    if fund_request.status_id not in _status_ids("fund_request", {
        "WITHDRAWN",
        "CLAIMS_SUBMITTED",
        "SETTLED",
    }):
        return fund_request.status_id

    claims = (
        db.session.query(PettyCashClaimDetail)
        .filter(
            PettyCashClaimDetail.fund_request_id == fund_request_id,
            PettyCashClaimDetail.status_id.notin_(_status_ids("petty_cash_claim", {"DRAFT", "REJECTED"})),
        )
        .all()
    )

    # Claim items are the source of truth for the amount. Older cat_6 claims
    # may already have their amount copied into total_amount, so adding the
    # cat_6 item on top of total_amount would count the return twice.
    claim_total = Decimal("0.00")
    transferred_claim_total = Decimal("0.00")
    for claim in claims:
        claim_items = list(claim.items or [])
        claim_status_id = claim.status_id
        is_cash_return_only = (
            claim_items
            and all(int(item.category_type or 0) == 6 for item in claim_items)
            and sum((_money_decimal(item.amount) for item in claim_items), Decimal("0.00")) > 0
        )
        if (
            is_cash_return_only
            and claim_status_id not in _status_ids("petty_cash_claim", {
                "CASH_RETURNED",
                CASH_TRANSFER_CODE,
                "SETTLED",
                "REJECTED",
            })
        ):
            # Older cat_6 claims were saved as รอตรวจสอบ even though they do
            # not require a finance review. Normalize them when the linked
            # FundRequest is recalculated.
            claim.status_id = _status_id_for_record(claim, "CASH_RETURNED")
            if not claim.transferred_at:
                claim.transferred_at = max(
                    (
                        item.receipt_date
                        for item in claim_items
                        if item.receipt_date
                    ),
                    default=None,
                )
        if (
            is_cash_return_only
            and claim_status_id != _status_id("petty_cash_claim", code="REJECTED")
            and not claim.approved_at
        ):
            # Category 6 is an immediate cash return and has no finance-review
            # step, so its submission time is also its approval time.
            claim.approved_at = claim.created_at or datetime.now()
        if claim_items:
            claim_amount = sum(
                (_money_decimal(item.amount) for item in claim_items),
                Decimal("0.00"),
            )
        else:
            # Keep compatibility with old claims that have no item rows.
            claim_amount = _money_decimal(claim.total_amount)
        claim_total += claim_amount
        if claim.transferred_at is not None:
            transferred_claim_total += claim_amount

    parcel_returns = (
        db.session.query(ParcelReturnDetail)
        .filter(
            ParcelReturnDetail.fund_request_id == fund_request_id,
            ParcelReturnDetail.approved_at.isnot(None),
            ParcelReturnDetail.status_id != _status_id("parcel_return", code="REJECTED"),
        )
        .all()
    )
    parcel_total = sum(
        (_money_decimal(parcel.amount_spent) for parcel in parcel_returns),
        Decimal("0.00"),
    )
    transferred_parcel_total = sum(
        (
            _money_decimal(parcel.amount_spent)
            for parcel in parcel_returns
            if parcel.transferred_at is not None
        ),
        Decimal("0.00"),
    )

    combined_total = claim_total + parcel_total
    transferred_total = transferred_claim_total + transferred_parcel_total
    target_total = _money_decimal(fund_request.amount)

    if combined_total >= target_total and target_total > 0:
        next_status = (
            "SETTLED"
            if transferred_total >= target_total
            else "CLAIMS_SUBMITTED"
        )
        fund_request.status_id = _status_id_for_record(fund_request, next_status)
    else:
        fund_request.status_id = _status_id_for_record(fund_request, "WITHDRAWN")

    db.session.commit()
    return fund_request.status_id


@bp.route("/borrower/tickets/<int:ticket_id>/parcel-return", methods=["POST"])
@module_system_required(ADVANCE_PAYMENT_SYSTEM)
def submit_parcel_return(ticket_id):
    borrowing_ticket = db.session.query(BorrowingTicket).filter_by(id=ticket_id).first()
    if borrowing_ticket is None:
        abort(404)
    if not _can_submit_return_detail(_current_user_id(), borrowing_ticket):
        abort(403)

    amount = request.form.get("amount", "0").replace(",", "")
    items_description = request.form.get("items_description", "").strip()
    sent_date_str = request.form.get("sent_date")
    unexpected_fund_request_id = (
        request.form.get("fund_request_id")
        or request.args.get("fund_request_id")
        or ""
    ).strip()
    if unexpected_fund_request_id:
        return _validation_error_response(
            "รายการส่งคืนจากสัญญาเงินยืมไม่สามารถผูกใบเบิกเงินสดย่อยพร้อมกันได้"
        )

    if not items_description or not sent_date_str:
        return _validation_redirect_response(
            "กรุณากรอกรายละเอียดรายการและวันที่ส่งให้ครบถ้วน",
            url_for("advance_payment.borrower_dashboard"),
        )

    try:
        parsed_amount = _parse_money_input(amount)
    except (TypeError, ValueError):
        return _validation_redirect_response(
            "กรุณาระบุจำนวนเงินให้ถูกต้อง",
            url_for(_dashboard_endpoint_for_role(_current_module_role())),
        )

    ticket_totals = _calculate_ticket_submission_totals_with_parcel(ticket_id)
    projected_ticket_total = ticket_totals["cumulative_total"] + parsed_amount
    if _is_over_limit(projected_ticket_total, ticket_totals["budget"]):
        return _redirect_with_limit_popup(
            url_for(_dashboard_endpoint_for_role(_current_module_role())),
            (
                "ยอดรวมเอกสารส่งใช้เงินยืมและส่งคืนพัสดุจะเป็น "
                f"{_format_currency_amount(projected_ticket_total)} บาท "
                f"ซึ่งเกินวงเงิน {_format_currency_amount(ticket_totals['budget'])} บาท"
            ),
        )

    sent_date = parse_date(sent_date_str)

    try:
        _create_parcel_return_record(
            ticket_id=ticket_id,
            amount=parsed_amount,
            items_description=items_description,
            sent_date=sent_date,
            status_id=_status_id("parcel_return", code="PENDING"),
        )
    except ValueError as error:
        db.session.rollback()
        return _validation_error_response(str(error))
    except IntegrityError:
        db.session.rollback()
        return _validation_error_response(
            "ไม่สามารถบันทึกรายละเอียดการส่งคืนได้ เนื่องจากข้อมูลไม่สอดคล้องกับข้อมูลในระบบ"
        )

    flash("บันทึกข้อมูลการส่งคืนฝ่ายพัสดุเรียบร้อยแล้ว")
    return verification_view(ticket_id)


@bp.route("/staff/fund-request/<int:fund_request_id>/parcel-return", methods=["GET", "POST"], endpoint="submit_fund_request_parcel_return")
@module_system_required(PETTY_CASH_SYSTEM)
def submit_fund_request_parcel_return(fund_request_id):
    fund_request = db.session.query(FundRequest).filter_by(id=fund_request_id).first()
    if fund_request is None:
        return _validation_redirect_response(
            "ไม่พบคำขอที่เลือก",
            url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
        )
    if _fund_request_is_borrowing_passthrough(fund_request):
        if request.method == "GET":
            flash(_borrowing_passthrough_validation_message(), "warning")
            return redirect(url_for("advance_payment.staff_fund_request_history"))
        return _validation_error_response(
            _borrowing_passthrough_validation_message()
        )
    if request.method == "GET":
        return redirect(url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id))

    setting = _resolve_petty_cash_setting(current_user)
    accessible_request = _fund_request_setting_filter(
        db.session.query(FundRequest).filter(FundRequest.id == fund_request.id),
        setting,
    ).first()
    if accessible_request is None:
        abort(403)
    if (
        fund_request.status_id != _status_id_for_record(fund_request, "WITHDRAWN")
        or not fund_request.request_date
    ):
        return _validation_error_response(
            "ไม่สามารถส่งคืนพัสดุจากรายการที่ยังไม่ได้รับอนุมัติ"
        )

    amount = request.form.get("amount", "0").replace(",", "")
    items_description = request.form.get("items_description", "").strip()
    sent_date_str = request.form.get("sent_date")

    if not items_description or not sent_date_str:
        return _validation_redirect_response(
            "กรุณากรอกรายละเอียดรายการและวันที่ส่งให้ครบถ้วน",
            url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
        )

    try:
        parsed_amount = _parse_money_input(amount)
    except (TypeError, ValueError):
        return _validation_redirect_response(
            "กรุณาระบุจำนวนเงินให้ถูกต้อง",
            url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
        )

    ticket_id = getattr(fund_request, "borrowing_ticket_id", None)
    if ticket_id:
        ticket_totals = _calculate_ticket_submission_totals_with_parcel(ticket_id)
        projected_ticket_total = ticket_totals["cumulative_total"] + parsed_amount
        if _is_over_limit(projected_ticket_total, ticket_totals["budget"]):
            return _redirect_with_limit_popup(
                url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
                (
                    "ยอดรวมเอกสารส่งใช้เงินยืมและส่งคืนพัสดุจะเป็น "
                    f"{_format_currency_amount(projected_ticket_total)} บาท "
                    f"ซึ่งเกินวงเงิน {_format_currency_amount(ticket_totals['budget'])} บาท"
                ),
            )

    fund_totals = _calculate_fund_request_totals(fund_request_id)
    projected_fund_total = fund_totals["cumulative_total"] + parsed_amount
    if _is_over_limit(projected_fund_total, fund_totals["request_amount"]):
        return _redirect_with_limit_popup(
            url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
            (
                "ยอดรวมใบเบิกเงินสดย่อยและส่งคืนพัสดุจะเป็น "
                f"{_format_currency_amount(projected_fund_total)} บาท "
                f"ซึ่งเกินยอดขอเบิก {_format_currency_amount(fund_totals['request_amount'])} บาท"
            ),
        )

    sent_date = parse_date(sent_date_str)

    _create_parcel_return_record(
        fund_request_id=fund_request.id,
        amount=parsed_amount,
        items_description=items_description,
        sent_date=sent_date,
        status_id=_status_id("parcel_return", code="PENDING"),
    )

    flash("บันทึกข้อมูลการส่งคืนฝ่ายพัสดุเรียบร้อยแล้ว")
    return submit_petty_cash_claim(
        _render_after_post=True,
        _forced_fund_request_id=fund_request_id,
    )


@bp.route("/coordinator/parcel-returns/<int:parcel_return_id>/edit", methods=["POST"], endpoint="coordinator_parcel_return_edit")
@module_system_required(ADVANCE_PAYMENT_SYSTEM)
def update_parcel_return(parcel_return_id):
    parcel_return = db.session.query(ParcelReturnDetail).get(parcel_return_id)
    if not parcel_return:
        abort(404)

    borrowing_ticket = db.session.query(BorrowingTicket).get(parcel_return.ticket_id)
    if not borrowing_ticket:
        abort(404)

    current_status_id = parcel_return.status_id
    if not _can_edit_parcel_return(
        _current_user_id(), parcel_return, borrowing_ticket
    ):
        if current_status_id not in _status_ids("parcel_return", {"PENDING", "REJECTED"}):
            return _validation_error_response(
                "สามารถแก้ไขรายการส่งคืนพัสดุได้เฉพาะก่อนฝ่ายการเงินตรวจสอบ หรือหลังถูกปฏิเสธเท่านั้น"
            )
        abort(403)

    amount = request.form.get("amount", "0").replace(",", "")
    items_description = request.form.get("items_description", "").strip()
    sent_date_str = request.form.get("sent_date")

    if not items_description or not sent_date_str:
        return _validation_error_response("กรุณากรอกรายละเอียดรายการและวันที่ส่งให้ครบถ้วน")

    try:
        parsed_amount = _parse_money_input(amount)
    except (TypeError, ValueError):
        return _validation_error_response("กรุณาระบุจำนวนเงินให้ถูกต้อง")

    ticket_totals = _calculate_ticket_submission_totals_with_parcel(
        parcel_return.ticket_id,
        exclude_parcel_return_id=parcel_return.id,
    )
    projected_ticket_total = ticket_totals["cumulative_total"] + parsed_amount
    if _is_over_limit(projected_ticket_total, ticket_totals["budget"]):
        return _redirect_with_limit_popup(
            url_for(_parcel_return_history_fallback(parcel_return)),
            (
                "ยอดรวมเอกสารส่งใช้เงินยืมและส่งคืนพัสดุจะเป็น "
                f"{_format_currency_amount(projected_ticket_total)} บาท "
                f"ซึ่งเกินวงเงิน {_format_currency_amount(ticket_totals['budget'])} บาท"
            ),
        )

    if parcel_return.fund_request_id:
        fund_totals = _calculate_fund_request_totals(parcel_return.fund_request_id, exclude_parcel_return_id=parcel_return.id)
        projected_fund_total = fund_totals["cumulative_total"] + parsed_amount
        if _is_over_limit(projected_fund_total, fund_totals["request_amount"]):
            return _redirect_with_limit_popup(
                url_for(_parcel_return_history_fallback(parcel_return)),
                (
                    "ยอดรวมใบเบิกเงินสดย่อยและส่งคืนพัสดุจะเป็น "
                    f"{_format_currency_amount(projected_fund_total)} บาท "
                    f"ซึ่งเกินยอดขอเบิก {_format_currency_amount(fund_totals['request_amount'])} บาท"
                ),
            )

    parcel_return.amount_spent = parsed_amount
    parcel_return.items_description = items_description
    parcel_return.sent_date = parse_date(sent_date_str)
    parcel_return.status_id = _status_id_for_record(parcel_return, "PENDING")
    parcel_return.approved_at = None
    parcel_return.settled_at = None
    db.session.commit()
    _send_notification_email(parcel_return, object_type="parcel_return")
    if parcel_return.fund_request_id:
        _recalculate_fund_request_submission_status(parcel_return.fund_request_id)

    _recalculate_borrowing_ticket_status(parcel_return.ticket_id)

    flash("แก้ไขรายการส่งคืนพัสดุเรียบร้อยแล้ว", "success")
    return verification_view(parcel_return.ticket_id)

@bp.route("/finance/parcel-returns/<int:parcel_return_id>/proofed", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def mark_parcel_proofed(parcel_return_id):
    parcel_return = _get_finance_visible_parcel_return(parcel_return_id)

    current_status_id = parcel_return.status_id
    if current_status_id in _status_ids("parcel_return", {
        PARCEL_RETURN_CONFIRMED_CODE,
        "DOCUMENT_RECEIVED",
        CASH_TRANSFER_CODE,
        "CLOSING",
        "SETTLED",
    }):
        return _validation_error_response("รายการนี้ผ่านขั้นตอนตรวจสอบแล้ว")

    if current_status_id not in _status_ids("parcel_return", {"PENDING", "IN_PROGRESS"}):
        return _validation_error_response("ต้องอยู่ในสถานะรอตรวจสอบก่อนจึงจะยืนยันการมีอยู่ของเอกสารพัสดุได้")

    parcel_return.status_id = _status_id_for_record(parcel_return, _parcel_return_status_after_review(parcel_return))
    parcel_return.approved_at = datetime.now()
    parcel_return.settled_at = None
    db.session.commit()
    _send_notification_email(parcel_return, object_type="parcel_return")
    if parcel_return.fund_request_id:
        _recalculate_fund_request_submission_status(parcel_return.fund_request_id)

    _recalculate_borrowing_ticket_status(parcel_return.ticket_id)
    flash(
        "ยืนยันการตรวจสอบรายการเรียบร้อยแล้ว"
        if _parcel_return_uses_confirmation_status(parcel_return)
        else "ยืนยันการมีอยู่ของเอกสารส่งคืนพัสดุเรียบร้อยแล้ว",
        "success",
    )
    if parcel_return.ticket_id:
        return verification_view(parcel_return.ticket_id)
    return submit_petty_cash_claim(
        _render_after_post=True,
        _forced_fund_request_id=parcel_return.fund_request_id,
    )


@bp.route("/finance/parcel-returns/<int:parcel_return_id>/received", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def mark_parcel_received(parcel_return_id):
    parcel_return = _get_finance_visible_parcel_return(parcel_return_id)

    if _parcel_return_uses_confirmation_status(parcel_return):
        return _validation_error_response(
            "รายการ ว-119/ว-5763 ใช้สถานะยืนยันการตรวจสอบและไม่มีขั้นตอนได้รับเอกสารแล้ว"
        )

    current_status_id = parcel_return.status_id
    if current_status_id not in _status_ids("parcel_return", {"IN_PROCESS", "IN_PROGRESS"}):
        return _validation_error_response("ต้องยืนยันการมีอยู่ของเอกสารส่งคืนพัสดุก่อนรับเอกสารจริง")

    parcel_return.status_id = _status_id_for_record(parcel_return, "DOCUMENT_RECEIVED")
    if parcel_return.fund_request_id:
        _recalculate_fund_request_submission_status(parcel_return.fund_request_id)

    db.session.commit()
    _send_notification_email(parcel_return, object_type="parcel_return")
    _recalculate_borrowing_ticket_status(parcel_return.ticket_id)

    flash("เปลี่ยนสถานะพัสดุเป็น 'ได้รับเอกสารแล้ว' เรียบร้อย")
    if parcel_return.ticket_id:
        return verification_view(parcel_return.ticket_id)
    return submit_petty_cash_claim(
        _render_after_post=True,
        _forced_fund_request_id=parcel_return.fund_request_id,
    )


@bp.route("/finance/parcel-returns/<int:parcel_return_id>/transfer", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def mark_parcel_return_transferred(parcel_return_id):
    """Record the petty-cash transfer for a parcel return tied to a fund request."""
    parcel_return = _get_finance_visible_parcel_return(parcel_return_id)

    if not parcel_return.fund_request_id:
        return _validation_error_response(
            "รายการส่งคืนพัสดุนี้ไม่ได้ผูกกับคำขอเงินสดย่อย จึงไม่ต้องบันทึกการโอนเงินสดย่อย"
        )

    required_status = _parcel_return_status_before_cash_transfer(parcel_return)
    if parcel_return.status_id != _status_id_for_record(parcel_return, required_status):
        return _validation_error_response(
            f"ต้องอยู่ในสถานะ{_status_name('parcel_return', required_status)}ก่อนจึงจะบันทึกการโอนเงินสดย่อยได้"
        )

    transferred_date_str = (request.form.get("transferred_at") or "").strip()
    if not transferred_date_str:
        return _validation_error_response("กรุณาระบุวันที่โอนเงินสดย่อย")

    try:
        transferred_at = parse_date(transferred_date_str)
    except (TypeError, ValueError):
        return _validation_error_response("กรุณาระบุวันที่โอนเงินสดย่อยให้ถูกต้อง")

    parcel_return.status_id = _status_id_for_record(parcel_return, CASH_TRANSFER_CODE)
    parcel_return.transferred_at = transferred_at
    _recalculate_fund_request_submission_status(parcel_return.fund_request_id)
    db.session.commit()
    _send_notification_email(parcel_return, object_type="parcel_return")
    flash("เปลี่ยนสถานะเป็น 'โอนเงินสดย่อยสำเร็จ' และบันทึกวันที่เรียบร้อยแล้ว", "success")
    if parcel_return.ticket_id:
        return verification_view(parcel_return.ticket_id)
    return submit_petty_cash_claim(
        _render_after_post=True,
        _forced_fund_request_id=parcel_return.fund_request_id,
    )


@bp.route("/finance/parcel-returns/<int:parcel_return_id>/reject", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def reject_parcel_return(parcel_return_id):
    parcel_return = _get_finance_visible_parcel_return(parcel_return_id)

    current_status_id = parcel_return.status_id
    if current_status_id in _status_ids("parcel_return", {
        "DOCUMENT_RECEIVED",
        CASH_TRANSFER_CODE,
        "CLOSING",
    }):
        return _validation_error_response("ไม่สามารถปฏิเสธรายการที่รับเอกสารแล้วหรือปิดรายการแล้วได้")

    new_comment = request.form.get("rejection_comment", "").strip()
    if not new_comment:
        return _validation_error_response("กรุณาระบุเหตุผลที่ปฏิเสธรายการ")

    staff = current_user
    user_name = staff.name if staff else "ไม่ระบุชื่อ"
    parcel_return.rejection_comment = _append_rejection_comment(
        parcel_return.rejection_comment,
        new_comment,
        "ผู้ปฏิเสธ",
        user_name,
    )

    parcel_return.status_id = _status_id_for_record(parcel_return, "REJECTED")
    parcel_return.approved_at = None
    parcel_return.settled_at = None
    db.session.commit()
    _send_notification_email(parcel_return, object_type="parcel_return")
    if parcel_return.fund_request_id:
        _recalculate_fund_request_submission_status(parcel_return.fund_request_id)

    _recalculate_borrowing_ticket_status(parcel_return.ticket_id)
    flash("ปฏิเสธรายการส่งคืนพัสดุเรียบร้อยแล้ว", "success")
    if parcel_return.ticket_id:
        return verification_view(parcel_return.ticket_id)
    return submit_petty_cash_claim(
        _render_after_post=True,
        _forced_fund_request_id=parcel_return.fund_request_id,
    )

@bp.route("/api/documents/suggest", methods=["GET"])
@flask_login_required
def suggest_documents():
    q = request.args.get("q", "").strip()
    # เปิดช่องค้นหาโดยไม่พิมพ์อะไร ให้แสดงเอกสารทั้งหมดก่อน
    # ส่วนการค้นหาด้วยข้อความยังจำกัดผลลัพธ์ไว้เพื่อไม่ให้รายการยาวเกินไป
    docs = _list_cash_mng_documents(search_query=q, limit=20 if q else None)
    return jsonify([
        {
            "id": doc["file_id"] or doc["id"],
            "title": doc["title"],
            "document_type": doc["document_type"],
            "note": doc["note"],
            "summary": doc["summary"],
            "tags": doc["tags"],
            "file_path": doc["download_url"],
            "download_url": doc["download_url"],
            "url": doc["view_url"],
            "status": doc["status"],
        }
        for doc in docs
    ])

@bp.route("/coordinator/tickets/returns", methods=["POST"], endpoint="coordinator_ticket_returns")
@bp.route("/borrower/tickets/returns", methods=["POST"], endpoint="borrower_ticket_returns")
@bp.route("/coordinator/tickets/returns", methods=["POST"], endpoint="submit_return_details")
@module_system_required(ADVANCE_PAYMENT_SYSTEM)
def submit_return_details():
    ticket_id = request.form.get("ticket_id") or request.args.get("ticket_id")
    if not ticket_id:
        return _validation_error_response("กรุณาระบุเอกสารสัญญาเงินยืมที่ต้องการส่งหลักฐาน")

    try:
        ticket_id = int(ticket_id)
    except (TypeError, ValueError):
        return _validation_error_response("เอกสารสัญญาเงินยืมไม่ถูกต้อง")

    requested_ticket_ids = request.form.getlist("ticket_ids[]") or request.form.getlist("ticket_ids")
    selected_ticket_ids = {ticket_id}
    for raw_id in requested_ticket_ids:
        try:
            selected_ticket_ids.add(int(raw_id))
        except (TypeError, ValueError):
            return _validation_error_response("พบเอกสารสัญญาเงินยืมที่ไม่ถูกต้อง")
    if len(selected_ticket_ids) > MAX_RETURN_LINKED_TICKETS:
        return _validation_error_response("สามารถเลือกคืนพร้อมกันได้ไม่เกิน 2 สัญญา")

    borrowing_ticket = db.session.query(BorrowingTicket).filter_by(id=ticket_id).first()
    if borrowing_ticket is None:
        abort(404)

    edit_return_id = request.form.get("edit_return_id", type=int)
    edit_return_detail = None
    if edit_return_id is not None:
        edit_return_detail = db.session.query(ReturnDetail).get(edit_return_id)
        if not edit_return_detail:
            abort(404)
        edit_ticket = _get_borrowing_ticket_by_id(edit_return_detail.ticket_id)
        if ticket_id not in _return_ticket_ids(edit_return_detail):
            abort(404)
        if not _can_edit_return_detail(
            _current_user_id(), edit_return_detail, edit_ticket
        ):
            if edit_return_detail.status_id not in _status_ids_for_record(edit_return_detail, RETURN_DETAIL_EDITABLE_CODES):
                return _validation_error_response(
                    "ไม่สามารถแก้ไขได้ เนื่องจากสถานะเอกสารถูกเปลี่ยนแปลงไปแล้ว"
                )
            abort(403)
        selected_ticket_ids.update(_return_ticket_ids(edit_return_detail))
        if len(selected_ticket_ids) > MAX_RETURN_LINKED_TICKETS:
            return _validation_error_response("สามารถเลือกคืนพร้อมกันได้ไม่เกิน 2 สัญญา")

    selected_tickets = db.session.query(BorrowingTicket).filter(
        BorrowingTicket.id.in_(selected_ticket_ids)
    ).all()
    if len(selected_tickets) != len(selected_ticket_ids):
        return _validation_error_response("ไม่พบเอกสารสัญญาเงินยืมที่เลือก")
    borrowing_org_id = db.session.query(StaffPersonalInfo.org_id).join(
        StaffAccount, StaffAccount.personal_id == StaffPersonalInfo.id
    ).filter(StaffAccount.id == borrowing_ticket.borrower_id).scalar()
    selected_org_ids = {
        org_id
        for (org_id,) in db.session.query(StaffPersonalInfo.org_id).join(
            StaffAccount, StaffAccount.personal_id == StaffPersonalInfo.id
        ).filter(
            StaffAccount.id.in_([ticket.borrower_id for ticket in selected_tickets])
        ).all()
    }
    if not borrowing_org_id or selected_org_ids != {borrowing_org_id}:
        return _validation_error_response("สามารถรวมได้เฉพาะสัญญาเงินยืมของบุคลากรในหน่วยงานเดียวกัน")
    allowed_statuses = {"APPROVED", "PARTIAL_RETURN"}
    if not edit_return_detail and any(ticket.status_id in _status_ids_for_record(ticket, {"CLOSED", "REJECTED"}) for ticket in selected_tickets):
        return _validation_error_response("ไม่สามารถเชื่อมกับสัญญาเงินยืมที่ปิดยอดหรือถูกปฏิเสธได้")
    if not edit_return_detail and any(ticket.id != ticket_id and ticket.status_id not in _status_ids_for_record(ticket, allowed_statuses) for ticket in selected_tickets):
        return _validation_error_response("สัญญาเงินยืมที่เชื่อมโยงต้องอยู่ในสถานะที่พร้อมส่งคืน")

    current_user_id = _current_user_id()
    if edit_return_detail is None and not _can_submit_return(current_user_id, borrowing_ticket):
        abort(403)

    action = request.form.get("action", "submit")
    is_draft = action == "draft" and edit_return_detail is None

    parcel_amount_raw = (request.form.get("amount") or "").replace(",", "").strip()
    parcel_items_description = (request.form.get("items_description") or "").strip()
    parcel_sent_date_raw = (request.form.get("sent_date") or "").strip()
    has_parcel_data = any((parcel_amount_raw, parcel_items_description, parcel_sent_date_raw))
    parcel_amount = None
    parcel_sent_date = None

    if has_parcel_data:
        if not parcel_amount_raw or not parcel_items_description or not parcel_sent_date_raw:
            return _validation_error_response("กรุณากรอกข้อมูลส่งคืนฝ่ายพัสดุให้ครบถ้วน")
        try:
            parcel_amount = _parse_money_input(parcel_amount_raw)
            parcel_sent_date = parse_date(parcel_sent_date_raw)
            if parcel_amount < 0:
                raise ValueError
        except (TypeError, ValueError):
            return _validation_error_response("กรุณาระบุข้อมูลส่งคืนฝ่ายพัสดุให้ถูกต้อง")

    circular_types_raw = request.form.getlist("circular_type")
    circular_amount_raw = (request.form.get("circular_amount") or "").replace(",", "").strip()
    circular_items_description = (request.form.get("circular_items_description") or "").strip()
    circular_sent_date_raw = (request.form.get("circular_sent_date") or "").strip()
    has_circular_data = bool(circular_types_raw) or any(
        (circular_amount_raw, circular_items_description, circular_sent_date_raw)
    )
    circular_type = None
    circular_amount = None
    circular_sent_date = None

    if has_circular_data:
        if len(circular_types_raw) != 1:
            return _validation_error_response("กรุณาเลือกประเภท ว-119 หรือ ว-5763 เพียงหนึ่งประเภท")
        try:
            circular_type = int(circular_types_raw[0])
        except (TypeError, ValueError):
            circular_type = None
        if circular_type not in PARCEL_RETURN_TYPE_LABELS:
            return _validation_error_response("ประเภท ว-119 / ว-5763 ไม่ถูกต้อง")
        if not circular_amount_raw or not circular_items_description or not circular_sent_date_raw:
            return _validation_error_response("กรุณากรอกข้อมูลยอดการคืนที่ส่ง ว-119 / ว-5763 ให้ครบถ้วน")
        try:
            circular_amount = _parse_money_input(circular_amount_raw)
            circular_sent_date = parse_date(circular_sent_date_raw)
            if circular_amount < 0:
                raise ValueError
        except (TypeError, ValueError):
            return _validation_error_response("กรุณาระบุข้อมูลยอดการคืนที่ส่ง ว-119 / ว-5763 ให้ถูกต้อง")

    cash_return_date_raw = (request.form.get("cash_return_date") or "").strip()
    cash_return_amount_raw = (request.form.get("cash_return_amount") or "").replace(",", "").strip()
    cash_return_existing_proof = request.form.getlist("cash_return_existing_proof")
    cash_return_file = request.files.get("cash_return_proof_file")
    has_cash_data = any((cash_return_date_raw, cash_return_amount_raw)) or bool(
        cash_return_file and cash_return_file.filename
    ) or bool(cash_return_existing_proof)
    cash_return_amount = None
    cash_return_date = None
    if not is_draft and has_cash_data:
        if not cash_return_date_raw or not cash_return_amount_raw:
            return _validation_error_response("กรุณากรอกข้อมูลเงินเหลือส่งใช้เงินยืมให้ครบถ้วน")
        if not (cash_return_file and cash_return_file.filename) and not cash_return_existing_proof:
            return _validation_error_response("กรุณาแนบไฟล์หลักฐานการโอนเงินเหลือส่งใช้เงินยืม")
        try:
            cash_return_amount = _parse_money_input(cash_return_amount_raw)
            cash_return_date = parse_date(cash_return_date_raw)
            if cash_return_amount < 0:
                raise ValueError
        except (TypeError, ValueError):
            return _validation_error_response("กรุณาระบุข้อมูลเงินเหลือส่งใช้เงินยืมให้ถูกต้อง")
    elif is_draft and has_cash_data:
        try:
            cash_return_amount = _parse_money_input(cash_return_amount_raw)
            cash_return_date = _coerce_date(cash_return_date_raw) if cash_return_date_raw else None
        except (TypeError, ValueError):
            cash_return_amount = Decimal("0.00")

    if (
        not is_draft
        and not has_parcel_data
        and not has_circular_data
        and not has_cash_data
        and not request.form.getlist("receipt_date[]")
    ):
        return _validation_error_response(
            "กรุณาเพิ่มข้อมูลส่งคืนฝ่ายพัสดุหรือรายละเอียดใบเสร็จอย่างน้อย 1 รายการ"
        )

    receipt_dates = request.form.getlist("receipt_date[]")
    store_names = request.form.getlist("store_name[]")
    descriptions = request.form.getlist("description[]")
    amounts = request.form.getlist("amount[]")
    note = (request.form.get("note") or "").strip() or None
    has_receipt_data = any(
        value.strip()
        for values in (receipt_dates, store_names, descriptions, amounts)
        for value in values
        if value
    ) or any(
        any(file and file.filename for file in request.files.getlist(f"proof_files_{index}[]"))
        or any(request.form.getlist(f"existing_proof_files_{index}[]"))
        for index in range(len(receipt_dates))
    )
    if edit_return_detail is not None:
        edit_is_cash = _return_detail_is_cash(edit_return_detail)
        if has_parcel_data or has_circular_data:
            return _validation_error_response(
                "การแก้ไขรายการนี้รองรับเฉพาะข้อมูลในเอกสารเดิม"
            )
        if edit_is_cash and has_receipt_data:
            return _validation_error_response("ไม่สามารถเพิ่มรายการใบเสร็จในเอกสารโอนเงินคืนได้")
        if not edit_is_cash and has_cash_data:
            return _validation_error_response("ไม่สามารถเพิ่มรายการโอนเงินคืนในเอกสารใบเสร็จนี้ได้")
    if not has_receipt_data:
        receipt_dates = []
        store_names = []
        descriptions = []
        amounts = []

    if not is_draft and not has_receipt_data and not has_parcel_data and not has_circular_data and not has_cash_data:
        return _validation_error_response("กรุณาเพิ่มรายละเอียดใบเสร็จอย่างน้อย 1 รายการ")

    if (
        not is_draft
        and not has_receipt_data
        and (parcel_amount is not None or circular_amount is not None)
        and not has_cash_data
    ):
        ticket_totals = _calculate_return_submission_totals(selected_ticket_ids)
        projected_total = (
            ticket_totals["cumulative_total"]
            + (parcel_amount or 0)
            + (circular_amount or 0)
        )
        if _is_over_limit(projected_total, ticket_totals["budget"]):
            return _redirect_with_limit_popup(
                url_for(_dashboard_endpoint_for_role(_current_module_role())),
                (
                    "ยอดรวมเอกสารส่งใช้เงินยืมและส่งคืนพัสดุจะเป็น "
                    f"{_format_currency_amount(projected_total)} บาท "
                    f"ซึ่งเกินวงเงิน {_format_currency_amount(ticket_totals['budget'])} บาท"
                ),
            )
        try:
            if parcel_amount is not None:
                _create_parcel_return_record(
                    ticket_id=ticket_id,
                    ticket_ids=selected_ticket_ids,
                    fund_request_id=None,
                    amount=parcel_amount,
                    items_description=parcel_items_description,
                    sent_date=parcel_sent_date,
                    status_id=_status_id("parcel_return", code="PENDING"),
                    reuse_draft=True,
                )
            if circular_amount is not None:
                _create_parcel_return_record(
                    ticket_id=ticket_id,
                    ticket_ids=selected_ticket_ids,
                    fund_request_id=None,
                    amount=circular_amount,
                    items_description=circular_items_description,
                    sent_date=circular_sent_date,
                    parcel_type=circular_type,
                    status_id=_status_id("parcel_return", code="PENDING"),
                    reuse_draft=True,
                )
        except IntegrityError:
            db.session.rollback()
            return _validation_error_response(
                "ไม่สามารถบันทึกรายละเอียดการส่งคืนได้ เนื่องจากข้อมูลไม่สอดคล้องกับข้อมูลในระบบ"
            )
        db.session.commit()
        flash("บันทึกข้อมูลการส่งคืนฝ่ายพัสดุเรียบร้อยแล้ว", "success")
        return verification_view(ticket_id)

    # ถ้ามีฉบับร่างเดิมอยู่แล้ว การ submit รอบนี้จะ "แทนที่" รายการเดิม
    # ดังนั้นต้องตัดฉบับร่างออกจากยอดที่ใช้เช็คเพดาน ไม่เช่นนั้นจะนับซ้ำ
    is_cash_item = lambda item: getattr(item, "is_cash", False) or (
        (item.store_name or "").strip() == "-"
        and (item.description or "").strip() == "เงินเหลือส่งใช้เงินยืม"
    )
    if edit_return_detail is not None:
        edit_is_cash = any(is_cash_item(item) for item in edit_return_detail.receipt_items)
        existing_draft = None if edit_is_cash else edit_return_detail
        existing_cash_draft = edit_return_detail if edit_is_cash else None
    else:
        draft_details = (
            db.session.query(ReturnDetail)
            .filter_by(ticket_id=ticket_id, creator_id=current_user_id, status_id=_status_id("return_detail", code="DRAFT"))
            .order_by(ReturnDetail.id.asc())
            .all()
        )
        existing_draft = next((detail for detail in draft_details if not any(is_cash_item(item) for item in detail.receipt_items)), None)
        existing_cash_draft = next((detail for detail in draft_details if any(is_cash_item(item) for item in detail.receipt_items)), None)
    exclude_return_id = (
        edit_return_detail.id
        if edit_return_detail is not None
        else (existing_draft.id if existing_draft else None)
    )

    parsed_rows = []
    total_amount_spent = Decimal("0.00")
    old_receipt_count = 0

    for i in range(len(receipt_dates)):
        r_date_raw = receipt_dates[i]
        description = descriptions[i].strip() if i < len(descriptions) else ""
        store_name = store_names[i].strip() if i < len(store_names) else ""
        amount_raw = amounts[i].strip() if i < len(amounts) else ""
        has_row_proof = any(
            file and file.filename for file in request.files.getlist(f"proof_files_{i}[]")
        ) or any(request.form.getlist(f"existing_proof_files_{i}[]"))
        if is_draft and not any((r_date_raw.strip(), store_name, description, amount_raw, has_row_proof)):
            continue
        r_date = _coerce_date(r_date_raw) if r_date_raw else None
        if is_draft and not r_date:
            return _validation_error_response(f"รายการที่ {i + 1} กรุณาระบุวันที่ใบเสร็จให้ถูกต้องก่อนบันทึกร่าง")
        if not is_draft and not r_date:
            return _validation_error_response("ทุกแถวของรายการใบเสร็จต้องระบุวันที่ที่ถูกต้อง")

        try:
            amt = _parse_money_input(amount_raw)
            if amt < 0:
                raise ValueError
        except (TypeError, ValueError):
            if not is_draft:
                return _validation_error_response("ทุกแถวของรายการใบเสร็จต้องระบุจำนวนเงินที่ถูกต้อง")
            amt = Decimal("0.00")

        if not is_draft and (not store_name or not description):
            return _validation_error_response(
                f"รายการที่ {i + 1} ต้องระบุชื่อร้านค้าและรายละเอียดรายการให้ครบถ้วน"
            )
        # รายการส่งใช้เงินยืมที่มียอดเกิน 100,000 บาทไม่ควรถูกล็อกตอนส่ง
        # ให้ฝ่ายการเงินตรวจสอบเอกสารอนุมัติจากคณบดีในขั้นตอน verification แทน

        if not is_draft and _receipt_requires_additional_document(r_date):
            old_receipt_count += 1

        total_amount_spent += amt
        parsed_rows.append(
            {
                "source_index": i,
                "receipt_date": r_date,
                "store_name": store_name,
                "description": description,
                "amount": amt,
            }
        )

    proof_file_error = _proof_file_validation_error(
        len(parsed_rows),
        row_indices=[row["source_index"] for row in parsed_rows],
    )
    if proof_file_error:
        return _validation_error_response(proof_file_error)

    if is_draft and not parsed_rows and parcel_amount is None and circular_amount is None and cash_return_date is None:
        return _validation_error_response("ยังไม่มีข้อมูลที่บันทึกเป็นฉบับร่างได้ กรุณากรอกรายการและวันที่ก่อน")

    if not is_draft:
        ticket_totals = _calculate_return_submission_totals(
            selected_ticket_ids,
            exclude_return_id=exclude_return_id,
        )
        projected_total = (
            ticket_totals["cumulative_total"]
            + total_amount_spent
            + (parcel_amount or 0)
            + (circular_amount or 0)
            + (cash_return_amount or 0)
        )
        if _is_over_limit(projected_total, ticket_totals["budget"]):
            return _redirect_with_limit_popup(
                url_for(_dashboard_endpoint_for_role(_current_module_role())),
                (
                    "ยอดรวมเอกสารส่งใช้เงินยืมและส่งคืนพัสดุจะเป็น "
                    f"{_format_currency_amount(projected_total)} บาท "
                    f"ซึ่งเกินวงเงิน {_format_currency_amount(ticket_totals['budget'])} บาท"
                ),
            )

    if existing_draft:
        old_items = db.session.query(ReturnReceiptItem).filter_by(return_detail_id=existing_draft.id).all()
        for oi in old_items:
            db.session.query(ReturnProofFile).filter_by(return_receipt_item_id=oi.id).delete()
        db.session.query(ReturnReceiptItem).filter_by(return_detail_id=existing_draft.id).delete()
        return_detail = existing_draft
    else:
        return_detail = ReturnDetail(
            ticket_id=ticket_id,
            creator_id=current_user_id,
            proof_reference="Itemized Details Stored",
            status_id=_status_id("return_detail"),
            created_at=datetime.now(),
        )
        db.session.add(return_detail)
        db.session.flush()

    if return_detail.creator_id is None:
        return_detail.creator_id = current_user_id

    next_status = (
        "EDIT_CONFIRMATION_REQUIRED"
        if edit_return_detail is not None
        else ("DRAFT" if is_draft else "PENDING")
    )
    return_detail.status_id = _status_id_for_record(return_detail, next_status)
    return_detail.note = note
    db.session.flush()

    legacy_uploaded_files = request.files.getlist("proof_files[]")
    legacy_existing_file_paths = request.form.getlist("existing_proof_files[]")
    legacy_existing_file_names = request.form.getlist("existing_proof_filenames[]")

    for row in parsed_rows:
        i = row["source_index"]
        receipt_obj = ReturnReceiptItem(
            return_detail_id=return_detail.id,
            receipt_date=row["receipt_date"],
            store_name=row["store_name"],
            description=row["description"],
            is_cash=False,
            amount=row["amount"]
        )
        db.session.add(receipt_obj)
        db.session.flush()

        uploaded_files = request.files.getlist(f"proof_files_{i}[]")
        if not uploaded_files and i < len(legacy_uploaded_files):
            uploaded_files = [legacy_uploaded_files[i]]

        for file_storage in uploaded_files:
            if not file_storage or not file_storage.filename:
                continue
            original_filename = os.path.basename(file_storage.filename)
            if not original_filename:
                continue

            proof_path = _store_uploaded_file(file_storage, str(ticket_id))

            proof_file_record = ReturnProofFile(
                return_detail_id=return_detail.id,
                return_receipt_item_id=receipt_obj.id,
                proof_reference=proof_path,
                filename=original_filename,
                created_at=datetime.now()
            )
            db.session.add(proof_file_record)

        existing_file_paths = request.form.getlist(f"existing_proof_files_{i}[]")
        existing_file_names = request.form.getlist(f"existing_proof_filenames_{i}[]")
        if any(file_storage and file_storage.filename for file_storage in uploaded_files):
            existing_file_paths = []
            existing_file_names = []
        elif not existing_file_paths and i < len(legacy_existing_file_paths):
            existing_file_paths = [legacy_existing_file_paths[i]] if legacy_existing_file_paths[i] else []
            existing_file_names = [legacy_existing_file_names[i] if i < len(legacy_existing_file_names) else "receipt"]
        for file_index, existing_file_path in enumerate(existing_file_paths):
            if existing_file_path:
                proof_file_record = ReturnProofFile(
                    return_detail_id=return_detail.id,
                    return_receipt_item_id=receipt_obj.id,
                    proof_reference=existing_file_path,
                    filename=existing_file_names[file_index] if file_index < len(existing_file_names) else "receipt"
                )
                db.session.add(proof_file_record)

    return_detail.amount_spent = total_amount_spent
    announcement_ids = request.form.getlist("announcement_ids[]")
    announcement_titles = request.form.getlist("announcement_titles[]")
    announcement_references = []
    for index, title in enumerate(announcement_titles):
        cleaned_title = (title or "").strip()
        cleaned_id = (announcement_ids[index] if index < len(announcement_ids) else "").strip()
        if cleaned_title or cleaned_id:
            announcement_references.append({
                "id": cleaned_id,
                "title": cleaned_title,
            })
    _replace_return_detail_documents(return_detail, announcement_references)

    if not parsed_rows:
        db.session.execute(
            return_borrowing_ticket_association.delete().where(
                return_borrowing_ticket_association.c.return_id == return_detail.id
            )
        )
        db.session.delete(return_detail)
        return_detail = None
    else:
        # Keep the legacy primary FK and add every selected ticket to the link table.
        db.session.execute(
            return_borrowing_ticket_association.delete().where(
                return_borrowing_ticket_association.c.return_id == return_detail.id
            )
        )
        db.session.execute(
            return_borrowing_ticket_association.insert(),
            [{"return_id": return_detail.id, "ticket_id": linked_id} for linked_id in sorted(selected_ticket_ids)],
        )

    if parcel_amount is not None:
        _create_parcel_return_record(
            ticket_id=ticket_id,
            ticket_ids=selected_ticket_ids,
            fund_request_id=None,
            amount=parcel_amount,
            items_description=parcel_items_description,
            sent_date=parcel_sent_date,
            status_id=_status_id("parcel_return", code="DRAFT" if is_draft else "PENDING"),
            reuse_draft=not is_draft,
        )

    if circular_amount is not None:
        _create_parcel_return_record(
            ticket_id=ticket_id,
            ticket_ids=selected_ticket_ids,
            fund_request_id=None,
            amount=circular_amount,
            items_description=circular_items_description,
            sent_date=circular_sent_date,
            parcel_type=circular_type,
            status_id=_status_id("parcel_return", code="DRAFT" if is_draft else "PENDING"),
            reuse_draft=not is_draft,
        )

    cash_detail = None
    if has_cash_data and cash_return_date is not None:
        cash_detail = existing_cash_draft or ReturnDetail(
            ticket_id=ticket_id,
            creator_id=current_user_id,
            proof_reference="Cash return stored",
            status_id=_status_id("return_detail"),
            created_at=datetime.now(),
        )
        if existing_cash_draft:
            for old_item in cash_detail.receipt_items:
                db.session.query(ReturnProofFile).filter_by(return_receipt_item_id=old_item.id).delete()
            db.session.query(ReturnReceiptItem).filter_by(return_detail_id=cash_detail.id).delete()
        else:
            db.session.add(cash_detail)
            db.session.flush()
        db.session.execute(
            return_borrowing_ticket_association.delete().where(
                return_borrowing_ticket_association.c.return_id == cash_detail.id
            )
        )
        db.session.execute(
            return_borrowing_ticket_association.insert(),
            [{"return_id": cash_detail.id, "ticket_id": linked_id} for linked_id in sorted(selected_ticket_ids)],
        )
        cash_detail.status_id = _status_id_for_record(cash_detail, next_status)
        cash_item = ReturnReceiptItem(
            return_detail_id=cash_detail.id,
            receipt_date=cash_return_date,
            store_name="-",
            description="เงินเหลือส่งใช้เงินยืม",
            amount=cash_return_amount or 0,
            is_cash=True,
        )
        db.session.add(cash_item)
        db.session.flush()
        if cash_return_file and cash_return_file.filename:
            original_filename = os.path.basename(cash_return_file.filename)
            proof_path = _store_uploaded_file(cash_return_file, str(ticket_id))
            db.session.add(ReturnProofFile(
                return_detail_id=cash_detail.id,
                return_receipt_item_id=cash_item.id,
                proof_reference=proof_path,
                filename=original_filename,
                created_at=datetime.now(),
            ))
        for existing_path, existing_name in zip(
            cash_return_existing_proof,
            request.form.getlist("cash_return_existing_filename"),
        ):
            if existing_path:
                db.session.add(ReturnProofFile(
                    return_detail_id=cash_detail.id,
                    return_receipt_item_id=cash_item.id,
                    proof_reference=existing_path,
                    filename=existing_name or "cash-return-proof",
                ))
        cash_detail.amount_spent = cash_return_amount or 0

    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return _validation_error_response(
            "ไม่สามารถบันทึกรายละเอียดการส่งคืนได้ เนื่องจากข้อมูลไม่สอดคล้องกับข้อมูลในระบบ"
        )

    if not is_draft and old_receipt_count > 0:
        flash(
            f"พบ {old_receipt_count} รายการที่มีใบเสร็จเกิน 10 วัน กรุณาเตรียมเอกสารขออนุมัติเบิกจ่ายล่าช้า",
            "warning",
        )

    if edit_return_detail is not None:
        flash("แก้ไขข้อมูลแล้ว กรุณาตรวจสอบและกดยืนยันการแก้ไขเพื่อส่งกลับไปตรวจสอบ", "success")
    elif is_draft:
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"ok": True, "success": True})
        flash("บันทึกฉบับร่างเรียบร้อยแล้ว", "success")
        return redirect(url_for("advance_payment.verification_view", ticket_id=ticket_id))
    else:
        for selected_ticket in selected_tickets:
            selected_ticket.status_id = _recalculate_borrowing_ticket_status(selected_ticket.id)
        if return_detail:
            _send_notification_email(return_detail, object_type="return")
        if cash_detail:
            _send_notification_email(cash_detail, object_type="return")
        db.session.commit()
        flash("ส่งหลักฐานเอกสารส่งใช้เงินยืมเรียบร้อยแล้ว", "success")

    return view_return_proof_detail((return_detail or cash_detail).id)

@bp.app_template_filter('filter_actionable_tickets')
def filter_actionable_tickets(tickets):
    actionable_statuses = {"APPROVED", "PARTIAL_RETURN"}
    return [
        t
        for t in tickets
        if t.status_id in _status_ids_for_record(t, actionable_statuses)
    ]

@bp.route("/proof-file/<int:file_id>/edit-inline", methods=["POST"])
@flask_login_required
def edit_receipt_item_inline(file_id):
    if (
        _selected_system() == ADVANCE_PAYMENT_SYSTEM
        and not _is_cash_mng_finance_open()
    ):
        return _validation_error_response(
            ADVANCE_PAYMENT_READ_ONLY_MESSAGE,
            status_code=423,
        )
    source = (request.form.get("source") or "").strip().lower()
    proof_file = None
    receipt_item = None
    is_claim = False

    if source == "petty_claim":
        is_claim = True
        receipt_item_id = request.form.get("receipt_item_id", type=int)
        receipt_item = db.session.query(PettyCashClaimItem).get(receipt_item_id) if receipt_item_id else None
        if receipt_item:
            proof_file = getattr(receipt_item, "proof_file", None) or (
                receipt_item.proof_files[0] if getattr(receipt_item, "proof_files", None) else None
            )
        else:
            proof_file = db.session.query(PettyCashClaimProofFile).get(file_id)
            if not proof_file:
                receipt_item = db.session.query(PettyCashClaimItem).get(file_id)
    elif source in {"return", "return_detail"}:
        receipt_item_id = request.form.get("receipt_item_id", type=int)
        receipt_item = db.session.query(ReturnReceiptItem).get(receipt_item_id) if receipt_item_id else None
        if receipt_item:
            proof_file = getattr(receipt_item, "proof_file", None) or (
                receipt_item.proof_files[0] if getattr(receipt_item, "proof_files", None) else None
            )
        else:
            proof_file = db.session.query(ReturnProofFile).get(file_id)
            if not proof_file:
                receipt_item = db.session.query(ReturnReceiptItem).get(file_id)
    else:
        # Fallback สำหรับลิงก์เก่าที่ยังไม่ได้ส่ง source มา
        proof_file = db.session.query(ReturnProofFile).get(file_id)
        if proof_file:
            is_claim = False
        else:
            proof_file = db.session.query(PettyCashClaimProofFile).get(file_id)
            if proof_file:
                is_claim = True

        if not proof_file:
            receipt_item = db.session.query(PettyCashClaimItem).get(file_id)
            if receipt_item:
                is_claim = True
                proof_file = getattr(receipt_item, "proof_file", None) or (
                    receipt_item.proof_files[0] if getattr(receipt_item, "proof_files", None) else None
                )
            else:
                receipt_item = db.session.query(ReturnReceiptItem).get(file_id)
                if receipt_item:
                    proof_file = getattr(receipt_item, "proof_file", None) or (
                        receipt_item.proof_files[0] if getattr(receipt_item, "proof_files", None) else None
                    )

    # หากค้นหาทั้งหมดแล้วยังไม่พบข้อมูล
    if not proof_file and not receipt_item:
        abort(404)

    # 4. ดึงข้อมูล Master และตรวจสอบสิทธิ์/สถานะ
    if is_claim:
        claim_detail_id = (
            getattr(receipt_item, 'claim_id', None) or
            getattr(receipt_item, 'claim_detail_id', None) or
            (receipt_item.claim_detail.id if hasattr(receipt_item, 'claim_detail') and receipt_item.claim_detail else None)
        ) if receipt_item else getattr(proof_file, 'claim_id', getattr(proof_file, 'claim_detail_id', None))

        claim_detail = db.session.query(PettyCashClaimDetail).get(claim_detail_id)

        if not claim_detail:
            abort(404)

        _attach_petty_cash_claim_context(claim_detail)
        claim_setting = db.session.query(PettyCashSetting).filter_by(
            id=claim_detail.petty_cash_setting_id,
        ).first()
        if not claim_setting and getattr(claim_detail, "fund_request", None):
            claim_setting = _resolve_petty_cash_setting_for_fund_request(
                current_user,
                claim_detail.fund_request,
            )
        if _selected_system() != PETTY_CASH_SYSTEM:
            abort(403)
        if not _can_edit_petty_cash_claim(
            current_user, claim_detail, claim_setting
        ):
            if claim_detail.status_id not in _status_ids_for_record(claim_detail, PETTY_CASH_CLAIM_EDITABLE_CODES):
                return _validation_error_response("ไม่สามารถแก้ไขได้ เนื่องจากสถานะเอกสารถูกเปลี่ยนแปลงไปแล้ว")
            abort(403)

        if claim_detail.status_id not in _status_ids_for_record(claim_detail, PETTY_CASH_CLAIM_EDITABLE_CODES):
            return _validation_error_response("ไม่สามารถแก้ไขได้ เนื่องจากสถานะเอกสารถูกเปลี่ยนแปลงไปแล้ว")

        if not receipt_item and proof_file:
            receipt_item = getattr(proof_file, "claim_item", None)
    else:
        return_detail_id = receipt_item.return_detail_id if receipt_item else proof_file.return_detail_id
        return_detail = db.session.query(ReturnDetail).get(return_detail_id)

        if not return_detail:
            abort(404)

        borrowing_ticket = db.session.query(BorrowingTicket).get(return_detail.ticket_id)
        if not borrowing_ticket:
            abort(404)

        if _selected_system() != ADVANCE_PAYMENT_SYSTEM:
            abort(403)
        if not _can_edit_return_detail(
            _current_user_id(), return_detail, borrowing_ticket
        ):
            if return_detail.status_id not in _status_ids_for_record(return_detail, RETURN_DETAIL_EDITABLE_CODES):
                return _validation_error_response("ไม่สามารถแก้ไขได้ เนื่องจากสถานะเอกสารถูกเปลี่ยนแปลงไปแล้ว")
            abort(403)

        if return_detail.status_id not in _status_ids_for_record(return_detail, RETURN_DETAIL_EDITABLE_CODES):
            return _validation_error_response("ไม่สามารถแก้ไขได้ เนื่องจากสถานะเอกสารถูกเปลี่ยนแปลงไปแล้ว")

        if not receipt_item and proof_file:
            receipt_item = getattr(proof_file, "receipt_item", None)

    # Keep the first save as a real change-detection step.  The item must not
    # move to a new workflow state when the submitted values are identical.
    submitted_receipt_date = _coerce_date(request.form.get("receipt_date")) if request.form.get("receipt_date") else None
    submitted_store_name = request.form.get("store_name", "").strip()
    submitted_description = request.form.get("description", "").strip()
    submitted_amount = Decimal(request.form.get("amount", "0").replace(",", ""))
    uploaded_file = request.files.get("proof_file")
    has_new_file = bool(uploaded_file and uploaded_file.filename)

    current_amount = Decimal(str(receipt_item.amount or 0)) if receipt_item else Decimal("0")
    has_changes = bool(receipt_item) and any((
        receipt_item.receipt_date != submitted_receipt_date,
        hasattr(receipt_item, "store_name") and (receipt_item.store_name or "") != submitted_store_name,
        (receipt_item.description or "") != submitted_description,
        current_amount != submitted_amount,
        has_new_file,
    ))
    if not has_changes:
        return _validation_error_response("ไม่มีการเปลี่ยนแปลงข้อมูล โปรดทำการแก้ไขก่อนบันทึก")

    # ==========================================
    # 5. อัปเดตข้อมูลรายละเอียด และ ตรวจสอบอายุใบเสร็จ
    # ==========================================
    receipt_is_old = False  # ตัวแปรสถานะตรวจสอบอายุใบเสร็จเกิน 10 วัน

    if receipt_item:
        if hasattr(receipt_item, "store_name"):
            receipt_item.store_name = submitted_store_name

        receipt_item.description = request.form.get("description", "").strip()

        receipt_date_str = request.form.get("receipt_date")
        if receipt_date_str:
            parsed_date = _coerce_date(receipt_date_str)
            receipt_item.receipt_date = parsed_date

            # --- [เพิ่มส่วนการตรวจสอบอายุใบเสร็จ] ---
            if _receipt_requires_additional_document(parsed_date):
                receipt_is_old = True

        amount_str = request.form.get("amount")
        if amount_str:
            parsed_item_amount = _parse_money_input(amount_str)
            receipt_item.amount = parsed_item_amount

    if is_claim:
        total_spent_for_claim = sum((_money_decimal(i.amount) for i in claim_detail.items), Decimal("0.00"))
        if claim_detail.fund_request_id:
            fund_totals = _calculate_fund_request_totals(claim_detail.fund_request_id, exclude_claim_id=claim_detail.id)
            projected_total = fund_totals["cumulative_total"] + total_spent_for_claim
            if _is_over_limit(projected_total, fund_totals["request_amount"]):
                db.session.rollback()
                return _redirect_with_limit_popup(
                    url_for("advance_payment.petty_cash_claim_detail", claim_id=claim_detail.id),
                    (
                        "ยอดรวมใบเบิกเงินสดย่อยและส่งคืนพัสดุจะเป็น "
                        f"{_format_currency_amount(projected_total)} บาท "
                        f"ซึ่งเกินยอดขอเบิก {_format_currency_amount(fund_totals['request_amount'])} บาท"
                    ),
                )
    else:
        total_spent_for_return = sum((_money_decimal(i.amount) for i in return_detail.receipt_items), Decimal("0.00"))
        ticket_totals = _calculate_ticket_submission_totals_with_parcel(
            return_detail.ticket_id,
            exclude_return_id=return_detail.id,
        )
        projected_total = ticket_totals["cumulative_total"] + total_spent_for_return
        if _is_over_limit(projected_total, ticket_totals["budget"]):
            db.session.rollback()
            return _redirect_with_limit_popup(
                url_for("advance_payment.view_return_proof_detail", return_id=return_detail.id),
                (
                    "ยอดรวมเอกสารส่งใช้เงินยืมและส่งคืนพัสดุจะเป็น "
                    f"{_format_currency_amount(projected_total)} บาท "
                    f"ซึ่งเกินวงเงิน {_format_currency_amount(ticket_totals['budget'])} บาท"
                ),
            )

    # 6. จัดการอัปโหลดไฟล์ใหม่ (ถ้ามีการแนบไฟล์)
    if uploaded_file and uploaded_file.filename != "":
        user_id = _current_user_id()
        original_filename = os.path.basename(uploaded_file.filename)
        if not original_filename:
            return _validation_error_response("ไม่พบชื่อไฟล์หลักฐานที่อัปโหลด")

        proof_path = _store_uploaded_file(uploaded_file, str(user_id or "claim"))

        if proof_file:
            proof_file.proof_reference = proof_path
            if hasattr(proof_file, "original_filename"):
                proof_file.original_filename = uploaded_file.filename
            elif hasattr(proof_file, "filename"):
                proof_file.filename = uploaded_file.filename
            proof_file.created_at = datetime.now()
        elif receipt_item:
            # An item can be edited before it has an uploaded proof file.
            # Create the record so the new image is shown after redirect.
            if is_claim:
                proof_file = PettyCashClaimProofFile(
                    claim_id=claim_detail.id,
                    claim_item_id=receipt_item.id,
                    proof_reference=proof_path,
                    filename=uploaded_file.filename,
                    created_at=datetime.now(),
                )
            else:
                proof_file = ReturnProofFile(
                    return_detail_id=return_detail.id,
                    return_receipt_item_id=receipt_item.id,
                    proof_reference=proof_path,
                    filename=uploaded_file.filename,
                    created_at=datetime.now(),
                )
            db.session.add(proof_file)

    # ==========================================
    # 7. บันทึกข้อมูลและแจ้งเตือน Warning หากใบเสร็จเกิน 10 วัน
    # ==========================================
    # created_at ของรายการใช้เป็นวันที่แก้ไขล่าสุดด้วย เมื่อมีการเปลี่ยนแปลงจริงเท่านั้น.
    receipt_item.created_at = datetime.now()

    if is_claim:
        claim_detail.status_id = _status_id_for_record(claim_detail, "EDIT_CONFIRMATION_REQUIRED")
        claim_detail.approved_at = None
        claim_detail.settled_at = None
        claim_detail.total_amount = total_spent_for_claim

        db.session.commit()
        if claim_detail.fund_request_id:
            _recalculate_fund_request_submission_status(claim_detail.fund_request_id)

        # แจ้งเตือนเรื่องใบเสร็จเกิน 10 วัน (ถ้ามี)
        if receipt_is_old:
            flash("ใบเสร็จมีอายุเกิน 10 วัน กรุณาจัดทำเอกสารขออนุมัติเบิกจ่ายล่าช้าประกอบการยื่นเพิ่มเติม", "warning")

        flash("แก้ไขข้อมูลแล้ว กรุณาตรวจสอบและกดยืนยันการแก้ไขเพื่อส่งกลับไปตรวจสอบ", "success")
        return petty_cash_claim_detail(claim_detail.id)
    else:
        return_detail.status_id = _status_id_for_record(return_detail, "EDIT_CONFIRMATION_REQUIRED")
        return_detail.approved_at = None
        return_detail.settled_at = None
        return_detail.amount_spent = total_spent_for_return

        db.session.commit()

        if receipt_is_old:
            flash("ใบเสร็จมีอายุเกิน 10 วัน กรุณาเตรียมเอกสารเพิ่มเติมประกอบการยื่น", "warning")

        flash("แก้ไขข้อมูลแล้ว กรุณาตรวจสอบและกดยืนยันการแก้ไขเพื่อส่งกลับไปตรวจสอบ", "success")
        return view_return_proof_detail(return_detail.id)


@bp.route("/finance/returns/<int:return_id>/confirm-edit", methods=["POST"])
@flask_login_required
def confirm_return_edit(return_id):
    if _selected_system() != ADVANCE_PAYMENT_SYSTEM:
        abort(403)
    if not _is_cash_mng_finance_open():
        return _validation_error_response(
            ADVANCE_PAYMENT_READ_ONLY_MESSAGE,
            status_code=423,
        )
    return_detail = db.session.query(ReturnDetail).get(return_id)
    if not return_detail:
        abort(404)
    borrowing_ticket = db.session.query(BorrowingTicket).get(return_detail.ticket_id)
    if not borrowing_ticket:
        abort(404)
    if not _can_access_return_detail(
        _current_user_id(), return_detail, borrowing_ticket
    ):
        abort(403)
    if return_detail.status_id != _status_id_for_record(return_detail, "EDIT_CONFIRMATION_REQUIRED"):
        return _validation_error_response("รายการนี้ไม่มีการแก้ไขที่รอการยืนยัน")

    return_detail.status_id = _status_id_for_record(return_detail, "PENDING")
    db.session.commit()
    _recalculate_borrowing_ticket_status(return_detail.ticket_id)
    _send_notification_email(return_detail, object_type="return")
    flash("ยืนยันการแก้ไขเรียบร้อยแล้ว และส่งรายการกลับไปรอตรวจสอบ", "success")
    return view_return_proof_detail(return_detail.id)

@bp.route("/finance/returns/<int:return_id>/proofed", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def mark_return_proofed(return_id):
    return_detail = _get_finance_visible_return(return_id)

    if return_detail.status_id == _status_id_for_record(return_detail, "CLOSING"):
        return _validation_error_response("ไม่สามารถย้อนกลับรายการหลักฐานเอกสารส่งใช้เงินยืมที่ปิดรายการไปแล้วได้")

    if return_detail.status_id == _status_id_for_record(return_detail, "APPROVED"):
        return _validation_error_response("รายการหลักฐานเอกสารส่งใช้เงินยืมนี้ได้รับการตรวจสอบและยืนยันแล้ว")

    if return_detail.status_id != _status_id_for_record(return_detail, "IN_PROGRESS"):
        return _validation_error_response("ต้องเริ่มการตรวจสอบรายการนี้ก่อนยืนยัน")

    if (
        _return_detail_has_over_limit_item(return_detail)
        and request.form.get("dean_document_acknowledged") != "1"
    ):
        return _validation_error_response(
            "กรุณายืนยันว่าได้ตรวจสอบเอกสารอนุมัติจากคณบดีแล้ว"
        )

    receipt_items = list(return_detail.receipt_items)
    if not receipt_items or sum(
        (_money_decimal(item.amount) for item in receipt_items), Decimal("0.00")
    ) != _money_decimal(return_detail.amount_spent):
        return _validation_error_response("ยอดรายการใบเสร็จไม่ตรงกับยอดส่งใช้เงินยืม")
    try:
        categories = parse_return_item_categories(request.form, receipt_items)
    except ValueError as exc:
        return _validation_error_response(str(exc))

    for item in receipt_items:
        item.category_type = categories.get(item.id)
    approved_at = datetime.now()
    return_detail.status_id = _status_id_for_record(return_detail, "APPROVED")
    return_detail.approved_at = approved_at
    return_detail.settled_at = (
        approved_at if _return_detail_is_cash(return_detail) else None
    )


    db.session.commit()

    _recalculate_borrowing_ticket_status(return_detail.ticket_id)
    _send_notification_email(return_detail, object_type="return")
    flash("ทำเครื่องหมายรายการเอกสารส่งใช้เงินยืมเป็น ผ่านการตรวจสอบ เรียบร้อยแล้ว")

    return verification_view(return_detail.ticket_id)

@bp.route("/finance/returns/<int:return_id>/categories", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def update_return_categories(return_id):
    return_detail = _get_finance_visible_return(return_id)
    if return_detail.approved_at is None:
        return _validation_error_response("ต้องยืนยันการตรวจสอบรายการก่อนจัดหมวด")

    receipt_items = list(return_detail.receipt_items)
    if not any(not item.is_cash for item in receipt_items):
        return _validation_error_response("ไม่พบรายการใบเสร็จที่ต้องจัดหมวด")
    if sum(
        (_money_decimal(item.amount) for item in receipt_items), Decimal("0.00")
    ) != _money_decimal(return_detail.amount_spent):
        return _validation_error_response("ยอดรายการใบเสร็จไม่ตรงกับยอดส่งใช้เงินยืม")
    try:
        categories = parse_return_item_categories(request.form, receipt_items)
    except ValueError as exc:
        return _validation_error_response(str(exc))

    for item in receipt_items:
        item.category_type = categories.get(item.id)
    db.session.commit()
    flash("บันทึกหมวดรายการเรียบร้อยแล้ว")
    return redirect(url_for("advance_payment.return_proof_detail", return_id=return_id))

@bp.route("/finance/returns/<int:return_id>/reject", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def reject_return_detail(return_id):
    return_detail = _get_finance_visible_return(return_id)

    if return_detail.status_id == _status_id_for_record(return_detail, "CLOSING"):
        return _validation_error_response("ไม่สามารถแก้ไขรายการหลักฐานเอกสารส่งใช้เงินยืมที่ปิดรายการไปแล้วได้")

    new_comment = request.form.get("rejection_comment", "").strip()
    if not new_comment:
        return _validation_error_response("กรุณาระบุเหตุผลที่ปฏิเสธรายการ")

    staff = current_user
    user_name = staff.name if staff else "ไม่ระบุชื่อ"
    return_detail.rejection_comment = _append_rejection_comment(
        return_detail.rejection_comment,
        new_comment,
        "ผู้ปฏิเสธ",
        user_name,
    )

    return_detail.status_id = _status_id_for_record(return_detail, "REJECTED")
    return_detail.approved_at = None
    return_detail.settled_at = None
    db.session.commit()

    _recalculate_borrowing_ticket_status(return_detail.ticket_id)
    _send_notification_email(return_detail, object_type="return")
    flash("ปฏิเสธรายการหลักฐานเอกสารส่งใช้เงินยืมเรียบร้อยแล้ว")

    return verification_view(return_detail.ticket_id)

@bp.route("/finance/tickets/<int:ticket_id>/approve", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def approve_borrowing_ticket(ticket_id):
    borrowing_ticket = (
        db.session.query(BorrowingTicket).filter_by(id=ticket_id).first()
    )
    if borrowing_ticket is None:
        abort(404)

    if borrowing_ticket.status_id != _status_id_for_record(borrowing_ticket, "IN_PROGRESS"):
        return _validation_error_response("เฉพาะสัญญาเงินยืมเงินที่ กำลังดำเนินการ เท่านั้นที่สามารถอนุมัติได้")

    raw_number = (request.form.get("number") or "").strip()
    if not raw_number:
        return _validation_error_response("กรุณาระบุเลขที่สัญญา")

    approval_ref_no = (request.form.get("borrowing_approval_ref_no") or "").strip()
    raw_approval_date = (request.form.get("borrowing_approval_date") or "").strip()
    raw_approved_at = (request.form.get("approved_at") or "").strip()
    if not approval_ref_no:
        return _validation_error_response("กรุณาระบุเลขที่อว.อนุมัติยืมเงิน")
    try:
        approval_date = parse_date(raw_approval_date)
    except ValueError:
        return _validation_error_response("กรุณาระบุวันที่อนุมัติให้ถูกต้อง")
    try:
        approved_at = parse_datetime(raw_approved_at)
    except ValueError:
        return _validation_error_response("กรุณาระบุวันที่อนุมัติจ่ายเงินให้ถูกต้อง")

    # Contract numbers may contain prefixes, separators, or leading zeroes.
    number = raw_number
    if db.session.query(BorrowingTicket.id).filter(
        BorrowingTicket.id != ticket_id,
        func.trim(BorrowingTicket.number) == number,
    ).first():
        return _validation_error_response("เลขที่ยืมนี้มีในระบบแล้ว")
    borrowing_ticket.status_id = _status_id_for_record(borrowing_ticket, "APPROVED")
    borrowing_ticket.number = number
    borrowing_ticket.borrowing_approval_ref_no = approval_ref_no
    borrowing_ticket.borrowing_approval_date = approval_date
    borrowing_ticket.approved_at = approved_at
    borrowing_ticket.finance_verified = True
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return _validation_error_response("เลขที่ยืมนี้มีในระบบแล้ว")

    _send_notification_email(borrowing_ticket)

    flash("อนุมัติสัญญาเงินยืมทดรองจ่ายและส่งอีเมลแจ้งเตือนเรียบร้อยแล้ว")

    return verification_view(ticket_id)


@bp.route("/finance/tickets/<int:ticket_id>/start-processing", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def start_processing_borrowing_ticket(ticket_id):
    borrowing_ticket = (
        db.session.query(BorrowingTicket).filter_by(id=ticket_id).first()
    )
    if borrowing_ticket is None:
        abort(404)

    if borrowing_ticket.status_id != _status_id_for_record(borrowing_ticket, "PENDING"):
        return _validation_error_response("เฉพาะสัญญาเงินยืมเงินที่ กำลังส่งคำขอ เท่านั้นที่สามารถเริ่มดำเนินการได้")

    borrowing_ticket.status_id = _status_id_for_record(borrowing_ticket, "IN_PROGRESS")
    db.session.commit()
    flash("เปลี่ยนสถานะสัญญาเงินยืมเป็นกำลังดำเนินการเรียบร้อยแล้ว")
    return verification_view(ticket_id)


@bp.route("/tickets/<int:ticket_id>/delete", methods=["POST"])
@module_system_required({ADVANCE_PAYMENT_SYSTEM, FINANCE_SYSTEM})
def delete_borrowing_ticket(ticket_id):
    borrowing_ticket = (
        db.session.query(BorrowingTicket).filter_by(id=ticket_id).first()
    )
    if borrowing_ticket is None:
        abort(404)

    if borrowing_ticket.status_id != _status_id_for_record(borrowing_ticket, "PENDING"):
        return _validation_error_response(
            "ลบได้เฉพาะสัญญาเงินยืมที่อยู่ในสถานะ กำลังส่งคำขอ เท่านั้น"
        )
    if not _can_delete_borrowing_ticket(_current_user_id(), borrowing_ticket):
        abort(403)

    has_related_records = any((
        db.session.query(ReturnDetail.id).filter_by(ticket_id=ticket_id).first(),
        db.session.query(ParcelReturnDetail.id).filter_by(ticket_id=ticket_id).first(),
        db.session.query(FundRequest.id).filter_by(borrowing_ticket_id=ticket_id).first(),
        db.session.query(return_borrowing_ticket_association.c.return_id).filter(
            return_borrowing_ticket_association.c.ticket_id == ticket_id
        ).first(),
        db.session.query(parcel_borrowing_ticket_association.c.parcel_return_id).filter(
            parcel_borrowing_ticket_association.c.ticket_id == ticket_id
        ).first(),
    ))
    if has_related_records:
        return _validation_error_response(
            "ไม่สามารถลบสัญญาเงินยืมนี้ได้ เนื่องจากมีรายการที่เชื่อมโยงอยู่"
        )

    if borrowing_ticket.notification is not None:
        db.session.delete(borrowing_ticket.notification)
    db.session.delete(borrowing_ticket)
    db.session.commit()

    flash("ลบสัญญาเงินยืมทดรองจ่ายเรียบร้อยแล้ว")
    dashboard_endpoint = (
        "advance_payment.finance_dashboard"
        if _selected_system() == FINANCE_SYSTEM
        else (
            "advance_payment.coordinator_dashboard"
            if _can_use_coordinator_dashboard()
            else "advance_payment.borrower_dashboard"
        )
    )
    return redirect(url_for(dashboard_endpoint))


@bp.route("/api/login", methods=["POST"])
def api_login():
    payload = request.get_json(silent=True) or request.form
    requested_role = (payload.get("role") or payload.get("login_path") or "").strip()
    staff = _current_module_user()
    if not staff:
        return jsonify({"ok": False, "message": "กรุณาเข้าสู่ระบบ MIS ก่อนใช้งาน Advance Payment"}), 401

    requested_role, error_message = _ensure_module_role(staff, requested_role)
    if not requested_role:
        return jsonify({"ok": False, "message": error_message or "กรุณาเลือกบทบาท"}), 401

    _set_selected_system(requested_role)
    dashboard_endpoint = _dashboard_endpoint_for_role(requested_role)

    return jsonify(
        {
            "ok": True,
            "message": "เข้าสู่ระบบสำเร็จแล้ว",
            "role": requested_role,
            "redirect_to": url_for(dashboard_endpoint),
        }
    )


@bp.route("/register", methods=["GET", "POST"])
def register():
    flash("Advance Payment ใช้บัญชี MIS ในการเข้าสู่ระบบแล้ว ไม่ต้องลงทะเบียนแยก", "info")
    return redirect(url_for("auth.login"))


@bp.route("/finance/tickets/<int:ticket_id>/reject", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def reject_borrowing_ticket(ticket_id):
    borrowing_ticket = (
        db.session.query(BorrowingTicket).filter_by(id=ticket_id).first()
    )
    if borrowing_ticket is None:
        abort(404)

    if borrowing_ticket.status_id not in _status_ids_for_record(borrowing_ticket, {"PENDING", "IN_PROGRESS"}):
        return _validation_error_response("เฉพาะสัญญาเงินยืมเงินที่ กำลังส่งคำขอ หรือ กำลังดำเนินการ เท่านั้นที่สามารถปฏิเสธได้")

    new_comment = request.form.get(
        "rejection_comment",
        ""
    ).strip()
    if not new_comment:
        return _validation_error_response("กรุณาระบุเหตุผลที่ปฏิเสธสัญญา")
    staff = current_user
    user_name = staff.name if staff else "ไม่ระบุชื่อ"
    borrowing_ticket.rejection_comment = _append_rejection_comment(
        borrowing_ticket.rejection_comment,
        new_comment,
        "ผู้ปฏิเสธ",
        user_name,
    )
    borrowing_ticket.finance_verified = False
    borrowing_ticket.status_id = _status_id_for_record(borrowing_ticket, "REJECTED")
    db.session.commit()
    _send_notification_email(borrowing_ticket)
    flash("ปฏิเสธสัญญาเงินยืมทดรองจ่ายเรียบร้อยแล้ว")
    return verification_view(ticket_id)

@bp.route("/finance/return-records", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def return_records_history():
    org_options = db.session.query(Org).order_by(Org.name.asc()).all()
    # 1. ดึงข้อมูลประวัติหลักฐานเอกสารส่งใช้เงินยืม (ReturnDetail)
    return_records = db.session.query(ReturnDetail).filter(ReturnDetail.status_id != _status_id("return_detail", code="DRAFT")).all()

    processed_records = []
    for record in return_records:
        ticket = db.session.query(BorrowingTicket).filter_by(id=record.ticket_id).first()
        closing_document = record.closing_document
        borrower_user = _get_user_by_id(getattr(ticket, "borrower_id", None)) if ticket else None
        borrower_org = _get_staff_org(borrower_user)
        account_name, account_number = _bank_account_search_info(getattr(ticket, "bank_account_info", None) if ticket else None)

        processed_records.append({
            "record_type": "return",
            "id": record.id,
            "ticket_id": record.ticket_id,
            "ticket_number": f"บย. {ticket.number}" if ticket and ticket.number else "N/A",
            "borrowing_ticket_purpose": ticket.borrowing_ticket_purpose if ticket else "N/A",
            "borrower_name": (ticket.borrower_name or getattr(_get_user_by_id(getattr(ticket, "borrower_id", None)), "name", "")) if ticket else "N/A",
            "org_id": getattr(borrower_org, "id", None),
            "org_name": getattr(borrower_org, "name", None) or getattr(borrower_org, "en_name", None) or "",
            "account_name": account_name,
            "account_number": account_number or (ticket.account_number if ticket else ""),
            "amount_spent": float(record.amount_spent or 0),
            "total_amount": float(record.amount_spent or 0),
            "status": status_name_for_record(record),
            "status_code": status_code_for_record(record),
            "created_at": record.created_at,
            "closed_at": closing_document.filing_date if closing_document else None,
            "closing_document_id": record.closing_document_id or "-",
            "closing_document_name": closing_document.document_number if closing_document else "-",
            "old_document_number": record.old_document_number or ""
        })

    # 2. ดึงข้อมูลรายการส่งคืนพัสดุ (ParcelReturnDetail)
    #    เฉพาะรายการที่ผูกกับ borrowing_ticket เท่านั้น
    parcel_records = (
        db.session.query(ParcelReturnDetail)
        .filter(
            ParcelReturnDetail.fund_request_id.is_(None),
            ParcelReturnDetail.status_id != _status_id("parcel_return", code="DRAFT"),
        )
        .order_by(ParcelReturnDetail.id.desc())
        .all()
    )
    for record in parcel_records:
        _attach_parcel_return_context(record)
        closing_document = record.closing_document
        ticket = getattr(record, "borrowing_ticket", None)
        fund_request = getattr(record, "fund_request", None)
        org = getattr(fund_request, "org", None) if fund_request else None
        if org is None and ticket:
            org = _get_staff_org(_get_user_by_id(getattr(ticket, "borrower_id", None)))
        account_name, account_number = _bank_account_search_info(getattr(ticket, "bank_account_info", None) if ticket else None)

        processed_records.append({
            "record_type": "parcel_return",
            "id": record.id,
            "ticket_id": record.ticket_id,
            "fund_request_id": record.fund_request_id,
            "ticket_number": (
                f"บย. {record.display_ticket_number}"
                if record.ticket_id and record.display_ticket_number not in {None, "-", "N/A"}
                else (record.display_ticket_number or "N/A")
            ),
            "borrowing_ticket_purpose": record.display_subject_name if getattr(record, "display_subject_name", None) else "N/A",
            "borrower_name": record.display_borrower_name if getattr(record, "display_borrower_name", None) else "N/A",
            "org_id": getattr(org, "id", None),
            "org_name": getattr(org, "name", None) or getattr(org, "en_name", None) or "",
            "account_name": account_name,
            "account_number": account_number or (ticket.account_number if ticket else ""),
            "amount_spent": float(record.amount_spent or 0),
            "total_amount": float(record.amount_spent or 0),
            "type_label": record.type_label,
            "status": status_name_for_record(record),
            "status_code": status_code_for_record(record),
            "created_at": record.created_at if hasattr(record, 'created_at') else None,
            "closed_at": closing_document.filing_date if closing_document else None,
            "closing_document_id": record.closing_document_id or "-",
            "closing_document_name": closing_document.document_number if closing_document else "-",
            "old_document_number": record.old_document_number or ""
        })

    pending_review_count = sum(
        record.status_id in _status_ids("return_detail", {"PENDING", "IN_PROGRESS"})
        for record in return_records
    ) + sum(
        record.status_id in _status_ids("parcel_return", {"PENDING", "IN_PROGRESS"})
        for record in parcel_records
    )
    proofed_count = sum(
        record.status_id == _status_id("return_detail", code="APPROVED")
        for record in return_records
    ) + sum(
        record.status_id in _status_ids("parcel_return", {"DOCUMENT_RECEIVED", PARCEL_RETURN_CONFIRMED_CODE})
        for record in parcel_records
    )

    return render_template(
        "advance_payment/return_records_history.html",
        records=processed_records,
        history_mode="return",
        pending_review_count=pending_review_count,
        proofed_count=proofed_count,
        org_options=org_options,
    )


@bp.route("/finance/interest-tracker", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def interest_tracker():
    pending_interest_departments, pending_interest_count, current_interest_period = _get_interest_tracker_data()

    return render_template(
        "advance_payment/interest_tracker.html",
        pending_interest_departments=pending_interest_departments,
        pending_interest_count=pending_interest_count,
        current_interest_period=current_interest_period,
    )


def _get_interest_tracker_data():
    today = datetime.now(ZoneInfo("Asia/Bangkok")).date()
    active_settings = db.session.query(PettyCashSetting).filter(
        PettyCashSetting.valid.is_(True),
    ).order_by(
        PettyCashSetting.org_id.asc(),
        PettyCashSetting.fiscal_year.asc(),
    ).all()
    for setting in active_settings:
        _attach_petty_cash_setting_people(setting)

    # Include every reached June and December round from valid settings.
    interest_period_keys = sorted({
        f"{month:02d}/{setting.fiscal_year + 543}"
        for setting in active_settings
        for month in (6, 12)
        if (setting.fiscal_year, month) <= (today.year, today.month)
    }, key=lambda period: (int(period[3:]), int(period[:2])))

    period_labels = {
        period_key: _format_interest_period_label(period_key)
        for period_key in interest_period_keys
    }
    current_interest_period = period_labels[interest_period_keys[-1]] if interest_period_keys else ""

    approved_interest_requests = db.session.query(FundRequest).filter(
        FundRequest.form_type == FUND_REQUEST_FORM_INTEREST,
        FundRequest.status_id == _status_id("fund_request", code="WITHDRAWN"),
    ).all()
    submitted_requests_by_org = {}
    for request in approved_interest_requests:
        if getattr(request, "org_id", None):
            period_key = _normalize_interest_period_value(request.period_year)
            submitted_requests_by_org.setdefault(request.org_id, {}).setdefault(
                period_key, request
            )

            current_request = submitted_requests_by_org[request.org_id][period_key]
            current_created_at = getattr(current_request, "created_at", None)
            request_created_at = getattr(request, "created_at", None)
            if (
                request_created_at and not current_created_at
            ) or (
                request_created_at
                and current_created_at
                and request_created_at > current_created_at
            ) or (
                request_created_at == current_created_at
                and (request.id or 0) > (current_request.id or 0)
            ):
                submitted_requests_by_org[request.org_id][period_key] = request

    pending_interest_departments = []
    for setting in active_settings:
        custodian = (
            setting.custodian_name
            or (setting.custodian_user.name if getattr(setting, "custodian_user", None) else None)
            or "-"
        )
        requests_for_org = submitted_requests_by_org.get(setting.org_id, {})

        for period_key in interest_period_keys:
            if setting.fiscal_year != int(period_key.split("/")[1]) - 543:
                continue
            submitted_request = requests_for_org.get(period_key)
            is_submitted = submitted_request is not None
            pending_interest_departments.append({
                "org_id": setting.org_id,
                "department_name": setting.department_name,
                "custodian_name": custodian,
                "is_submitted": is_submitted,
                "status_label": "ส่งแล้วเรียบร้อย" if is_submitted else "มีดอกเบี้ยค้างส่ง",
                "period_key": period_key,
                "period_label": period_labels[period_key],
                "withdrawal_proof_reference": (
                    submitted_request.withdrawal_proof_reference
                    if submitted_request else None
                ),
                "withdrawal_proof_filename": (
                    submitted_request.withdrawal_proof_filename
                    if submitted_request else None
                ),
            })

    pending_interest_count = len({
        item["org_id"]
        for item in pending_interest_departments
        if not item["is_submitted"]
    })
    return pending_interest_departments, pending_interest_count, current_interest_period


@bp.route("/finance/petty-cash-claim-records", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def petty_cash_claim_history():
    current_fiscal_year = _current_petty_cash_fiscal_year()
    today = datetime.now().date()
    fiscal_year_start = date(current_fiscal_year - 1, 10, 1)
    fiscal_year_end = date(current_fiscal_year, 9, 30)
    legacy_claim_settings = (
        db.session.query(PettyCashSetting)
        .join(Org, Org.id == PettyCashSetting.org_id)
        .filter(
            PettyCashSetting.fiscal_year == current_fiscal_year,
            PettyCashSetting.valid.is_(True),
            PettyCashSetting.custodian_id.isnot(None),
        )
        .order_by(Org.name.asc(), PettyCashSetting.id.asc())
        .all()
    )
    org_options = db.session.query(Org).order_by(Org.name.asc()).all()
    # 1. ดึงข้อมูลรายการขอเบิกเงินสดย่อย (PettyCashClaimDetail)
    claim_details = (
        db.session.query(PettyCashClaimDetail)
        .filter(PettyCashClaimDetail.status_id != _status_id("petty_cash_claim", code="DRAFT"))
        .order_by(PettyCashClaimDetail.created_at.desc())
        .all()
    )
    claim_details = [
        claim for claim in claim_details
        if not _claim_has_only_category_six(claim)
    ]

    processed_claims = []
    for claim in claim_details:
        _attach_petty_cash_claim_context(claim)
        closing_doc = claim.closing_document
        is_direct_legacy = bool(
            claim.fund_request_id is None
            and (claim.note or "").strip() == DIRECT_LEGACY_CLAIM_NOTE
        )
        first_item = claim.items[0] if claim.items else None
        ticket_num = (
            claim.fund_request.ticket_number
            if claim.fund_request and claim.fund_request.ticket_number
            else (claim.claim_number or f"PC-{claim.id}")
        )
        dept_name = (
            claim.setting.department_name
            if claim.setting
            else (_get_staff_department_name(claim.user, "ไม่ระบุ") if claim.user else "ไม่ระบุ")
        )
        org = getattr(claim.setting, "org", None) if claim.setting else None
        if org is None and getattr(claim, "fund_request", None):
            org = getattr(claim.fund_request, "org", None)
        account_name, account_number = _bank_account_search_info(getattr(claim.setting, "bank_account_info", None) if claim.setting else None)
        borrower_name = claim.user.name if claim.user else '-'

        processed_claims.append({
            "record_type": "petty_cash",
            "id": claim.id,
            "fund_request_id": claim.fund_request_id,
            "ticket_id": None,
            "ticket_number": ticket_num,
            "borrowing_ticket_purpose": dept_name,
            "borrower_name": borrower_name,
            "org_id": getattr(org, "id", None),
            "org_name": getattr(org, "name", None) or getattr(org, "en_name", None) or "",
            "account_name": account_name,
            "account_number": account_number or (claim.setting.account_number if claim.setting else ""),
            "amount_spent": float(claim.total_amount),
            "total_amount": float(claim.total_amount),
            "status": status_name_for_record(claim),
            "status_code": status_code_for_record(claim),
            "created_at": claim.created_at,
            "transferred_at": claim.transferred_at,
            "is_direct_legacy": is_direct_legacy,
            "category_label": (
                CATEGORY_CHOICES.get(int(first_item.category_type or 0), "")
                if first_item else ""
            ),
            "closed_at": closing_doc.filing_date if closing_doc else None,
            "closing_document_id": claim.closing_document_id or "-",
            "closing_document_name": closing_doc.document_number if closing_doc else "-",
            "old_document_number": claim.old_document_number or ""
        })

    # 2. ดึงข้อมูลรายการส่งคืนพัสดุที่ผูกกับ fund_request
    parcel_records = (
        db.session.query(ParcelReturnDetail)
        .filter(
            ParcelReturnDetail.fund_request_id.isnot(None),
            ParcelReturnDetail.status_id != _status_id("parcel_return", code="DRAFT"),
        )
        .order_by(ParcelReturnDetail.id.desc())
        .all()
    )

    for record in parcel_records:
        _attach_parcel_return_context(record)
        closing_document = record.closing_document
        ticket = getattr(record, "borrowing_ticket", None)
        fund_request = getattr(record, "fund_request", None)
        org = getattr(fund_request, "org", None) if fund_request else None
        if org is None and ticket:
            org = _get_staff_org(_get_user_by_id(getattr(ticket, "borrower_id", None)))
        account_name, account_number = _bank_account_search_info(getattr(ticket, "bank_account_info", None) if ticket else None)

        processed_claims.append({
            "record_type": "parcel_return",
            "id": record.id,
            "ticket_id": record.ticket_id,
            "fund_request_id": record.fund_request_id,
            "ticket_number": (
                f"บย. {record.display_ticket_number}"
                if record.ticket_id and record.display_ticket_number not in {None, "-", "N/A"}
                else (record.display_ticket_number or "N/A")
            ),
                "borrowing_ticket_purpose": record.display_subject_name if getattr(record, "display_subject_name", None) else "N/A",
            "borrower_name": record.display_borrower_name if getattr(record, "display_borrower_name", None) else "N/A",
            "org_id": getattr(org, "id", None),
            "org_name": getattr(org, "name", None) or getattr(org, "en_name", None) or "",
            "account_name": account_name,
            "account_number": account_number or (ticket.account_number if ticket else ""),
            "amount_spent": float(record.amount_spent or 0),
            "total_amount": float(record.amount_spent or 0),
            "type_label": record.type_label,
            "status": status_name_for_record(record),
            "status_code": status_code_for_record(record),
            "created_at": record.created_at if hasattr(record, 'created_at') else None,
            "closed_at": closing_document.filing_date if closing_document else None,
            "closing_document_id": record.closing_document_id or "-",
            "closing_document_name": closing_document.document_number if closing_document else "-",
            "old_document_number": record.old_document_number or ""
        })

    claim_proofed_count = sum(
        claim.status_id == _status_id("petty_cash_claim", code="APPROVED")
        for claim in claim_details
    )
    proofed_count = sum(
        claim.status_id == _status_id("petty_cash_claim", code=CASH_TRANSFER_CODE)
        for claim in claim_details
    ) + sum(
        record.status_id == _status_id("parcel_return", code=CASH_TRANSFER_CODE)
        for record in parcel_records
    )
    pending_review_count = sum(
        claim.status_id in _status_ids("petty_cash_claim", {"PENDING", "IN_PROCESS"})
        for claim in claim_details
    ) + sum(
        record.status_id in _status_ids("parcel_return", {"PENDING", "IN_PROGRESS"})
        for record in parcel_records
    )
    pending_interest_departments, pending_interest_count, current_interest_period = _get_interest_tracker_data()

    return render_template(
        "advance_payment/petty_cash_claim_history.html",
        records=processed_claims,
        history_mode="petty_cash",
        claim_proofed_count=claim_proofed_count,
        pending_review_count=pending_review_count,
        proofed_count=proofed_count,
        pending_interest_departments=pending_interest_departments,
        pending_interest_count=pending_interest_count,
        current_interest_period=current_interest_period,
        org_options=org_options,
        legacy_claim_settings=legacy_claim_settings,
        legacy_claim_category_choices={
            category_id: label
            for category_id, label in CATEGORY_CHOICES.items()
            if category_id in {1, 2, 3, 4, 5}
        },
        current_fiscal_year=current_fiscal_year,
        legacy_transfer_min=fiscal_year_start.isoformat(),
        legacy_transfer_max=min(today, fiscal_year_end).isoformat(),
    )


@bp.route("/finance/petty-cash-claim-records/legacy", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def create_legacy_petty_cash_claim():
    """Create a transferred claim for an off-system legacy transaction."""
    current_fiscal_year = _current_petty_cash_fiscal_year()
    today = datetime.now().date()
    fiscal_year_start = date(current_fiscal_year - 1, 10, 1)
    fiscal_year_end = date(current_fiscal_year, 9, 30)

    setting_id_raw = (request.form.get("petty_cash_setting_id") or "").strip()
    claim_number = (request.form.get("claim_number") or "").strip()
    category_raw = (request.form.get("category_type") or "").strip()
    amount_raw = (request.form.get("amount") or "").strip().replace(",", "")
    transferred_at_raw = (request.form.get("transferred_at") or "").strip()

    if not setting_id_raw.isdigit():
        return _validation_error_response("กรุณาเลือกหน่วยงานเงินสดย่อย")

    if not claim_number:
        return _validation_error_response("กรุณาระบุเลขที่ใบเบิก")
    if len(claim_number) > 255:
        return _validation_error_response("เลขที่ใบเบิกต้องไม่เกิน 255 ตัวอักษร")

    setting = (
        db.session.query(PettyCashSetting)
        .filter(
            PettyCashSetting.id == int(setting_id_raw),
            PettyCashSetting.fiscal_year == current_fiscal_year,
            PettyCashSetting.valid.is_(True),
            PettyCashSetting.custodian_id.isnot(None),
        )
        .first()
    )
    if setting is None:
        return _validation_error_response(
            "ไม่พบ Setting ที่ใช้งานได้สำหรับปีงบประมาณปัจจุบัน"
        )

    duplicate_claim = (
        db.session.query(PettyCashClaimDetail.id)
        .filter(
            PettyCashClaimDetail.petty_cash_setting_id == setting.id,
            func.lower(func.trim(PettyCashClaimDetail.claim_number))
            == claim_number.lower(),
        )
        .first()
    )
    if duplicate_claim:
        return _validation_error_response(
            "เลขที่ใบเบิกนี้มีอยู่แล้วใน Setting ที่เลือก"
        )

    if not category_raw.isdigit() or int(category_raw) not in {1, 2, 3, 4, 5}:
        return _validation_error_response("กรุณาเลือกหมวดค่าใช้จ่ายให้ถูกต้อง")
    category_type = int(category_raw)

    try:
        amount = Decimal(amount_raw).quantize(Decimal("0.01"))
    except Exception:
        return _validation_error_response("กรุณาระบุจำนวนเงินให้ถูกต้อง")
    if not amount.is_finite() or amount <= 0:
        return _validation_error_response("จำนวนเงินต้องมากกว่า 0")
    if amount > Decimal("9999999999.99"):
        return _validation_error_response("จำนวนเงินเกินขอบเขตที่ระบบรองรับ")

    transferred_at = _coerce_date(transferred_at_raw)
    if transferred_at is None:
        return _validation_error_response("กรุณาระบุวันที่โอนเงินสำเร็จให้ถูกต้อง")
    if transferred_at < fiscal_year_start or transferred_at > fiscal_year_end:
        return _validation_error_response(
            "วันที่โอนเงินต้องอยู่ในปีงบประมาณปัจจุบันของ Setting ที่เลือก"
        )
    if transferred_at > today:
        return _validation_error_response("วันที่โอนเงินสำเร็จต้องไม่เป็นวันที่ในอนาคต")

    created_at = datetime.now()
    try:
        claim = PettyCashClaimDetail(
            user_id=setting.custodian_id,
            petty_cash_setting_id=setting.id,
            fund_request_id=None,
            claim_number=claim_number,
            status_id=_status_id("petty_cash_claim", code="CASH_TRANSFER_COMPLETED"),
            total_amount=amount,
            approved_at=created_at,
            settled_at=None,
            transferred_at=transferred_at,
            created_at=created_at,
            note=DIRECT_LEGACY_CLAIM_NOTE,
            fiscal_year=setting.fiscal_year,
        )
        db.session.add(claim)
        db.session.flush()
        db.session.add(
            PettyCashClaimItem(
                claim_id=claim.id,
                receipt_date=transferred_at,
                description=CATEGORY_CHOICES[category_type],
                amount=amount,
                category_type=category_type,
                created_at=created_at,
            )
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Unable to create a direct legacy petty-cash claim")
        return _validation_error_response(
            "ไม่สามารถสร้างรายการย้อนหลังได้ กรุณาลองใหม่อีกครั้ง",
            status_code=500,
        )

    flash(
        f"สร้างรายการย้อนหลัง {claim.claim_number} จำนวน {amount:,.2f} บาทเรียบร้อยแล้ว",
        "success",
    )
    return redirect(url_for("advance_payment.petty_cash_claim_history"))


def _parcel_return_history_fallback(parcel_return):
    if getattr(parcel_return, "fund_request_id", None):
        return "advance_payment.petty_cash_claim_history"
    return "advance_payment.return_records_history"


def _petty_cash_history_budget(fund_request):
    setting = getattr(fund_request, "petty_cash_setting", None)
    if setting is None:
        return None
    return Decimal(str(setting.budget))


@bp.route("/finance/petty-cash-settings", methods=["GET", "POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def petty_cash_settings(_render_after_post=False):
    bank_account_options = _get_bank_account_dropdown_options()
    bank_account_values = {option["value"] for option in bank_account_options}
    org_options = db.session.query(Org).order_by(Org.name.asc()).all()
    staff_options = _get_staff_accounts_from_directory()
    current_fiscal_year = _current_petty_cash_fiscal_year()

    if request.method == "POST" and not _render_after_post:
        setting_ids = request.form.getlist("setting_id[]")
        fiscal_years = request.form.getlist("fiscal_year[]")
        dept_names = request.form.getlist("dept_name[]")
        org_ids = request.form.getlist("org_id[]")
        custodian_names = request.form.getlist("custodian_name[]")
        custodian_ids = request.form.getlist("custodian_id[]")
        budgets = request.form.getlist("budget[]")
        acc_numbers = request.form.getlist("account_number[]")
        bank_account_info_ids = request.form.getlist("bank_account_info_id[]")
        valid_dept_names = request.form.getlist("valid_dept[]")

        errors = []
        row_count = max(len(dept_names), len(org_ids))
        for i in range(row_count):
            raw_setting_id = setting_ids[i].strip() if i < len(setting_ids) else ""
            raw_org_id = org_ids[i].strip() if i < len(org_ids) else ""
            selected_org = db.session.query(Org).filter_by(id=int(raw_org_id)).first() if raw_org_id.isdigit() else None
            name = selected_org.name if selected_org else (dept_names[i].strip() if i < len(dept_names) else "")
            fy_str = fiscal_years[i].strip() if i < len(fiscal_years) else ""
            raw_custodian_id = custodian_ids[i].strip() if i < len(custodian_ids) else ""
            selected_custodian = (
                db.session.query(StaffAccount).filter_by(id=int(raw_custodian_id)).first()
                if raw_custodian_id.isdigit() else None
            )
            custodian = (
                selected_custodian.fullname
                if selected_custodian
                else (custodian_names[i].strip() if i < len(custodian_names) else "")
            )
            bg_str = (budgets[i].strip().replace(",", "") if i < len(budgets) else "")
            acc = acc_numbers[i].strip() if i < len(acc_numbers) else ""
            raw_bank_account_info_id = bank_account_info_ids[i].strip() if i < len(bank_account_info_ids) else ""

            # A row containing anything besides fiscal year or the valid flag
            # is an actual setting row and must be complete before saving.
            # This prevents partially filled new rows from being silently
            # ignored by the condition below.
            row_has_setting_data = any(
                (
                    raw_org_id,
                    name,
                    raw_custodian_id,
                    custodian,
                    bg_str,
                    acc,
                    raw_bank_account_info_id,
                )
            )
            if row_has_setting_data and not all((name, custodian, bg_str, acc)):
                errors.append(f"แถวที่ {i + 1} กรุณากรอกข้อมูลให้ครบทุกช่อง")
                continue

            selected_bank_account = _get_bank_account_info(
                bank_account_info_id=raw_bank_account_info_id,
                account_number=acc,
            )
            bank_account_info_id = selected_bank_account.id if selected_bank_account else None
            if selected_bank_account and selected_bank_account.account_number:
                acc = selected_bank_account.account_number
            elif acc:
                errors.append(f"แถวที่ {i + 1} เลขที่บัญชีนี้ถูกปิดแล้วหรือไม่อยู่ในรายการที่ใช้งานได้")
                continue
            is_valid = name in valid_dept_names

            if name and bg_str and acc and fy_str:
                selected_org = selected_org or _resolve_org_by_department_name(name)
                if not selected_org:
                    continue

                # The settings form accepts Buddhist Era years; persist Gregorian years internally.
                requested_fiscal_year = int(fy_str) - 543

                # ค้นหาว่ามี Setting ของ (หน่วยงานนี้ + ปีงบประมาณนี้) อยู่แล้วหรือไม่
                existing = (
                    db.session.query(PettyCashSetting)
                    .filter_by(org_id=selected_org.id, fiscal_year=requested_fiscal_year)
                    .first()
                )

                if existing:
                    # ถ้ามีข้อมูลของปีงบประมาณนี้อยู่แล้ว ให้ UPDATE ข้อมูล
                    existing.custodian_id = selected_custodian.id if selected_custodian else None
                    existing.budget = Decimal(bg_str)
                    existing.bank_account_info_id = bank_account_info_id
                    existing.valid = is_valid
                else:
                    # ถ้ายังไม่มีข้อมูลของปีงบประมาณนี้ ให้ INSERT เป็นรายการใหม่
                    new_setting = PettyCashSetting(
                        fiscal_year=requested_fiscal_year,
                        org_id=selected_org.id,
                        custodian_id=selected_custodian.id if selected_custodian else None,
                        budget=Decimal(bg_str),
                        bank_account_info_id=bank_account_info_id,
                        valid=is_valid,
                        created_at=datetime.now(),
                    )
                    db.session.add(new_setting)

        try:
            db.session.commit()
            flash("บันทึกข้อมูลตั้งต้นเงินสดย่อยเรียบร้อยแล้ว", "success")
        except Exception as e:
            db.session.rollback()
            return _validation_error_response(f"เกิดข้อผิดพลาดในการบันทึก: {str(e)}", 500)

        return petty_cash_settings(_render_after_post=True)

    # ดึง Setting ทั้งหมดเรียงตาม org_id
    all_settings = (
        db.session.query(PettyCashSetting)
        .order_by(PettyCashSetting.org_id.asc(), PettyCashSetting.fiscal_year.desc(), PettyCashSetting.id.desc())
        .all()
    )

    # จัดกลุ่ม Setting ตาม org_id
    settings_by_org = {}
    for setting in all_settings:
        settings_by_org.setdefault(setting.org_id, []).append(setting)

    # เลือก Setting ที่จะนำมาแสดงผล:
    # 1. ยึดข้อมูลของปีงบประมาณปัจจุบัน (current_fiscal_year) ก่อน
    # 2. ถ้ายังไม่มีของปีปัจจุบัน ให้เลือกปีล่าสุดที่มีแทน
    display_settings = []
    for org_id, org_settings in settings_by_org.items():
        current_setting = next((s for s in org_settings if s.fiscal_year == current_fiscal_year), None)
        if current_setting:
            display_settings.append(current_setting)
        elif org_settings:
            display_settings.append(org_settings[0]) # org_settings ถูกเรียง fiscal_year.desc() ไว้แล้ว

    display_settings.sort(
        key=lambda setting: (
            getattr(setting, "department_name", "ไม่พบข้อมูลหน่วยงาน") or "ไม่พบข้อมูลหน่วยงาน",
            getattr(setting, "fiscal_year", 0) or 0,
            0 if getattr(setting, "id", None) else 1,
        )
    )

    setting_org_ids = {setting.id: setting.org_id for setting in display_settings if getattr(setting, "id", None)}
    setting_custodian_ids = {setting.id: setting.custodian_id for setting in display_settings if getattr(setting, "id", None)}

    # Summarize petty-cash requests across all fiscal years by department.
    # Seed the summary from every setting so years/departments with no requests
    # yet are still shown with zero totals.
    request_summary = {}
    for setting in all_settings:
        key = (setting.fiscal_year, setting.org_id)
        request_summary[key] = {
            "fiscal_year": setting.fiscal_year,
            "department_name": setting.department_name or "ไม่พบข้อมูลหน่วยงาน",
            "budget": Decimal(setting.budget),
            "request_count": 0,
            "used_amount": Decimal("0.00"),
        }

    history_requests = (
        db.session.query(FundRequest)
        .filter(
            FundRequest.form_type == FUND_REQUEST_FORM_PETTY_CASH,
            FundRequest.is_legacy_import.is_(False),
            FundRequest.petty_cash_setting_id.isnot(None),
            FundRequest.status_id.notin_(_status_ids("fund_request", [
                "PENDING",
                "CLAIM_CANCELLED",
                "REJECTED",
            ])),
            FundRequest.request_date.isnot(None),
        )
        .all()
    )

    for fund_request in history_requests:
        setting = getattr(fund_request, "petty_cash_setting", None)
        if setting is None:
            continue

        fiscal_year = convert_to_fiscal_year(fund_request.request_date)
        budget = _petty_cash_history_budget(fund_request)
        key = (fiscal_year, setting.org_id)
        summary = request_summary.setdefault(
            key,
            {
                "fiscal_year": fiscal_year,
                "department_name": setting.department_name or "ไม่พบข้อมูลหน่วยงาน",
                "budget": budget,
                "request_count": 0,
                "used_amount": Decimal("0.00"),
            },
        )
        summary["request_count"] += 1
        summary["used_amount"] += Decimal(fund_request.amount or 0)

    # Only show departments and fiscal years with actual request history.
    history_summary = sorted(
        request_summary.values(),
        key=lambda item: (-item["fiscal_year"], item["department_name"]),
    )

    claim_details = (
        db.session.query(PettyCashClaimDetail)
        .filter(PettyCashClaimDetail.status_id == _status_id("petty_cash_claim", code="APPROVED"))
        .order_by(PettyCashClaimDetail.created_at.desc())
        .all()
    )
    claim_details = [
        claim
        for claim in claim_details
        if getattr(claim, "created_at", None)
        and convert_to_fiscal_year(claim.created_at.date()) == current_fiscal_year
        and not _claim_has_only_category_six(claim)
    ]

    parcel_return_details = (
        db.session.query(ParcelReturnDetail)
        .filter(
            ParcelReturnDetail.fund_request_id.isnot(None),
            ParcelReturnDetail.status_id == _status_id("parcel_return", code=PARCEL_RETURN_CONFIRMED_CODE),
            ~ParcelReturnDetail.closing_links.any(is_active=True),
        )
        .order_by(ParcelReturnDetail.created_at.desc(), ParcelReturnDetail.id.desc())
        .all()
    )
    parcel_return_details = [
        parcel
        for parcel in parcel_return_details
        if getattr(parcel, "created_at", None)
        and convert_to_fiscal_year(parcel.created_at.date()) == current_fiscal_year
    ]
    for parcel in parcel_return_details:
        _attach_parcel_return_context(parcel)

    dept_summary = {}
    for s in display_settings:
        summary = _calculate_petty_cash_balance_summary(s)
        summary["setting"] = s
        # Use the setting primary key as the canonical summary key so the
        # template is not dependent on a mutable department name string.
        dept_summary[getattr(s, "id", None)] = summary

    for claim in claim_details:
        _attach_petty_cash_claim_context(claim)
        setting_id = claim.petty_cash_setting_id or (claim.setting.id if claim.setting else None)

        if setting_id not in dept_summary:
            if claim.setting:
                summary = _calculate_petty_cash_balance_summary(claim.setting)
            else:
                summary = {
                    "setting": None,
                    "total_claims": 0,
                    "total_spent": Decimal("0.00"),
                    "total_amount": Decimal("0.00"),
                    "remaining_budget": Decimal("0.00"),
                    "initial_budget": Decimal("0.00"),
                }
            summary["setting"] = claim.setting
            dept_summary[setting_id] = summary

    return render_template(
        "petty_cash_settings.html",
        settings=display_settings,
        claim_details=claim_details,
        parcel_return_details=parcel_return_details,
        dept_summary=dept_summary,
        bank_account_options=bank_account_options,
        bank_account_values=bank_account_values,
        org_options=org_options,
        staff_options=staff_options,
        setting_org_ids=setting_org_ids,
        setting_custodian_ids=setting_custodian_ids,
        history_summary=history_summary,
        current_fiscal_year=current_fiscal_year,
        cash_mng_finance_open=_is_cash_mng_finance_open(),
    )


@bp.route("/finance/petty-cash-settings/finance-state", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def toggle_cash_mng_finance_state():
    action = (request.form.get("action") or "").strip().lower()
    if action not in {"open", "close"}:
        return _validation_error_response("คำสั่งเปิด/ปิดปีงบประมาณไม่ถูกต้อง")

    state = db.session.query(CashManagementFinanceState).filter_by(id=1).first()
    if state is None:
        state = CashManagementFinanceState(id=1)
        db.session.add(state)

    state.is_open = action == "open"
    state.updated_at = datetime.now(ZoneInfo("Asia/Bangkok"))
    db.session.commit()
    flash(
        "เปิดปีงบประมาณเงินสดย่อยเรียบร้อยแล้ว"
        if state.is_open
        else "ปิดปีงบประมาณเงินสดย่อยเรียบร้อยแล้ว",
        "success",
    )
    return redirect(url_for("advance_payment.finance_dashboard"))


def _carryover_amount(value):
    raw = (value or "").replace(",", "").strip()
    if raw == "":
        return None
    try:
        amount = Decimal(raw)
    except Exception:
        raise ValueError("จำนวนเงินไม่ถูกต้อง")
    if amount < 0:
        raise ValueError("จำนวนเงินต้องไม่ติดลบ")
    return amount.quantize(Decimal("0.01"))


def _petty_cash_top_up_difference(current_budget, previous_budget):
    """Return the default transfer amount for the new fiscal year."""
    current_amount = Decimal(str(current_budget or 0))
    previous_amount = Decimal(str(previous_budget or 0))
    return (current_amount - previous_amount).quantize(Decimal("0.01"))


def _partition_petty_cash_transfer_rows(rows):
    """Group rows by their saved type or their suggested budget difference."""
    top_up_rows = [
        row for row in rows
        if row.transfer_type in (PETTY_CASH_TRANSFER_NONE, PETTY_CASH_TRANSFER_TOP_UP)
    ]
    reduction_rows = [row for row in rows if row.transfer_type == PETTY_CASH_TRANSFER_REDUCTION]
    return top_up_rows, reduction_rows


def _petty_cash_top_up_amount(value):
    raw = (value or "").replace(",", "").strip()
    if not raw:
        raise ValueError("กรุณาระบุส่วนต่าง")
    try:
        amount = Decimal(raw)
    except Exception as exc:
        raise ValueError("จำนวนเงินส่วนต่างไม่ถูกต้อง") from exc
    if not amount.is_finite():
        raise ValueError("จำนวนเงินส่วนต่างไม่ถูกต้อง")
    if amount < 0:
        raise ValueError("จำนวนเงินส่วนต่างต้องไม่ติดลบ")
    return amount.quantize(Decimal("0.01"))


def _petty_cash_transfer_type(value, amount):
    try:
        transfer_type = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("ประเภทการปรับวงเงินไม่ถูกต้อง") from exc
    if transfer_type == PETTY_CASH_TRANSFER_NONE and amount == 0:
        return transfer_type
    if transfer_type in (PETTY_CASH_TRANSFER_TOP_UP, PETTY_CASH_TRANSFER_REDUCTION) and amount > 0:
        return transfer_type
    raise ValueError("ประเภทและจำนวนเงินส่วนต่างไม่สอดคล้องกัน")


def _single_reduction_request(requests_by_setting_id, setting_id):
    matching_requests = requests_by_setting_id.get(setting_id, [])
    if len(matching_requests) != 1:
        raise ValueError("ต้องมีใบเบิกลดวงเงินของหน่วยงานนี้เพียงหนึ่งใบ")
    return matching_requests[0]


@bp.route("/finance/petty-cash-fiscal-year-top-up-transfers", methods=["GET", "POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def petty_cash_fiscal_year_top_up_transfers():
    """Record annual petty-cash top-up transfers for the current settings."""
    current_fiscal_year = _current_petty_cash_fiscal_year()
    previous_fiscal_year = current_fiscal_year - 1
    current_settings = (
        db.session.query(PettyCashSetting)
        .filter(PettyCashSetting.fiscal_year == current_fiscal_year)
        .order_by(PettyCashSetting.org_id.asc(), PettyCashSetting.id.asc())
        .all()
    )
    settings_by_id = {setting.id: setting for setting in current_settings}

    previous_carryovers = (
        db.session.query(PettyCashFiscalYearCarryover)
        .filter(
            PettyCashFiscalYearCarryover.source_fiscal_year == previous_fiscal_year,
            PettyCashFiscalYearCarryover.target_fiscal_year == current_fiscal_year,
            PettyCashFiscalYearCarryover.org_id.in_(
                [setting.org_id for setting in current_settings]
            ),
        )
        .all()
        if current_settings
        else []
    )
    previous_carryover_by_org_id = {
        carryover.org_id: carryover for carryover in previous_carryovers
    }

    transfers = (
        db.session.query(PettyCashFiscalYearTopUpTransfer)
        .filter(
            PettyCashFiscalYearTopUpTransfer.petty_cash_setting_id.in_(
                list(settings_by_id)
            )
        )
        .all()
        if settings_by_id
        else []
    )
    transfers_by_setting_id = {
        transfer.petty_cash_setting_id: transfer for transfer in transfers
    }

    reduction_requests = (
        db.session.query(FundRequest)
        .filter(
            FundRequest.form_type == FUND_REQUEST_FORM_REDUCTION,
            FundRequest.is_legacy_import.is_(False),
            FundRequest.petty_cash_setting_id.in_(list(settings_by_id)),
        )
        .order_by(FundRequest.created_at.desc(), FundRequest.id.desc())
        .all()
        if settings_by_id
        else []
    )
    reduction_requests_by_setting_id = {}
    for fund_request in reduction_requests:
        reduction_requests_by_setting_id.setdefault(
            fund_request.petty_cash_setting_id, []
        ).append(fund_request)

    if request.method == "POST":
        try:
            raw_setting_id = (request.form.get("setting_id") or "").strip()
            setting_id = int(raw_setting_id) if raw_setting_id.isdigit() else None
            if setting_id not in settings_by_id:
                raise ValueError("ไม่พบข้อมูลหน่วยงานของปีงบประมาณปัจจุบัน")

            amount = _petty_cash_top_up_amount(request.form.get("transfer_amount"))
            transfer_type = _petty_cash_transfer_type(
                request.form.get("transfer_type"), amount
            )
            reduction_request = None
            if transfer_type == PETTY_CASH_TRANSFER_REDUCTION:
                reduction_request = _single_reduction_request(
                    reduction_requests_by_setting_id, setting_id
                )
                if reduction_request.request_date is None:
                    raise ValueError("ต้องบันทึกวันที่เบิกเงินของใบเบิกลดวงเงินก่อน")
                if amount != _money_decimal(reduction_request.amount):
                    raise ValueError("ยอดลดวงเงินต้องตรงกับยอดใบเบิกลดวงเงิน")
            raw_transferred_at = (request.form.get("transferred_at") or "").strip()
            try:
                transferred_at = parse_date(raw_transferred_at) if raw_transferred_at else None
            except ValueError as exc:
                raise ValueError("วันที่โอนหรือได้รับเงินไม่ถูกต้อง") from exc
            if transfer_type == PETTY_CASH_TRANSFER_NONE and transferred_at is not None:
                raise ValueError("รายการไม่มีการโอนไม่ควรมีวันที่โอนเงินสำเร็จ")
            if transfer_type == PETTY_CASH_TRANSFER_REDUCTION and transferred_at is None:
                raise ValueError("กรุณาระบุวันที่ได้รับเงินคืนจริง")

            transfer = transfers_by_setting_id.get(setting_id)
            if transfer is None:
                transfer = PettyCashFiscalYearTopUpTransfer(
                    petty_cash_setting_id=setting_id,
                )
            transfer.transfer_type = transfer_type
            transfer.transfer_amount = amount
            transfer.fund_request_id = reduction_request.id if reduction_request else None
            transfer.transferred_at = transferred_at
            db.session.add(transfer)

            db.session.commit()
            flash("บันทึกข้อมูลการปรับวงเงินของหน่วยงานเรียบร้อยแล้ว", "success")
            return redirect(url_for("advance_payment.petty_cash_fiscal_year_top_up_transfers"))
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Unable to save petty-cash fiscal-year top-up transfers")
            flash("เกิดข้อผิดพลาดในการบันทึกข้อมูล กรุณาลองใหม่อีกครั้ง", "danger")

    rows = []
    for setting in current_settings:
        previous_carryover = previous_carryover_by_org_id.get(setting.org_id)
        previous_budget = (
            previous_carryover.finance_budget
            if previous_carryover is not None
            else None
        )
        transfer = transfers_by_setting_id.get(setting.id)
        suggested_difference = _petty_cash_top_up_difference(
            setting.budget, previous_budget
        )
        transfer_type = (
            transfer.transfer_type
            if transfer is not None
            else (
                PETTY_CASH_TRANSFER_TOP_UP if suggested_difference > 0
                else PETTY_CASH_TRANSFER_REDUCTION if suggested_difference < 0
                else PETTY_CASH_TRANSFER_NONE
            )
        )
        matching_requests = reduction_requests_by_setting_id.get(setting.id, [])
        reduction_request = matching_requests[0] if len(matching_requests) == 1 else None
        if transfer is not None:
            transfer_amount = transfer.transfer_amount
        elif transfer_type == PETTY_CASH_TRANSFER_REDUCTION and reduction_request is not None:
            transfer_amount = reduction_request.amount
        else:
            transfer_amount = abs(suggested_difference)
        display_transferred_at = transfer.transferred_at if transfer is not None else None
        rows.append(
            SimpleNamespace(
                setting=setting,
                previous_carryover=previous_carryover,
                previous_budget=previous_budget,
                transfer=transfer,
                transfer_type=transfer_type,
                transfer_amount=transfer_amount,
                reduction_request=reduction_request,
                reduction_request_count=len(matching_requests),
                display_transferred_at=display_transferred_at,
            )
        )

    top_up_rows, reduction_rows = _partition_petty_cash_transfer_rows(rows)

    return render_template(
        "petty_cash_fiscal_year_top_up_transfers.html",
        rows=rows,
        top_up_rows=top_up_rows,
        reduction_rows=reduction_rows,
        transfer_records=transfers,
        current_fiscal_year=current_fiscal_year,
        previous_fiscal_year=previous_fiscal_year,
    )


@bp.route("/petty-cash/fiscal-year-carryover", methods=["GET", "POST"])
@module_system_required(FINANCE_SYSTEM)
def petty_cash_fiscal_year_carryover():
    """หน้ากรอกข้อมูลยกยอดเงินสดย่อยสำหรับฝ่ายการเงิน."""
    source_fiscal_year = _current_petty_cash_fiscal_year() -1
    target_fiscal_year = source_fiscal_year + 1

    rows = db.session.query(PettyCashFiscalYearCarryover).filter_by(
        source_fiscal_year=source_fiscal_year,
        target_fiscal_year=target_fiscal_year,
    ).order_by(PettyCashFiscalYearCarryover.org_id.asc()).all()

    if request.method == "POST":
        try:
            org_ids = request.form.getlist("org_id[]")
            budgets = request.form.getlist("finance_budget[]")
            pending_transfers = request.form.getlist("finance_pending_transfer[]")
            bank_balances = request.form.getlist("custodian_bank_balance[]")
            cash_on_hands = request.form.getlist("custodian_cash_on_hand[]")
            pending_budgets = request.form.getlist("custodian_pending_budget[]")
            seen_org_ids = set()
            for index, raw_org_id in enumerate(org_ids):
                org_id = int(raw_org_id) if raw_org_id.isdigit() else None
                if not org_id:
                    raise ValueError(f"แถวที่ {index + 1} กรุณาเลือกหน่วยงาน")
                if org_id in seen_org_ids:
                    raise ValueError("ไม่สามารถเพิ่มหน่วยงานเดิมซ้ำในรายการเดียวกันได้")
                seen_org_ids.add(org_id)
                carryover = db.session.query(PettyCashFiscalYearCarryover).filter_by(
                    org_id=org_id,
                    source_fiscal_year=source_fiscal_year,
                    target_fiscal_year=target_fiscal_year,
                ).first()
                if carryover is None:
                    carryover = PettyCashFiscalYearCarryover(
                        org_id=org_id,
                        source_fiscal_year=source_fiscal_year,
                        target_fiscal_year=target_fiscal_year,
                    )
                carryover.finance_budget = _carryover_amount(budgets[index] if index < len(budgets) else "")
                carryover.finance_pending_transfer = _carryover_amount(pending_transfers[index] if index < len(pending_transfers) else "")
                carryover.custodian_bank_balance = _carryover_amount(bank_balances[index] if index < len(bank_balances) else "")
                carryover.custodian_cash_on_hand = _carryover_amount(cash_on_hands[index] if index < len(cash_on_hands) else "")
                carryover.custodian_pending_budget = _carryover_amount(pending_budgets[index] if index < len(pending_budgets) else "")
                carryover.finance_updated_at = datetime.now(ZoneInfo("Asia/Bangkok"))
                carryover.custodian_updated_at = carryover.finance_updated_at
                db.session.add(carryover)
            db.session.commit()
            flash("บันทึกข้อมูลยกยอดเงินสดย่อยเรียบร้อยแล้ว", "success")
            return redirect(url_for("advance_payment.petty_cash_fiscal_year_carryover"))
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "danger")

    return render_template(
        "petty_cash_fiscal_year_carryover.html",
        rows=rows or [PettyCashFiscalYearCarryover(
            source_fiscal_year=source_fiscal_year,
            target_fiscal_year=target_fiscal_year,
        )],
        org_options=db.session.query(Org).order_by(Org.name.asc()).all(),
        source_fiscal_year=source_fiscal_year,
        target_fiscal_year=target_fiscal_year,
    )


@bp.route("/api/custodian/suggest", methods=["GET"])
@module_system_required(FINANCE_SYSTEM)
def suggest_custodian():
    """ API สำหรับแนะนำชื่อผู้รักษาเงินสดย่อย จากชื่อหน่วยงาน """
    dept_name = request.args.get("department_name", "").strip()
    if not dept_name:
        return jsonify({"custodian_name": ""})

    dept_data = get_department_data_service(dept_name)
    if dept_data and "account_controller" in dept_data:
        controller_name = dept_data["account_controller"].get("name", "")
        if controller_name and "..." not in controller_name:
            return jsonify({"custodian_name": controller_name})

    org = _resolve_org_by_department_name(dept_name)
    setting = (
        db.session.query(PettyCashSetting)
        .filter_by(org_id=org.id, fiscal_year=_current_petty_cash_fiscal_year(), valid=True)
        .first()
        if org
        else None
    )
    if setting and setting.custodian_name:
        return jsonify({"custodian_name": setting.custodian_name})

    return jsonify({"custodian_name": ""})

@bp.route("/api/petty-cash-options", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def api_petty_cash_options():
    q = request.args.get("q", "").strip()
    query = db.session.query(PettyCashSetting).filter(
        PettyCashSetting.valid == True,
        PettyCashSetting.fiscal_year == _current_petty_cash_fiscal_year(),
    )
    settings = query.all()
    if q:
        settings = [s for s in settings if q.casefold() in (s.department_name or "ไม่พบข้อมูลชื่อหน่วยงาน").casefold()]
    results = [
        {
            "id": s.id,
            "department_name": s.department_name,
            "budget": float(s.budget),
            "account_number": s.account_number
        }
        for s in settings
    ]
    return jsonify(results)

def _closing_document_result(searched_doc, *, include_details=True):
    """Prepare totals and historical links for one closing document."""
    doc_returns = [
        link.ticket_return for link in searched_doc.links
        if link.ticket_return is not None and link.ticket_return.status_id != _status_id_for_record(link.ticket_return, "DRAFT")
    ]
    doc_parcel_returns = [
        link.parcel_return for link in searched_doc.links
        if link.parcel_return is not None and link.parcel_return.status_id != _status_id_for_record(link.parcel_return, "DRAFT")
    ]
    doc_petty_cash = [
        link.claim for link in searched_doc.links
        if link.claim is not None and link.claim.status_id != _status_id_for_record(link.claim, "DRAFT")
    ]

    if include_details:
        for petty in doc_petty_cash:
            related_claim = _attach_petty_cash_claim_context(petty)
            petty.amount = _money_decimal(petty.total_amount)
            petty.department_name = (
                petty.setting.department_name
                if petty.setting
                else (petty.user.department if petty.user else "ไม่ระบุ")
            )
            petty.requester_name = "-"
            petty.display_claim_number = "-"
            if related_claim:
                fund_request = related_claim.fund_request
                petty.requester_name = _fund_request_requester_name(fund_request, getattr(related_claim.user, "name", petty.requester_name)) if fund_request else (related_claim.user.name if related_claim.user else petty.requester_name)
                petty.display_claim_number = (
                    related_claim.claim_number
                    or (fund_request.ticket_number if fund_request and fund_request.ticket_number else None)
                    or f"PC-{related_claim.id}"
                )
                petty.name = petty.requester_name

        for ret in doc_returns:
            if not hasattr(ret, 'borrowing_ticket') or ret.borrowing_ticket is None:
                ret.borrowing_ticket = db.session.query(BorrowingTicket).filter_by(id=ret.ticket_id).first()

        for pr in doc_parcel_returns:
            _attach_parcel_return_context(pr)

    # Reopened documents use their new active total. Partly cancelled older
    # documents retain their original total until they are fully cancelled.
    current_links = [link for link in searched_doc.links if link.is_active]
    def category_totals(links):
        return _closing_document_category_totals(
            [link.ticket_return for link in links if link.ticket_return is not None],
            [link.parcel_return for link in links if link.parcel_return is not None],
            [link.claim for link in links if link.claim is not None],
        )
    current_totals = category_totals(current_links)
    petty_cash_total, loan_total = (
        current_totals
        if searched_doc.is_active and sum(current_totals) == searched_doc.total_amount
        else category_totals(searched_doc.links)
    )
    return {
        "doc": searched_doc,
        "can_edit": _closing_document_can_edit(searched_doc),
        "returns": doc_returns,
        "parcel_returns": doc_parcel_returns,
        "petty_cash": doc_petty_cash,
        "historical_return_ids": {link.ticket_return_id for link in searched_doc.links if not link.is_active},
        "historical_parcel_ids": {link.parcel_return_id for link in searched_doc.links if not link.is_active},
        "historical_claim_ids": {link.claim_id for link in searched_doc.links if not link.is_active},
        "petty_cash_total": petty_cash_total,
        "loan_total": loan_total,
    }


def _closing_document_can_edit(closing_doc):
    """A closing document can change until any current item has been settled."""
    return not closing_doc.is_settled and not any(
        link.is_active and (
            link.record.status_id == _status_id_for_record(link.record, "SETTLED")
            or link.record.settled_at is not None
        )
        for link in closing_doc.links
    )


@bp.route("/finance/closing-documents/<int:closing_doc_id>", methods=["GET"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def closing_document_detail(closing_doc_id):
    closing_doc = db.session.get(ClosingDocument, closing_doc_id)
    if closing_doc is None:
        abort(404)
    return render_template(
        "closing_document_detail.html",
        result=_closing_document_result(closing_doc),
        search_closing_number=request.args.get("search_closing_number", "").strip(),
        closing_page=max(request.args.get("page", 1, type=int), 1),
    )


@bp.route("/finance/closing-management", methods=["GET", "POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def closing_management(_render_after_post=False, _forced_search_closing_number=None):
    search_closing_number = (
        _forced_search_closing_number
        if _forced_search_closing_number is not None
        else request.args.get("search_closing_number", "").strip()
    )
    searched_closing_results = []
    show_closing_list = bool(search_closing_number) or request.args.get("view") == "documents"
    closing_page = max(request.args.get("page", 1, type=int), 1)
    closing_page_size = 25
    closing_total = 0
    edit_closing_doc = None
    edit_return_ids, edit_parcel_ids, edit_claim_ids = set(), set(), set()
    if request.method == "GET" and "edit_closing_doc_id" in request.args:
        edit_doc_id = request.args.get("edit_closing_doc_id", type=int)
        if edit_doc_id is None:
            abort(404)
        edit_closing_doc = db.session.get(ClosingDocument, edit_doc_id)
        if edit_closing_doc is None:
            abort(404)
        if not _closing_document_can_edit(edit_closing_doc):
            return _validation_error_response("ไม่สามารถแก้ไขฎีกาที่มีรายการล้างลูกหนี้แล้ว")
        edit_return_ids = {link.ticket_return_id for link in edit_closing_doc.links if link.is_active and link.ticket_return_id is not None}
        edit_parcel_ids = {link.parcel_return_id for link in edit_closing_doc.links if link.is_active and link.parcel_return_id is not None}
        edit_claim_ids = {link.claim_id for link in edit_closing_doc.links if link.is_active and link.claim_id is not None}

    # The successful POST renders this view again; load the list then as well,
    # so switching to the documents tab shows the newly created document.
    if request.method == "GET" or show_closing_list or _render_after_post:
        closing_query = db.session.query(ClosingDocument)
        if search_closing_number:
            closing_query = closing_query.filter(ClosingDocument.document_number.contains(search_closing_number))
        closing_total = closing_query.count()
        closing_page = min(closing_page, max(1, (closing_total + closing_page_size - 1) // closing_page_size))
        searched_docs = (
            closing_query.order_by(ClosingDocument.filing_date.desc(), ClosingDocument.id.desc())
            .offset((closing_page - 1) * closing_page_size)
            .limit(closing_page_size)
            .all()
        )

        for searched_doc in searched_docs:
            searched_closing_results.append(_closing_document_result(searched_doc, include_details=False))

    if request.method == "POST" and not _render_after_post:
        document_number = request.form.get("document_number", "").strip()
        edit_doc_id = request.form.get("edit_closing_doc_id", type=int)
        edit_doc = None
        if edit_doc_id is not None:
            edit_doc = db.session.query(ClosingDocument).filter_by(id=edit_doc_id).with_for_update().first()
            if edit_doc is None or not _closing_document_can_edit(edit_doc):
                return _validation_error_response("ฎีกานี้ไม่อยู่ในสถานะที่แก้ไขได้")
        try:
            filing_date = parse_date(request.form.get("filing_date", ""))
            selections = [
                (ReturnDetail, {int(value) for value in request.form.getlist("return_ids[]")}),
                (ParcelReturnDetail, {int(value) for value in request.form.getlist("parcel_return_ids[]")}),
                (PettyCashClaimDetail, {int(value) for value in request.form.getlist("petty_claim_ids[]")}),
            ]
        except (ValueError, TypeError):
            return _validation_error_response("วันที่หรือรายการตั้งฎีกาไม่ถูกต้อง")
        if not document_number or len(document_number) > 255:
            return _validation_error_response("กรุณาระบุเลขที่ฎีกาให้ถูกต้อง")
        if edit_doc is None and not any(ids for _, ids in selections):
            return _validation_error_response("กรุณาเลือกรายการตั้งฎีกา")
        if edit_doc is not None and not any(ids for _, ids in selections) and request.form.get("confirm_empty_edit") != "1":
            return _validation_error_response("กรุณายืนยันการแก้ไขฎีกาให้เหลือ 0 รายการ")
        if edit_doc is not None and document_number != edit_doc.document_number:
            return _validation_error_response("การแก้ไขฎีกาต้องใช้เลขฎีกาเดิม")
        if edit_doc is None and db.session.query(ClosingDocument).filter_by(document_number=document_number).first():
            return _validation_error_response("ในระบบมีเลขที่ฎีกานี้อยู่แล้ว กรุณาตรวจสอบข้อมูลอีกครั้ง")

        selected_records = []
        for model, ids in selections:
            records = db.session.query(model).filter(model.id.in_(ids)).with_for_update().all()
            invalid_status = any(
                not (edit_doc is not None and record.closing_document is edit_doc) and (
                    not _parcel_return_ready_for_closing(record)
                    if isinstance(record, ParcelReturnDetail)
                    else record.status_id != _status_id_for_record(
                        record,
                        CASH_TRANSFER_CODE
                        if isinstance(record, PettyCashClaimDetail)
                        else "APPROVED",
                    )
                )
                for record in records
            )
            if len(records) != len(ids) or invalid_status or any(
                record.closing_document is not None and record.closing_document is not edit_doc
                for record in records
            ):
                db.session.rollback()
                return _validation_error_response("มีรายการที่ไม่พร้อมตั้งฎีกาหรือผูกกับฎีกาอื่นแล้ว กรุณาตรวจสอบอีกครั้ง")
            selected_records.extend(records)

        total_amount = sum((record.total_amount if isinstance(record, PettyCashClaimDetail)
                            else record.closing_amount if isinstance(record, ReturnDetail)
                            else record.amount_spent) or Decimal("0") for record in selected_records)
        updated_ticket_ids = set()
        updated_fund_request_ids = set()
        if edit_doc is not None:
            selected_ids_by_type = {
                ReturnDetail: selections[0][1],
                ParcelReturnDetail: selections[1][1],
                PettyCashClaimDetail: selections[2][1],
            }
            for link in edit_doc.links:
                if not link.is_active:
                    continue
                record = link.record
                if record.id in selected_ids_by_type[type(record)]:
                    continue
                # Editing corrects a mistaken selection. Remove the link so it
                # does not become history; cancellation keeps its inactive link.
                link.is_active = False
                db.session.delete(link)
                record.settled_at = None
                if link.ticket_return_id is not None:
                    record.status_id = _status_id_for_record(record, "APPROVED")
                    updated_ticket_ids.update(_return_ticket_ids(record))
                elif link.parcel_return_id is not None:
                    record.status_id = _status_id_for_record(record, _parcel_return_status_after_closing_cancel(record))
                    updated_ticket_ids.update(_parcel_return_ticket_ids(record))
                    if record.fund_request_id:
                        updated_fund_request_ids.add(record.fund_request_id)
                else:
                    record.status_id = _status_id_for_record(record, CASH_TRANSFER_CODE)
            new_closing_doc = edit_doc
            new_closing_doc.filing_date = filing_date
            new_closing_doc.total_amount = total_amount
            new_closing_doc.is_active = bool(selected_records)
            new_closing_doc.settled_at = None
        else:
            new_closing_doc = ClosingDocument(
                document_number=document_number, filing_date=filing_date,
                total_amount=total_amount, created_at=datetime.now(),
            )
            db.session.add(new_closing_doc)
        for record in selected_records:
            if not isinstance(record, PettyCashClaimDetail):
                record.status_id = _status_id_for_record(record, "CLOSING")
            record.settled_at = None
            record.closing_document = new_closing_doc
            if isinstance(record, ReturnDetail):
                updated_ticket_ids.update(_return_ticket_ids(record))
            elif isinstance(record, ParcelReturnDetail):
                updated_ticket_ids.update(_parcel_return_ticket_ids(record))
        for fund_request_id in updated_fund_request_ids:
            _recalculate_fund_request_submission_status(fund_request_id)
        for ticket_id in updated_ticket_ids:
            _recalculate_borrowing_ticket_status(
                ticket_id,
                commit=False,
                notify=False,
                recalculate_settlement=False,
            )
        _recalculate_borrowing_ticket_settlement(updated_ticket_ids)
        db.session.commit()
        if edit_doc is not None and not selected_records:
            flash(f"ยกเลิกการใช้ฎีกาเลขที่ {document_number} เรียบร้อยแล้ว")
        else:
            action = "แก้ไขฎีกา" if edit_doc is not None else "บันทึกเอกสารตั้งฎีกา"
            flash(f"{action}เลขที่ {document_number} ยอดรวม {total_amount:,.2f} บาท สำเร็จ")
        return closing_management(
            _render_after_post=True,
            _forced_search_closing_number=document_number if edit_doc is not None else None,
        )

    # --- ส่วนการดึงข้อมูลเพื่อแสดงผล (GET) ---
    proofed_records = (
        db.session.query(ReturnDetail)
        .filter(
            ReturnDetail.status_id == _status_id("return_detail", code="APPROVED"),
            ~ReturnDetail.closing_links.any(is_active=True),
            db.session.query(ReturnReceiptItem.id)
            .filter(
                ReturnReceiptItem.return_detail_id == ReturnDetail.id,
                ReturnReceiptItem.is_cash.is_(False),
                ~and_(
                    func.trim(ReturnReceiptItem.store_name) == "-",
                    func.trim(ReturnReceiptItem.description) == "เงินเหลือส่งใช้เงินยืม",
                ),
            )
            .exists(),
        )
        .all()
    )
    if edit_closing_doc is not None:
        proofed_records.extend(link.ticket_return for link in edit_closing_doc.links if link.is_active and link.ticket_return is not None)
    processed_records = []
    for record in proofed_records:
        closing_amount = record.closing_amount
        if closing_amount == 0:
            continue
        ticket = db.session.query(BorrowingTicket).filter_by(id=record.ticket_id).first()
        processed_records.append({
            "id": record.id,
            "ticket_id": record.ticket_id,
            "borrowing_ticket_purpose": ticket.borrowing_ticket_purpose if ticket else "N/A",
            "borrowing_ticket_number": ticket.number if ticket else "N/A",
            "borrower_name": (ticket.borrower_name or getattr(_get_user_by_id(getattr(ticket, "borrower_id", None)), "name", "")) if ticket else "N/A",
            "amount_spent": float(record.amount_spent or 0),
            "closing_amount": float(closing_amount),
            "cash_amount": float(sum(
                item.amount or 0
                for item in record.receipt_items
                if item.is_cash or (
                    (item.store_name or "").strip() == "-"
                    and (item.description or "").strip() == "เงินเหลือส่งใช้เงินยืม"
                )
            )),
            "status": status_name_for_record(record),
            "status_code": status_code_for_record(record),
            "created_at": record.created_at,
        })

    proofed_parcels = (
        db.session.query(ParcelReturnDetail)
        .filter(
            ~ParcelReturnDetail.closing_links.any(is_active=True),
            or_(
                and_(
                    ParcelReturnDetail.fund_request_id.is_(None),
                    ParcelReturnDetail.status_id == _status_id("parcel_return", code=PARCEL_RETURN_CONFIRMED_CODE),
                ),
                and_(
                    ParcelReturnDetail.fund_request_id.isnot(None),
                    ParcelReturnDetail.status_id == _status_id("parcel_return", code=CASH_TRANSFER_CODE),
                ),
            ),
        )
        .all()
    )
    if edit_closing_doc is not None:
        proofed_parcels.extend(link.parcel_return for link in edit_closing_doc.links if link.is_active and link.parcel_return is not None)
    processed_parcels = []
    for pr in proofed_parcels:
        _attach_parcel_return_context(pr)
        ticket = getattr(pr, "borrowing_ticket", None)
        fund_request = getattr(pr, "fund_request", None)
        borrower_name = "N/A"
        borrowing_ticket_number = "N/A"
        borrowing_ticket_purpose = "N/A"
        display_ticket_id = getattr(pr, "display_ticket_id", None)

        if ticket:
            borrowing_ticket_number = ticket.number if ticket.number else "N/A"
            borrowing_ticket_purpose = ticket.borrowing_ticket_purpose
            borrower_name = (
                ticket.borrower_name
                or getattr(_get_user_by_id(getattr(ticket, "borrower_id", None)), "name", "")
                or borrower_name
            )
        elif fund_request:
            borrowing_ticket_number = fund_request.ticket_number if fund_request.ticket_number else "ไม่พบข้อมูล"
            borrowing_ticket_purpose = fund_request.purpose or "ไม่พบข้อมูล"
            borrower_name = _fund_request_requester_name(fund_request, borrower_name)

        processed_parcels.append({
            "id": pr.id,
            "ticket_id": pr.ticket_id,
            "fund_request_id": pr.fund_request_id,
            "display_ticket_id": display_ticket_id,
            "borrowing_ticket_purpose": borrowing_ticket_purpose,
            "borrowing_ticket_number": borrowing_ticket_number,
            "borrower_name": borrower_name,
            "amount_spent": float(pr.amount_spent or 0),
            "items_description": pr.items_description,
            "type_label": pr.type_label,
            "status": status_name_for_record(pr),
            "status_code": status_code_for_record(pr),
            "created_at": pr.created_at,
        })

    # ดึงรายการเงินสดย่อยที่มีสถานะเป็น transferred เพื่อนำไปแสดงในตารางที่ 3
    transferred_petty_claims = db.session.query(PettyCashClaimDetail).filter(
        PettyCashClaimDetail.status_id == _status_id("petty_cash_claim", code=CASH_TRANSFER_CODE),
        ~PettyCashClaimDetail.closing_links.any(is_active=True),
    ).all()
    if edit_closing_doc is not None:
        transferred_petty_claims.extend(link.claim for link in edit_closing_doc.links if link.is_active and link.claim is not None)
    for petty in transferred_petty_claims:
        _attach_petty_cash_claim_context(petty)

    all_petty_settings = db.session.query(PettyCashSetting).all()

    return render_template(
        "closing_management.html",
        search_closing_number=search_closing_number,
        show_closing_list=show_closing_list,
        closing_page=closing_page,
        closing_page_size=closing_page_size,
        closing_total=closing_total,
        searched_closing_results=searched_closing_results,
        records=processed_records,
        parcel_records=processed_parcels,
        transferred_petty_claims=transferred_petty_claims,
        pending_last_edit_records=[*proofed_records, *proofed_parcels, *transferred_petty_claims],
        all_petty_settings=all_petty_settings,
        edit_closing_doc=edit_closing_doc,
        edit_return_ids=edit_return_ids,
        edit_parcel_ids=edit_parcel_ids,
        edit_claim_ids=edit_claim_ids,
    )

@bp.route("/finance/returns/<int:return_id>/update-closing-doc", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def update_return_closing_doc(return_id):
    """ แก้ไขเลขฎีกาของใบคืนเงินชิ้นนี้ พร้อมบันทึกประวัติเดิม """
    return_detail = db.session.query(ReturnDetail).filter_by(id=return_id).with_for_update().first()
    if not return_detail or return_detail.status_id == _status_id_for_record(return_detail, "DRAFT"):
        abort(404)

    new_doc_number = request.form.get("new_document_number", "").strip()
    if not new_doc_number:
        flash("กรุณาระบุหมายเลขฎีกาใหม่", "danger")
        return redirect(request.referrer)

    current_doc = return_detail.closing_document
    if current_doc and current_doc.document_number == new_doc_number:
        return redirect(request.referrer or url_for("advance_payment.closing_management"))

    target_doc = db.session.query(ClosingDocument).filter_by(document_number=new_doc_number).with_for_update().first()
    if target_doc and not target_doc.is_active:
        flash("ไม่สามารถย้ายรายการไปฎีกาที่ถูกยกเลิกแล้ว", "danger")
        return redirect(request.referrer or url_for("advance_payment.closing_management"))
    if not target_doc:
        target_doc = ClosingDocument(
            document_number=new_doc_number,
            filing_date=date.today(),
            total_amount=0,
            created_at=datetime.now(),
        )
        db.session.add(target_doc)
        db.session.flush()

    if current_doc:
        current_doc = db.session.query(ClosingDocument).filter_by(id=current_doc.id).with_for_update().first()
        current_doc.total_amount = max(0, current_doc.total_amount - return_detail.closing_amount)
    target_doc.total_amount += return_detail.closing_amount
    return_detail.closing_document = target_doc
    return_detail.status_id = _status_id_for_record(return_detail, "CLOSING")

    db.session.commit()
    flash(f"อัปเดตเลขฎีกาเป็น {new_doc_number} เรียบร้อยแล้ว", "success")
    return redirect(request.referrer)

@bp.route("/returns/<int:return_id>/return-number", methods=["POST"])
@module_system_required(ADVANCE_PAYMENT_SYSTEM)
def update_return_number(return_id):
    return_detail = db.session.get(ReturnDetail, return_id)
    if return_detail is None:
        abort(404)
    if not _can_access_return_detail(_current_user_id(), return_detail):
        abort(403)

    return_number = request.form.get("return_number", "").strip()
    if len(return_number) > 255:
        abort(400, description="เลขอว. ขออนุมัติเบิกจ่ายต้องไม่เกิน 255 ตัวอักษร")
    return_detail.return_number = return_number or None
    db.session.commit()
    flash("บันทึกเลขอว. ขออนุมัติเบิกจ่ายเรียบร้อยแล้ว", "success")
    return redirect(url_for("advance_payment.return_proof_detail", return_id=return_id))


@bp.route("/finance/returns/<int:return_id>/proof")
@bp.route("/finance/returns/<int:return_id>/proof", endpoint="return_proof_detail")
@module_system_required({ADVANCE_PAYMENT_SYSTEM, FINANCE_SYSTEM})
def view_return_proof_detail(return_id):
    return_detail = db.session.query(ReturnDetail).get(return_id)
    if not return_detail:
        abort(404)
    if _selected_system() == FINANCE_SYSTEM and return_detail.status_id == _status_id_for_record(return_detail, "DRAFT"):
        abort(404)

    borrowing_ticket = db.session.query(BorrowingTicket).get(return_detail.ticket_id)
    if not borrowing_ticket:
        abort(404)

    if (
        _selected_system() == ADVANCE_PAYMENT_SYSTEM
        and not _can_access_return_detail(
            _current_user_id(), return_detail, borrowing_ticket
        )
    ):
        abort(403)

    _prepare_document_display_list(return_detail.documents)

    proof_files = (
        db.session.query(ReturnProofFile)
        .filter(ReturnProofFile.return_detail_id == return_id)
        .order_by(ReturnProofFile.id.asc())
        .all()
    )
    receipt_items = (
        db.session.query(ReturnReceiptItem)
        .filter(ReturnReceiptItem.return_detail_id == return_id)
        .order_by(ReturnReceiptItem.id.asc())
        .all()
    )
    return_detail.has_over_limit_item = _return_detail_has_over_limit_item(return_detail)

    # รองรับไฟล์หลักฐานเก่าที่มี return_detail_id แต่ไม่มี receipt_item_id
    linked_item_ids = {
        file.receipt_item.id
        for file in proof_files
        if file.receipt_item
    }
    unlinked_files = [file for file in proof_files if not file.receipt_item]
    unlinked_items = [item for item in receipt_items if item.id not in linked_item_ids]
    for file, item in zip(unlinked_files, unlinked_items):
        file.receipt_item = item

    # Render every receipt item, including items without an uploaded proof file.
    proof_file_by_item_id = {}
    orphan_proof_files = []
    for file in proof_files:
        item = getattr(file, "receipt_item", None)
        if item is None:
            orphan_proof_files.append(file)
        elif item.id not in proof_file_by_item_id:
            proof_file_by_item_id[item.id] = file

    proof_rows = []
    for item in receipt_items:
        file = proof_file_by_item_id.get(item.id)
        proof_rows.append(
            file
            or SimpleNamespace(
                id=None,
                receipt_item=item,
                proof_reference=None,
                filename=None,
                original_filename=None,
                created_at=None,
            )
        )
    proof_rows.extend(orphan_proof_files)

    return render_template(
        "return_proof_detail.html",
        return_detail=return_detail,
        borrowing_ticket=borrowing_ticket,
        proof_files=proof_rows,
        can_edit_return_detail=(
            _selected_system() == ADVANCE_PAYMENT_SYSTEM
            and _can_edit_return_detail(
                _current_user_id(), return_detail, borrowing_ticket
            )
        ),
        can_edit_return_number=(
            _selected_system() == ADVANCE_PAYMENT_SYSTEM
            and _can_access_return_detail(
                _current_user_id(), return_detail, borrowing_ticket
            )
        ),
        pdf_reference_options=_pdf_reference_options(),
        pdf_fiscal_year_default=convert_to_fiscal_year(datetime.now().date()),
    )

@bp.route(
    "/finance/ticket/<int:ticket_id>/note",
    methods=["POST"]
)
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def update_finance_note(ticket_id):

    ticket = db.session.query(
        BorrowingTicket
    ).get(ticket_id)

    ticket.finance_note = request.form.get(
        "finance_note",
        ""
    )

    db.session.commit()

    flash("Note saved")

    return verification_view(ticket_id)

@bp.errorhandler(CSRFError)
def csrf_error(error):
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify(
            ok=False,
            title="แบบฟอร์มหมดอายุ",
            message="แบบฟอร์มนี้หมดอายุแล้ว กรุณาโหลดหน้าเว็บใหม่ แล้วลองส่งข้อมูลอีกครั้ง",
        ), 400
    return error.get_response()


@bp.errorhandler(403)
def forbidden(error):
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        message = (
            error.description
            if error.description != Forbidden.description
            else "บัญชีของคุณไม่มีสิทธิ์ดำเนินการรายการนี้ กรุณาติดต่อผู้ดูแลระบบหากต้องการความช่วยเหลือ"
        )
        title = "ไม่สามารถทำรายการได้" if message.startswith("ระบบงานที่เลือกไม่ตรงกับรายการนี้") else "ไม่มีสิทธิ์ทำรายการ"
        return jsonify(ok=False, title=title, message=message), 403
    return render_template("advance_payment/403.html"), 403


@bp.errorhandler(PermissionDenied)
def permission_denied(_error):
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify(
            ok=False,
            title="ไม่มีสิทธิ์ทำรายการ",
            message="บัญชีของคุณไม่มีสิทธิ์ดำเนินการรายการนี้ตามบทบาทที่ได้รับ",
        ), 403
    return render_template("advance_payment/403.html"), 403


@bp.route("/staff/fund-request/<int:request_id>/note", methods=["POST"])
@module_system_required(PETTY_CASH_SYSTEM)
def update_fund_request_note(request_id):
    fund_request = db.session.query(FundRequest).get(request_id)
    if fund_request is None:
        abort(404)
    if not _fund_request_note_can_be_edited(current_user, fund_request):
        abort(403)

    note = (request.form.get("personal_note") or "").strip()
    if len(note) > 2000:
        return _validation_error_response("หมายเหตุต้องไม่เกิน 2,000 ตัวอักษร")

    fund_request.personal_note = note or None
    db.session.commit()
    flash("บันทึกหมายเหตุใบเบิกแล้ว", "success")
    return redirect(url_for("advance_payment.submit_petty_cash_claim", fund_request_id=request_id))


@bp.route("/staff/fund-request", methods=["GET", "POST"])
@module_system_required(PETTY_CASH_SYSTEM)
def staff_fund_request():
    user = db.session.query(StaffAccount).filter_by(id=_current_user_id()).first()
    if not user:
        abort(404)

    edit_request_id = request.values.get("edit_request_id", type=int)
    editing_request = None
    if edit_request_id is not None:
        editing_request = db.session.query(FundRequest).get(edit_request_id)
        if not editing_request:
            abort(404)
        if not _fund_request_can_be_edited(user, editing_request):
            abort(403)

    user_display_name = getattr(user, "name", None) or getattr(user, "fullname", None) or getattr(user, "email", None) or "ไม่พบข้อมูลชื่อ"
    user_display_position = getattr(user, "position", None) or "ไม่พบข้อมูลตำแหน่ง"
    setting = (
        _resolve_petty_cash_setting_for_fund_request(user, editing_request)
        if editing_request
        else _resolve_petty_cash_setting(user)
    )

    def form_url(form_type, *, borrowing_ticket_id=None):
        kwargs = {"form_type": form_type}
        if editing_request:
            kwargs["edit_request_id"] = editing_request.id
        if borrowing_ticket_id:
            kwargs["borrowing_ticket_id"] = borrowing_ticket_id
        return url_for("advance_payment.staff_fund_request", **kwargs)

    # A fund request must always be backed by an active petty-cash setting
    # for the current fiscal year. The UI disables the button when there is
    # no setting, but this backend check also blocks direct POST requests.
    if request.method == "POST" and (
        not setting
        or not getattr(setting, "id", None)
        or not getattr(setting, "valid", False)
        or getattr(setting, "fiscal_year", None) != _current_petty_cash_fiscal_year()
    ):
        return _validation_redirect_response(
            "ไม่พบการตั้งค่าเงินสดย่อยของหน่วยงานหรือปีงบประมาณปัจจุบัน",
            form_url(request.values.get("form_type", FUND_REQUEST_FORM_PETTY_CASH)),
        )

    existing_reduction_request = (
        db.session.query(FundRequest)
        .filter_by(
            petty_cash_setting_id=setting.id,
            form_type=FUND_REQUEST_FORM_REDUCTION,
        )
        .order_by(FundRequest.id.asc())
        .first()
        if setting is not None and getattr(setting, "id", None)
        else None
    )
    reduction_locked = existing_reduction_request is not None and editing_request is None
    if (
        request.method == "POST"
        and request.form.get("form_type") == FUND_REQUEST_FORM_REDUCTION
        and reduction_locked
    ):
        return _validation_redirect_response(
            "หน่วยงานนี้มีประวัติเบิกลดวงเงินแล้ว ไม่สามารถสร้างใบเบิกซ้ำได้",
            form_url(FUND_REQUEST_FORM_PETTY_CASH),
        )

    is_custodian = _is_petty_cash_custodian(user, setting)
    _attach_petty_cash_setting_people(setting)
    approved_borrowing_tickets = _get_approved_borrowing_tickets_for_setting(
        setting,
        exclude_fund_request_id=getattr(editing_request, "id", None),
    )
    if not is_custodian:
        approved_borrowing_tickets = [
            ticket
            for ticket in approved_borrowing_tickets
            if getattr(ticket, "borrower_id", None) == user.id
        ]
    dept_summary = _calculate_petty_cash_balance_summary(
        setting,
        user_id=user.id if not (setting and setting.id) else None,
    )
    ledger_running_balance = (
        _build_petty_cash_ledger(
            user,
            selected_month_start=datetime.now().date().replace(day=1),
            balance_only=True,
        )
        if setting
        else Decimal("0.00")
    )
    previous_carryover = (
        db.session.query(PettyCashFiscalYearCarryover)
        .filter_by(
            org_id=setting.org_id,
            source_fiscal_year=setting.fiscal_year - 1,
            target_fiscal_year=setting.fiscal_year,
        )
        .first()
        if setting is not None
        else None
    )
    previous_budget = previous_carryover.finance_budget if previous_carryover else None
    reduction_suggested_amount = (
        max(
            -_petty_cash_top_up_difference(setting.budget, previous_budget),
            Decimal("0.00"),
        )
        if setting is not None
        else Decimal("0.00")
    )
    # Borrower choices must follow the organization configured for the petty-cash
    # setting, including every child organization, not the custodian's own profile
    # organization.
    setting_org = getattr(setting, "org", None) if setting else None
    if setting_org is None and setting:
        setting_org = _resolve_org_by_department_name(getattr(setting, "department_name", None))
    staff_org = setting_org
    department_employees = (
        _serialize_org_department(
            setting_org,
            include_child_orgs=True,
        ).get("staff_members", [])
        if setting_org and is_custodian
        else []
    )
    custodian_user = getattr(setting, "custodian_user", None) if setting else None
    custodian_display_name = (
        getattr(custodian_user, "name", None)
        or getattr(custodian_user, "fullname", None)
        or getattr(custodian_user, "email", None)
        or user_display_name
    )
    custodian_display_position = getattr(custodian_user, "position", None) or "ไม่พบข้อมูลตำแหน่ง"
    for ticket in approved_borrowing_tickets:
        _attach_borrowing_ticket_people(ticket)
    form = FundRequestForm(request.form, obj=editing_request)

    selected_form_type = (
        editing_request.form_type
        if editing_request
        else request.args.get("form_type", form.form_type.data or FUND_REQUEST_FORM_PETTY_CASH)
    )
    if selected_form_type == FUND_REQUEST_FORM_REDUCTION and reduction_locked:
        selected_form_type = FUND_REQUEST_FORM_PETTY_CASH
    if selected_form_type in {
        FUND_REQUEST_FORM_INTEREST,
        FUND_REQUEST_FORM_REDUCTION,
    } and not is_custodian:
        selected_form_type = FUND_REQUEST_FORM_PETTY_CASH
    if request.method == "GET":
        if editing_request:
            form.requester_name.data = _fund_request_requester_name(editing_request, "")
            form.requester_position.data = _fund_request_requester_position(editing_request, "")
            form.department.data = _fund_request_department_name(editing_request, "")
            form.account_number.data = _fund_request_account_number(editing_request, "")
        elif selected_form_type in {
            FUND_REQUEST_FORM_INTEREST,
            FUND_REQUEST_FORM_REDUCTION,
        } or (
            selected_form_type == FUND_REQUEST_FORM_PETTY_CASH and is_custodian
        ):
            form.requester_name.data = custodian_display_name
            form.requester_position.data = custodian_display_position
        else:
            form.requester_name.data = user_display_name
            form.requester_position.data = user_display_position
        # Use the petty-cash setting's organization for employee lookup and display.
        if not editing_request and setting_org:
            form.department.data = setting_org.name
        elif not editing_request and setting:
            form.department.data = setting.department_name

        if not editing_request and setting:
            form.account_number.data = setting.account_number

        if not editing_request:
            form.period_year.data = str(datetime.now().year)

    if (
        request.method == "POST"
        and request.form.get("form_type") in {
            FUND_REQUEST_FORM_INTEREST,
            FUND_REQUEST_FORM_REDUCTION,
        }
        and not is_custodian
    ):
        requested_form_type = request.form.get("form_type")
        return _validation_redirect_response(
            (
                "แบบฟอร์มเบิกลดวงเงินสร้างได้เฉพาะผู้ดูแลเงินสดย่อยเท่านั้น"
                if requested_form_type == FUND_REQUEST_FORM_REDUCTION
                else "แบบฟอร์มขออนุมัติเบิกดอกเบี้ยสร้างได้เฉพาะผู้ดูแลเงินสดย่อยเท่านั้น"
            ),
            form_url(FUND_REQUEST_FORM_PETTY_CASH),
        )

    if request.method == "POST" and form.validate():
        try:
            req_dept = (setting.department_name if setting else None) or _get_staff_department_name(user) or "ไม่ระบุหน่วยงาน"
            req_acc = setting.account_number if setting else ""
            form_type = form.form_type.data
            allowed_form_types = {
                FUND_REQUEST_FORM_PETTY_CASH,
                FUND_REQUEST_FORM_INTEREST,
                FUND_REQUEST_FORM_BORROWING_TICKET,
                FUND_REQUEST_FORM_REDUCTION,
            }
            if form_type not in allowed_form_types:
                return _validation_redirect_response(
                    "ประเภทแบบฟอร์มไม่ถูกต้อง",
                    form_url(FUND_REQUEST_FORM_PETTY_CASH),
                )
            if editing_request and form_type != editing_request.form_type:
                return _validation_redirect_response(
                    "ไม่สามารถเปลี่ยนประเภทแบบฟอร์มขณะแก้ไขรายการได้",
                    form_url(editing_request.form_type),
                )
            estimate_file = request.files.get("estimate_proof_file") if form_type == FUND_REQUEST_FORM_PETTY_CASH else None
            estimate_filename = None
            if estimate_file and estimate_file.filename:
                estimate_filename = os.path.basename(estimate_file.filename.replace("\\", "/"))
                if (
                    not estimate_filename
                    or len(estimate_filename) > 255
                    or os.path.splitext(estimate_filename)[1].lower()
                    not in {".pdf", ".jpg", ".jpeg", ".png", ".heic", ".heif"}
                ):
                    return _validation_redirect_response(
                        "ไฟล์หลักฐานประมาณยอดต้องเป็น PDF หรือรูปภาพ (JPG, PNG, HEIC, HEIF) และชื่อไฟล์ไม่เกิน 255 ตัวอักษร",
                        form_url(form_type),
                    )
            selected_borrowing_ticket = None
            requester_id = user.id
            available_budget = _money_decimal(ledger_running_balance)

            if form_type in {
                FUND_REQUEST_FORM_INTEREST,
                FUND_REQUEST_FORM_REDUCTION,
            }:
                requester_id = getattr(setting, "custodian_id", None)
                if not requester_id:
                    return _validation_redirect_response(
                        "ไม่พบผู้ดูแลเงินสดย่อยสำหรับแบบฟอร์มนี้",
                        form_url(form_type),
                    )
                req_name = custodian_display_name
                req_pos = custodian_display_position
            elif form_type == FUND_REQUEST_FORM_BORROWING_TICKET:
                borrowing_ticket_id = request.form.get("borrowing_ticket_id", type=int)
                if not borrowing_ticket_id:
                    return _validation_redirect_response(
                        "กรุณาเลือกใบยืมเงินที่ต้องการเบิกผ่านบัญชีเงินสดย่อย",
                        form_url(FUND_REQUEST_FORM_BORROWING_TICKET),
                    )

                selected_borrowing_ticket = next(
                    (ticket for ticket in approved_borrowing_tickets if ticket.id == borrowing_ticket_id),
                    None,
                )
                if not selected_borrowing_ticket:
                    return _validation_redirect_response(
                        "ไม่พบใบยืมเงินที่สามารถใช้งานได้สำหรับหน่วยงานนี้ หรือใบยืมเงินถูกใช้สร้างใบเบิกแล้ว",
                        form_url(FUND_REQUEST_FORM_BORROWING_TICKET),
                    )

                borrower_user = getattr(selected_borrowing_ticket, "borrower_user", None)
                requester_id = getattr(borrower_user, "id", None) or selected_borrowing_ticket.borrower_id
                if not requester_id:
                    return _validation_redirect_response(
                        "ไม่พบผู้ยืมในใบยืมเงินที่เลือก",
                        form_url(FUND_REQUEST_FORM_BORROWING_TICKET),
                    )
                req_name = selected_borrowing_ticket.borrower_name or getattr(borrower_user, "name", "") or user_display_name
                req_pos = getattr(borrower_user, "position", "") or user_display_position or "ไม่พบข้อมูลตำแหน่ง"
                req_dept = _get_staff_department_name(borrower_user, req_dept) or req_dept
                req_acc = selected_borrowing_ticket.account_number or req_acc
            else:
                if is_custodian:
                    selected_requester_id = request.form.get("requester_id", type=int)
                    selected_requester = next(
                        (employee for employee in department_employees if employee.get("id") == selected_requester_id),
                        None,
                    )
                    if (
                        not selected_requester
                        and form_type == FUND_REQUEST_FORM_PETTY_CASH
                        and selected_requester_id == getattr(setting, "custodian_id", None)
                        and custodian_user
                    ):
                        selected_requester = {
                            "id": selected_requester_id,
                            "name": custodian_display_name,
                            "position": custodian_display_position,
                        }
                    if not selected_requester:
                        return _validation_redirect_response(
                            "กรุณาเลือกผู้ขอเบิกจากรายชื่อบุคลากรในหน่วยงาน",
                            form_url(form_type),
                        )
                    requester_id = selected_requester_id
                    req_name = selected_requester.get("name", "")
                    req_pos = selected_requester.get("position", "")
                else:
                    requester_id = user.id
                    req_name = user_display_name
                    req_pos = user_display_position

            if not is_custodian and requester_id != user.id:
                return _validation_redirect_response(
                    "ผู้ใช้ทั่วไปสามารถสร้างใบเบิกในนามของตนเองเท่านั้น",
                    form_url(form_type),
                )

            custodian_id = getattr(setting, "custodian_id", None)
            if user.id not in {requester_id, custodian_id}:
                return _validation_redirect_response(
                    "ผู้สร้างรายการต้องเป็นผู้ขอเบิกหรือผู้ดูแลเงินสดย่อยเท่านั้น",
                    form_url(form_type),
                )

            requested_amount = _money_decimal(form.amount.data)
            if form_type == FUND_REQUEST_FORM_BORROWING_TICKET and selected_borrowing_ticket:
                requested_amount = _money_decimal(selected_borrowing_ticket.required_budget)

            if form_type not in {FUND_REQUEST_FORM_INTEREST, FUND_REQUEST_FORM_BORROWING_TICKET} and requested_amount > available_budget:
                error_message = (
                    f"ยอดขอเบิก {requested_amount:,.2f} บาท เกินยอดคงเหลือ "
                    f"{available_budget:,.2f} บาท กรุณาปรับจำนวนเงินก่อนส่งแบบฟอร์ม"
                )
                return _validation_redirect_response(
                    error_message,
                    form_url(
                        form_type,
                        borrowing_ticket_id=(
                            selected_borrowing_ticket.id
                            if selected_borrowing_ticket
                            else None
                        ),
                    ),
                )

            is_editing = editing_request is not None
            created_at = datetime.now()
            if form_type == FUND_REQUEST_FORM_REDUCTION:
                fund_request_purpose = FUND_REQUEST_REDUCTION_PURPOSE
            elif form_type == FUND_REQUEST_FORM_PETTY_CASH:
                fund_request_purpose = form.purpose.data
            elif form_type == FUND_REQUEST_FORM_INTEREST:
                fund_request_purpose = "ขออนุมัติเบิกดอกเบี้ย"
            else:
                fund_request_purpose = ""
            if is_editing:
                new_request = editing_request
                new_request.requester_id = requester_id
                new_request.amount = form.amount.data
                new_request.purpose = fund_request_purpose
                if form_type == FUND_REQUEST_FORM_REDUCTION:
                    new_request.period_year = ""
                new_request.personal_note = (form.personal_note.data or "").strip() or None
                new_request.borrowing_ticket_id = (
                    selected_borrowing_ticket.id if selected_borrowing_ticket else None
                )
                for existing_item in list(new_request.items):
                    db.session.delete(existing_item)
            else:
                # ออกเลขที่ใบเบิกทันที แต่เริ่มกระบวนการที่สถานะรอการอนุมัติ
                new_request = FundRequest(
                    requester_id=requester_id,
                    creator_id=user.id,
                    org_id=getattr(staff_org, "id", None),
                    petty_cash_setting_id=getattr(setting, "id", None),
                    form_type=form_type,
                    ticket_number=None,  # ระบบจะออกเลขที่ให้ทันทีหลังสร้างรายการ
                    request_date=None,
                    amount=form.amount.data,
                    purpose=fund_request_purpose,
                    personal_note=(form.personal_note.data or "").strip() or None,
                    period_year=_normalize_interest_period_value(request.form.get("period_year")) if form_type == FUND_REQUEST_FORM_INTEREST else "",
                    borrowing_ticket_id=selected_borrowing_ticket.id if selected_borrowing_ticket else None,
                    created_at=created_at,
                    status_id=_status_id("fund_request"),
                )

                # Creating the request signs every requester/custodian role held by
                # the creator. When the same account holds both roles there is no
                # separate counterparty confirmation to wait for.
                if requester_id == user.id and custodian_id == user.id:
                    new_request.confirmed_at = created_at
                    new_request.confirmed_by_id = user.id

                db.session.add(new_request)
                db.session.flush()

            if form_type == FUND_REQUEST_FORM_PETTY_CASH:
                descriptions = request.form.getlist("item_description[]")
                amounts = request.form.getlist("item_amount[]")
                categories = request.form.getlist("item_category[]")

                for i in range(len(descriptions)):
                    desc = descriptions[i].strip()
                    amt_str = amounts[i].strip().replace(",", "")
                    category = (
                        categories[i].strip()
                        if i < len(categories)
                        else ""
                    )

                    if desc:
                        amt = _parse_money_input(amt_str) if amt_str else Decimal("0.00")
                        item_obj = FundRequestItem(
                            fund_request_id=new_request.id,
                            description=desc,
                            amount=amt,
                            category_type=int(category) if category.isdigit() else 1,
                            created_at=datetime.now()
                        )
                        db.session.add(item_obj)

            if form_type == FUND_REQUEST_FORM_BORROWING_TICKET and selected_borrowing_ticket:
                ticket_amount = _money_decimal(selected_borrowing_ticket.required_budget)
                ticket_number = selected_borrowing_ticket.number or "-"
                ticket_name = selected_borrowing_ticket.borrowing_ticket_purpose or "ใบยืมเงิน"
                new_request.amount = ticket_amount
                new_request.purpose = f"เบิกเงินยืมผ่านบัญชีเงินสดย่อย บ.ย. {ticket_number}"
                db.session.add(
                    FundRequestItem(
                        fund_request_id=new_request.id,
                        description=f"เบิกเงินยืมผ่านบัญชีเงินสดย่อยตามใบยืมเงิน บ.ย. {ticket_number}",
                        amount=ticket_amount,
                        category_type=5,
                        created_at=datetime.now(),
                    )
                )

            if form_type == FUND_REQUEST_FORM_REDUCTION:
                db.session.add(
                    FundRequestItem(
                        fund_request_id=new_request.id,
                        description=FUND_REQUEST_REDUCTION_ITEM_DESCRIPTION,
                        amount=form.amount.data,
                        category_type=5,
                        created_at=datetime.now(),
                    )
                )

            if form_type == FUND_REQUEST_FORM_INTEREST:
                # 1. ดึงค่าจาก Radio Button (จะได้ เช่น "มิถุนายน พ.ศ. 2567" หรือ "ธันวาคม พ.ศ. 2567")
                selected_period = request.form.get("period_year_radio", "")
                period_year_val = _normalize_interest_period_value(selected_period)

                new_request.period_year = period_year_val

            if estimate_filename:
                new_request.estimate_proof_reference = _store_uploaded_file(
                    estimate_file, f"fund_requests/{user.id}"
                )
                new_request.estimate_proof_filename = estimate_filename

            _sync_fund_request_approval_status(new_request)
            if not is_editing:
                _assign_fund_request_ticket_number(
                    new_request,
                    reference_date=created_at.date(),
                )
            db.session.commit()
            if is_editing:
                _send_fund_request_edited_notification(new_request, user)
            else:
                _send_fund_request_flow_notification(new_request)

            flash(
                "แก้ไขใบเบิกเรียบร้อยแล้ว"
                if is_editing
                else "สร้างใบเบิกเรียบร้อยแล้ว",
                "success",
            )
            if form_type != FUND_REQUEST_FORM_PETTY_CASH:
                return staff_fund_request_history()
            return submit_petty_cash_claim(
                _render_after_post=True,
                _forced_fund_request_id=new_request.id,
            )

        except Exception as e:
            db.session.rollback()
            import traceback
            traceback.print_exc()
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return _validation_error_response(f"เกิดข้อผิดพลาด: {str(e)}", 500)
            return f"เกิดข้อผิดพลาด: {str(e)}", 500

    if request.method == "POST" and request.headers.get("X-Requested-With") == "XMLHttpRequest":
        form_errors = "; ".join(
            ", ".join(errors)
            for errors in form.errors.values()
        )
        return _validation_error_response(form_errors or "กรุณาตรวจสอบข้อมูลในฟอร์ม")

    selected_borrowing_ticket_id = (
        getattr(editing_request, "borrowing_ticket_id", None)
        if editing_request
        else request.args.get("borrowing_ticket_id", type=int)
    )
    return render_template(
        "staff_fund_request.html",
        form=form,
        editing_request=editing_request,
        setting=setting,
        approved_borrowing_tickets=approved_borrowing_tickets,
        department_employees=department_employees,
        current_year_be=convert_to_fiscal_year(datetime.now().date()) + 543,
        selected_form_type=selected_form_type,
        reduction_locked=reduction_locked,
        existing_reduction_request=existing_reduction_request,
        selected_requester_id=getattr(editing_request, "requester_id", None),
        selected_borrowing_ticket_id=selected_borrowing_ticket_id,
        is_custodian=is_custodian,
        current_user_display_name=user_display_name,
        current_user_display_position=user_display_position,
        custodian_display_name=custodian_display_name,
        custodian_display_position=custodian_display_position,
        dept_summary=dept_summary,
        ledger_running_balance=ledger_running_balance,
        reduction_suggested_amount=reduction_suggested_amount,
        reduction_previous_budget=previous_budget,
    )


@bp.route("/staff/fund-request/<int:request_id>/confirm", methods=["POST"])
@module_system_required(PETTY_CASH_SYSTEM)
def confirm_fund_request(request_id):
    fund_req = db.session.query(FundRequest).get(request_id)
    if not fund_req:
        abort(404)

    staff = current_user
    if not staff.is_authenticated:
        abort(403)

    expected_confirmer_id = _fund_request_expected_confirmer_id(fund_req)
    if expected_confirmer_id != getattr(staff, "id", None):
        abort(403)

    if fund_req.status_id != _status_id_for_record(fund_req, "PENDING"):
        return redirect(
            url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_req.id)
        )

    acted_at = datetime.now()
    fund_req.confirmed_at = acted_at
    fund_req.confirmed_by_id = staff.id

    _sync_fund_request_approval_status(fund_req)
    db.session.commit()
    _send_fund_request_flow_notification(fund_req)
    return redirect(
        url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_req.id)
    )


@bp.route("/staff/fund-request/<int:request_id>/approve", methods=["POST"])
@module_system_required(PETTY_CASH_SYSTEM)
def approve_fund_request(request_id):
    fund_req = db.session.query(FundRequest).get(request_id)
    if not fund_req:
        abort(404)

    staff = current_user
    is_head = _is_fund_request_org_head(staff, fund_req)
    if not staff.is_authenticated or not is_head:
        abort(403)

    # Usually a head may approve and satisfy their own outstanding signature
    # in one click. When the custodian created the request for the head, the
    # head must first confirm as requester and approve in a separate action.
    expected_confirmer_id = _fund_request_expected_confirmer_id(fund_req)
    requires_separate_head_confirmation = (
        _fund_request_requires_separate_head_requester_confirmation(fund_req)
    )
    allowed_expected_confirmer_ids = {None}
    if not requires_separate_head_confirmation:
        allowed_expected_confirmer_ids.add(getattr(staff, "id", None))
    if expected_confirmer_id not in allowed_expected_confirmer_ids:
        abort(403)

    if (
        fund_req.status_id == _status_id_for_record(fund_req, "PENDING")
        and not fund_req.approved_at
    ):
        acted_at = datetime.now()
        fund_req.approved_at = acted_at
        fund_req.approved_by_id = staff.id

        # When the head is also the outstanding requester/custodian, this
        # single action records both identities as the same real actor.
        if expected_confirmer_id == staff.id:
            fund_req.confirmed_at = acted_at
            fund_req.confirmed_by_id = staff.id

        _sync_fund_request_approval_status(fund_req)
        db.session.commit()
        _send_fund_request_flow_notification(fund_req)

    if request.form.get("source") == "claim" and fund_req.form_type == FUND_REQUEST_FORM_PETTY_CASH:
        return redirect(
            url_for(
                "advance_payment.submit_petty_cash_claim",
                fund_request_id=fund_req.id,
            )
        )
    return redirect(url_for("advance_payment.staff_fund_request_history"))


@bp.route("/staff/fund-request/<int:request_id>/withdrawal", methods=["POST"])
@module_system_required(PETTY_CASH_SYSTEM)
def record_fund_request_withdrawal(request_id):
    fund_req = db.session.query(FundRequest).get(request_id)
    if not fund_req:
        abort(404)
    if db.session.query(PettyCashClaimDetail.id).filter_by(
        excess_return_fund_request_id=request_id
    ).first():
        return _validation_error_response("ใบเบิกนี้ใช้เคลียร์ยอดโอนเกินแล้ว")

    staff = current_user
    setting = _resolve_petty_cash_setting_for_fund_request(staff, fund_req)
    if not staff.is_authenticated or not _is_petty_cash_custodian(staff, setting):
        abort(403)

    status_id = fund_req.status_id
    is_editing_withdrawal_date = (
        status_id in _status_ids("fund_request", {"WITHDRAWN", "CLAIMS_SUBMITTED", "SETTLED"})
        and fund_req.request_date is not None
    )
    if (
        status_id != _status_id("fund_request", code="APPROVED") and not is_editing_withdrawal_date
    ) or not _fund_request_is_fully_approved(fund_req):
        return _validation_error_response(
            "ไม่สามารถบันทึกหรือแก้ไขวันที่เบิกเงินในสถานะนี้ได้"
        )

    if is_editing_withdrawal_date and not _within_edit_window(fund_req.approved_at):
        return _validation_error_response(
            f"แก้ไขวันที่เบิกเงินได้ภายใน {edit_window_days} วันนับจากวันที่เซ็นอนุมัติเท่านั้น"
        )

    request_date = _coerce_date(request.form.get("request_date"))
    if request_date is None:
        return _validation_error_response("กรุณาระบุวันที่เบิกเงินให้ถูกต้อง")

    proof_file = request.files.get("withdrawal_proof_file")
    if fund_req.form_type == FUND_REQUEST_FORM_INTEREST:
        if (not proof_file or not proof_file.filename) and not (
            is_editing_withdrawal_date and fund_req.withdrawal_proof_reference
        ):
            return _validation_error_response(
                "กรุณาแนบหลักฐานการเบิกดอกเบี้ย"
            )
        if proof_file and proof_file.filename:
            original_filename = os.path.basename(proof_file.filename)
            if not original_filename:
                return _validation_error_response("ชื่อไฟล์หลักฐานไม่ถูกต้อง")
            fund_req.withdrawal_proof_reference = _store_uploaded_file(
                proof_file,
                f"fund_requests/{staff.id}",
            )
            fund_req.withdrawal_proof_filename = original_filename

    if fund_req.form_type == FUND_REQUEST_FORM_REDUCTION:
        if fund_req.petty_cash_setting_id is None:
            return _validation_error_response("ใบเบิกลดวงเงินยังไม่ได้เชื่อมหน่วยงานเงินสดย่อย")
        linked_transfer = (
            db.session.query(PettyCashFiscalYearTopUpTransfer)
            .filter_by(
                petty_cash_setting_id=fund_req.petty_cash_setting_id,
            )
            .with_for_update()
            .first()
        )
        if linked_transfer is not None and (
            linked_transfer.transfer_type == PETTY_CASH_TRANSFER_TOP_UP
            or linked_transfer.fund_request_id not in (None, fund_req.id)
        ):
            return _validation_error_response("ข้อมูลปรับวงเงินเชื่อมกับรายการอื่นอยู่ กรุณาติดต่อฝ่ายการเงิน")
        amount = _money_decimal(fund_req.amount)
        if amount <= 0:
            return _validation_error_response("ยอดลดวงเงินต้องมากกว่า 0")
        if linked_transfer is None:
            linked_transfer = PettyCashFiscalYearTopUpTransfer(
                petty_cash_setting_id=fund_req.petty_cash_setting_id,
            )
        linked_transfer.transfer_type = PETTY_CASH_TRANSFER_REDUCTION
        linked_transfer.transfer_amount = amount
        linked_transfer.fund_request_id = fund_req.id
        db.session.add(linked_transfer)
    fund_req.request_date = request_date
    if not is_editing_withdrawal_date:
        fund_req.status_id = _status_id_for_record(fund_req, "WITHDRAWN")
    db.session.commit()
    flash(
        "แก้ไขวันที่เบิกเงินเรียบร้อยแล้ว"
        if is_editing_withdrawal_date
        else "บันทึกวันที่เบิกเงินเรียบร้อยแล้ว",
        "success",
    )
    return redirect(
        url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_req.id)
        if fund_req.form_type == FUND_REQUEST_FORM_PETTY_CASH
        else url_for("advance_payment.staff_fund_request_history")
    )


@bp.route("/staff/fund-request/<int:request_id>/reject", methods=["POST"])
@module_system_required(PETTY_CASH_SYSTEM)
def reject_fund_request(request_id):
    fund_req = db.session.query(FundRequest).get(request_id)
    if not fund_req:
        abort(404)

    staff = current_user
    setting = _resolve_petty_cash_setting_for_fund_request(staff, fund_req)
    is_head = _is_fund_request_org_head(staff, fund_req)
    is_custodian = _is_petty_cash_custodian(staff, setting)
    if not staff.is_authenticated or not (is_head or is_custodian):
        abort(403)

    same_setting = _fund_request_setting_filter(
        db.session.query(FundRequest).filter(FundRequest.id == fund_req.id),
        setting,
    ).first()
    if not same_setting:
        abort(403)

    if fund_req.status_id != _status_id_for_record(fund_req, "PENDING"):
        flash("สามารถปฏิเสธได้เฉพาะรายการที่อยู่ในสถานะรอการอนุมัติเท่านั้น", "warning")
        return redirect(
            url_for(
                "advance_payment.submit_petty_cash_claim",
                fund_request_id=fund_req.id,
            )
        )

    rejection_comment = (request.form.get("rejection_comment") or "").strip()
    if not rejection_comment:
        return _validation_error_response("กรุณาระบุเหตุผลที่ปฏิเสธใบยืม/ใบเบิก")

    original_ticket_number = (fund_req.ticket_number or "").strip()
    fund_req.status_id = _status_id_for_record(fund_req, "REJECTED")
    fund_req.cancel_at = datetime.now()
    fund_req.rejection_comment = rejection_comment
    if original_ticket_number and not original_ticket_number.endswith("(ยกเลิก)"):
        fund_req.ticket_number = f"{original_ticket_number}(ยกเลิก)"

    db.session.commit()
    flash("ปฏิเสธใบยืม/ใบเบิกเรียบร้อยแล้ว", "info")
    return redirect(
        url_for(
            "advance_payment.submit_petty_cash_claim",
            fund_request_id=fund_req.id,
        )
    )


@bp.route("/staff/fund-request/<int:request_id>/cancel", methods=["POST"])
@module_system_required(PETTY_CASH_SYSTEM)
def cancel_fund_request(request_id):
    staff = current_user
    setting = _resolve_petty_cash_setting(staff)
    if not staff.is_authenticated or not _is_petty_cash_custodian(staff, setting):
        abort(403)

    fund_req = db.session.query(FundRequest).get(request_id)
    if not fund_req:
        abort(404)

    if not _fund_request_setting_filter(
        db.session.query(FundRequest).filter(FundRequest.id == fund_req.id),
        setting,
    ).first():
        abort(403)

    if fund_req.status_id in _status_ids_for_record(fund_req, {
        "CLAIM_CANCELLED",
        "REJECTED",
        "CLAIMS_SUBMITTED",
        "SETTLED",
    }):
        return _validation_error_response("ไม่สามารถยกเลิกรายการที่สิ้นสุดกระบวนการแล้วได้")
    if fund_req.status_id not in _status_ids_for_record(fund_req, {"APPROVED", "WITHDRAWN"}):
        return _validation_error_response("สามารถยกเลิกได้เฉพาะใบยืม/ใบเบิกที่ยังไม่ได้เริ่มส่งเบิก")

    submitted_claim_exists = db.session.query(PettyCashClaimDetail.id).filter(
        PettyCashClaimDetail.fund_request_id == fund_req.id,
        PettyCashClaimDetail.status_id != _status_id("petty_cash_claim", code="DRAFT"),
    ).first() is not None
    parcel_return_exists = db.session.query(ParcelReturnDetail.id).filter(
        ParcelReturnDetail.fund_request_id == fund_req.id,
    ).first() is not None
    if submitted_claim_exists or parcel_return_exists:
        return _validation_error_response("ไม่สามารถยกเลิกได้ เนื่องจากมีการส่ง claim หรือส่งคืนพัสดุแล้ว")

    transferred_at_raw = (request.form.get("transferred_at") or "").strip()
    try:
        cancel_transferred_at = parse_date(transferred_at_raw)
    except ValueError:
        return _validation_error_response("กรุณาระบุวันที่นำเงินกลับเข้าสู่ระบบให้ถูกต้อง")

    cancellation_reason = request.form.get("cancellation_reason", "").strip()

    original_ticket_number = (fund_req.ticket_number or "").strip()
    fund_req.status_id = _status_id_for_record(fund_req, _closed_fund_request_status(fund_req))
    fund_req.cancel_at = datetime.now()
    fund_req.cancel_transferred_at = cancel_transferred_at
    if original_ticket_number and not original_ticket_number.endswith("(ยกเลิก)"):
        fund_req.ticket_number = f"{original_ticket_number}(ยกเลิก)"
    fund_req.rejection_comment = cancellation_reason

    db.session.commit()
    flash("ยกเลิกใบเบิกเรียบร้อยแล้ว (สิ้นสุดกระบวนการ)", "info")
    return staff_fund_request_history()

@bp.route("/staff/fund-request-history", methods=["GET"])
@module_system_required(PETTY_CASH_SYSTEM)
def staff_fund_request_history():
    user = db.session.query(StaffAccount).filter_by(id=_current_user_id()).first()
    if not user:
        abort(404)

    carryover_setting, _carryover = _resolve_petty_cash_carryover_context(user)
    setting = carryover_setting if getattr(carryover_setting, "id", None) else _resolve_petty_cash_setting(user)
    is_custodian = _is_petty_cash_custodian(user, setting)

    if setting and setting.id:
        fund_requests_query = _fund_request_setting_filter(
            db.session.query(FundRequest), setting
        ).filter(FundRequest.is_legacy_import.is_(False))
    else:
        fund_requests_query = db.session.query(FundRequest).filter(False)
    fund_requests = fund_requests_query.order_by(FundRequest.id.desc()).all()
    for fund_request in fund_requests:
        fund_request.display_requester_name = _fund_request_requester_name(fund_request, "-")
        fund_request.can_edit = _fund_request_can_be_edited(
            user,
            fund_request,
        )

    history_items_query = _exclude_legacy_fund_request_claims(
        db.session.query(PettyCashClaimDetail).filter(
            PettyCashClaimDetail.status_id != _status_id("petty_cash_claim", code="DRAFT"),
        )
    )
    if setting and setting.id:
        history_items_query = history_items_query.filter(
            PettyCashClaimDetail.petty_cash_setting_id == setting.id,
        )
    else:
        history_items_query = history_items_query.filter(False)
    history_items = history_items_query.order_by(PettyCashClaimDetail.id.desc()).all()

    dept_summary = _calculate_petty_cash_balance_summary(
        setting,
        user_id=user.id if not (setting and setting.id) else None,
    )
    ledger_running_balance = (
        _build_petty_cash_ledger(
            user,
            selected_month_start=datetime.now().date().replace(day=1),
            balance_only=True,
        )
        if setting
        else Decimal("0.00")
    )
    dept_summary["total_claims"] = len(history_items)
    dept_summary["history"] = history_items

    claim_history_query = _exclude_legacy_fund_request_claims(
        db.session.query(PettyCashClaimDetail)
    )
    if setting and setting.id:
        claim_history_query = claim_history_query.filter(
            or_(
                PettyCashClaimDetail.petty_cash_setting_id == setting.id,
                PettyCashClaimDetail.fund_request.has(FundRequest.requester_id == user.id),
            ),
        )
    else:
        claim_history_query = claim_history_query.filter(
            PettyCashClaimDetail.fund_request.has(FundRequest.requester_id == user.id)
        )
    claim_history = claim_history_query.order_by(PettyCashClaimDetail.id.desc()).all()

    for claim in claim_history:
        _attach_petty_cash_claim_context(claim)
        fund_request = claim.fund_request
        claim.items_description_summary = ", ".join(
            item.description
            for item in getattr(claim, "items", [])
            if (item.description or "").strip()
        ) or "-"
        claim.display_claim_number = (
            claim.claim_number
            or (fund_request.ticket_number if fund_request and fund_request.ticket_number else None)
            or f"PC-{claim.id}"
        )
        claim.has_rejected_followup = claim.status_id == _status_id_for_record(claim, "REJECTED")
        claim.cash_return_excess = _category_six_excess(claim) if _claim_has_only_category_six(claim) else Decimal("0.00")

    # Include parcel-return records belonging to the same fund requests as the
    # petty-cash claim history shown on this page.
    history_fund_request_ids = [
        fund_request.id
        for fund_request in fund_requests
        if getattr(fund_request, "id", None) is not None
    ]
    parcel_return_history = []
    if history_fund_request_ids:
        parcel_return_history = (
            db.session.query(ParcelReturnDetail)
            .filter(ParcelReturnDetail.fund_request_id.in_(history_fund_request_ids))
            .order_by(ParcelReturnDetail.sent_date.desc(), ParcelReturnDetail.created_at.desc())
            .all()
        )
        for parcel_return in parcel_return_history:
            _attach_parcel_return_context(parcel_return)

    rejected_followup_fund_request_ids = set()
    if fund_requests:
        rejected_followup_fund_request_ids.update(
            fund_request_id
            for (fund_request_id,) in db.session.query(PettyCashClaimDetail.fund_request_id)
            .filter(
                PettyCashClaimDetail.fund_request_id.in_([fr.id for fr in fund_requests if getattr(fr, "id", None)]),
                PettyCashClaimDetail.status_id == _status_id("petty_cash_claim", code="REJECTED"),
            )
            .all()
            if fund_request_id is not None
        )
        rejected_followup_fund_request_ids.update(
            fund_request_id
            for (fund_request_id,) in db.session.query(ParcelReturnDetail.fund_request_id)
            .filter(
                ParcelReturnDetail.fund_request_id.in_([fr.id for fr in fund_requests if getattr(fr, "id", None)]),
                ParcelReturnDetail.status_id == _status_id("parcel_return", code="REJECTED"),
            )
            .all()
            if fund_request_id is not None
        )
    for fund_request in fund_requests:
        fund_request.has_rejected_followup = (
            fund_request.id in rejected_followup_fund_request_ids
        )
        fund_request.has_abnormal_cash_return = any(
            claim.fund_request_id == fund_request.id
            and claim.cash_return_excess > _money_decimal(claim.excess_withdrawn_amount)
            and not claim.excess_return_fund_request_id
            for claim in claim_history
        )

    fund_request_total_info = {
        fund_request.id: _calculate_fund_request_display_summary(fund_request.id)
        for fund_request in fund_requests
    }

    return render_template(
        "staff_fund_request_history.html",
        is_custodian=is_custodian,
        setting=setting,
        fund_requests=fund_requests,
        claim_history=claim_history,
        parcel_return_history=parcel_return_history,
        dept_summary=dept_summary,
        ledger_running_balance=ledger_running_balance,
        fund_request_total_info=fund_request_total_info,
        can_import_legacy_fund_request=bool(
            carryover_setting
            and getattr(carryover_setting, "id", None)
            and getattr(carryover_setting, "custodian_id", None) == user.id
        ),
    )


@bp.route("/petty-cash/pending-approvals", methods=["GET"])
@module_system_required(PETTY_CASH_SYSTEM)
def petty_cash_pending_approvals():
    user = db.session.query(StaffAccount).filter_by(id=_current_user_id()).first()
    if not user:
        abort(404)
    if not _is_staff_org_head(user):
        abort(403)

    org = _get_staff_org(user)
    setting = _resolve_petty_cash_setting(user)
    is_custodian = _is_petty_cash_custodian(user, setting)

    pending_fund_requests = (
        _fund_request_org_filter(db.session.query(FundRequest), org)
        .filter(
            FundRequest.is_legacy_import.is_(False),
            FundRequest.status_id == _status_id("fund_request", code="PENDING"),
            FundRequest.approved_at.is_(None),
        )
        .order_by(FundRequest.id.desc())
        .all()
    )
    fund_requests = []
    for fund_request in pending_fund_requests:
        if not _is_fund_request_org_head(user, fund_request):
            continue

        expected_confirmer_id = _fund_request_expected_confirmer_id(fund_request)
        if expected_confirmer_id:
            expected_confirmer = _get_user_by_id(expected_confirmer_id)
            if not _staff_accounts_match(expected_confirmer, user):
                continue

        fund_request.pending_head_action = (
            "confirm"
            if expected_confirmer_id
            and _fund_request_requires_separate_head_requester_confirmation(
                fund_request
            )
            else "approve"
        )
        fund_requests.append(fund_request)

    for fund_request in fund_requests:
        fund_request.display_requester_name = _fund_request_requester_name(
            fund_request,
            "-",
        )
        fund_request.can_edit = False
        fund_request.has_rejected_followup = False

    fund_request_total_info = {
        fund_request.id: _calculate_fund_request_display_summary(fund_request.id)
        for fund_request in fund_requests
    }

    return render_template(
        "petty_cash_pending_approvals.html",
        approval_queue_mode=True,
        approval_org=org,
        is_custodian=is_custodian,
        setting=setting,
        fund_requests=fund_requests,
        claim_history=[],
        parcel_return_history=[],
        dept_summary={},
        ledger_running_balance=Decimal("0.00"),
        fund_request_total_info=fund_request_total_info,
        can_import_legacy_fund_request=False,
    )


@bp.route("/staff/petty-cash/legacy-fund-request", methods=["GET", "POST"])
@module_system_required(PETTY_CASH_SYSTEM)
def staff_legacy_fund_request():
    """บันทึกรายการเบิกเดิมเพื่อใช้ดำเนินการ claim/ส่งคืนพัสดุในระบบ."""
    user = db.session.query(StaffAccount).filter_by(id=_current_user_id()).first()
    if not user:
        abort(404)

    setting, carryover = _resolve_petty_cash_carryover_context(user)
    if (
        not setting
        or not getattr(setting, "id", None)
        or not getattr(setting, "valid", False)
        or getattr(setting, "custodian_id", None) != user.id
    ):
        abort(403)

    target_fiscal_year = getattr(setting, "fiscal_year", None) or _current_petty_cash_fiscal_year()
    source_fiscal_year = target_fiscal_year - 1
    target_fiscal_year_start = date(target_fiscal_year - 1, 10, 1)
    max_request_date = target_fiscal_year_start - timedelta(days=1)

    form_values = {
        "ticket_number": (request.form.get("ticket_number") or "").strip(),
        "request_date": (request.form.get("request_date") or "").strip(),
        "amount": (request.form.get("amount") or "").strip(),
        "purpose": (request.form.get("purpose") or "").strip(),
        "personal_note": (request.form.get("personal_note") or "").strip(),
    }

    if request.method == "POST":
        try:
            if not carryover:
                raise ValueError("ไม่พบข้อมูลยกยอดเงินสดย่อยของหน่วยงานสำหรับปีงบประมาณนี้")
            if not form_values["ticket_number"]:
                raise ValueError("กรุณากรอกเลขที่เอกสารเดิม")
            if not form_values["request_date"]:
                raise ValueError("กรุณาระบุวันที่เบิกเงิน")
            try:
                request_date = parse_date(form_values["request_date"])
            except ValueError:
                raise ValueError("รูปแบบวันที่เบิกเงินไม่ถูกต้อง")
            if request_date >= target_fiscal_year_start:
                raise ValueError(
                    f"วันที่เบิกเงินต้องก่อนวันที่ {target_fiscal_year_start.strftime('%d/%m/%Y')}"
                )

            try:
                amount = Decimal(form_values["amount"].replace(",", "")).quantize(Decimal("0.01"))
            except Exception:
                raise ValueError("กรุณาระบุจำนวนเงินให้ถูกต้อง")
            if amount <= 0:
                raise ValueError("จำนวนเงินต้องมากกว่า 0")

            normalized_ticket = form_values["ticket_number"].casefold()
            duplicate = (
                db.session.query(FundRequest)
                .filter(
                    FundRequest.org_id == setting.org_id,
                    FundRequest.is_legacy_import.is_(True),
                    FundRequest.status_id.notin_(_status_ids("fund_request", [
                        "CLAIM_CANCELLED",
                        "REJECTED",
                    ])),
                    func.lower(func.trim(FundRequest.ticket_number)) == normalized_ticket,
                )
                .first()
            )
            if duplicate:
                raise ValueError("เลขที่เอกสารเดิมนี้ถูกบันทึกไว้แล้ว")

            imported_at = datetime.now()
            fund_request = FundRequest(
                requester_id=setting.custodian_id,
                creator_id=user.id,
                org_id=setting.org_id,
                petty_cash_setting_id=setting.id,
                borrowing_ticket_id=None,
                form_type=FUND_REQUEST_FORM_PETTY_CASH,
                ticket_number=form_values["ticket_number"],
                request_date=request_date,
                status_id=_status_id("fund_request", code="WITHDRAWN"),
                amount=amount,
                is_legacy_import=True,
                approved_at=imported_at,
                approved_by_id=user.id,
                confirmed_at=imported_at,
                confirmed_by_id=user.id,
                purpose=form_values["purpose"] or "รายการเบิกเดิมจากปีงบประมาณก่อนหน้า",
                personal_note=form_values["personal_note"] or None,
                period_year="",
                created_at=imported_at,
            )
            db.session.add(fund_request)
            db.session.commit()
            flash("บันทึกรายการเบิกเดิมเรียบร้อยแล้ว", "success")
            return redirect(url_for("advance_payment.staff_legacy_fund_request"))
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Unable to create a legacy petty-cash fund request")
            flash("ไม่สามารถบันทึกรายการเบิกเดิมได้ กรุณาลองใหม่อีกครั้ง", "danger")

    legacy_requests = (
        db.session.query(FundRequest)
        .filter(
            FundRequest.petty_cash_setting_id == setting.id,
            FundRequest.is_legacy_import.is_(True),
        )
        .order_by(FundRequest.request_date.desc(), FundRequest.id.desc())
        .all()
    )
    for fund_request in legacy_requests:
        fund_request.display_requester_name = _fund_request_requester_name(fund_request, "-")

    return render_template(
        "staff_legacy_fund_request.html",
        setting=setting,
        carryover=carryover,
        legacy_requests=legacy_requests,
        source_fiscal_year=source_fiscal_year,
        target_fiscal_year=target_fiscal_year,
        target_fiscal_year_start=target_fiscal_year_start,
        max_request_date=max_request_date,
        form_values=form_values,
    )


@bp.route("/staff/petty-cash-claims/<int:claim_id>/claim-number", methods=["POST"])
@module_system_required(PETTY_CASH_SYSTEM)
def update_petty_cash_claim_number(claim_id):
    staff = current_user

    claim = db.session.query(PettyCashClaimDetail).get(claim_id)
    if not claim:
        abort(404)

    setting = _resolve_petty_cash_setting(staff)
    same_setting = bool(
        setting and setting.id and claim.petty_cash_setting_id == setting.id
    )
    if _is_petty_cash_custodian(staff, setting):
        can_edit = same_setting
    else:
        can_edit = same_setting and claim.user_id == staff.id

    if not can_edit or claim.status_code == "CASH_RETURNED":
        abort(403)

    claim_number = request.form.get("claim_number", "").strip()
    if not claim_number:
        return _validation_error_response("กรุณาระบุเลขอว.")

    claim.claim_number = claim_number
    db.session.commit()
    flash("บันทึกเลขอว. เรียบร้อยแล้ว", "success")
    return staff_fund_request_history()

@bp.route("/staff/fund-request/<int:request_id>/pdf")
@module_system_required(PETTY_CASH_SYSTEM)
def export_fund_request_pdf(request_id):
    fund_req = db.session.query(FundRequest).get(request_id)
    if not fund_req:
        abort(404)

    if not _can_download_fund_request_pdf(current_user, fund_req):
        abort(403)
        
    pdf_bytes = generate_fund_request_pdf(fund_req)
    
    response = current_app.response_class(pdf_bytes, mimetype='application/pdf')
    if fund_req.form_type == FUND_REQUEST_FORM_BORROWING_TICKET:
        filename = f"Borrowing_Ticket_Petty_Cash_{request_id}.pdf"
    else:
        filename = f"FundRequest_Form{fund_req.form_type}_{request_id}.pdf"
    response.headers['Content-Disposition'] = f'attachment; filename={filename}'
    return response


@bp.route("/staff/fund-request/<int:request_id>/withdrawal-proof")
@module_system_required(PETTY_CASH_SYSTEM)
def view_fund_request_withdrawal_proof(request_id):
    fund_req = db.session.get(FundRequest, request_id)
    if fund_req is None or fund_req.form_type != FUND_REQUEST_FORM_INTEREST:
        abort(404)
    if not _can_download_fund_request_pdf(current_user, fund_req):
        abort(403)

    reference = fund_req.withdrawal_proof_reference or ""
    filename = os.path.basename(
        (fund_req.withdrawal_proof_filename or "").replace("\\", "/")
    ) or "withdrawal_proof"
    if reference.startswith("uploads/fund_requests/"):
        return send_from_directory(
            _upload_root(),
            reference.removeprefix("uploads/"),
            as_attachment=False,
            download_name=filename,
            mimetype=mimetypes.guess_type(filename)[0] or "application/octet-stream",
        )
    abort(404)


def _pdf_reference_options():
    return {
        "product_codes": db.session.query(ProductCode).order_by(ProductCode.id.asc()).all(),
        "cost_centers": db.session.query(CostCenter).order_by(CostCenter.id.asc()).all(),
        "iocodes": db.session.query(IOCode).filter(IOCode.is_active.is_(True)).order_by(IOCode.id.asc()).all(),
    }


def _save_pdf_reference_data(document, borrowing_ticket=None, *, require_reference=True):
    reference_number = request.form.get("reference_number", "").strip()
    reference_date = request.form.get("reference_date", "").strip()
    fiscal_year = request.form.get("fiscal_year", "").strip()
    product_code_id = request.form.get("product_code_id", "").strip()
    cost_center_id = request.form.get("cost_center_id", "").strip()
    iocode_id = request.form.get("iocode_id", "").strip()
    if borrowing_ticket is not None:
        require_reference = True
        reference_number = getattr(borrowing_ticket, "aip_ref_no", None) or reference_number
        reference_date = getattr(borrowing_ticket, "aip_ref_date", None) or reference_date
    else:
        # The PDF modal no longer collects these fields. Reuse the values
        # already saved on the claim instead of treating the missing form
        # fields as an incomplete reference.
        reference_number = reference_number or getattr(document, "reference_number", None)
        reference_date = reference_date or getattr(document, "reference_date", None)
    if not all((fiscal_year, product_code_id, cost_center_id, iocode_id)) or (
        require_reference and not all((reference_number, reference_date))
    ):
        abort(400, description="กรุณากรอกข้อมูลอ้างอิงสำหรับเอกสาร PDF ให้ครบถ้วน")
    if not require_reference:
        parsed_date = None
    elif isinstance(document, PettyCashClaimDetail):
        parsed_date = normalize_reference_date(reference_date)
    elif isinstance(reference_date, date):
        parsed_date = reference_date
    else:
        try:
            parsed_date = parse_date(reference_date)
        except ValueError:
            abort(400, description="รูปแบบวันที่หนังสือไม่ถูกต้อง")
    try:
        fiscal_year = int(fiscal_year)
    except ValueError:
        abort(400, description="ปีงบประมาณไม่ถูกต้อง")
    if fiscal_year >= 2400:
        fiscal_year -= 543
    if fiscal_year <= 0:
        abort(400, description="ปีงบประมาณไม่ถูกต้อง")

    if require_reference:
        document.reference_number = reference_number
        document.reference_date = parsed_date
    document.fiscal_year = fiscal_year
    document.product_code = db.session.get(ProductCode, product_code_id)
    document.cost_center = db.session.get(CostCenter, cost_center_id)
    document.iocode = db.session.get(IOCode, iocode_id)
    if not all((document.product_code, document.cost_center, document.iocode)):
        abort(400, description="ไม่พบข้อมูลรหัสงบประมาณที่เลือก")
    db.session.commit()


@bp.route("/staff/petty-cash-claim/<int:claim_id>/pdf", methods=["GET", "POST"])
@module_system_required(PETTY_CASH_SYSTEM)
def export_petty_cash_claim_pdf(claim_id):
    claim = db.session.query(PettyCashClaimDetail).get(claim_id)
    if not claim:
        abort(404)

    if _selected_system() == PETTY_CASH_SYSTEM:
        staff = current_user
        setting = _resolve_petty_cash_setting(staff)
        same_setting = bool(
            setting and setting.id and claim.petty_cash_setting_id == setting.id
        )
        requester_id = getattr(getattr(claim, "fund_request", None), "requester_id", None)
        if staff.id == requester_id and not same_setting:
            setting = db.session.query(PettyCashSetting).get(claim.petty_cash_setting_id)
        can_view = _can_download_petty_cash_claim_pdf(staff, claim, setting)
        if not can_view:
            abort(403)

    if request.method == "GET":
        return redirect(url_for("advance_payment.petty_cash_claim_detail", claim_id=claim_id))

    claim_type = request.form.get("claim_type")
    if claim_type not in ("1", "2"):
        claim_type = "1" if claim.reference_number and claim.reference_date else "2"
    if claim_type not in ("1", "2"):
        abort(400, description="ประเภทเอกสาร PDF ไม่ถูกต้อง")
    _save_pdf_reference_data(claim, require_reference=claim_type == "1")
    _attach_petty_cash_claim_context(claim)
    pdf_bytes = generate_petty_claim(claim, claim_type=claim_type)

    response = current_app.response_class(pdf_bytes, mimetype='application/pdf')
    filename = f"Petty_Claim_{claim_id}.pdf"
    response.headers['Content-Disposition'] = f'attachment; filename={filename}'
    return response


@bp.route("/staff/petty-cash-claim/<int:claim_id>/word", methods=["POST"])
@module_system_required(PETTY_CASH_SYSTEM)
def export_petty_cash_claim_word(claim_id):
    claim = db.session.query(PettyCashClaimDetail).get(claim_id)
    if not claim:
        abort(404)
    staff = current_user
    setting = _resolve_petty_cash_setting(staff)
    same_setting = bool(setting and setting.id and claim.petty_cash_setting_id == setting.id)
    requester_id = getattr(getattr(claim, "fund_request", None), "requester_id", None)
    if staff.id == requester_id and not same_setting:
        setting = db.session.query(PettyCashSetting).get(claim.petty_cash_setting_id)
    if not _can_download_petty_cash_claim_pdf(staff, claim, setting):
        abort(403)
    claim_type = request.form.get("claim_type")
    if claim_type not in ("1", "2"):
        claim_type = "1" if claim.reference_number and claim.reference_date else "2"
    _save_pdf_reference_data(claim, require_reference=claim_type == "1")
    _attach_petty_cash_claim_context(claim)
    document_bytes = generate_petty_claim_docx(claim, claim_type=claim_type)
    response = current_app.response_class(
        document_bytes,
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    response.headers["Content-Disposition"] = f"attachment; filename=Petty_Claim_{claim_id}.docx"
    return response


@bp.route("/finance/returns/<int:return_id>/pdf", methods=["GET", "POST"])
@module_system_required({ADVANCE_PAYMENT_SYSTEM, FINANCE_SYSTEM})
def export_ticket_return_pdf(return_id):
    return_detail = db.session.query(ReturnDetail).get(return_id)
    if not return_detail:
        abort(404)
    if return_detail.approved_at is not None:
        abort(403)
    if _selected_system() == FINANCE_SYSTEM and return_detail.status_id == _status_id_for_record(return_detail, "DRAFT"):
        abort(404)
    if not can_download_return_detail(return_detail):
        abort(403)

    borrowing_ticket = db.session.query(BorrowingTicket).get(return_detail.ticket_id)
    if not borrowing_ticket:
        abort(404)
    if _selected_system() == FINANCE_SYSTEM:
        can_download = bool(return_detail.approved_at)
    else:
        can_download = bool(
            can_download_return_detail(return_detail)
            or _can_edit_return_detail(
                _current_user_id(), return_detail, borrowing_ticket
            )
        )
        if not _can_access_return_detail(
            _current_user_id(), return_detail, borrowing_ticket
        ):
            abort(403)
    if not can_download:
        abort(403)

    if request.method == "GET":
        return redirect(url_for("advance_payment.return_proof_detail", return_id=return_id))

    return_detail.borrowing_ticket = borrowing_ticket
    _save_pdf_reference_data(return_detail, borrowing_ticket=borrowing_ticket)
    pdf_bytes = generate_ticket_return(return_detail)

    response = current_app.response_class(pdf_bytes, mimetype="application/pdf")
    response.headers["Content-Disposition"] = (
        f"attachment; filename=Ticket_Return_{return_id}.pdf"
    )
    return response


def get_department_data_service(dept_name=None):
    """แหล่งข้อมูลหน่วยงานจาก MIS Org model."""
    if dept_name:
        org = _resolve_org_by_department_name(dept_name)
        return _serialize_org_department(org)

    orgs = db.session.query(Org).order_by(Org.name.asc()).all()
    return {
        org.name: _serialize_org_department(org)
        for org in orgs
        if org and org.name
    }

@bp.route("/api/employees/departments", methods=["GET"])
@module_system_required(PETTY_CASH_SYSTEM)
def api_get_department_employees():
    """ API สำหรับส่ง JSON ไปยังระบบ Frontend """
    dept = request.args.get("department")
    data = get_department_data_service(dept)

    if dept and not data:
        return jsonify([]) 
    
    staff_list = data.get("staff_members", []) if isinstance(data, dict) else []
    return jsonify(staff_list)

@bp.route("/staff/petty-cash/claim", methods=["GET", "POST"])
@module_system_required({PETTY_CASH_SYSTEM, FINANCE_SYSTEM})
def submit_petty_cash_claim(_render_after_post=False, _forced_fund_request_id=None):
    user_id = _current_user_id()
    cash_mng_finance_open = _is_cash_mng_finance_open()
    current_role = _current_module_role() or getattr(current_user, "role", None)
    if _selected_system() not in {PETTY_CASH_SYSTEM, FINANCE_SYSTEM}:
        abort(403)

    edit_claim_id = (
        request.form.get("edit_claim_id", type=int)
        if request.method == "POST"
        else request.args.get("edit_claim_id", type=int)
    )
    edit_claim_detail = (
        db.session.query(PettyCashClaimDetail).get(edit_claim_id)
        if edit_claim_id is not None
        else None
    )
    if edit_claim_id is not None and not edit_claim_detail:
        abort(404)
    if edit_claim_detail:
        if _selected_system() != PETTY_CASH_SYSTEM:
            abort(403)
        _attach_petty_cash_claim_context(edit_claim_detail)

    if edit_claim_detail is not None:
        selected_fr_id = edit_claim_detail.fund_request_id
    elif _forced_fund_request_id is not None:
        selected_fr_id = _forced_fund_request_id
    else:
        selected_fr_id = request.args.get("fund_request_id", type=int)
    selected_fund_request_context = (
        db.session.query(FundRequest).filter_by(id=selected_fr_id).first()
        if selected_fr_id
        else None
    )
    if request.method == "POST" and _fund_request_is_borrowing_passthrough(selected_fund_request_context):
        return _validation_error_response(
            _borrowing_passthrough_validation_message()
        )
    setting = _resolve_petty_cash_setting_for_fund_request(
        current_user,
        selected_fund_request_context,
    )
    if edit_claim_detail and not _can_edit_petty_cash_claim(
        current_user, edit_claim_detail, setting
    ):
        if edit_claim_detail.status_id not in _status_ids_for_record(edit_claim_detail, PETTY_CASH_CLAIM_EDITABLE_CODES):
            return _validation_error_response(
                "ไม่สามารถแก้ไขได้ เนื่องจากสถานะเอกสารถูกเปลี่ยนแปลงไปแล้ว"
            )
        abort(403)
    is_custodian = (
        _selected_system() == PETTY_CASH_SYSTEM
        and _is_petty_cash_custodian(current_user, setting)
    )
    is_finance_user = (current_role == "finance")
    can_submit_claim = (
        _selected_system() == PETTY_CASH_SYSTEM
        or edit_claim_detail is not None
    )
    can_work_org_requests = _selected_system() == PETTY_CASH_SYSTEM

    approved_fund_requests = []
    if can_submit_claim:
        fund_request_query = db.session.query(FundRequest)
        fund_request_query = _fund_request_setting_filter(fund_request_query, setting)
        if not can_work_org_requests:
            fund_request_query = fund_request_query.filter(FundRequest.requester_id == user_id)
        if request.method == "GET":
            # Existing rejected claims may have left their request marked as
            # fully submitted. Restore its available balance before building
            # the list of requests that can receive a replacement claim.
            stale_request_ids = (
                fund_request_query.join(
                    PettyCashClaimDetail,
                    PettyCashClaimDetail.fund_request_id == FundRequest.id,
                )
                .filter(
                    FundRequest.status_id.in_(_status_ids("fund_request", {"CLAIMS_SUBMITTED", "SETTLED"})),
                    PettyCashClaimDetail.status_id == _status_id("petty_cash_claim", code="REJECTED"),
                )
                .with_entities(FundRequest.id)
                .distinct()
                .all()
            )
            for (stale_request_id,) in stale_request_ids:
                _recalculate_fund_request_submission_status(stale_request_id)
        approved_fund_requests = [
            fund_request for fund_request in fund_request_query.order_by(FundRequest.id.desc()).all()
            if fund_request.status_id == _status_id_for_record(fund_request, "WITHDRAWN")
            and not _fund_request_is_borrowing_passthrough(fund_request)
        ]
    elif setting and setting.id and not is_finance_user:
        fund_request_query = db.session.query(FundRequest).filter(FundRequest.requester_id == user_id)
        fund_request_query = _fund_request_setting_filter(fund_request_query, setting)
        approved_fund_requests = [
            fund_request for fund_request in fund_request_query.order_by(FundRequest.id.desc()).all()
            if fund_request.status_id == _status_id_for_record(fund_request, "WITHDRAWN")
            and not _fund_request_is_borrowing_passthrough(fund_request)
        ]
    else:
        approved_fund_requests = [
            fund_request
            for fund_request in db.session.query(FundRequest).filter(
                FundRequest.requester_id == user_id,
            ).order_by(FundRequest.id.desc()).all()
            if fund_request.status_id == _status_id_for_record(fund_request, "WITHDRAWN")
            and not _fund_request_is_borrowing_passthrough(fund_request)
        ]

    # 2. ตรวจสอบการเลือก Fund Request เพื่อ Auto-fill ในหน้า Submit Claim
    selected_fund_request = None
    # A custodian may be assigned to multiple petty-cash accounts. When
    # opening a fund request directly, use the account attached to that
    # request instead of falling back to the custodian's default account.
    if selected_fr_id and is_custodian:
        requested_fund_request = db.session.query(FundRequest).filter_by(id=selected_fr_id).first()
        if requested_fund_request:
            custodian_setting_query = db.session.query(PettyCashSetting).filter(
                PettyCashSetting.custodian_id == user_id,
                PettyCashSetting.valid == True,
                PettyCashSetting.fiscal_year == _current_petty_cash_fiscal_year(),
            )
            managed_settings = custodian_setting_query.all()
            managed_setting_ids = {item.id for item in managed_settings}
            managed_org_ids = {item.org_id for item in managed_settings if item.org_id}
            creator = _get_user_by_id(getattr(requested_fund_request, "creator_id", None))
            creator_org = _get_staff_org(creator) if creator else None
            creator_org_id = getattr(creator_org, "id", None)
            requested_setting_id = getattr(requested_fund_request, "petty_cash_setting_id", None)
            requested_setting = (
                db.session.query(PettyCashSetting)
                .filter(
                    PettyCashSetting.id == requested_setting_id,
                    PettyCashSetting.custodian_id == user_id,
                    PettyCashSetting.valid.is_(True),
                )
                .first()
            )
            if requested_setting is None and requested_setting_id in managed_setting_ids:
                requested_setting = next(
                    item for item in managed_settings if item.id == requested_setting_id
                )
            elif requested_setting is None and (
                getattr(requested_fund_request, "org_id", None) in managed_org_ids
                or creator_org_id in managed_org_ids
            ):
                requested_setting = next(
                    item for item in managed_settings
                    if item.org_id in {
                        getattr(requested_fund_request, "org_id", None),
                        creator_org_id,
                    }
                )
            if requested_setting:
                setting = requested_setting
                session[PETTY_CASH_SETTING_SESSION_KEY] = requested_setting.id
    if selected_fr_id:
        selected_request_query = db.session.query(FundRequest).filter_by(id=selected_fr_id)
        direct_owned_request = bool(
            'requested_fund_request' in locals()
            and requested_fund_request is not None
            and requested_fund_request.requester_id == user_id
        )
        direct_custodian_request = bool(
            direct_owned_request
            or (
                is_custodian
                and selected_fr_id
                and 'requested_fund_request' in locals()
                and requested_fund_request is not None
                and requested_setting is not None
            )
        )
        if can_work_org_requests:
            selected_request_query = _fund_request_setting_filter(selected_request_query, setting)
        elif (setting and setting.id and not is_finance_user) and not direct_custodian_request:
            selected_request_query = _fund_request_setting_filter(selected_request_query, setting)
        if (can_submit_claim or not is_finance_user) and not can_work_org_requests:
            selected_request_query = selected_request_query.filter_by(requester_id=user_id)
        selected_fund_request = selected_request_query.first()

    # Recalculate when opening an existing request as well. Parcel returns or
    # cat_6-only claims may have been completed before the last status-changing
    # request reached this flow, leaving the FundRequest status stale.
    if request.method == "GET" and selected_fund_request:
        workflow_state_before = (
            selected_fund_request.status_id,
            selected_fund_request.confirmed_at,
            selected_fund_request.confirmed_by_id,
        )
        _sync_fund_request_approval_status(selected_fund_request)
        workflow_state_after = (
            selected_fund_request.status_id,
            selected_fund_request.confirmed_at,
            selected_fund_request.confirmed_by_id,
        )
        if workflow_state_after != workflow_state_before:
            db.session.commit()
        if edit_claim_detail is None:
            _recalculate_fund_request_submission_status(selected_fund_request.id)
        selected_fund_request = db.session.query(FundRequest).get(selected_fund_request.id)

    if request.method == "POST" and not _render_after_post:
        action = request.form.get("action", "submit")
        is_draft = action == "draft" and edit_claim_detail is None

        receipt_dates = request.form.getlist("receipt_date[]")
        descriptions = request.form.getlist("description[]")
        category_types = request.form.getlist("category_type[]")
        amounts = request.form.getlist("amount[]")
        announcement_ids = request.form.getlist("announcement_ids[]")
        announcement_titles = request.form.getlist("announcement_titles[]")
        reference_number = (request.form.get("reference_number") or "").strip()
        reference_date_raw = (request.form.get("reference_date") or "").strip()
        note = (request.form.get("note") or "").strip() or None
        reference_files = [
            file_storage
            for file_storage in request.files.getlist("reference_files[]")
            if file_storage and file_storage.filename
        ]
        reference_file_names = request.form.getlist("reference_filenames[]")
        existing_reference_paths = request.form.getlist("existing_reference_files[]")
        existing_reference_names = request.form.getlist("existing_reference_filenames[]")
        fund_request_id_raw = (request.form.get("fund_request_id") or "").strip()
        fund_request_id = int(fund_request_id_raw) if fund_request_id_raw.isdigit() else None
        no_reference_info = request.form.get("has_reference_info") == "true"

        if (
            edit_claim_detail is not None
            and fund_request_id != edit_claim_detail.fund_request_id
        ):
            return _validation_error_response(
                "ไม่สามารถเปลี่ยนคำขอเบิกของรายการเดิมได้"
            )

        if fund_request_id:
            posted_request_query = db.session.query(FundRequest).filter(
                FundRequest.id == fund_request_id,
            )
            posted_request = posted_request_query.first()
            if _fund_request_is_borrowing_passthrough(posted_request):
                return _validation_error_response(
                    _borrowing_passthrough_validation_message()
                )
            if posted_request is not None and posted_request.form_type != FUND_REQUEST_FORM_PETTY_CASH:
                return _validation_error_response(
                    "ส่งเบิกเงินสดย่อยได้เฉพาะใบเบิกเงินสดย่อยเท่านั้น"
                )
            if posted_request is not None:
                setting = _resolve_petty_cash_setting_for_fund_request(
                    current_user,
                    posted_request,
                )
            direct_owned_post = bool(posted_request and posted_request.requester_id == user_id)
            if can_work_org_requests:
                posted_request_query = _fund_request_setting_filter(posted_request_query, setting)
                selected_fund_request = posted_request_query.first()
            elif (
                posted_request
                and getattr(posted_request, "is_legacy_import", False)
                and direct_owned_post
            ):
                selected_fund_request = posted_request
            else:
                if (setting and setting.id and not is_finance_user) and not direct_owned_post:
                    posted_request_query = _fund_request_setting_filter(posted_request_query, setting)
                if (can_submit_claim or not is_finance_user) and not can_work_org_requests:
                    posted_request_query = posted_request_query.filter(
                        FundRequest.requester_id == user_id,
                    )
                selected_fund_request = posted_request_query.first()
            if selected_fund_request is None:
                abort(403)
            if edit_claim_detail is None and (
                selected_fund_request.status_id != _status_id_for_record(selected_fund_request, "WITHDRAWN")
                or not selected_fund_request.request_date
            ):
                return _validation_redirect_response(
                    "ไม่สามารถส่งเบิกจากรายการที่ยังไม่ได้รับอนุมัติ",
                    request.referrer or url_for(
                        "advance_payment.submit_petty_cash_claim",
                        fund_request_id=fund_request_id,
                    ),
                )
            setting = _resolve_petty_cash_setting_for_fund_request(
                current_user,
                selected_fund_request,
            )
            if edit_claim_detail is not None and not _can_edit_petty_cash_claim(
                current_user, edit_claim_detail, setting
            ):
                if edit_claim_detail.status_id not in _status_ids_for_record(edit_claim_detail, PETTY_CASH_CLAIM_EDITABLE_CODES):
                    return _validation_error_response(
                        "ไม่สามารถแก้ไขได้ เนื่องจากสถานะเอกสารถูกเปลี่ยนแปลงไปแล้ว"
                    )
                abort(403)

        if no_reference_info:
            reference_number = ""
            reference_date_raw = ""
            reference_files = []
            reference_file_names = []
            existing_reference_paths = []
            existing_reference_names = []

        existing_reference_files = [
            (path, existing_reference_names[index] if index < len(existing_reference_names) else "reference")
            for index, path in enumerate(existing_reference_paths)
            if path
        ]
        reference_file_count = len(existing_reference_files) + len(reference_files)
        if reference_file_count > 2:
            return _validation_redirect_response(
                "แนบไฟล์เอกสารอ้างอิงได้ไม่เกิน 2 ไฟล์",
                request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id or None),
            )

        reference_date = None
        if reference_number or reference_date_raw:
            if not reference_number or not reference_date_raw:
                return _validation_redirect_response(
                    "กรุณากรอกเลขที่อนุมัติในหลักการและวันที่หนังสือให้ครบถ้วน หรือเว้นว่างทั้งสองช่อง",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id or None),
                )
        reference_numbers = [value.strip() for value in reference_number.split(",") if value.strip()]
        reference_dates = [value.strip() for value in reference_date_raw.split(",") if value.strip()]
        if reference_file_count and (
            len(reference_numbers) != reference_file_count
            or len(reference_dates) != reference_file_count
        ):
            return _validation_redirect_response(
                f"มีเอกสารอ้างอิง {reference_file_count} ไฟล์ กรุณากรอกเลขที่ อว. และวันที่อย่างละ {reference_file_count} รายการ โดยคั่นด้วยเครื่องหมายจุลภาค (,) กรณีมีหลายรายการ",
                request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id or None),
            )
        if reference_numbers and reference_dates:
            reference_number = ", ".join(reference_numbers)
            reference_date = ", ".join(
                normalize_reference_date(value) or value for value in reference_dates
            )

        parcel_amount_raw = (request.form.get("parcel_amount") or "").replace(",", "").strip()
        parcel_items_description = (request.form.get("items_description") or "").strip()
        parcel_sent_date_raw = (request.form.get("sent_date") or "").strip()
        has_parcel_data = any((parcel_amount_raw, parcel_items_description, parcel_sent_date_raw))
        parcel_amount = None
        parcel_sent_date = None

        if has_parcel_data:
            if not fund_request_id:
                return _validation_redirect_response(
                    "กรุณาเลือกคำขอเบิกเงินก่อนส่งข้อมูลพัสดุ",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim"),
                )
            if not parcel_amount_raw or not parcel_items_description or not parcel_sent_date_raw:
                return _validation_redirect_response(
                    "กรุณากรอกข้อมูลส่งคืนฝ่ายพัสดุให้ครบถ้วน",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
                )
            try:
                parcel_amount = _parse_money_input(parcel_amount_raw)
                parcel_sent_date = parse_date(parcel_sent_date_raw)
                if parcel_amount < 0:
                    raise ValueError
            except (TypeError, ValueError):
                return _validation_redirect_response(
                    "กรุณาระบุข้อมูลส่งคืนฝ่ายพัสดุให้ถูกต้อง",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
                )

        circular_types_raw = request.form.getlist("circular_type")
        circular_amount_raw = (request.form.get("circular_amount") or "").replace(",", "").strip()
        circular_items_description = (request.form.get("circular_items_description") or "").strip()
        circular_sent_date_raw = (request.form.get("circular_sent_date") or "").strip()
        has_circular_data = bool(circular_types_raw) or any(
            (circular_amount_raw, circular_items_description, circular_sent_date_raw)
        )
        circular_type = None
        circular_amount = None
        circular_sent_date = None

        if has_circular_data:
            if not fund_request_id:
                return _validation_redirect_response(
                    "กรุณาเลือกคำขอเบิกเงินก่อนส่งข้อมูล ว-119 / ว-5763",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim"),
                )
            if len(circular_types_raw) != 1:
                return _validation_redirect_response(
                    "กรุณาเลือกประเภท ว-119 หรือ ว-5763 เพียงหนึ่งประเภท",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
                )
            try:
                circular_type = int(circular_types_raw[0])
            except (TypeError, ValueError):
                circular_type = None
            if circular_type not in PARCEL_RETURN_TYPE_LABELS:
                return _validation_redirect_response(
                    "ประเภท ว-119 / ว-5763 ไม่ถูกต้อง",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
                )
            if not circular_amount_raw or not circular_items_description or not circular_sent_date_raw:
                return _validation_redirect_response(
                    "กรุณากรอกข้อมูลยอดการคืนที่ส่ง ว-119 / ว-5763 ให้ครบถ้วน",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
                )
            try:
                circular_amount = _parse_money_input(circular_amount_raw)
                circular_sent_date = parse_date(circular_sent_date_raw)
                if circular_amount < 0:
                    raise ValueError
            except (TypeError, ValueError):
                return _validation_redirect_response(
                    "กรุณาระบุข้อมูลยอดการคืนที่ส่ง ว-119 / ว-5763 ให้ถูกต้อง",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
                )

        cash_return_date_raw = (request.form.get("cash_return_date") or "").strip()
        cash_return_amount_raw = (request.form.get("cash_return_amount") or "").replace(",", "").strip()
        cash_return_existing_proof = request.form.getlist("cash_return_existing_proof")
        cash_return_file = request.files.get("cash_return_proof_file")
        has_cash_return_data = any((cash_return_date_raw, cash_return_amount_raw)) or bool(
            cash_return_file and cash_return_file.filename
        ) or bool(cash_return_existing_proof)
        cash_return_date = None
        cash_return_amount = None
        if not is_draft and has_cash_return_data:
            if not cash_return_date_raw or not cash_return_amount_raw:
                return _validation_redirect_response(
                    "กรุณากรอกข้อมูลเงินโอนคืนบัญชีหน่วยให้ครบถ้วน",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
                )
            if not (cash_return_file and cash_return_file.filename) and not cash_return_existing_proof:
                return _validation_redirect_response(
                    "กรุณาแนบไฟล์หลักฐานการโอนคืนบัญชีหน่วย",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
                )
            try:
                cash_return_date = parse_date(cash_return_date_raw)
                cash_return_amount = _parse_money_input(cash_return_amount_raw)
                if cash_return_amount < 0:
                    raise ValueError
            except (TypeError, ValueError):
                return _validation_redirect_response(
                    "กรุณาระบุข้อมูลเงินโอนคืนบัญชีหน่วยให้ถูกต้อง",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
                )
        elif is_draft and has_cash_return_data:
            cash_return_date = _coerce_date(cash_return_date_raw) if cash_return_date_raw else None
            if cash_return_date is None:
                return _validation_error_response("กรุณาระบุวันที่โอนเงินก่อนบันทึกร่าง")
            try:
                cash_return_amount = _parse_money_input(cash_return_amount_raw)
            except (TypeError, ValueError):
                cash_return_amount = Decimal("0.00")

        has_claim_item_data = any(
            value.strip()
            for values in (receipt_dates, descriptions, amounts)
            for value in values
            if value
        )
        has_claim_data = has_claim_item_data or any(
            file_storage and file_storage.filename
            for key, file_storage in request.files.items()
            if key.startswith("proof_files_") or key == "reference_files[]"
        )
        if not cash_mng_finance_open and (
            has_claim_data or has_parcel_data or has_circular_data
        ):
            return _validation_error_response(
                "ไม่สามารถส่งรายการได้เนื่องจากอยู่ในช่วงปิดปีงบประมาณ"
            )
        if (
            not cash_mng_finance_open
            and edit_claim_detail is not None
            and not _claim_has_only_category_six(edit_claim_detail)
        ):
            return _validation_error_response(
                "ไม่สามารถส่งรายการได้เนื่องจากอยู่ในช่วงปิดปีงบประมาณ"
            )
        if edit_claim_detail is not None:
            edit_is_cash_return = _claim_has_only_category_six(edit_claim_detail)
            if has_parcel_data or has_circular_data:
                return _validation_error_response(
                    "การแก้ไขรายการนี้รองรับเฉพาะข้อมูลในใบเบิกเดิม"
                )
            if edit_is_cash_return and has_claim_item_data:
                return _validation_error_response(
                    "ไม่สามารถเพิ่มรายการค่าใช้จ่ายในเอกสารโอนเงินคืนได้"
                )
            if not edit_is_cash_return and has_cash_return_data:
                return _validation_error_response(
                    "ไม่สามารถเพิ่มรายการโอนเงินคืนในใบเบิกนี้ได้"
                )
        if (
            not is_draft
            and not has_claim_data
            and not has_parcel_data
            and not has_circular_data
            and not has_cash_return_data
        ):
            return _validation_redirect_response(
                "กรุณากรอกข้อมูลรายการเบิกหรือข้อมูลส่งคืนฝ่ายพัสดุอย่างน้อยหนึ่งรายการ",
                request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id),
            )
        if not is_draft and not has_claim_data:
            receipt_dates = []
            descriptions = []
            category_types = []
            amounts = []

        if (
            not has_claim_data
            and (parcel_amount is not None or circular_amount is not None)
            and not has_cash_return_data
        ):
            if parcel_amount is not None:
                _create_parcel_return_record(
                    ticket_id=None,
                    fund_request_id=fund_request_id,
                    amount=parcel_amount,
                    items_description=parcel_items_description,
                    sent_date=parcel_sent_date,
                    status_id=_status_id("parcel_return", code="DRAFT" if is_draft else "PENDING"),
                    reuse_draft=not is_draft,
                )
            if circular_amount is not None:
                _create_parcel_return_record(
                    ticket_id=None,
                    fund_request_id=fund_request_id,
                    amount=circular_amount,
                    items_description=circular_items_description,
                    sent_date=circular_sent_date,
                    parcel_type=circular_type,
                    status_id=_status_id("parcel_return", code="DRAFT" if is_draft else "PENDING"),
                    reuse_draft=not is_draft,
                )
            db.session.commit()
            if is_draft and request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return jsonify({"ok": True, "success": True, "draft_saved": True})
            flash(
                "บันทึกฉบับร่างเรียบร้อยแล้ว" if is_draft else "บันทึกข้อมูลการส่งคืนฝ่ายพัสดุเรียบร้อยแล้ว",
                "success",
            )
            return submit_petty_cash_claim(
                _render_after_post=True,
                _forced_fund_request_id=fund_request_id,
            )

        parsed_items = []
        total_claim_amount = Decimal("0.00")
        old_receipt_count = 0

        for i in range(len(receipt_dates)):
            description_raw = (descriptions[i] or "").strip() if i < len(descriptions) else ""
            amount_raw = (amounts[i] or "").strip() if i < len(amounts) else ""
            has_row_proof = any(
                file and file.filename for file in request.files.getlist(f"proof_files_{i}[]")
            ) or any(request.form.getlist(f"existing_proof_files_{i}[]"))
            if is_draft and not any((receipt_dates[i].strip(), description_raw, amount_raw, has_row_proof)):
                continue
            r_date = _coerce_date(receipt_dates[i]) if i < len(receipt_dates) and receipt_dates[i] else None
            if is_draft and not r_date:
                return _validation_error_response(f"รายการที่ {i + 1} กรุณาระบุวันที่ใบเสร็จให้ถูกต้องก่อนบันทึกร่าง")
            cat_val_str = str(category_types[i]).strip() if i < len(category_types) and category_types[i] else "1"
            cat_val_int = int(cat_val_str) if cat_val_str.isdigit() else 1

            if not is_draft and (
                not r_date
                or not (descriptions[i].strip() if i < len(descriptions) else "")
                or not (amounts[i].strip() if i < len(amounts) else "")
            ):
                return _validation_redirect_response(
                    f"รายการที่ {i + 1} ต้องกรอกวันที่ รายละเอียด และจำนวนเงินให้ครบถ้วน",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id or None),
                )

            try:
                amt = _parse_money_input(amounts[i]) if i < len(amounts) else Decimal("0.00")
            except (ValueError, TypeError):
                amt = Decimal("0.00")

            if not is_draft and amt > 20000 and cat_val_int != 6:
                return _validation_redirect_response(
                    "เงินสดย่อยจ่ายได้ครั้งละไม่เกินสองหมื่นบาท",
                    request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id or None),
                )

            if not is_draft and r_date and _receipt_requires_additional_document(r_date):
                old_receipt_count += 1

            if cat_val_str == "6" or cat_val_int == 6:
                item_desc = "เงินโอนคงเหลือจากการยืมเงินสดย่อย"
            else:
                item_desc = (descriptions[i] or "").strip() if i < len(descriptions) else ""
            total_claim_amount += amt

            parsed_items.append(
                {
                    "source_index": i,
                    "receipt_date": r_date,
                    "description": item_desc,
                    "category_type": cat_val_int,
                    "amount": amt,
                }
            )

        submitted_category_types = [
            item["category_type"] for item in parsed_items
        ]
        if _petty_cash_category_groups_are_mixed(submitted_category_types):
            return _validation_redirect_response(
                "รายการเดียวกันต้องเป็นเงินโอนคืนประเภท 6 ทั้งชุด หรือเป็นค่าใช้จ่ายที่ไม่ใช่ประเภท 6 ทั้งชุด",
                request.referrer or url_for(
                    "advance_payment.submit_petty_cash_claim",
                    fund_request_id=fund_request_id or None,
                ),
            )

        proof_file_error = _proof_file_validation_error(
            len(parsed_items),
            row_indices=[item["source_index"] for item in parsed_items],
        )
        if proof_file_error:
            return _validation_redirect_response(
                proof_file_error,
                request.referrer or url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request_id or None),
            )

        if edit_claim_detail is not None:
            existing_draft = edit_claim_detail
        else:
            existing_draft_query = db.session.query(PettyCashClaimDetail).filter_by(
                user_id=user_id,
                status_id=_status_id("petty_cash_claim", code="DRAFT"),
            )
            if setting and setting.id:
                existing_draft_query = existing_draft_query.filter(
                    or_(
                        PettyCashClaimDetail.petty_cash_setting_id == setting.id,
                        PettyCashClaimDetail.petty_cash_setting_id.is_(None),
                    )
                )
            if fund_request_id is not None:
                existing_draft_query = existing_draft_query.filter(
                    PettyCashClaimDetail.fund_request_id == fund_request_id
                )
            if parsed_items and parsed_items[0]["category_type"] != 6:
                existing_draft_query = existing_draft_query.filter(
                    ~PettyCashClaimDetail.items.any(PettyCashClaimItem.category_type == 6)
                )
            elif has_cash_return_data:
                existing_draft_query = existing_draft_query.filter(
                    PettyCashClaimDetail.items.any(PettyCashClaimItem.category_type == 6),
                    ~PettyCashClaimDetail.items.any(PettyCashClaimItem.category_type != 6),
                )
            existing_draft = existing_draft_query.first()

        if existing_draft:
            if fund_request_id is not None and existing_draft.fund_request_id != fund_request_id:
                existing_draft.fund_request_id = fund_request_id
            old_items = db.session.query(PettyCashClaimItem).filter_by(claim_id=existing_draft.id).all()
            for oi in old_items:
                db.session.query(PettyCashClaimProofFile).filter_by(claim_item_id=oi.id).delete()
            db.session.query(PettyCashClaimItem).filter_by(claim_id=existing_draft.id).delete()
            db.session.query(PettyCashClaimProofFile).filter_by(
                claim_id=existing_draft.id,
                claim_item_id=None,
            ).delete()
            claim_detail = existing_draft
        else:
            if not setting or not setting.id:
                return _validation_error_response("ไม่พบการตั้งค่าเงินสดย่อยสำหรับหน่วยงาน")
            claim_detail = PettyCashClaimDetail(
                user_id=user_id,
                petty_cash_setting_id=setting.id if setting and setting.id else None,
                fund_request_id=fund_request_id,
                status_id=_status_id("petty_cash_claim"),
            )
            db.session.add(claim_detail)

        if setting and setting.id and not claim_detail.petty_cash_setting_id:
            claim_detail.petty_cash_setting_id = setting.id

        # บันทึก Fund Request ID ที่ผูกกับเอกสารฉบับนี้
        if hasattr(claim_detail, 'fund_request_id'):
            claim_detail.fund_request_id = fund_request_id
        claim_detail.reference_number = reference_number or None
        claim_detail.reference_date = reference_date
        claim_detail.note = note

        legacy_uploaded_files = request.files.getlist("proof_file[]")
        legacy_existing_file_paths = request.form.getlist("existing_proof_files[]")
        legacy_existing_file_names = request.form.getlist("existing_proof_filenames[]")

        submitted_items = list(parsed_items)
        separate_cash_return = bool(parsed_items and parsed_items[0]["category_type"] != 6 and has_cash_return_data and cash_return_date is not None)
        if has_cash_return_data and cash_return_date is not None and not separate_cash_return:
            submitted_items.append({
                "category_type": 6,
                "amount": cash_return_amount or 0,
                "receipt_date": cash_return_date,
            })
        is_cash_return_only = bool(
            not is_draft
            and submitted_items
            and all(int(item.get("category_type") or 0) == 6 for item in submitted_items)
            and sum((_money_decimal(item.get("amount")) for item in submitted_items), Decimal("0.00")) > 0
        )

        next_status = (
            "EDIT_CONFIRMATION_REQUIRED"
            if edit_claim_detail is not None
            else (
                "DRAFT"
                if is_draft
                else ("CASH_RETURNED" if is_cash_return_only else "PENDING")
            )
        )
        claim_detail.status_id = _status_id_for_record(claim_detail, next_status)
        claim_detail.approved_at = None
        claim_detail.settled_at = None
        claim_detail.transferred_at = None
        submitted_at = datetime.now(ZoneInfo("Asia/Bangkok"))
        if is_cash_return_only:
            # Category 6 is already money returned to the unit account.  It is
            # settled by successful submission and never waits for finance review.
            claim_detail.approved_at = datetime.now()
            claim_detail.settled_at = submitted_at
            claim_detail.transferred_at = next(
                (
                    item.get("receipt_date")
                    for item in reversed(submitted_items)
                    if item.get("receipt_date")
                ),
                None,
            )
        if edit_claim_detail is None:
            claim_detail.created_at = submitted_at.replace(tzinfo=None)
        db.session.flush()

        saved_claim_items = []
        for item_data in parsed_items:
            i = item_data["source_index"]
            item = PettyCashClaimItem(
                claim_id=claim_detail.id,
                receipt_date=item_data["receipt_date"],
                description=item_data["description"],
                category_type=item_data["category_type"],
                amount=item_data["amount"]
            )
            db.session.add(item)
            db.session.flush()
            saved_claim_items.append((i, item.id))

            uploaded_files = request.files.getlist(f"proof_files_{i}[]")
            if not uploaded_files and i < len(legacy_uploaded_files):
                uploaded_files = [legacy_uploaded_files[i]]

            for file_storage in uploaded_files:
                if not file_storage or not file_storage.filename:
                    continue
                original_filename = os.path.basename(file_storage.filename)
                if not original_filename:
                    continue

                proof_path = _store_uploaded_file(file_storage, f"petty_cash/{user_id}")

                proof_file_record = PettyCashClaimProofFile(
                    claim_id=claim_detail.id,
                    claim_item_id=item.id,
                    proof_reference=proof_path,
                    filename=original_filename,
                    created_at=datetime.now()
                )
                db.session.add(proof_file_record)

            existing_file_paths = request.form.getlist(f"existing_proof_files_{i}[]")
            existing_file_names = request.form.getlist(f"existing_proof_filenames_{i}[]")
            if any(file_storage and file_storage.filename for file_storage in uploaded_files):
                existing_file_paths = []
                existing_file_names = []
            elif not existing_file_paths and i < len(legacy_existing_file_paths):
                existing_file_paths = [legacy_existing_file_paths[i]] if legacy_existing_file_paths[i] else []
                existing_file_names = [legacy_existing_file_names[i] if i < len(legacy_existing_file_names) else "receipt"]
            for file_index, existing_file_path in enumerate(existing_file_paths):
                if existing_file_path:
                    proof_file_record = PettyCashClaimProofFile(
                        claim_id=claim_detail.id,
                        claim_item_id=item.id,
                        proof_reference=existing_file_path,
                        filename=existing_file_names[file_index] if file_index < len(existing_file_names) else "receipt",
                        created_at=datetime.now()
                    )
                    db.session.add(proof_file_record)

        cash_item = None
        if has_cash_return_data and cash_return_date is not None:
            cash_claim_detail = claim_detail
            if separate_cash_return:
                cash_draft_query = db.session.query(PettyCashClaimDetail).filter(
                    PettyCashClaimDetail.user_id == user_id,
                    PettyCashClaimDetail.status_id == _status_id("petty_cash_claim", code="DRAFT"),
                    PettyCashClaimDetail.fund_request_id == fund_request_id,
                    PettyCashClaimDetail.petty_cash_setting_id == setting.id,
                    PettyCashClaimDetail.items.any(PettyCashClaimItem.category_type == 6),
                    ~PettyCashClaimDetail.items.any(PettyCashClaimItem.category_type != 6),
                )
                cash_claim_detail = cash_draft_query.order_by(PettyCashClaimDetail.id.desc()).first()
                if cash_claim_detail is None:
                    cash_claim_detail = PettyCashClaimDetail(
                        user_id=user_id, petty_cash_setting_id=setting.id,
                        fund_request_id=fund_request_id,
                        status_id=_status_id("petty_cash_claim"),
                    )
                    db.session.add(cash_claim_detail)
                else:
                    for old_item in list(cash_claim_detail.items):
                        db.session.query(PettyCashClaimProofFile).filter_by(claim_item_id=old_item.id).delete()
                        db.session.delete(old_item)
                    db.session.flush()
                cash_claim_detail.status_id = _status_id_for_record(cash_claim_detail, "DRAFT" if is_draft else "CASH_RETURNED")
                cash_claim_detail.amount = cash_return_amount or 0
                cash_claim_detail.total_amount = cash_return_amount or 0
                cash_claim_detail.created_at = submitted_at.replace(tzinfo=None)
                cash_claim_detail.note = note
                cash_claim_detail.reference_number = reference_number or None
                cash_claim_detail.reference_date = reference_date
                if not is_draft:
                    cash_claim_detail.approved_at = datetime.now()
                    cash_claim_detail.settled_at = submitted_at
                    cash_claim_detail.transferred_at = cash_return_date
                db.session.flush()
            cash_item = PettyCashClaimItem(
                claim_id=cash_claim_detail.id,
                receipt_date=cash_return_date,
                description="เงินโอนคงเหลือจากการยืมเงินสดย่อย",
                category_type=6,
                amount=cash_return_amount or 0,
            )
            db.session.add(cash_item)
            db.session.flush()

            if cash_return_file and cash_return_file.filename:
                original_filename = os.path.basename(cash_return_file.filename)
                proof_path = _store_uploaded_file(cash_return_file, f"petty_cash/{user_id}")
                db.session.add(PettyCashClaimProofFile(
                    claim_id=cash_claim_detail.id,
                    claim_item_id=cash_item.id,
                    proof_reference=proof_path,
                    filename=original_filename,
                    created_at=datetime.now(),
                ))

            for existing_path, existing_name in zip(
                [] if cash_return_file and cash_return_file.filename else cash_return_existing_proof,
                request.form.getlist("cash_return_existing_filename"),
            ):
                if existing_path:
                    db.session.add(PettyCashClaimProofFile(
                        claim_id=cash_claim_detail.id,
                        claim_item_id=cash_item.id,
                        proof_reference=existing_path,
                        filename=existing_name or "cash-return-proof",
                        created_at=datetime.now(),
                    ))

        for filename_index, file_storage in enumerate(reference_files):
            original_filename = os.path.basename(file_storage.filename)
            if not original_filename:
                continue
            display_filename = (
                os.path.basename(reference_file_names[filename_index]).strip()
                if filename_index < len(reference_file_names) and reference_file_names[filename_index].strip()
                else original_filename
            )
            reference_path = _store_uploaded_file(file_storage, f"petty_cash/{user_id}")
            db.session.add(PettyCashClaimProofFile(
                claim_id=claim_detail.id,
                claim_item_id=None,
                proof_reference=reference_path,
                filename=display_filename,
                created_at=datetime.now(),
            ))

        for existing_path, existing_name in existing_reference_files:
            db.session.add(PettyCashClaimProofFile(
                claim_id=claim_detail.id,
                claim_item_id=None,
                proof_reference=existing_path,
                filename=os.path.basename(existing_name).strip() or "reference",
                created_at=datetime.now(),
            ))

        # บันทึกยอดรวมของรายการ Claim รวมหมวด 6 ด้วย
        claim_amount = total_claim_amount + (0 if separate_cash_return else (cash_return_amount or 0))
        claim_detail.amount = claim_amount
        if hasattr(claim_detail, 'total_amount'):
            claim_detail.total_amount = claim_amount

        # ปรับปรุงส่วนบันทึกเอกสารประกาศประกอบ ให้รองรับมากกว่า 1 รายการ และบันทึกถูกต้อง
        announcement_references = []
        for i, title in enumerate(announcement_titles):
            cleaned_title = (title or "").strip()
            cleaned_id = (announcement_ids[i] if i < len(announcement_ids) else "").strip()
            if cleaned_title or cleaned_id:
                announcement_references.append({
                    "id": cleaned_id,
                    "title": cleaned_title,
                })
        _replace_claim_detail_documents(claim_detail, announcement_references)

        if parcel_amount is not None:
            _create_parcel_return_record(
                ticket_id=None,
                fund_request_id=fund_request_id,
                amount=parcel_amount,
                items_description=parcel_items_description,
                sent_date=parcel_sent_date,
                status_id=_status_id("parcel_return", code="DRAFT" if is_draft else "PENDING"),
                reuse_draft=not is_draft,
            )

        if circular_amount is not None:
            _create_parcel_return_record(
                ticket_id=None,
                fund_request_id=fund_request_id,
                amount=circular_amount,
                items_description=circular_items_description,
                sent_date=circular_sent_date,
                parcel_type=circular_type,
                status_id=_status_id("parcel_return", code="DRAFT" if is_draft else "PENDING"),
                reuse_draft=not is_draft,
            )

        # ตรวจสอบยอดและเปลี่ยนสถานะ FundRequest เมื่อส่งเบิก (ไม่ใช่ Draft)
        if not is_draft and fund_request_id:
            fund_req = db.session.query(FundRequest).get(fund_request_id)
            if fund_req:
                _recalculate_fund_request_submission_status(fund_req.id)

        db.session.commit()
        if not is_draft and edit_claim_detail is None:
            _send_notification_email(claim_detail, object_type="petty_claim")

        if not is_draft and old_receipt_count > 0:
            flash(
                f"พบ {old_receipt_count} รายการที่มีใบเสร็จเกิน 10 วัน กรุณาจัดทำเอกสารขออนุมัติเบิกจ่ายล่าช้าเกิน 30 วัน",
                "warning",
            )

        if edit_claim_detail is not None:
            flash("แก้ไขข้อมูลแล้ว กรุณาตรวจสอบและกดยืนยันการแก้ไขเพื่อส่งกลับไปตรวจสอบ", "success")
            return petty_cash_claim_detail(claim_detail.id)

        if is_draft:
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                def saved_proofs(claim_id, item_id):
                    return [
                        {
                            "proof_reference": proof.proof_reference,
                            "filename": proof.filename,
                            "url": advance_payment_file_url(proof.proof_reference),
                        }
                        for proof in db.session.query(PettyCashClaimProofFile).filter_by(
                            claim_id=claim_id, claim_item_id=item_id
                        ).order_by(PettyCashClaimProofFile.id).all()
                    ]

                return jsonify({
                    "ok": True,
                    "success": True,
                    "draft_saved": True,
                    "claim_id": claim_detail.id,
                    "receipt_proofs": {
                        str(index): saved_proofs(claim_detail.id, item_id)
                        for index, item_id in saved_claim_items
                    },
                    "cash_proofs": saved_proofs(cash_claim_detail.id, cash_item.id) if cash_item else None,
                    "reference_proofs": saved_proofs(claim_detail.id, None),
                })
            flash("บันทึกฉบับร่างเรียบร้อยแล้ว", "success")
            return submit_petty_cash_claim(
                _render_after_post=True,
                _forced_fund_request_id=fund_request_id,
            )

        flash("ส่งใบเบิกเงินสดย่อยเรียบร้อยแล้ว", "success")
        return petty_cash_claim_detail(claim_detail.id)

    cash_return_draft = None
    if edit_claim_detail is not None:
        claim_detail = edit_claim_detail
    elif _selected_system() == FINANCE_SYSTEM:
        claim_detail = None
    else:
        claim_query = db.session.query(PettyCashClaimDetail).filter_by(
            user_id=user_id,
            status_id=_status_id("petty_cash_claim", code="DRAFT"),
        )
        if setting and setting.id and selected_fund_request is None:
            claim_query = claim_query.filter(
                or_(
                    PettyCashClaimDetail.petty_cash_setting_id == setting.id,
                    PettyCashClaimDetail.petty_cash_setting_id.is_(None),
                )
            )
        if selected_fund_request:
            claim_query = claim_query.filter(PettyCashClaimDetail.fund_request_id == selected_fund_request.id)
        cash_return_draft = claim_query.filter(
            PettyCashClaimDetail.items.any(PettyCashClaimItem.category_type == 6),
            ~PettyCashClaimDetail.items.any(PettyCashClaimItem.category_type != 6),
        ).order_by(PettyCashClaimDetail.id.desc()).first()
        expense_draft = claim_query.filter(
            PettyCashClaimDetail.items.any(PettyCashClaimItem.category_type != 6),
            ~PettyCashClaimDetail.items.any(PettyCashClaimItem.category_type == 6),
        ).order_by(PettyCashClaimDetail.id.desc()).first()
        claim_detail = (
            cash_return_draft if not cash_mng_finance_open
            else expense_draft or cash_return_draft or claim_query.order_by(PettyCashClaimDetail.id.desc()).first()
        )
    _attach_petty_cash_claim_context(claim_detail)
    if cash_return_draft is not claim_detail:
        _attach_petty_cash_claim_context(cash_return_draft)

    history_fund_request = selected_fund_request
    if history_fund_request is None and claim_detail and getattr(claim_detail, "fund_request", None):
        history_fund_request = claim_detail.fund_request

    parcel_draft = None
    circular_draft = None
    if history_fund_request and _selected_system() == PETTY_CASH_SYSTEM:
        parcel_drafts = (
            db.session.query(ParcelReturnDetail)
            .filter_by(fund_request_id=history_fund_request.id, status_id=_status_id("parcel_return", code="DRAFT"))
            .order_by(ParcelReturnDetail.id.desc())
            .all()
        )
        parcel_draft = next((item for item in parcel_drafts if item.type is None), None)
        circular_draft = next((item for item in parcel_drafts if item.type is not None), None)

    claim_history = []
    parcel_return_history = []
    fund_request_total_info = {"request_amount": Decimal("0.00"), "parcel_total": Decimal("0.00")}
    if history_fund_request:
        fund_request_total_info = _calculate_fund_request_display_summary(
            history_fund_request.id,
            exclude_claim_id=claim_detail.id if claim_detail else None,
        )
        claim_history = (
            db.session.query(PettyCashClaimDetail)
            .filter(
                PettyCashClaimDetail.fund_request_id == history_fund_request.id,
                PettyCashClaimDetail.status_id != _status_id("petty_cash_claim", code="DRAFT"),
            )
            .filter(
                PettyCashClaimDetail.petty_cash_setting_id == setting.id
                if setting and setting.id
                else False
            )
            .order_by(PettyCashClaimDetail.created_at.desc())
            .all()
        )
        for claim in claim_history:
            _attach_petty_cash_claim_context(claim)
            claim.items_description_summary = ", ".join(
                item.description for item in claim.items if (item.description or "").strip()
            ) or "-"
            claim.cash_return_excess = _category_six_excess(claim) if _claim_has_only_category_six(claim) else Decimal("0.00")

        parcel_return_history = (
            db.session.query(ParcelReturnDetail)
            .filter(
                ParcelReturnDetail.fund_request_id == history_fund_request.id,
                ParcelReturnDetail.status_id != _status_id("parcel_return", code="DRAFT"),
            )
            .order_by(ParcelReturnDetail.sent_date.desc(), ParcelReturnDetail.created_at.desc())
            .all()
        )
        for parcel_return in parcel_return_history:
            _attach_parcel_return_context(parcel_return)

    for fund_request in approved_fund_requests:
        _attach_fund_request_people(fund_request)
        _attach_fund_request_ticket(fund_request)
    if selected_fund_request:
        _attach_fund_request_people(selected_fund_request)
        _attach_fund_request_ticket(selected_fund_request)

    verification_fund_request = selected_fund_request
    if verification_fund_request is None and claim_detail:
        verification_fund_request = getattr(claim_detail, "fund_request", None)
    is_excess_return_request = bool(
        verification_fund_request
        and db.session.query(PettyCashClaimDetail.id)
        .filter(PettyCashClaimDetail.excess_return_fund_request_id == verification_fund_request.id)
        .first()
    )

    fund_request_status_id = getattr(verification_fund_request, "status_id", None)
    current_is_head = bool(
        verification_fund_request
        and _is_fund_request_org_head(current_user, verification_fund_request)
    )
    current_is_custodian = bool(
        verification_fund_request
        and _is_petty_cash_custodian(current_user, setting)
    )
    expected_confirmer_id = (
        _fund_request_expected_confirmer_id(verification_fund_request)
        if verification_fund_request
        else None
    )
    requires_separate_head_confirmation = bool(
        verification_fund_request
        and _fund_request_requires_separate_head_requester_confirmation(
            verification_fund_request
        )
    )
    fund_request_waiting_message = None
    if verification_fund_request and fund_request_status_id == _status_id("fund_request", code="PENDING"):
        expected_confirmer = _get_user_by_id(expected_confirmer_id)
        fund_request_head = _fund_request_org_head(verification_fund_request)
        if (
            requires_separate_head_confirmation
            and expected_confirmer_id
            == getattr(verification_fund_request, "requester_id", None)
        ):
            fund_request_waiting_message = (
                "อยู่ระหว่างรอผู้ยืมตรวจสอบและยืนยันข้อมูล"
            )
        elif expected_confirmer_id and _staff_accounts_match(
            expected_confirmer,
            fund_request_head,
        ):
            fund_request_waiting_message = (
                "อยู่ระหว่างรอผู้มีอำนาจพิจารณาอนุมัติ"
            )
        elif expected_confirmer_id == getattr(
            verification_fund_request,
            "requester_id",
            None,
        ):
            fund_request_waiting_message = (
                "อยู่ระหว่างรอผู้ยืมตรวจสอบและยืนยันข้อมูล"
            )
        elif expected_confirmer_id == _fund_request_custodian_id(
            verification_fund_request
        ):
            fund_request_waiting_message = (
                "อยู่ระหว่างรอผู้เก็บรักษาเงินสดย่อยตรวจสอบและยืนยันข้อมูล"
            )
        elif expected_confirmer_id:
            fund_request_waiting_message = (
                "อยู่ระหว่างรอผู้เกี่ยวข้องตรวจสอบและยืนยันข้อมูล"
            )
        elif not getattr(verification_fund_request, "approved_at", None):
            fund_request_waiting_message = (
                "อยู่ระหว่างรอผู้มีอำนาจพิจารณาอนุมัติ"
            )
    elif verification_fund_request and fund_request_status_id == _status_id("fund_request", code="APPROVED"):
        fund_request_waiting_message = (
            "อยู่ระหว่างรอผู้เก็บรักษาเงินสดย่อยบันทึกวันที่เบิกเงิน"
        )
    can_confirm_fund_request = bool(
        verification_fund_request
        and fund_request_status_id == _status_id("fund_request", code="PENDING")
        and expected_confirmer_id == getattr(current_user, "id", None)
        and (not current_is_head or requires_separate_head_confirmation)
    )
    can_approve_fund_request = bool(
        verification_fund_request
        and fund_request_status_id == _status_id("fund_request", code="PENDING")
        and not getattr(verification_fund_request, "approved_at", None)
        and current_is_head
        and (
            expected_confirmer_id is None
            or (
                expected_confirmer_id == getattr(current_user, "id", None)
                and not requires_separate_head_confirmation
            )
        )
    )
    can_reject_fund_request = bool(
        verification_fund_request
        and fund_request_status_id == _status_id("fund_request", code="PENDING")
        and (current_is_head or current_is_custodian)
    )
    can_record_fund_request_withdrawal = bool(
        verification_fund_request
        and fund_request_status_id == _status_id("fund_request", code="APPROVED")
        and current_is_custodian
        and _fund_request_is_fully_approved(verification_fund_request)
    )
    can_edit_fund_request_withdrawal_date = bool(
        verification_fund_request
        and fund_request_status_id in _status_ids("fund_request", {"WITHDRAWN", "CLAIMS_SUBMITTED", "SETTLED"})
        and verification_fund_request.request_date is not None
        and _within_edit_window(verification_fund_request.approved_at)
        and current_is_custodian
        and _fund_request_is_fully_approved(verification_fund_request)
    )
    can_edit_fund_request = bool(
        verification_fund_request
        and _fund_request_can_be_edited(
            current_user,
            verification_fund_request,
        )
    )
    can_edit_fund_request_note = (
        _selected_system() == PETTY_CASH_SYSTEM
        and _fund_request_note_can_be_edited(current_user, verification_fund_request)
    )
    can_download_fund_request_pdf = bool(
        verification_fund_request
        and _can_download_fund_request_pdf(
            current_user,
            verification_fund_request,
        )
    )
    can_cancel_fund_request = False
    if (
        verification_fund_request
        and fund_request_status_id == _status_id("fund_request", code="WITHDRAWN")
        and current_is_custodian
        and _fund_request_setting_filter(
            db.session.query(FundRequest).filter(
                FundRequest.id == verification_fund_request.id,
            ),
            setting,
        ).first()
    ):
        has_submitted_claim = db.session.query(PettyCashClaimDetail.id).filter(
            PettyCashClaimDetail.fund_request_id == verification_fund_request.id,
            PettyCashClaimDetail.status_id != _status_id("petty_cash_claim", code="DRAFT"),
        ).first() is not None
        has_parcel_return = db.session.query(ParcelReturnDetail.id).filter(
            ParcelReturnDetail.fund_request_id == verification_fund_request.id,
        ).first() is not None
        can_cancel_fund_request = not has_submitted_claim and not has_parcel_return
    verification_creator_name = None
    if claim_detail and getattr(claim_detail, "user", None) and getattr(claim_detail.user, "name", None):
        verification_creator_name = claim_detail.user.name
    elif (
        verification_fund_request
        and getattr(verification_fund_request, "creator", None)
        and getattr(verification_fund_request.creator, "name", None)
    ):
        verification_creator_name = verification_fund_request.creator.name

    verification_requester_name = None
    if (
        verification_fund_request
        and getattr(verification_fund_request, "requester_user", None)
        and getattr(verification_fund_request.requester_user, "name", None)
    ):
        verification_requester_name = verification_fund_request.requester_user.name

    verification_ticket_number = (
        getattr(verification_fund_request, "ticket_number", None) or "-"
    )
    verification_request_date = (
        getattr(verification_fund_request, "request_date", None)
        or (claim_detail.created_at.date() if claim_detail and claim_detail.created_at else None)
    )
    verification_purpose = getattr(verification_fund_request, "purpose", None) or "-"
    verification_created_at = (
        claim_detail.created_at
        if claim_detail and claim_detail.created_at
        else (
            getattr(verification_fund_request, "created_at", None)
            if verification_fund_request
            else None
        )
    )
    verification_amount = (
        getattr(selected_fund_request, "amount", None)
        if selected_fund_request and getattr(selected_fund_request, "amount", None)
        else (
            getattr(verification_fund_request, "amount", None)
            if verification_fund_request and getattr(verification_fund_request, "amount", None)
            else 0
        )
    )
    verification_status = (
        status_name_for_record(claim_detail)
        if claim_detail and claim_detail.status_id
        else (status_name_for_record(verification_fund_request) if verification_fund_request else "-")
    )

    return render_template(
        "submit_petty_cash_claim.html",
        setting=setting,
        claim_detail=claim_detail,
        cash_return_draft=cash_return_draft,
        claim_edit_mode=edit_claim_detail is not None,
        approved_fund_requests=approved_fund_requests,
        selected_fund_request=selected_fund_request,
        can_submit_claim=can_submit_claim,
        history_fund_request=history_fund_request,
        claim_history=claim_history,
        parcel_return_history=parcel_return_history,
        parcel_draft=parcel_draft,
        circular_draft=circular_draft,
        fund_request_total_info=fund_request_total_info,
        fund_request_status=(status_name_for_record(verification_fund_request) if verification_fund_request else None),
        fund_request_status_code=(status_code_for_record(verification_fund_request) if verification_fund_request else None),
        fund_request_waiting_message=fund_request_waiting_message,
        can_approve_fund_request=can_approve_fund_request,
        can_confirm_fund_request=can_confirm_fund_request,
        can_reject_fund_request=can_reject_fund_request,
        can_record_fund_request_withdrawal=can_record_fund_request_withdrawal,
        can_edit_fund_request_withdrawal_date=can_edit_fund_request_withdrawal_date,
        can_edit_fund_request=can_edit_fund_request,
        can_edit_fund_request_note=can_edit_fund_request_note,
        can_download_fund_request_pdf=can_download_fund_request_pdf,
        current_is_custodian=current_is_custodian,
        current_is_head=current_is_head,
        fund_request_signature_state=(
            _fund_request_signature_state(verification_fund_request)
            if verification_fund_request
            else {}
        ),
        can_cancel_fund_request=can_cancel_fund_request,
        verification_fund_request=verification_fund_request,
        is_excess_return_request=is_excess_return_request,
        verification_creator_name=verification_creator_name,
        verification_requester_name=verification_requester_name,
        verification_ticket_number=verification_ticket_number,
        verification_request_date=verification_request_date,
        verification_purpose=verification_purpose,
        verification_created_at=verification_created_at,
        verification_amount=verification_amount,
        verification_status=verification_status,
        fund_request_status_steps=[{"code": code, "name": _status_name("fund_request", code)} for code in FUND_REQUEST_STATUS_STEPS],
        circular_return_reference_document=_get_circular_return_reference_document(),
        cash_mng_finance_open=cash_mng_finance_open,
    )


@bp.route("/staff/petty-cash/parcel-returns/<int:parcel_return_id>/edit", methods=["POST"], endpoint="staff_parcel_return_edit")
@module_system_required(PETTY_CASH_SYSTEM)
def staff_parcel_return_edit(parcel_return_id):
    if not _is_cash_mng_finance_open():
        return _validation_error_response(
            "ไม่สามารถส่งรายการได้เนื่องจากอยู่ในช่วงปิดปีงบประมาณ"
        )

    parcel_return = db.session.query(ParcelReturnDetail).get(parcel_return_id)
    if not parcel_return:
        abort(404)

    staff = current_user
    if not staff.is_authenticated or _selected_system() != PETTY_CASH_SYSTEM:
        abort(403)

    fund_request = _get_fund_request_by_id(getattr(parcel_return, "fund_request_id", None))
    if not fund_request:
        return _validation_redirect_response(
            "ไม่พบคำขอที่เกี่ยวข้องกับรายการนี้",
            request.referrer or url_for("advance_payment.staff_fund_request_history"),
        )

    setting = _resolve_petty_cash_setting(staff)
    same_setting = bool(
        _fund_request_setting_filter(
            db.session.query(FundRequest).filter(FundRequest.id == fund_request.id),
            setting,
        ).first()
    )
    if not same_setting:
        abort(403)

    current_status_id = parcel_return.status_id
    if current_status_id not in _status_ids("parcel_return", {"PENDING", "REJECTED"}):
        return _validation_redirect_response(
            "สามารถแก้ไขรายการส่งคืนพัสดุได้เฉพาะก่อนฝ่ายการเงินตรวจสอบ หรือหลังถูกปฏิเสธเท่านั้น",
            url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request.id),
        )

    amount = request.form.get("amount", "0").replace(",", "")
    items_description = request.form.get("items_description", "").strip()
    sent_date_str = request.form.get("sent_date")

    if not items_description or not sent_date_str:
        return _validation_redirect_response(
            "กรุณากรอกรายละเอียดรายการและวันที่ส่งให้ครบถ้วน",
            url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request.id),
        )

    try:
        parsed_amount = _parse_money_input(amount)
    except (TypeError, ValueError):
        return _validation_redirect_response(
            "กรุณาระบุจำนวนเงินให้ถูกต้อง",
            url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request.id),
        )

    ticket_id = getattr(fund_request, "borrowing_ticket_id", None)
    if ticket_id:
        ticket_totals = _calculate_ticket_submission_totals_with_parcel(
            ticket_id,
            exclude_parcel_return_id=parcel_return.id,
        )
        projected_ticket_total = ticket_totals["cumulative_total"] + parsed_amount
        if _is_over_limit(projected_ticket_total, ticket_totals["budget"]):
            return _redirect_with_limit_popup(
                url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request.id),
                (
                    "ยอดรวมเอกสารส่งใช้เงินยืมและส่งคืนพัสดุจะเป็น "
                    f"{_format_currency_amount(projected_ticket_total)} บาท "
                    f"ซึ่งเกินวงเงิน {_format_currency_amount(ticket_totals['budget'])} บาท"
                ),
            )

    fund_totals = _calculate_fund_request_totals(fund_request.id, exclude_parcel_return_id=parcel_return.id)
    projected_fund_total = fund_totals["cumulative_total"] + parsed_amount
    if _is_over_limit(projected_fund_total, fund_totals["request_amount"]):
        return _redirect_with_limit_popup(
            url_for("advance_payment.submit_petty_cash_claim", fund_request_id=fund_request.id),
            (
                "ยอดรวมใบเบิกเงินสดย่อยและส่งคืนพัสดุจะเป็น "
                f"{_format_currency_amount(projected_fund_total)} บาท "
                f"ซึ่งเกินยอดขอเบิก {_format_currency_amount(fund_totals['request_amount'])} บาท"
            ),
        )

    parcel_return.amount_spent = parsed_amount
    parcel_return.items_description = items_description
    parcel_return.sent_date = parse_date(sent_date_str)
    parcel_return.status_id = _status_id_for_record(parcel_return, "PENDING")
    parcel_return.approved_at = None
    parcel_return.settled_at = None
    db.session.commit()
    _send_notification_email(parcel_return, object_type="parcel_return")

    flash("แก้ไขรายการส่งคืนพัสดุเรียบร้อยแล้ว", "success")
    return submit_petty_cash_claim(
        _render_after_post=True,
        _forced_fund_request_id=fund_request.id,
    )

@bp.route("/finance/petty-claims/<int:claim_id>/detail", methods=["GET"])
@module_system_required({PETTY_CASH_SYSTEM, FINANCE_SYSTEM})
def petty_cash_claim_detail(claim_id):
    claim_detail = db.session.query(PettyCashClaimDetail).get(claim_id)
    if not claim_detail:
        abort(404)
    if _selected_system() == FINANCE_SYSTEM and (
        claim_detail.status_id == _status_id_for_record(claim_detail, "DRAFT") or _claim_has_only_category_six(claim_detail)
    ):
        abort(404)
    _attach_petty_cash_claim_context(claim_detail)
    borrowing_ticket = None
    if getattr(claim_detail, "fund_request", None):
        borrowing_ticket = getattr(claim_detail.fund_request, "borrowing_ticket", None)
    if borrowing_ticket is None and getattr(claim_detail, "fund_request", None):
        borrowing_ticket = _get_borrowing_ticket_by_id(getattr(claim_detail.fund_request, "borrowing_ticket_id", None))

    can_manage_claim = False
    setting = None
    if _selected_system() == PETTY_CASH_SYSTEM:
        setting = db.session.query(PettyCashSetting).filter_by(
            id=claim_detail.petty_cash_setting_id,
        ).first()
        if not setting and getattr(claim_detail, "fund_request", None):
            setting = _resolve_petty_cash_setting_for_fund_request(
                current_user,
                claim_detail.fund_request,
            )
        same_setting = bool(
            setting
            and setting.id
            and claim_detail.petty_cash_setting_id == setting.id
        )
        requester_id = getattr(getattr(claim_detail, "fund_request", None), "requester_id", None)
        is_requester = bool(current_user.id and current_user.id == requester_id)
        if not same_setting or not (
            _can_view_petty_cash_claim(current_user, claim_detail, setting)
            or is_requester
        ):
            abort(403)
        can_manage_claim = _can_manage_petty_cash_claim(
            current_user,
            claim_detail,
            setting,
        )

    cash_return_excess = _category_six_excess(claim_detail)
    can_review_excess = bool(
        _selected_system() == PETTY_CASH_SYSTEM
        and setting
        and _is_petty_cash_custodian(current_user, setting)
        and cash_return_excess > 0
        and _money_decimal(claim_detail.excess_withdrawn_amount) == 0
        and not claim_detail.excess_return_fund_request_id
    )
    excess_return_candidates = (
        _excess_return_fund_request_candidates(claim_detail, cash_return_excess)
        if can_review_excess else []
    )

    can_download_claim_pdf = bool(
        _selected_system() == PETTY_CASH_SYSTEM
        and _can_download_petty_cash_claim_pdf(current_user, claim_detail, setting)
    )
        
    return render_template(
        "petty_cash_claim_detail.html", # หรือชื่อไฟล์ HTML template ที่คุณใช้อยู่
        claim_detail=claim_detail,
        borrowing_ticket=borrowing_ticket,
        can_manage_claim=can_manage_claim,
        cash_return_excess=cash_return_excess,
        can_review_excess=can_review_excess,
        excess_return_candidates=excess_return_candidates,
        can_download_claim_pdf=can_download_claim_pdf,
        can_edit_claim=(
            _selected_system() == PETTY_CASH_SYSTEM
            and _can_edit_petty_cash_claim(current_user, claim_detail, setting)
        ),
        pdf_reference_options=_pdf_reference_options(),
        pdf_fiscal_year_default=convert_to_fiscal_year(datetime.now().date()),
    )

def _excess_return_fund_request_candidates(claim, excess):
    """Find withdrawn requests available for a one-to-one excess reconciliation."""
    if excess <= 0 or not claim.petty_cash_setting_id:
        return []
    candidates = db.session.query(FundRequest).filter(
        FundRequest.petty_cash_setting_id == claim.petty_cash_setting_id,
        FundRequest.form_type == FUND_REQUEST_FORM_PETTY_CASH,
        FundRequest.amount == excess,
        FundRequest.status_id == _status_id("fund_request", code="WITHDRAWN"),
        FundRequest.request_date.isnot(None),
        FundRequest.approved_at.isnot(None),
        FundRequest.id != claim.fund_request_id,
        FundRequest.is_legacy_import.is_(False),
    ).order_by(FundRequest.request_date.desc(), FundRequest.id.desc()).all()
    occupied = {
        row[0] for row in db.session.query(PettyCashClaimDetail.excess_return_fund_request_id)
        .filter(PettyCashClaimDetail.excess_return_fund_request_id.isnot(None)).all()
    }
    return [fr for fr in candidates if fr.id not in occupied and not fr.claims and not fr.parcel_returns]


@bp.route("/petty-claims/<int:claim_id>/excess-review", methods=["POST"])
@module_system_required(PETTY_CASH_SYSTEM)
def review_petty_cash_excess(claim_id):
    claim = db.session.query(PettyCashClaimDetail).filter_by(id=claim_id).with_for_update().first()
    if claim is None:
        abort(404)
    setting = db.session.get(PettyCashSetting, claim.petty_cash_setting_id)
    if not setting or not _is_petty_cash_custodian(current_user, setting) or not _can_access_petty_cash_setting(current_user, setting):
        abort(403)
    excess = _category_six_excess(claim)
    if excess <= 0 or _money_decimal(claim.excess_withdrawn_amount) > 0 or claim.excess_return_fund_request_id:
        return _validation_error_response("รายการนี้ไม่มียอดเงินโอนเกินให้ตรวจสอบ")
    try:
        selected_id = int(request.form.get("excess_return_fund_request_id") or "")
    except ValueError:
        return _validation_error_response("กรุณาเลือกใบเบิกที่ใช้ถอนคืนยอดโอนเกิน")
    candidate = db.session.query(FundRequest).filter_by(id=selected_id).with_for_update().first()
    if candidate is None or selected_id not in {
        fr.id for fr in _excess_return_fund_request_candidates(claim, excess)
    }:
        return _validation_error_response("ใบเบิกไม่ตรงกับยอดโอนเกิน หรือถูกใช้เคลียร์ยอดแล้ว")
    claim.excess_reviewed_at = datetime.now()
    claim.excess_reviewed_by_id = current_user.id
    claim.excess_return_fund_request_id = candidate.id
    candidate.status_id = _status_id_for_record(candidate, "SETTLED")
    db.session.commit()
    flash("บันทึกผลการตรวจสอบยอดเงินโอนเกินแล้ว", "success")
    return redirect(url_for("advance_payment.petty_cash_claim_detail", claim_id=claim_id))


@bp.route("/finance/petty-claims/<int:claim_id>/checking", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def mark_petty_claim_checking(claim_id):
    claim = _get_finance_visible_claim(claim_id)
    
    claim.status_id = _status_id_for_record(claim, "IN_PROCESS")
    db.session.commit()
    _send_notification_email(claim, object_type="petty_claim")
    flash("เปลี่ยนสถานะเป็น 'กำลังตรวจสอบ' เรียบร้อยแล้ว", "success")
    return petty_cash_claim_detail(claim.id)

# 2. ยืนยันการตรวจสอบ (ผ่านการตรวจสอบ)
@bp.route("/finance/petty-claims/<int:claim_id>/proofed", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def mark_petty_claim_proofed(claim_id):
    claim = _get_finance_visible_claim(claim_id)

    claim.status_id = _status_id_for_record(claim, "APPROVED")
    claim.approved_at = datetime.now()
    db.session.commit()
    flash("ทำเครื่องหมายรายการเงินสดย่อยเป็น 'ผ่านการตรวจสอบ' เรียบร้อยแล้ว", "success")
    return petty_cash_claim_detail(claim.id)


# 3. โอนเงินสดย่อยสำเร็จ (โอนเงินสดย่อยสำเร็จ / transferred + บันทึกวันที่)
@bp.route("/finance/petty-claims/<int:claim_id>/transfer", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def mark_petty_claim_transferred(claim_id):
    claim = _get_finance_visible_claim(claim_id)
        
    transferred_date_str = request.form.get("transferred_at")
    if not transferred_date_str:
        return _validation_error_response("กรุณาระบุวันที่หน่วยงานได้รับเงิน/วันที่โอนเงิน")

    claim.status_id = _status_id_for_record(claim, "CASH_TRANSFER_COMPLETED")
    claim.transferred_at = parse_date(transferred_date_str)
    fund_req = db.session.query(FundRequest).get(claim.fund_request_id)
    if fund_req:
        _recalculate_fund_request_submission_status(fund_req.id)
    
    db.session.commit()
    _send_notification_email(claim, object_type="petty_claim")
    flash("เปลี่ยนสถานะเป็น 'โอนเงินสดย่อยสำเร็จ' และบันทึกวันที่เรียบร้อยแล้ว", "success")
    return petty_cash_claim_detail(claim.id)


# 4. เปลี่ยนสถานะเป็น ได้รับเงินแล้ว/ล้างลูกหนี้เสร็จสมบูรณ์
@bp.route("/finance/petty-claims/<int:claim_id>/received", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def mark_petty_claim_received(claim_id):
    claim = _get_finance_visible_claim(claim_id)

    closing_document = claim.closing_document
    if not closing_document or not closing_document.is_settled:
        return _validation_error_response("ต้องล้างลูกหนี้ผ่านฎีกาที่ปิดบัญชีแล้วก่อน")
        
    if claim.settled_at is None:
        return _validation_error_response("ไม่พบวันที่ล้างลูกหนี้ของรายการนี้")
    claim.status_id = _status_id_for_record(claim, "SETTLED")
    db.session.commit()
    _send_notification_email(claim, object_type="petty_claim")
    flash("เปลี่ยนสถานะเป็น 'ได้รับเงินแล้ว' สิ้นสุดกระบวนการเรียบร้อย", "success")
    return petty_cash_claim_detail(claim.id)


# 5. ปฏิเสธรายการเบิกเงินสดย่อย
@bp.route("/finance/petty-claims/<int:claim_id>/reject", methods=["POST"])
@module_role_required(finance_permission, FINANCE_SYSTEM, FINANCE_SYSTEM)
def reject_petty_claim(claim_id):
    claim = _get_finance_visible_claim(claim_id)

    rejection_comment = request.form.get("rejection_comment", "").strip()
    if not rejection_comment:
        return _validation_error_response("กรุณาระบุเหตุผลที่ปฏิเสธรายการ")
    staff = current_user
    user_name = staff.name if staff else "ไม่ระบุชื่อ"
    claim.rejection_comment = _append_rejection_comment(
        claim.rejection_comment,
        rejection_comment,
        "ผู้ปฏิเสธ",
        user_name,
    )

    claim.status_id = _status_id_for_record(claim, "REJECTED")
    claim.approved_at = None
    claim.settled_at = None
    db.session.commit()
    if claim.fund_request_id:
        _recalculate_fund_request_submission_status(claim.fund_request_id)
    _send_notification_email(claim, object_type="petty_claim")
    flash("ปฏิเสธรายการเบิกเงินสดย่อยเรียบร้อยแล้ว", "info")
    return petty_cash_claim_detail(claim.id)


@bp.route("/finance/petty-claims/<int:claim_id>/confirm-edit", methods=["POST"])
@flask_login_required
def confirm_petty_claim_edit(claim_id):
    if _selected_system() != PETTY_CASH_SYSTEM:
        abort(403)
    claim = db.session.query(PettyCashClaimDetail).get(claim_id)
    if not claim:
        abort(404)
    _attach_petty_cash_claim_context(claim)
    setting = db.session.query(PettyCashSetting).filter_by(
        id=claim.petty_cash_setting_id,
    ).first()
    if not setting and getattr(claim, "fund_request", None):
        setting = _resolve_petty_cash_setting_for_fund_request(
            current_user,
            claim.fund_request,
        )
    if not setting or not setting.id or claim.petty_cash_setting_id != setting.id:
        abort(403)
    if not _can_manage_petty_cash_claim(current_user, claim, setting):
        abort(403)
    if claim.status_id != _status_id_for_record(claim, "EDIT_CONFIRMATION_REQUIRED"):
        return _validation_error_response("รายการนี้ไม่มีการแก้ไขที่รอการยืนยัน")

    is_cash_return_only = _claim_has_only_category_six(claim)
    if not _is_cash_mng_finance_open() and not is_cash_return_only:
        return _validation_error_response(
            "ไม่สามารถส่งรายการได้เนื่องจากอยู่ในช่วงปิดปีงบประมาณ"
        )

    if is_cash_return_only:
        claim.status_id = _status_id_for_record(claim, "CASH_RETURNED")
        claim.approved_at = datetime.now()
        claim.settled_at = datetime.now(ZoneInfo("Asia/Bangkok"))
        claim.transferred_at = next(
            (
                item.receipt_date
                for item in reversed(claim.items)
                if item.receipt_date
            ),
            None,
        )
    else:
        claim.status_id = _status_id_for_record(claim, "PENDING")
        claim.approved_at = None
        claim.settled_at = None
    db.session.commit()
    if claim.fund_request_id:
        _recalculate_fund_request_submission_status(claim.fund_request_id)
    if not is_cash_return_only:
        _send_notification_email(claim, object_type="petty_claim")
    flash(
        "ยืนยันการแก้ไขรายการโอนคืนเงินสดย่อยเรียบร้อยแล้ว"
        if is_cash_return_only
        else "ยืนยันการแก้ไขเรียบร้อยแล้ว และส่งรายการกลับไปรอตรวจสอบ",
        "success",
    )
    return petty_cash_claim_detail(claim.id)

def _build_petty_cash_ledger(staff, *, selected_month_start=None, balance_only=False):
    """Build the ledger once so other pages can use its exact running balance."""
    today = datetime.now().date()
    default_month = today.replace(day=1)

    if selected_month_start is None:
        selected_month = (request.args.get("month") or "").strip()
        try:
            selected_month_start = datetime.strptime(f"{selected_month}-01", "%Y-%m-%d").date()
        except ValueError:
            selected_month_start = default_month
    else:
        selected_month_start = selected_month_start.replace(day=1)

    selected_month = selected_month_start.strftime("%Y-%m")
    fiscal_year = selected_month_start.year + (selected_month_start.month >= 10)
    current_setting = _resolve_petty_cash_setting(staff, fiscal_year=fiscal_year)

    if selected_month_start.year == 9999 and selected_month_start.month == 12:
        next_month_start = selected_month_start
    else:
        next_month_start = (
            date(selected_month_start.year + 1, 1, 1)
            if selected_month_start.month == 12
            else date(selected_month_start.year, selected_month_start.month + 1, 1)
        )
    
    # 1. ดึงงบประมาณตั้งต้นของหน่วยงาน
    initial_budget = Decimal("0.00")
    if current_setting:
        initial_budget = _money_decimal(current_setting.budget or 0)
    department_org = getattr(current_setting, "org", None) if current_setting else None
    department_name = getattr(department_org, "name", None) or (current_setting.department_name if current_setting else None)
    account_number = (current_setting.account_number or "").strip() if current_setting else ""

    ledger_raw_items = []
    fiscal_year_start = date(fiscal_year - 1, 10, 1)

    def _legacy_transaction_before_fiscal_year(record, receipt_date):
        fund_request = getattr(record, "fund_request", None)
        return bool(
            fund_request
            and getattr(fund_request, "is_legacy_import", False)
            and receipt_date
            and receipt_date < fiscal_year_start
        )

    def _append_ledger_row(
        *,
        receipt_date,
        created_at,
        description,
        doc_number=" ",
        bank_income=Decimal("0.00"),
        bank_expense=Decimal("0.00"),
        cat_7=Decimal("0.00"),
        cat_8=Decimal("0.00"),
        cat_9=Decimal("0.00"),
        cat_10=Decimal("0.00"),
        cat_11=Decimal("0.00"),
        custom_category=" ",
        cat_12=Decimal("0.00"),
        submitted_date=None,
        is_fund_request=False,
        sort_order=0,
    ):
        normalized_dates = _normalize_ledger_row_dates(receipt_date, created_at)
        if normalized_dates is None:
            return
        receipt_date, created_at = normalized_dates

        ledger_raw_items.append({
            "receipt_date": receipt_date,
            "created_at": created_at,
            "description": description,
            "doc_number": doc_number,
            "bank_income": bank_income,
            "bank_expense": bank_expense,
            "cat_7": cat_7,
            "cat_8": cat_8,
            "cat_9": cat_9,
            "cat_10": cat_10,
            "cat_11": cat_11,
            "custom_category": custom_category,
            "cat_12": cat_12,
            "submitted_date": submitted_date,
            "is_fund_request": is_fund_request,
            "sort_order": sort_order,
        })

    if current_setting and current_setting.id:
        top_up_transfer = (
            db.session.query(PettyCashFiscalYearTopUpTransfer)
            .filter_by(
                petty_cash_setting_id=current_setting.id,
                transfer_type=PETTY_CASH_TRANSFER_TOP_UP,
            )
            .first()
        )
        if (
            top_up_transfer
            and top_up_transfer.transferred_at
            and top_up_transfer.transfer_amount > 0
        ):
            _append_ledger_row(
                receipt_date=top_up_transfer.transferred_at,
                created_at=top_up_transfer.created_at,
                description="เงินโอนจากการเพิ่มวงเงินตามปีงบประมาณ",
                bank_income=_money_decimal(top_up_transfer.transfer_amount),
            )

    # 2. ดึงข้อมูล Fund Request (การเบิก/ยืมเงิน) -> แยกยอดเงินตามหมวดหมู่
    # Ledger entries are scoped to the selected setting. The helper also
    # includes legacy rows that can still be mapped by org and fiscal year.
    fund_request_query = _fund_request_setting_filter(
        db.session.query(FundRequest),
        current_setting,
    )
    approved_fund_requests = fund_request_query.all()

    for fr in approved_fund_requests:
        if fr.status_id in _status_ids_for_record(fr, {
            "PENDING",
            "REJECTED",
        }):
            # ใบเบิกที่ยังไม่ผ่านการอนุมัติยังไม่ใช่รายการเงินออกใน ledger
            continue
        if getattr(fr, "is_legacy_import", False):
            # รายการเบิกเดิมเกิดก่อนวันที่ 1 ตุลาคมแล้ว ไม่หักซ้ำจากยอดยกมา
            continue
        amt = _money_decimal(fr.amount or 0)
        if str(fr.form_type) == FUND_REQUEST_FORM_BORROWING_TICKET and amt <= 0:
            amt = _money_decimal(getattr(fr.borrowing_ticket, "required_budget", 0) or 0)
        ticket_label = f"({fr.ticket_number or '-'})"

        if str(fr.form_type) == FUND_REQUEST_FORM_INTEREST:
            interest_date = _interest_receipt_date(fr.period_year)
            withdrawal_date = _coerce_date(fr.request_date)
            created_at = fr.created_at or datetime.now()
            submitted_date = created_at.date()

            if interest_date and interest_date <= today:
                _append_ledger_row(
                    # ดอกเบี้ยเข้าบัญชีเฉพาะวันที่ 25 มิถุนายนหรือ 25 ธันวาคม
                    receipt_date=interest_date,
                    created_at=created_at,
                    description=f"ดอกเบี้ยจากธนาคาร",
                    bank_income=amt,
                    submitted_date=submitted_date,
                    is_fund_request=True,
                    sort_order=0,
                )

            if withdrawal_date:
                _append_ledger_row(
                    # ใช้วันที่ทำการเบิกเป็นวันที่รายการเบิกดอกเบี้ย
                    receipt_date=withdrawal_date,
                    created_at=created_at,
                    description=f"เบิกดอกเบี้ย {ticket_label}",
                    bank_expense=amt,
                    cat_11=amt,
                    custom_category=f"เบิกดอกเบี้ยตามงวดเดือน {_format_interest_period_label(fr.period_year)} ",
                    submitted_date=submitted_date,
                    is_fund_request=True,
                    sort_order=1,
                )
            continue
        
        # คำนวณจำแนกยอดเงินตามหมวดหมู่ที่เบิกไป (1-6)
        cat_7 = sum(_money_decimal(item.amount or 0) for item in fr.items if str(item.category_type) == "1")
        cat_8 = sum(_money_decimal(item.amount or 0) for item in fr.items if str(item.category_type) == "2")
        cat_9 = sum(_money_decimal(item.amount or 0) for item in fr.items if str(item.category_type) == "3")
        cat_10 = sum(_money_decimal(item.amount or 0) for item in fr.items if str(item.category_type) == "4")
        cat_11 = sum(_money_decimal(item.amount or 0) for item in fr.items if str(item.category_type) == "5")
        cat_12 = sum(_money_decimal(item.amount or 0) for item in fr.items if str(item.category_type) == "6")
        custom_category = " / ".join(
            dict.fromkeys(
                item.description.strip()
                for item in fr.items
                if str(item.category_type) == "5" and (item.description or "").strip()
            )
        ) or None

        _append_ledger_row(
            receipt_date=fr.request_date,
            created_at=fr.created_at,
            description=f"{fr.purpose or fr.department_name} {ticket_label}",
            bank_expense=amt,  # ยอดรายจ่ายเบิกเงินสดย่อย
            cat_7=cat_7,
            cat_8=cat_8,
            cat_9=cat_9,
            cat_10=cat_10,
            cat_11=cat_11,
            custom_category=custom_category,
            cat_12=cat_12,
            submitted_date=fr.created_at.date(),
            is_fund_request=True,
            sort_order=0,
        )

    if account_number:
        approved_borrowing_tickets = (
            db.session.query(BorrowingTicket)
            .filter(
                BorrowingTicket.account_number == account_number,
                BorrowingTicket.approved_at.isnot(None),
                BorrowingTicket.import_batch_id.is_(None),
            )
            .order_by(BorrowingTicket.approved_at.asc(), BorrowingTicket.created_at.asc())
            .all()
        )

        for ticket in approved_borrowing_tickets:
            approved_at = ticket.approved_at
            if not approved_at:
                continue

            borrow_amount = _money_decimal(ticket.required_budget or 0)
            _append_ledger_row(
                receipt_date=approved_at.date(),
                created_at=ticket.created_at,
                description=f"เงินยืมตามสัญญา บ.ย. {ticket.number or '-'}",
                bank_income=borrow_amount,
                submitted_date=approved_at.date(),
                is_fund_request=False,
                sort_order=0,
            )

    # เงินที่นำกลับเข้าระบบเมื่อยกเลิกใบเบิก
    if current_setting and current_setting.id:
        cancelled_fund_requests = (
            _fund_request_setting_filter(db.session.query(FundRequest), current_setting)
            .filter(FundRequest.status_id == _status_id("fund_request", code="CLAIM_CANCELLED"))
            .all()
        )
        for fr in cancelled_fund_requests:
            refund_date = _coerce_date(
                getattr(fr, "cancel_transferred_at", None) or getattr(fr, "cancel_at", None)
            )
            if not refund_date:
                continue
            transaction_time = fr.cancel_at or fr.created_at or datetime.now()
            refund_amount = _money_decimal(fr.amount or 0)
            if str(fr.form_type) == FUND_REQUEST_FORM_BORROWING_TICKET and refund_amount <= 0:
                refund_amount = _money_decimal(getattr(fr.borrowing_ticket, "required_budget", 0) or 0)
            _append_ledger_row(
                receipt_date=refund_date,
                created_at=transaction_time,
                description=f"โอนเงินคืนจากการยกเลิกใบเบิก ({fr.ticket_number or '-'})",
                bank_income=refund_amount,
                custom_category="โอนเงินคืนจากการยกเลิกใบเบิก",
                submitted_date=transaction_time.date(),
                is_fund_request=False,
                sort_order=0,
            )

    all_claims = []
    if current_setting and current_setting.id:
        all_claims = (
            db.session.query(PettyCashClaimDetail)
            .filter(PettyCashClaimDetail.petty_cash_setting_id == current_setting.id)
            .all()
        )
    elif staff:
        all_claims = (
            db.session.query(PettyCashClaimDetail)
            .filter(PettyCashClaimDetail.user_id == staff.id)
            .all()
        )
    # แยกรายการที่เป็นหมวด 6 (โอนคืนบัญชีหน่วย) ออกมาเป็น Row ใหม่
    for claim in all_claims:
        _attach_petty_cash_claim_context(claim)
        if claim.status_id == _status_id_for_record(claim, "REJECTED"):
            continue
        for item in claim.items:   
            if str(item.category_type) == "6":
                item_amt = _money_decimal(item.amount or 0)
                receipt_date = item.receipt_date or claim.transferred_at or claim.created_at.date()
                if _legacy_transaction_before_fiscal_year(claim, receipt_date):
                    continue
                _append_ledger_row(
                    receipt_date=receipt_date,
                    created_at=claim.created_at,
                    description=f"{item.description} (" + (claim.fund_request.ticket_number if claim.fund_request else "-") + ")",
                    doc_number=claim.claim_number or "-",
                    bank_income=item_amt,  # แสดงยอดเงินโอนคืนเป็นรายรับ
                    cat_12=item_amt,
                    submitted_date=claim.created_at.date(),
                    is_fund_request=False,
                    sort_order=0,
                )
        if _claim_has_only_category_six(claim) and claim.excess_withdrawn_at and _money_decimal(claim.excess_withdrawn_amount) > 0:
            _append_ledger_row(
                receipt_date=claim.excess_withdrawn_at,
                created_at=claim.excess_reviewed_at or claim.created_at,
                description=f"ถอนคืนยอดโอนเกิน ({claim.fund_request.ticket_number if claim.fund_request else '-'})",
                doc_number=claim.claim_number or "-",
                bank_expense=_money_decimal(claim.excess_withdrawn_amount),
                cat_11=_money_decimal(claim.excess_withdrawn_amount),
                custom_category="ถอนคืนยอดโอนเกิน",
                submitted_date=None,
                is_fund_request=False,
                sort_order=1,
            )

    # 3. ดึงข้อมูล Claim ที่คณะคืน
    transferred_claims = []
    if current_setting and current_setting.id:
        transferred_claims = [
            claim
            for claim in db.session.query(PettyCashClaimDetail)
            .filter(PettyCashClaimDetail.petty_cash_setting_id == current_setting.id)
            .all()
            if claim.status_id not in _status_ids_for_record(claim, {
                "DRAFT",
                "PENDING",
                "REJECTED",
                "IN_PROCESS",
                "APPROVED",
            })
        ]
    elif staff:
        transferred_claims = [
            claim
            for claim in db.session.query(PettyCashClaimDetail)
            .filter(PettyCashClaimDetail.user_id == staff.id)
            .all()
            if claim.status_id not in _status_ids_for_record(claim, {
                "DRAFT",
                "PENDING",
                "REJECTED",
                "IN_PROCESS",
                "APPROVED",
            })
        ]

    for claim in transferred_claims:
        # Category 6 returns already have their own ledger rows above.
        if _claim_has_only_category_six(claim):
            continue
        _attach_petty_cash_claim_context(claim)
        claim_receipt_date = claim.transferred_at or claim.created_at.date()
        if _legacy_transaction_before_fiscal_year(claim, claim_receipt_date):
            continue

        # ยอดรับเงินคืนเข้าบัญชีธนาคาร (คำนวณจากหมวด 1-5)
        claim_total = _money_decimal(
            claim.total_amount or sum(_money_decimal(i.amount or 0) for i in claim.items if str(i.category_type) != "6"))

        # คำนวณยอดแยกตามหมวดหมู่เฉพาะของ Claim (หมวด 1-5)
        cat_7 = sum(_money_decimal(i.amount or 0) for i in claim.items if str(i.category_type) == "1")
        cat_8 = sum(_money_decimal(i.amount or 0) for i in claim.items if str(i.category_type) == "2")
        cat_9 = sum(_money_decimal(i.amount or 0) for i in claim.items if str(i.category_type) == "3")
        cat_10 = sum(_money_decimal(i.amount or 0) for i in claim.items if str(i.category_type) == "4")
        cat_11 = sum(_money_decimal(i.amount or 0) for i in claim.items if str(i.category_type) == "5")
        custom_category = " / ".join(
            dict.fromkeys(
                item.description.strip()
                for item in claim.items
                if str(item.category_type) == "5" and (item.description or "").strip()
            )
        ) or None

        # เพิ่ม Row หลักสำหรับเงินที่ได้รับโอนคืนจากคณะ (หมวด 1-5)
        claim_reference = (
            claim.fund_request.ticket_number
            if claim.fund_request and claim.fund_request.ticket_number
            else (claim.claim_number or f"PC-{claim.id}")
        )
        _append_ledger_row(
            receipt_date=claim_receipt_date,
            created_at=claim.created_at,
            description=f"งานคลังคืนเงินสดย่อย ({claim_reference})",
            doc_number=claim.claim_number or "-",
            bank_income=claim_total,
            cat_7=cat_7,
            cat_8=cat_8,
            cat_9=cat_9,
            cat_10=cat_10,
            cat_11=cat_11,
            custom_category=custom_category,
            cat_12=Decimal("0.00"),  # กำหนด cat_12 ของ Row หลักให้เป็น 0
            submitted_date=claim.created_at.date(),
            is_fund_request=False,
            sort_order=0,
        )

    # 3. ดึงข้อมูลส่งคืนพัสดุที่โอนเงินคืนแล้ว
    # การส่งคืนพัสดุคิดเป็นรายจ่ายหมวด 3 (ค่าวัสดุ) เท่านั้น
    fund_request_ids = [fr.id for fr in approved_fund_requests if fr.id]
    if fund_request_ids:
        transferred_parcel_returns = (
            db.session.query(ParcelReturnDetail)
            .filter(
                ParcelReturnDetail.fund_request_id.in_(fund_request_ids),
                ParcelReturnDetail.transferred_at.isnot(None),
            )
            .all()
        )
    else:
        transferred_parcel_returns = []

    for parcel_return in transferred_parcel_returns:
        amount = _money_decimal(parcel_return.amount_spent or 0)
        created_at = parcel_return.created_at or datetime.now()
        fund_request = parcel_return.fund_request
        ticket_number = getattr(fund_request, "ticket_number", None) or "-"
        if _legacy_transaction_before_fiscal_year(parcel_return, parcel_return.transferred_at):
            continue

        _append_ledger_row(
            receipt_date=parcel_return.transferred_at,
            created_at=created_at,
            description=f"คณะคืนเงินสดย่อย (ส่งคืนพัสดุ {ticket_number})",
            bank_income=amount,
            cat_9=amount,  # category_type 3 = ค่าวัสดุ
            submitted_date=created_at.date(),
            is_fund_request=False,
            sort_order=0,
        )

    # 4. เรียงลำดับรายการตามวันที่ทำรายการ (receipt_date) และเวลาที่สร้าง
    ledger_raw_items.sort(key=lambda x: (x["receipt_date"], x["created_at"], x.get("sort_order", 0)))

    opening_balance = initial_budget
    carryover = None
    if current_setting and current_setting.id:
        carryover = (
            db.session.query(PettyCashFiscalYearCarryover)
            .filter_by(
                org_id=current_setting.org_id,
                source_fiscal_year=fiscal_year - 1,
                target_fiscal_year=fiscal_year,
            )
            .first()
        )
        if carryover and carryover.custodian_bank_balance is not None:
            opening_balance = _money_decimal(carryover.custodian_bank_balance)

    # The carryover is already the balance as of 1 October. Historical
    # claim/return rows before the target fiscal year must not be added again.
    if carryover:
        ledger_raw_items = [
            item
            for item in ledger_raw_items
            if item["receipt_date"] >= fiscal_year_start
        ]

    has_prior_transactions = False
    for item in ledger_raw_items:
        if item["receipt_date"] < selected_month_start:
            has_prior_transactions = True
            opening_balance += item["bank_income"] - item["bank_expense"]

    opening_row_description = (
        "ยกยอดมาจากปีก่อน"
        if carryover
        else ("งบประมาณตั้งต้น" if selected_month_start.month == 10 else "ยกยอดมา")
    )
    opening_row_income = (
        opening_balance
        if carryover and not has_prior_transactions
        else (initial_budget if not has_prior_transactions else opening_balance)
    )

    month_ledger_items = [
        item
        for item in ledger_raw_items
        if selected_month_start <= item["receipt_date"] < next_month_start
    ]

    month_ledger_items.sort(key=lambda x: (x["receipt_date"], x["created_at"], x.get("sort_order", 0)))

    ledger_items = []
    running_balance = opening_row_income

    ledger_items.append(
        {
            "receipt_date": selected_month_start,
            "created_at": None,
            "description": opening_row_description,
            "doc_number": " ",
            "bank_income": opening_row_income,
            "bank_expense": Decimal("0.00"),
            "cat_7": Decimal("0.00"),
            "cat_8": Decimal("0.00"),
            "cat_9": Decimal("0.00"),
            "cat_10": Decimal("0.00"),
            "cat_11": Decimal("0.00"),
            "custom_category": " ",
            "cat_12": Decimal("0.00"),
            "submitted_date": selected_month_start,
            "is_fund_request": False,
            "sort_order": -1,
            "running_balance": running_balance,
            "is_opening_row": True,
        }
    )

    for item in month_ledger_items:
        running_balance += item["bank_income"] - item["bank_expense"]
        item_copy = item.copy()
        item_copy["running_balance"] = running_balance
        item_copy["is_opening_row"] = False
        ledger_items.append(item_copy)

    if balance_only:
        return running_balance

    if request.args.get("download") == "monthly-report":
        if not current_setting or not getattr(current_setting, "id", None):
            flash("ไม่พบการตั้งค่าเงินสดย่อยสำหรับหน่วยงาน", "warning")
            return redirect(url_for("advance_payment.petty_cash_ledger", month=selected_month))
        # Include earlier requests and stop at the end of the selected month.
        summary_fund_requests = (
            _fund_request_setting_filter(
                db.session.query(FundRequest),
                current_setting,
            )
            .filter(
                ~FundRequest.status_id.in_(_status_ids("fund_request", [
                    "PENDING",
                    "CLAIM_CANCELLED",
                    "REJECTED",
                ])),
                FundRequest.request_date < next_month_start,
            )
            .all()
        )
        summary = summarize_petty_cash_month(selected_month_start, summary_fund_requests, all_claims)
        imported_legacy_request_amount = sum(
            (Decimal(str(fr.amount or 0)) for fr in summary_fund_requests if fr.is_legacy_import),
            Decimal("0.00"),
        )
        direct_legacy_transferred = sum(
            (
                Decimal(str(claim.total_amount or 0))
                for claim in all_claims
                if claim.fund_request_id is None
                and (claim.note or "").strip() == DIRECT_LEGACY_CLAIM_NOTE
                and claim.status_id in _status_ids_for_record(claim, {
                    "CASH_RETURNED", "CASH_TRANSFER_COMPLETED", "SETTLED",
                })
                and claim.transferred_at is not None
                and fiscal_year_start <= claim.transferred_at < next_month_start
            ),
            Decimal("0.00"),
        )
        department_data = get_department_data_service(department_name) or {}
        pdf_bytes = generate_petty_cash_monthly_report_pdf(
            setting=current_setting,
            month_start=selected_month_start,
            remaining_budget=running_balance,
            summary=summary,
            carryover=carryover,
            direct_legacy_transferred=direct_legacy_transferred,
            imported_legacy_request_amount=imported_legacy_request_amount,
            telephone_number=department_data.get("telephone_number", ""),
        )
        # Use the same petty-cash setting scope as the ledger, including all
        # request statuses as requested for the monthly attachment bundle.
        monthly_requests = (
            _fund_request_setting_filter(
                db.session.query(FundRequest),
                current_setting,
            )
            .filter(
                FundRequest.request_date >= selected_month_start,
                FundRequest.request_date < next_month_start,
            )
            .order_by(FundRequest.request_date.asc(), FundRequest.id.asc())
            .all()
        )
        pdf_bytes = append_petty_cash_monthly_attachments(
            pdf_bytes, setting=current_setting, month_start=selected_month_start,
            ledger_items=ledger_items, fund_requests=monthly_requests,
        )
        response = current_app.response_class(pdf_bytes, mimetype="application/pdf")
        response.headers["Content-Disposition"] = (
            f'attachment; filename="Petty_Cash_Monthly_Report_{selected_month_start:%Y-%m}.pdf"'
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response

    return render_template(
        "petty_cash_ledger.html",
        initial_budget=initial_budget,
        opening_balance=opening_balance,
        ledger_items=ledger_items,
        selected_month=selected_month,
        selected_month_start=selected_month_start,
        selected_month_end=next_month_start,
    )


@bp.route("/staff/petty-cash-ledger", methods=["GET"])
@module_system_required(PETTY_CASH_SYSTEM)
def petty_cash_ledger():
    staff = current_user
    active_setting = _resolve_petty_cash_setting(staff)
    if not (
        _is_petty_cash_custodian(staff, active_setting)
        or _is_staff_org_head(staff)
    ):
        abort(403)
    return _build_petty_cash_ledger(staff)
