import base64
import html
import logging
import os
import re
from calendar import monthrange
from decimal import Decimal
from io import BytesIO
from datetime import datetime
from pathlib import Path
from .date_utils import reference_date_long, thai_long_date
from .categories import CATEGORY_LABELS
from bahttext import bahttext
from sqlalchemy import func

from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, KeepTogether, PageBreak, HRFlowable, Flowable
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT, TA_LEFT, TA_JUSTIFY
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.graphics.shapes import Drawing, Circle
from reportlab.lib.units import mm
from wcwidth import center

from .models import (
    db,
    BankAccountInfo,
    StaffAccount,
    PettyCashSetting,
    ParcelReturnDetail,
)
from .views import (
    FUND_REQUEST_FORM_BORROWING_TICKET,
    FUND_REQUEST_FORM_INTEREST,
    FUND_REQUEST_FORM_PETTY_CASH,
)
from app.models import Org
from app.staff.models import StaffHeadPosition, StaffLeaveApprover, StaffPersonalInfo


# Non-breaking spaces keep a writable gap in ReportLab paragraphs.
# Unicode whitespace also remains empty under strip() in data checks.
PDF_BLANK = "\u00a0" * 24
SIGNATURE_FIRST_GAP_MM = 16
SIGNATURE_NEXT_GAP_MM = 22
SIGNATURE_FIRST_GAP = SIGNATURE_FIRST_GAP_MM * mm
SIGNATURE_NEXT_GAP = SIGNATURE_NEXT_GAP_MM * mm


def _letter_signature_markup(name, position, *, separator="<br/>"):
    """Format a letter signer's name and position for HTML or ReportLab."""
    return (
        f"({html.escape(str(name), quote=True)}){separator}"
        f"{html.escape(str(position), quote=True)}"
    )


def _letter_signature_html(name, position, *, class_name="letter-signature"):
    return f'<div class="{class_name}">{_letter_signature_markup(name, position, separator="<br>")}</div>'


def _letter_signature_paragraph(name, position, style):
    return Paragraph(_letter_signature_markup(name, position), style)

INTEREST_PERIOD_MONTH_LABELS = {
    "06": "มิถุนายน",
    "12": "ธันวาคม",
}


def _format_interest_period_label(period_value):
    normalized = (period_value or "").strip()
    if not normalized:
        return PDF_BLANK

    short_match = re.fullmatch(r"(\d{2})/(\d{4})", normalized)
    if short_match:
        month_code, year_be = short_match.groups()
        month_name = INTEREST_PERIOD_MONTH_LABELS.get(month_code)
        if month_name:
            return f"{month_name} พ.ศ. {year_be}"

    long_match = re.search(r"(มิถุนายน|ธันวาคม)\s*พ\.?ศ\.?\s*(\d{4})", normalized)
    if long_match:
        month_name, year_be = long_match.groups()
        return f"{month_name} พ.ศ. {year_be}"

    return normalized


# =========================================================================
# 1. GLOBAL FONT REGISTRATION & STYLES SETUP
# =========================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FONTS_DIR = os.path.join(BASE_DIR, 'fonts')
APP_STATIC_DIR = Path(BASE_DIR).parent / "static"
PDF_REGULAR_FONT_PATH = APP_STATIC_DIR / "fonts" / "THSarabunNew.ttf"
PDF_BOLD_FONT_PATH = APP_STATIC_DIR / "fonts" / "THSarabunNewBold.ttf"
PDF_CHECKBOX_FONT_PATH = Path(FONTS_DIR) / "DejaVuSans.ttf"
PDF_LOGO_PATH = Path(BASE_DIR) / "static" / "logo-MU_black-white-2-1.png"

R_PATH = os.path.join(FONTS_DIR, 'THSarabun.ttf')
B_PATH = os.path.join(FONTS_DIR, 'THSarabun Bold.ttf')
I_PATH = os.path.join(FONTS_DIR, 'THSarabun Italic.ttf')
BI_PATH = os.path.join(FONTS_DIR, 'THSarabun BoldItalic.ttf')

DEJAVU_PATH = str(PDF_CHECKBOX_FONT_PATH)
if os.path.exists(DEJAVU_PATH):
    pdfmetrics.registerFont(TTFont('DejaVuSans', DEJAVU_PATH))

pdfmetrics.registerFont(TTFont('Sarabun', R_PATH))
pdfmetrics.registerFont(TTFont('SarabunBold', B_PATH if os.path.exists(B_PATH) else R_PATH))
pdfmetrics.registerFont(TTFont('SarabunItalic', I_PATH if os.path.exists(I_PATH) else R_PATH))
pdfmetrics.registerFont(TTFont('SarabunBoldItalic', BI_PATH if os.path.exists(BI_PATH) else R_PATH))

# Global Styles Configuration (Standard Font Size = 16)
DEFAULT_FONT_SIZE = 16
DEFAULT_LEADING = 20
LETTER_INFO_GAP = "\u00a0" * 3

styles = getSampleStyleSheet()

# สไตล์มาตรฐาน (Font Size 16)
styles.add(ParagraphStyle(name='ThaiNormal', fontName='Sarabun', fontSize=DEFAULT_FONT_SIZE, leading=DEFAULT_LEADING, alignment=TA_LEFT))
styles.add(ParagraphStyle(name='ThaiBold', fontName='SarabunBold', fontSize=DEFAULT_FONT_SIZE, leading=DEFAULT_LEADING, alignment=TA_LEFT))
styles.add(ParagraphStyle(name='ThaiCenter', fontName='Sarabun', fontSize=DEFAULT_FONT_SIZE, leading=DEFAULT_LEADING, alignment=TA_CENTER))
styles.add(ParagraphStyle(name='ThaiCenterBold', fontName='SarabunBold', fontSize=DEFAULT_FONT_SIZE, leading=DEFAULT_LEADING, alignment=TA_CENTER))
styles.add(ParagraphStyle(name='ThaiRight', fontName='Sarabun', fontSize=DEFAULT_FONT_SIZE, leading=DEFAULT_LEADING, alignment=TA_RIGHT))
styles.add(ParagraphStyle(name='ThaiRightBold', fontName='SarabunBold', fontSize=DEFAULT_FONT_SIZE, leading=DEFAULT_LEADING, alignment=TA_RIGHT))
styles.add(ParagraphStyle(name='ThaiJustify', fontName='Sarabun', fontSize=DEFAULT_FONT_SIZE, leading=DEFAULT_LEADING, alignment=TA_JUSTIFY, wordWrap='CJK'))

# สไตล์เฉพาะกรณี (เช่น ข้อความเชิงอรรถ/ตัวอักษรขนาดเล็ก)
styles.add(ParagraphStyle(name='ThaiSmallRight', fontName='Sarabun', fontSize=13, leading=16, alignment=TA_RIGHT))
styles.add(ParagraphStyle(name='ThaiFooter', fontName='Sarabun', fontSize=11, leading=14, alignment=TA_CENTER))

# เพิ่มสไตล์ย่อหน้าหนังสือราชการ (ย่อหน้า 2.5 ซม.)
styles.add(ParagraphStyle(
    name='ThaiOfficial',
    fontName='Sarabun',
    fontSize=DEFAULT_FONT_SIZE,
    leading=DEFAULT_LEADING,
    alignment=TA_JUSTIFY,
    # Do not use ReportLab's CJK line-break mode here.  In that mode the
    # paragraph is split into character-based lines and many lines are
    # marked as hard breaks, so TA_JUSTIFY cannot distribute word spacing.
    # The official memo text contains normal Thai word spaces, allowing the
    # default word wrapper to justify each non-final line correctly.
    firstLineIndent=70  # ปรับระยะย่อหน้าให้เท่ากันทุกพารากราฟที่นี่
))
# =========================================================================
# 2. HELPER FUNCTIONS
# =========================================================================
def _pdf_text(value):
    """Leave room to handwrite missing data while preserving real values such as zero."""
    if value is None:
        return PDF_BLANK
    text = str(value)
    if not text.strip() or re.fullmatch(r"[.\s]+", text) or text.strip().startswith("ไม่พบข้อมูล"):
        return PDF_BLANK
    return text


def _pdf_telephone_number(value):
    """Keep the telephone number and extensions, excluding a fax number."""
    telephone = re.split(r"\s*โทรสาร", _pdf_text(value), maxsplit=1)[0]
    telephone = re.sub(r"^\s*โทร(?![ก-๙])\s*[.:：]?\s*", "", telephone).strip()
    return telephone or PDF_BLANK


def _pdf_amount(value):
    if not _pdf_text(value).strip():
        return PDF_BLANK
    amount = Decimal(str(value))
    return "-" if amount == 0 else f"{amount:,.2f}"


def _pdf_count(value):
    if not _pdf_text(value).strip():
        return PDF_BLANK
    return "-" if Decimal(str(value)) == 0 else str(value)


def get_department_info_from_api(dept_name):
    """ ดึงข้อมูลจาก Service โดยใช้ชื่อหน่วยงาน (dept_name) เป็น Key """
    from .views import get_department_data_service

    dept_data = get_department_data_service(dept_name) if str(dept_name or "").strip() else None
    
    if dept_data:
        controller_info = dept_data.get("account_controller") or {}
        if not _pdf_text(controller_info.get("name")).strip():
            controller_info = {}

        return {
            "head": PDF_BLANK,
            "head_position": PDF_BLANK,
            "custodian": _pdf_text(controller_info.get("name")),
            "position": _pdf_text(controller_info.get("position"))
        }
    
    # Leave missing department fields blank.
    return {
        "head": PDF_BLANK,
        "head_position": PDF_BLANK,
        "custodian": PDF_BLANK,
        "position": PDF_BLANK
    }

def get_thai_month_year(date_obj):
    if not date_obj:
        return PDF_BLANK
    return thai_long_date(date_obj)


def _format_fiscal_year_for_pdf(value):
    """Format stored fiscal-year values as the Buddhist year used in PDFs."""
    if value is None or str(value).strip() == "":
        return PDF_BLANK
    try:
        fiscal_year = int(value)
    except (TypeError, ValueError):
        return str(value)
    return str(fiscal_year + 543 if fiscal_year < 2400 else fiscal_year)

def draw_dotted_line():
    return Paragraph("....................................................................................................................................................", styles['ThaiCenter'])


def _build_global_header(
    department_name,
    telephone_number,
    paragraph_style,
    *,
    logo_size=78,
    leave_style=False,
):
    """Build the shared university letterhead.

    ``leave_style`` reproduces the five-column arrangement used by the
    leave_record_info PDF.  It is opt-in so existing PDFs using the original
    three-column header keep their current layout.
    """
    if PDF_LOGO_PATH.is_file():
        logo = Image(str(PDF_LOGO_PATH), width=logo_size, height=logo_size)
        logo.hAlign = "CENTER"
    else:
        logo = Drawing(logo_size, logo_size)
        radius = logo_size / 2 - 4
        logo.add(Circle(logo_size / 2, logo_size / 2, radius,
                        strokeColor=colors.black, strokeWidth=1,
                        fillColor=colors.white))

    header_right = Paragraph(
        f"{department_name}<br/>"
        f"คณะเทคนิคการแพทย์ มหาวิทยาลัยมหิดล<br/>"
        f"โทร.{telephone_number}",
        paragraph_style,
    )
    if leave_style:
        # Same column structure as leave_record_info:
        # [left spacer, spacer, logo, organization text, right spacer].
        header_table = Table(
            [["", "", logo, header_right, ""]],
            colWidths=[100, 92, 66, 212, 1],
        )
    else:
        header_table = Table(
            [["", logo, header_right]],
            # Keep the right-hand text in a dedicated column so it cannot
            # overlap the logo when a department name is long.
            colWidths=[170, 110, 165],
        )
    header_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("VALIGN", (2, 0), (2, 0), "TOP"),
        ("ALIGN", (1, 0), (1, 0), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    if leave_style:
        header_table.setStyle(TableStyle([
            ("ALIGN", (2, 0), (2, 0), "CENTER"),
        ]))
        header_table.hAlign = "LEFT"
    return header_table


_LETTERHEAD_HTML_CSS = """
  .global-letterhead {
    position: relative;
    height: 27.5mm;
    margin-bottom: 6mm;
    font-size: 16pt;
    line-height: 1.25;
  }
  .global-letterhead .logo {
    position: absolute;
    top: 0;
    left: 50%;
    width: 23.3mm;
    height: 23.3mm;
    transform: translateX(-50%);
    object-fit: contain;
  }
  .global-letterhead .organization {
    position: absolute;
    top: 6mm;
    right: 0;
    width: 74.8mm;
    text-align: right;
  }
"""


def _letterhead_html(department_name, telephone_number):
    """Use the same Chromium letterhead for memo, claim/return, and reminder."""
    department = html.escape(str(department_name), quote=True)
    telephone = html.escape(str(telephone_number), quote=True)
    return (
        '<header class="global-letterhead">'
        f'<img class="logo" src="{PDF_LOGO_DATA_URI}" alt="ตรามหาวิทยาลัยมหิดล">'
        '<div class="organization">'
        f'<br>{department}<br>'
        'คณะเทคนิคการแพทย์ มหาวิทยาลัยมหิดล<br>'
        f'โทร.{telephone}</div>'
        '</header>'
    )


_LETTER_DOCUMENT_INFO_CSS = f"""
  .letter-document-info {{
    padding-top: {DEFAULT_LEADING}pt;
    font-size: 16pt;
    line-height: 1.25;
  }}
  .letter-document-info > div + div {{ margin-top: .5mm; }}
"""


def _letter_info_lines(subject, recipient, *, date=""):
    """Format letter fields with a blank line before the recipient."""
    values = (("ที่", ""), ("วันที่", ""), ("เรื่อง", subject), ("เรียน", recipient))
    lines = [
        html.escape(label) + (LETTER_INFO_GAP + html.escape(str(value), quote=True) if value else "")
        for label, value in values
    ]
    lines.insert(3, "\u00a0")
    return lines


def _letter_document_info_html(subject, recipient, *, date=""):
    lines = "".join(f"<div>{line}</div>" for line in _letter_info_lines(subject, recipient, date=date))
    return f'<section class="letter-document-info">{lines}</section>'


def missing_department_notice():
    return PDF_BLANK


def _get_head_position_name(position_keyword):
    """Return the latest staff member assigned to a matching head position."""
    record = (
        db.session.query(StaffHeadPosition)
        .filter(
            func.replace(StaffHeadPosition.position, " ", "").contains(
                position_keyword.replace(" ", "")
            )
        )
        .order_by(StaffHeadPosition.id.desc())
        .first()
    )
    staff = getattr(record, "staff", None) if record is not None else None
    personal_info = getattr(staff, "personal_info", None)
    return getattr(personal_info, "fullname", None) or PDF_BLANK


def _get_dean_name():
    return _get_head_position_name("คณบดีคณะเทคนิคการแพทย์")


def _get_finance_deputy_dean_name():
    return _get_head_position_name("รองคณบดีฝ่ายการคลัง")


def _get_user_by_id(user_id):
    if not user_id:
        return None
    return db.session.query(StaffAccount).get(user_id)


def _thai_signature_name(staff):
    """Return a Thai signature name without the personal title."""
    personal_info = getattr(staff, "personal_info", None)
    if personal_info is None:
        return None
    name_parts = (
        getattr(personal_info, "th_firstname", None),
        getattr(personal_info, "th_lastname", None),
    )
    signature_name = " ".join(
        str(value).strip() for value in name_parts if value and str(value).strip()
    )
    return signature_name or None


def _get_head_signature(
    *,
    ticket=None,
    fund_request=None,
    claim=None,
    setting=None,
    staff_account_id=None,
):
    """Resolve the organization head and position for PDF signatures.

    ``StaffHeadPosition`` is organization-specific. Fund requests and
    petty-cash reports use their setting organization. Standalone claim/ticket
    documents use their requesting staff member's organization.
    """
    if fund_request is None and claim is not None:
        fund_request = getattr(claim, "fund_request", None)
    if ticket is None and fund_request is not None:
        ticket = getattr(fund_request, "borrowing_ticket", None)

    borrower_account_id = (
        getattr(ticket, "borrower_id", None)
        or getattr(fund_request, "requester_id", None)
        or getattr(claim, "user_id", None)
        or staff_account_id
    )

    borrower_account = _get_user_by_id(borrower_account_id)
    borrower_org = getattr(
        getattr(borrower_account, "personal_info", None), "org", None
    )

    # Fund-request approval authority and its displayed head must both come
    # from the petty-cash setting organization. Standalone ticket/report PDFs
    # continue to derive their organization from the requesting staff member.
    if setting is None and fund_request is not None:
        setting = getattr(fund_request, "petty_cash_setting", None)
        if setting is None and getattr(fund_request, "petty_cash_setting_id", None):
            setting = db.session.query(PettyCashSetting).get(
                fund_request.petty_cash_setting_id
            )

    org = getattr(setting, "org", None)
    if org is None and getattr(setting, "org_id", None):
        org = db.session.query(Org).get(setting.org_id)

    if setting is None:
        org = borrower_org

    candidate_org_ids = []
    org_id = getattr(org, "id", None)
    if org_id is not None:
        candidate_org_ids.append(org_id)

    for candidate_org_id in candidate_org_ids:
        candidate_org = (
            org if getattr(org, "id", None) == candidate_org_id
            else db.session.query(Org).get(candidate_org_id)
        )
        head_identifier = (getattr(candidate_org, "head", None) or "").strip()
        head_account = (
            db.session.query(StaffAccount)
            .filter(StaffAccount.email == head_identifier)
            .first()
            if head_identifier else None
        )

        head_position_query = db.session.query(StaffHeadPosition).filter(
            StaffHeadPosition.org_id == candidate_org_id
        )
        # Match the head account as well as org_id.  This prevents selecting
        # the other position when the same person heads multiple orgs.
        if head_account is not None:
            head_position_query = head_position_query.filter(
                StaffHeadPosition.staff_account_id == head_account.id
            )
        head_position_record = (
            head_position_query
            .order_by(StaffHeadPosition.id.desc())
            .first()
        )
        if head_position_record is None:
            continue

        head_account = getattr(head_position_record, "staff", None) or head_account
        head_personal_info = getattr(head_account, "personal_info", None)
        if head_personal_info is None and getattr(head_account, "personal_id", None):
            head_personal_info = (
                db.session.query(StaffPersonalInfo)
                .filter(StaffPersonalInfo.id == head_account.personal_id)
                .first()
            )
        if head_personal_info is None:
            continue

        head_name = head_personal_info.fullname
        return _pdf_text(head_name), _pdf_text(head_position_record.position)

    # If the current organization has no head, walk up its parent hierarchy
    # until a head email is found. Keep a visited set to avoid malformed cycles.
    head_email = None
    current_org = org
    visited_org_ids = set()
    while current_org is not None:
        org_key = getattr(current_org, "id", None) or id(current_org)
        if org_key in visited_org_ids:
            break
        visited_org_ids.add(org_key)

        head_email = (getattr(current_org, "head", None) or "").strip()
        if head_email:
            break

        parent_id = getattr(current_org, "parent_id", None)
        current_org = (
            db.session.query(Org).get(parent_id)
            if parent_id
            else None
        )

    if not head_email:
        return _pdf_text(None), _pdf_text(None)

    head_account = (
        db.session.query(StaffAccount)
        .filter(StaffAccount.email == head_email)
        .first()
    )
    personal_id = getattr(head_account, "personal_id", None)
    if not personal_id:
        return _pdf_text(None), _pdf_text(None)

    head_personal_info = (
        db.session.query(StaffPersonalInfo)
        .filter(StaffPersonalInfo.id == personal_id)
        .first()
    )
    if not head_personal_info:
        return _pdf_text(None), _pdf_text(None)

    head_name = head_personal_info.fullname
    # The position is organization-specific and must come from
    # staff_head_positions, never from the staff member's generic position.
    head_position_record = (
        db.session.query(StaffHeadPosition)
        .filter_by(org_id=getattr(current_org, "id", None), staff_account_id=head_account.id)
        .order_by(StaffHeadPosition.id.desc())
        .first()
        if getattr(current_org, "id", None) and head_account is not None
        else None
    )
    return _pdf_text(head_name), _pdf_text(getattr(head_position_record, "position", None))


def _get_leave_approver_signatures(ticket=None, *, staff_account_id=None, middle_level_only=False,
                                   include_account_ids=False):
    """Return active approvers, optionally restricted to the middle level."""
    borrower_id = staff_account_id or getattr(ticket, "borrower_id", None)
    if not borrower_id:
        return []

    def approver_signature(approver):
        approver_account = getattr(approver, "account", None)
        if approver_account is None:
            approver_account = _get_user_by_id(getattr(approver, "approver_account_id", None))
        if approver_account is None:
            return None

        personal_info = getattr(approver_account, "personal_info", None)
        signer_name = getattr(personal_info, "fullname", None)
        if not signer_name and personal_info is not None:
            signer_name = " ".join(
                value for value in (
                    getattr(personal_info, "th_firstname", None),
                    getattr(personal_info, "th_lastname", None),
                ) if value
            )

        position_record = (
            db.session.query(StaffHeadPosition)
            .filter_by(staff_account_id=approver_account.id)
            .first()
        )
        signature = (
            _pdf_text(signer_name),
            _pdf_text(getattr(position_record, "position", None)),
        )
        return signature + (approver_account.id,) if include_account_ids else signature

    signatures = []
    approver_filters = (
        ({"is_middle_level": True},)
        if middle_level_only
        else ({"is_lower_level": True}, {"is_middle_level": True})
    )
    for level_filter in approver_filters:
        approver = (
            db.session.query(StaffLeaveApprover)
            .filter_by(
                staff_account_id=borrower_id,
                is_active=True,
                **level_filter,
            )
            .first()
        )
        if approver is None:
            continue
        signature = approver_signature(approver)
        if signature is not None:
            signatures.append(signature)

    if not signatures and not middle_level_only:
        fallback_approver = (
            db.session.query(StaffLeaveApprover)
            .filter_by(
                staff_account_id=borrower_id,
                is_active=True,
            )
            .order_by(StaffLeaveApprover.id.asc())
            .first()
        )
        if fallback_approver is not None:
            fallback_signature = approver_signature(fallback_approver)
            if fallback_signature is not None:
                signatures.append(fallback_signature)

    return signatures


def _get_leave_approver_signature(ticket=None, *, staff_account_id=None, middle_level_only=False):
    """Resolve one signer, preferring lower level unless middle is required."""
    signatures = _get_leave_approver_signatures(
        ticket, staff_account_id=staff_account_id, middle_level_only=middle_level_only
    )
    if signatures:
        return signatures[0]
    return _pdf_text(None), _pdf_text(None)


def _get_bank_account_info_for_ticket(ticket):
    if not ticket:
        return None

    cached_account = getattr(ticket, "bank_account_info", None)
    if cached_account is not None:
        return cached_account

    bank_account_info_id = getattr(ticket, "bank_account_info_id", None)
    if bank_account_info_id:
        record = db.session.query(BankAccountInfo).get(bank_account_info_id)
        if record is not None:
            return record

    account_number = (getattr(ticket, "account_number", "") or "").strip()
    if account_number:
        return db.session.query(BankAccountInfo).filter_by(account_number=account_number).first()

    return None


def _get_bank_account_info_for_account_number(account_number):
    normalized_account_number = (account_number or "").strip()
    if not normalized_account_number:
        return None

    return db.session.query(BankAccountInfo).filter_by(account_number=normalized_account_number).first()


def _get_bank_account_info_for_petty_cash_setting(setting):
    """Resolve the petty-cash account from the setting's FK and organization."""
    if not setting:
        return None

    bank_account_info_id = getattr(setting, "bank_account_info_id", None)
    if bank_account_info_id:
        account = db.session.query(BankAccountInfo).get(bank_account_info_id)
        if account:
            return account

    org_id = getattr(setting, "org_id", None)
    if org_id:
        return (
            db.session.query(BankAccountInfo)
            .filter_by(org_id=org_id, record_type="petty_cash")
            .order_by(BankAccountInfo.id.asc())
            .first()
        )
    return None


# =========================================================================
# 3. PDF GENERATION FUNCTIONS
# =========================================================================
def summarize_petty_cash_month(month_start, fund_requests, claims):
    """Summarize petty-cash documents through the end of the selected month.

    A submitted document is counted per claim, but only while the claim is in
    one of the three review statuses. Parcel-return documents in the
    ``รอตรวจสอบ``, ``พัสดุกำลังดำเนินการ``, or ``ได้รับเอกสารแล้ว`` statuses
    are submitted documents as well. The pending amount is the unsubmitted
    remainder of each petty-cash FundRequest after non-rejected linked
    documents are accounted for. Requests whose linked documents are all
    rejected therefore remain pending for their full requested amount. Claims
    use their creation date and parcel returns use their sent date.
    """
    def through_selected_month(value):
        return value is not None and (value.year, value.month) <= (month_start.year, month_start.month)

    requests = [fr for fr in fund_requests if through_selected_month(fr.request_date)]
    request_ids = {fr.id for fr in requests}
    eligible_claims = [claim for claim in claims if through_selected_month(claim.created_at)]
    legacy_status_codes = {"ฉบับร่าง":"DRAFT","รอตรวจสอบ":"PENDING","กำลังตรวจสอบ":"IN_PROCESS","ผ่านการตรวจสอบ":"APPROVED","พัสดุกำลังดำเนินการ":"IN_PROCESS","ได้รับเอกสารแล้ว":"DOCUMENT_RECEIVED","ปฏิเสธ":"REJECTED","ถูกปฏิเสธ":"REJECTED","ยกเลิก":"CLAIM_CANCELLED"}
    def record_status_code(record):
        return getattr(record, "status_code", None) or legacy_status_codes.get((getattr(record, "status", None) or "").strip())
    submitted_status_codes = {"PENDING", "IN_PROCESS", "APPROVED"}
    non_accounted_claim_codes = {"REJECTED", "DRAFT", "CLAIM_CANCELLED"}
    submitted_claims = [
        claim for claim in eligible_claims
        if claim.fund_request_id in request_ids
        and record_status_code(claim) in submitted_status_codes
    ]
    parcel_returns = (
        db.session.query(ParcelReturnDetail)
        .filter(ParcelReturnDetail.fund_request_id.in_(request_ids))
        .all()
        if request_ids else []
    )
    parcel_returns = [parcel for parcel in parcel_returns if through_selected_month(parcel.sent_date)]
    submitted_parcel_returns = [
        parcel for parcel in parcel_returns
        if record_status_code(parcel) in {"PENDING", "IN_PROCESS", "DOCUMENT_RECEIVED"}
    ]
    # Track the amount already represented by every non-rejected linked
    # document. This also handles partially submitted FundRequests: the
    # remaining amount must stay in the "ยังไม่ส่งเบิก" row.
    accounted_amount_by_request = {}
    for claim in eligible_claims:
        if claim.fund_request_id not in request_ids:
            continue
        if record_status_code(claim) in non_accounted_claim_codes:
            continue
        accounted_amount_by_request.setdefault(claim.fund_request_id, Decimal("0.00"))
        accounted_amount_by_request[claim.fund_request_id] += sum(
            (Decimal(str(item.amount or 0)) for item in claim.items),
            Decimal("0.00"),
        )
    for parcel in parcel_returns:
        if parcel.fund_request_id not in request_ids:
            continue
        if record_status_code(parcel) in {"REJECTED", "DRAFT"}:
            continue
        accounted_amount_by_request.setdefault(parcel.fund_request_id, Decimal("0.00"))
        accounted_amount_by_request[parcel.fund_request_id] += Decimal(str(parcel.amount_spent or 0))

    pending = []
    pending_amount = Decimal("0.00")
    for fr in requests:
        if (fr.form_type != FUND_REQUEST_FORM_PETTY_CASH or not fr.request_date
                or record_status_code(fr) == "SETTLED"):
            continue
        remaining = max(
            Decimal(str(fr.amount or 0))
            - accounted_amount_by_request.get(fr.id, Decimal("0.00")),
            Decimal("0.00"),
        )
        if remaining <= 0:
            continue
        pending.append(fr)
        pending_amount += remaining
    submitted_amount = sum(
        (Decimal(str(item.amount or 0))
         for claim in submitted_claims
         for item in claim.items
         if str(item.category_type) != "6"
         and item.receipt_date),
        Decimal("0.00"),
    )
    submitted_parcel_amount = sum(
        (Decimal(str(parcel.amount_spent or 0)) for parcel in submitted_parcel_returns),
        Decimal("0.00"),
    )
    return {
        "submitted_count": len(submitted_claims) + len(submitted_parcel_returns),
        "submitted_amount": submitted_amount,
        "submitted_parcel_amount": submitted_parcel_amount,
        "pending_count": len(pending),
        "pending_amount": pending_amount,
    }


def _petty_cash_monthly_report_document_amounts(
        summary, carryover=None, direct_legacy_transferred=0,
        imported_legacy_request_amount=0):
    """Move imported opening amounts out of carryover as they enter the report."""
    submitted_values = (
        summary.get("submitted_amount"),
        summary.get("submitted_parcel_amount"),
    )
    submitted = (
        sum(Decimal(str(value or 0)) for value in submitted_values)
        if any(value is not None for value in submitted_values)
        else None
    )
    pending = summary.get("pending_amount")
    if carryover is None:
        return submitted, pending

    submitted_carryover = Decimal(str(carryover.finance_pending_transfer or 0))
    pending_carryover = (
        Decimal(str(carryover.custodian_cash_on_hand or 0))
        + Decimal(str(carryover.custodian_pending_budget or 0))
    )
    transferred = max(Decimal(str(direct_legacy_transferred or 0)), Decimal("0.00"))
    # Direct legacy transfers enter the bank balance. Consume the submitted
    # carryover first, then only the excess from the pending carryover.
    submitted_offset = min(submitted_carryover, transferred)
    pending_offset = transferred - submitted_offset
    pending_offset += Decimal(str(imported_legacy_request_amount or 0))

    submitted = Decimal(str(submitted or 0)) + submitted_carryover - submitted_offset
    pending = Decimal(str(pending or 0)) + max(
        pending_carryover - pending_offset, Decimal("0.00")
    )
    return submitted, pending


def generate_petty_cash_monthly_report_pdf(*, setting, month_start, remaining_budget,
                                          summary, carryover=None,
                                          direct_legacy_transferred=0,
                                          imported_legacy_request_amount=0,
                                          telephone_number=""):
    """Create the MT-Petty Cash-004 monthly status letter as PDF bytes."""
    from reportlab.platypus import Image

    department_name = setting.department_name or missing_department_notice()
    department = str(department_name)
    approver_signatures = _get_leave_approver_signatures(
        staff_account_id=getattr(setting, "custodian_id", None)
    )
    telephone = _pdf_telephone_number(telephone_number)
    last_day = month_start.replace(day=monthrange(month_start.year, month_start.month)[1])
    month_label = get_thai_month_year(month_start).split(" ", 1)[1]
    last_day_label = get_thai_month_year(last_day)
    budget = setting.budget
    balance = Decimal(str(remaining_budget)).quantize(Decimal("0.01")) if remaining_budget is not None else None
    submitted, pending = _petty_cash_monthly_report_document_amounts(
        summary, carryover=carryover,
        direct_legacy_transferred=direct_legacy_transferred,
        imported_legacy_request_amount=imported_legacy_request_amount,
    )
    total = (sum(Decimal(str(value)) for value in (balance, submitted, pending))
             if all(value is not None for value in (balance, submitted, pending)) else None)
    normal = ParagraphStyle("MonthlyNormal", parent=styles["ThaiNormal"], fontSize=14, leading=18, wordWrap="CJK")
    right = ParagraphStyle("MonthlyRight", parent=normal, alignment=TA_RIGHT)
    center = ParagraphStyle("MonthlyCenter", parent=normal, alignment=TA_CENTER)
    official = ParagraphStyle(
        "MonthlyOfficial", parent=styles["ThaiNormal"], fontSize=14,
        leading=18, alignment=TA_JUSTIFY, firstLineIndent=48,
    )
    p = lambda text, style=normal: Paragraph(text, style)
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=68, rightMargin=50,
                            topMargin=36, bottomMargin=40,
                            title=f"รายงานสถานะเงินสดย่อย ประจำเดือน{month_label}")
    story = [p("MT-Petty Cash-004", right), _build_global_header(
        department, telephone, styles["ThaiRight"], logo_size=73,
    )]
    story.extend([
        Spacer(1, 24 + normal.leading),
        _rl_document_info(
            f"รายงานสถานะเงินสดย่อยของ{department} ประจำเดือน{month_label}",
            "คณบดีคณะเทคนิคการแพทย์", doc.width, normal,
        ),
        Spacer(1, 8),
    ])
    attachments = Table([[p("สิ่งที่ส่งมาด้วย"), p(
        f"1. ทะเบียนคุมเงินสดย่อย ณ วันที่ {last_day_label}<br/>"
        "2. สำเนาใบยืมเงินสดย่อย/ใบเบิกเงินสดย่อย<br/>"
        "3. สำเนาสมุดเงินฝากออมทรัพย์ 1 เล่ม")]], colWidths=[78, doc.width - 78])
    attachments.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
                                    ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story.extend([attachments, Spacer(1, 16), _rl_thai_edge_paragraph(
        f"ตามที่ {department} ได้รับจัดสรรเงินสดย่อยจากเงินทดรองจ่ายของคณะฯ "
        f"ประจำปีงบประมาณ {_format_fiscal_year_for_pdf(setting.fiscal_year)} "
        f"เป็นจำนวนเงิน {_pdf_amount(budget)} บาท ({bahttext(budget) if budget is not None else PDF_BLANK}) "
        f"{department} ขอรายงานสถานะเงินสดย่อย ณ วันที่ {last_day_label} ดังนี้", official, doc.width),
        Spacer(1, 4)])
    rows = [
        [p("ลำดับที่", center), p("รายการ", center), p("จำนวนเงิน", center)],
        [p("1", center), p("เงินฝากอยู่ในบัญชีเงินฝากออมทรัพย์ 1 เล่ม"), p(f"{_pdf_amount(balance)}", right)],
        [p("2", center), p(f'เอกสารเบิกจ่ายที่ส่งเบิกมาแล้ว รวม {_pdf_count(summary.get("submitted_count"))} ฉบับ'), p(f"{_pdf_amount(submitted)}", right)],
        [p("3", center), p(f'เอกสารเบิกจ่ายที่ยังไม่ส่งเบิก รวม {_pdf_count(summary.get("pending_count"))} ฉบับ'), p(f"{_pdf_amount(pending)}", right)],
        ["", p(f"ตัวอักษร ({bahttext(total) if total is not None else PDF_BLANK}) <b>รวมทั้งสิ้น</b>", right), p(f"<b>{_pdf_amount(total)}</b>", right)],
    ]
    table = Table(rows, colWidths=[44, doc.width - 156, 112])
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black),
                               ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("TOPPADDING", (0, 0), (-1, -1), 3),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
    story.extend([table, _rl_thai_edge_paragraph("จึงเรียนมาเพื่อโปรดทราบ", official, doc.width)])
    for index, (signer_name, signer_position) in enumerate(approver_signatures):
        signature = Table([[
            "",
            _letter_signature_paragraph(signer_name, signer_position, center),
        ]], colWidths=[doc.width * 0.45, doc.width * 0.55])
        story.extend([Spacer(1, SIGNATURE_FIRST_GAP if index == 0 else SIGNATURE_NEXT_GAP), signature])
    doc.build(story)
    return buffer.getvalue()


def _build_fnar02_context(ticket, approver_signatures=None):
    """Collect values shared by the FNAR02 PDF and Word renderers."""
    borrower_name = getattr(ticket, "borrower_name", None) or PDF_BLANK
    borrower_user = (
        getattr(ticket, "borrower_user", None)
        or _get_user_by_id(getattr(ticket, "borrower_id", None))
    )
    borrower_org = getattr(
        getattr(borrower_user, "personal_info", None),
        "org",
        None,
    )
    department_name = (
        getattr(borrower_org, "name", None)
        or getattr(borrower_user, "department", None)
        or getattr(ticket, "borrower_department", None)
        or PDF_BLANK
    )
    header_org = getattr(borrower_org, "parent", None) or borrower_org
    header_department_name = (
        getattr(header_org, "name", None)
        or department_name
    )

    due_date = getattr(ticket, "due_date", None)
    start_date = getattr(ticket, "borrowing_ticket_start_date", None)
    end_date = getattr(ticket, "borrowing_ticket_end_date", None)
    required_budget = getattr(ticket, "required_budget", None)

    bank_account_info = _get_bank_account_info_for_ticket(ticket)
    account_number = (getattr(ticket, "account_number", "") or "").strip() or (
        _pdf_text(bank_account_info.account_number)
        if bank_account_info
        else PDF_BLANK
    )
    account_name = (
        bank_account_info.thai_name
        if bank_account_info and bank_account_info.thai_name
        else PDF_BLANK
    )
    borrowing_purpose = (
        getattr(ticket, "borrowing_ticket_purpose", None)
        or PDF_BLANK
    )
    borrower_position = (
        getattr(borrower_user, "position", None)
        or getattr(ticket, "borrower_position", None)
        or PDF_BLANK
    )

    from .views import convert_to_fiscal_year, get_department_data_service

    telephone_number = _pdf_telephone_number(
        (get_department_data_service(department_name) or {}).get("telephone_number")
    )
    fiscal_year_date = (
        getattr(ticket, "request_date", None)
        or getattr(ticket, "approved_at", None)
        or getattr(ticket, "created_at", None)
    )
    fiscal_year_label = (
        convert_to_fiscal_year(fiscal_year_date) + 543
        if fiscal_year_date
        else PDF_BLANK
    )
    return {
        "borrower_name": borrower_name,
        "borrower_position": borrower_position,
        "department_name": department_name,
        "header_department_name": header_department_name,
        "leave_approver_signatures": (
            _get_leave_approver_signatures(ticket)
            if approver_signatures is None else approver_signatures
        ),
        "due_date_thai": get_thai_month_year(due_date) if due_date else PDF_BLANK,
        "start_date_str": get_thai_month_year(start_date) if start_date else PDF_BLANK,
        "end_date_str": get_thai_month_year(end_date) if end_date else PDF_BLANK,
        "amount_numeric": _pdf_amount(required_budget),
        "amount_text": (
            bahttext(required_budget)
            if required_budget is not None
            else PDF_BLANK
        ),
        "account_number": account_number,
        "account_name": account_name,
        "borrowing_purpose": borrowing_purpose,
        "telephone_number": telephone_number,
        "fiscal_year_label": fiscal_year_label,
    }


def _build_fnar02_content(context):
    """Keep FNAR02 wording shared by Chromium, ReportLab, and Word."""
    amount = context["amount_numeric"]
    amount_text = context["amount_text"]
    borrower = context["borrower_name"]
    return {
        "subject": "ขออนุมัติยืมเงินทดรองจ่าย",
        "recipient": "คณบดีคณะเทคนิคการแพทย์",
        "memo_paragraphs": (
            f"ด้วย{context['department_name']} มีความประสงค์จะขอยืมเงินทดรองจ่าย "
            f"จำนวนเงิน {amount} บาท ({amount_text}) "
            f"เพื่อทดรองจ่าย{context['borrowing_purpose']} ตั้งแต่วันที่ "
            f"{context['start_date_str']} - {context['end_date_str']}",
            f"ทั้งนี้ ขอมอบหมายให้ {borrower} เป็นผู้ยืมเงิน "
            f"โดยโปรดโอนเงินเข้าบัญชี เลขที่ {context['account_number']} "
            f"ชื่อบัญชี {context['account_name']} โดยมีระยะเวลาในการดำเนินภายในวันที่ "
            f"{context['due_date_thai']}",
            "จึงเรียนมาเพื่อโปรดพิจารณาอนุมัติ และลงนามในสัญญาการยืมเงินที่แนบมาพร้อมนี้ด้วยจักเป็นพระคุณยิ่ง",
        ),
        "contract_title": "สัญญาการยืมเงิน",
        "contract_recipient": "ยื่นต่อ คณบดีคณะเทคนิคการแพทย์ มหาวิทยาลัยมหิดล",
        "contract_number": f"เลขที่.................................../{context['fiscal_year_label']}",
        "due_label": "วันครบกำหนด",
        "due_date": context["due_date_thai"],
        "borrower_lines": (
            f"ข้าพเจ้า  {borrower}  ตำแหน่ง  {context['borrower_position']}",
            f"สังกัด  {context['department_name']} มหาวิทยาลัยมหิดล",
            "มีความประสงค์ขอยืมเงินจาก คณะเทคนิคการแพทย์ มหาวิทยาลัยมหิดล",
            f"เพื่อทดรองจ่าย  {context['borrowing_purpose']}",
        ),
        "amount_words": f"(ตัวอักษร) ({amount_text})",
        "amount_digits": f"(ตัวเลข) {amount} บาท",
        "signature_date_label": "วันที่",
        "sections": (
            {
                "title": "",
                "body": "ข้าพเจ้าสัญญาว่าจะปฏิบัติตามระเบียบของมหาวิทยาลัยมหิดลทุกประการ "
                        "และจะนำใบสำคัญคู่จ่ายที่ถูกต้อง พร้อมทั้งเงินเหลือจ่าย (ถ้ามี) "
                        "ส่งใช้ภายในกำหนด 15 วัน หลังจากเสร็จสิ้นภารกิจ "
                        f"คือวันที่ {context['due_date_thai']} ถ้าข้าพเจ้าไม่ส่งตามกำหนด "
                        "ข้าพเจ้ายินยอมให้หักเงินเดือน ค่าจ้าง เบี้ยหวัด บำเหน็จ "
                        "บำนาญหรือเงินอื่นใด ที่ข้าพเจ้าพึงได้รับจากมหาวิทยาลัยมหิดล "
                        "ชดใช้จำนวนเงินที่ยืมไปจนครบถ้วนได้ทันที",
                "signature_label": "ลงชื่อ", "signer": borrower,
                "position": "", "suffix": "ผู้ยืม",
            },
            {
                "title": "เสนอ คณบดี",
                "body": f"ได้ตรวจสอบแล้ว เห็นสมควรอนุมัติให้ยืมตามใบยืมฉบับนี้ได้ จำนวนเงิน {amount} บาท ({amount_text})",
                "signature_label": "ลงชื่อ", "signer": _get_finance_deputy_dean_name(),
                "position": "รองคณบดีฝ่ายการคลังและสินทรัพย์", "suffix": "",
            },
            {
                "title": "คำอนุมัติ",
                "body": f"อนุมัติให้ยืมตามเงื่อนไขข้างต้นได้ เป็นจำนวนเงิน {amount} บาท ({amount_text})",
                "signature_label": "ลงชื่อผู้อนุมัติ", "signer": _get_dean_name(),
                "position": "คณบดีคณะเทคนิคการแพทย์", "suffix": "",
            },
            {
                "title": "ใบรับเงิน",
                "body": f"ได้รับเงินยืมจำนวนเงิน {amount} บาท ({amount_text}) ไว้เป็นการถูกต้องแล้ว",
                "signature_label": "ลายมือชื่อ", "signer": borrower,
                "position": "", "suffix": "ผู้รับเงิน",
            },
        ),
        "footer": "หมายเหตุ: ใบเสร็จแต่ละใบจะต้องมียอดไม่เกิน -100,000- บาท",
    }


def _pdf_asset_data_uri(path, mime_type):
    """Embed a local font or image so Chromium can render self-contained HTML."""
    asset_path = Path(path)
    if not asset_path.is_file():
        raise FileNotFoundError(f"PDF asset not found: {asset_path}")
    encoded = base64.b64encode(asset_path.read_bytes()).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


PDF_REGULAR_FONT_DATA_URI = _pdf_asset_data_uri(PDF_REGULAR_FONT_PATH, "font/ttf")
PDF_BOLD_FONT_DATA_URI = _pdf_asset_data_uri(PDF_BOLD_FONT_PATH, "font/ttf")
PDF_CHECKBOX_FONT_DATA_URI = _pdf_asset_data_uri(PDF_CHECKBOX_FONT_PATH, "font/ttf")
PDF_LOGO_DATA_URI = _pdf_asset_data_uri(PDF_LOGO_PATH, "image/png")


def _build_fnar02_html(memo_context):
    """Build both FNAR02 pages as Thai print HTML for Chromium."""
    content = _build_fnar02_content(memo_context)
    agreement, proposal, approval, receipt = content["sections"]
    escape = lambda value: html.escape(str(value), quote=True)
    signatures_html = "".join(
        _letter_signature_html(name, position, class_name="signature")
        for name, position in memo_context["leave_approver_signatures"]
    )

    return f"""<!doctype html>
<html lang="th">
<head>
<meta charset="utf-8">
<title>บันทึกข้อความ - {escape(content['subject'])}</title>
<style>
  @font-face {{
    font-family: "TH Sarabun New";
    src: url("{PDF_REGULAR_FONT_DATA_URI}") format("truetype");
    font-style: normal;
    font-weight: 400;
  }}
  @font-face {{
    font-family: "TH Sarabun New";
    src: url("{PDF_BOLD_FONT_DATA_URI}") format("truetype");
    font-style: normal;
    font-weight: 700;
  }}
  @page {{ size: A4; margin: 0; }}
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; }}
  body {{
    font-family: "TH Sarabun New", "TH Sarabun PSK", sans-serif;
    font-size: 16pt;
    line-height: 1.25;
    color: #000;
  }}
  .page {{
    min-height: 297mm;
    margin: 0 auto;
    break-after: page;
  }}
  .memo-page {{
    width: 210mm;
    padding: 7.8mm 19.4mm 7mm;
  }}
  .contract-page {{
    width: 190mm;
    padding: 14.8mm 0 5mm;
    break-after: auto;
  }}
  {_LETTERHEAD_HTML_CSS}
  {_LETTER_DOCUMENT_INFO_CSS}
  .memo-body {{ margin-top: 4mm; }}
  .government-text {{
    font-family: "TH Sarabun New", "TH Sarabun PSK", sans-serif;
    word-break: normal;
    line-break: strict;
    overflow-wrap: normal;
    text-align: justify;
    text-justify: inter-word;
    text-align-last: left;
    margin: 0 0 4.2mm;
    text-indent: 24.7mm;
  }}
  .memo-body .government-text:last-child {{ margin-bottom: 0; }}
  .signatures {{
    margin-left: 51%;
    padding-top: {SIGNATURE_FIRST_GAP_MM}mm;
    text-align: center;
  }}
  .signature {{ break-inside: avoid; }}
  .signature + .signature {{ margin-top: {SIGNATURE_NEXT_GAP_MM}mm; }}
  .contract-page {{
    font-size: 16pt;
    line-height: 1.15;
  }}
  .contract-table {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
  }}
  .contract-table td {{
    border: .3mm solid #000;
    padding: 1.4mm 3.5mm;
    vertical-align: top;
  }}
  .contract-table tr {{ break-inside: avoid; }}
  .contract-center {{ text-align: center; }}
  .contract-title {{
    font-size: 17pt;
    font-weight: 700;
    margin-bottom: 7mm;
  }}
  .contract-section-title {{
    font-weight: 700;
    text-align: center;
    margin-bottom: 1mm;
  }}
  .contract-line {{ margin-bottom: .7mm; }}
  .contract-indent {{
    margin: 0;
    text-indent: 12mm;
    text-align: justify;
    text-justify: inter-word;
    text-align-last: left;
    word-break: normal;
    line-break: strict;
  }}
  .contract-header {{ height: 25mm; }}
  .contract-borrower {{ height: 31mm; }}
  .contract-amount {{ height: 10.5mm; }}
  .contract-agreement {{ height: 50mm; }}
  .contract-proposal {{ height: 46mm; }}
  .contract-approval {{ height: 45mm; }}
  .contract-receipt {{ height: 40.5mm; }}
  .signature-grid {{
    display: grid;
    grid-template-columns: minmax(0, 58fr) minmax(0, 42fr);
    column-gap: 4mm;
    align-items: start;
    margin-top: 8mm;
  }}
  .signature-block {{
    display: grid;
    grid-template-columns: auto minmax(0, 1fr) auto;
    column-gap: 0;
    align-items: end;
    padding-right: 11mm;
  }}
  .signature-line {{
    display: contents;
  }}
  .signature-rule {{
    height: .9em;
    overflow: hidden;
    white-space: nowrap;
    line-height: .75em;
  }}
  .signature-rule::after {{
    content: "..................................................................................................................................";
    letter-spacing: .25mm;
  }}
  .signature-name,
  .signature-position {{
    grid-column: 2;
    text-align: center;
    line-height: 1.1;
  }}
  .date-line {{
    display: grid;
    grid-template-columns: auto 1fr;
    column-gap: 1mm;
    align-items: end;
    align-self: start;
  }}
  .contract-footer {{
    margin-top: 1mm;
    font-size: 11pt;
    line-height: 1;
    text-align: center;
  }}
</style>
</head>
<body>
<main class="page memo-page">
  {_letterhead_html(memo_context['header_department_name'], memo_context['telephone_number'])}
  {_letter_document_info_html(content['subject'], content['recipient'])}
  <section class="memo-body">
    <p class="government-text">{escape(content['memo_paragraphs'][0])}</p>
    <p class="government-text">{escape(content['memo_paragraphs'][1])}</p>
    <p class="government-text">{escape(content['memo_paragraphs'][2])}</p>
  </section>
  <section class="signatures">{signatures_html}</section>
</main>
<main class="page contract-page">
  <table class="contract-table">
    <colgroup>
      <col style="width: 50%">
      <col style="width: 50%">
    </colgroup>
    <tr class="contract-header">
      <td class="contract-center">
        <div class="contract-title">{escape(content['contract_title'])}</div>
        <div>{escape(content['contract_recipient'])}</div>
      </td>
      <td class="contract-center">
        <div class="contract-line">{escape(content['contract_number'])}</div>
        <div class="contract-section-title">{escape(content['due_label'])}</div>
        <div>{escape(content['due_date'])}</div>
      </td>
    </tr>
    <tr class="contract-borrower">
      <td colspan="2">
        <div class="contract-line">{escape(content['borrower_lines'][0]).replace('  ', '&nbsp;&nbsp;')}</div>
        <div class="contract-line">{escape(content['borrower_lines'][1]).replace('  ', '&nbsp;&nbsp;')}</div>
        <div class="contract-line">{escape(content['borrower_lines'][2])}</div>
        <div>{escape(content['borrower_lines'][3]).replace('  ', '&nbsp;&nbsp;')}</div>
      </td>
    </tr>
    <tr class="contract-amount">
      <td class="contract-center">{escape(content['amount_words'])}</td>
      <td class="contract-center">{escape(content['amount_digits'])}</td>
    </tr>
    <tr class="contract-agreement">
      <td colspan="2">
        <p class="contract-indent">{escape(agreement['body'])}</p>
        <div class="signature-grid">
          <div class="signature-block">
            <div class="signature-line"><span>{escape(agreement['signature_label'])}</span><span class="signature-rule"></span><span>{escape(agreement['suffix'])}</span></div>
            <div class="signature-name">(&nbsp;{escape(agreement['signer'])}&nbsp;)</div>
          </div>
          <div class="date-line"><span>{escape(content['signature_date_label'])}</span><span class="signature-rule"></span></div>
        </div>
      </td>
    </tr>
    <tr class="contract-proposal">
      <td colspan="2">
        <div>{escape(proposal['title'])}</div>
        <p class="contract-indent">{escape(proposal['body'])}</p>
        <div class="signature-grid">
          <div class="signature-block">
            <div class="signature-line"><span>{escape(proposal['signature_label'])}</span><span class="signature-rule"></span><span>{escape(proposal['suffix'])}</span></div>
            <div class="signature-name">(&nbsp;{escape(proposal['signer'])}&nbsp;)</div>
            <div class="signature-position">{escape(proposal['position'])}</div>
          </div>
          <div class="date-line"><span>{escape(content['signature_date_label'])}</span><span class="signature-rule"></span></div>
        </div>
      </td>
    </tr>
    <tr class="contract-approval">
      <td colspan="2">
        <div class="contract-section-title">{escape(approval['title'])}</div>
        <p class="contract-indent">{escape(approval['body'])}</p>
        <div class="signature-grid">
          <div class="signature-block">
            <div class="signature-line"><span>{escape(approval['signature_label'])}</span><span class="signature-rule"></span><span>{escape(approval['suffix'])}</span></div>
            <div class="signature-name">(&nbsp;{escape(approval['signer'])}&nbsp;)</div>
            <div class="signature-position">{escape(approval['position'])}</div>
          </div>
          <div class="date-line"><span>{escape(content['signature_date_label'])}</span><span class="signature-rule"></span></div>
        </div>
      </td>
    </tr>
    <tr class="contract-receipt">
      <td colspan="2">
        <div class="contract-section-title">{escape(receipt['title'])}</div>
        <p class="contract-indent">{escape(receipt['body'])}</p>
        <div class="signature-grid">
          <div class="signature-block">
            <div class="signature-line"><span>{escape(receipt['signature_label'])}</span><span class="signature-rule"></span><span>{escape(receipt['suffix'])}</span></div>
            <div class="signature-name">(&nbsp;{escape(receipt['signer'])}&nbsp;)</div>
          </div>
          <div class="date-line"><span>{escape(content['signature_date_label'])}</span><span class="signature-rule"></span></div>
        </div>
      </td>
    </tr>
  </table>
  <div class="contract-footer">{escape(content['footer'])}</div>
</main>
</body>
</html>"""


def _render_html_with_chromium(html_source):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            executable_path=os.environ.get("CHROMIUM_EXECUTABLE_PATH") or None,
            args=["--no-sandbox", "--disable-setuid-sandbox"],
        )
        try:
            page = browser.new_page()
            page.set_content(html_source, wait_until="load")
            page.evaluate("() => document.fonts.ready")
            return page.pdf(
                format="A4",
                print_background=True,
                prefer_css_page_size=True,
                display_header_footer=False,
                margin={
                    "top": "0",
                    "right": "0",
                    "bottom": "0",
                    "left": "0",
                },
            )
        finally:
            browser.close()


def _render_fnar02_with_chromium(fnar02_context):
    return _render_html_with_chromium(_build_fnar02_html(fnar02_context))


_pdf_log = logging.getLogger(__name__)


def _render_with_reportlab_fallback(chromium_render, reportlab_render, document_name):
    # if os.environ.get("ADVANCE_PAYMENT_PDF_RENDERER", "").strip().lower() == "reportlab":
    #     pdf = reportlab_render()
    #     _pdf_log.warning(
    #         "PDF generated: document=%s renderer=ReportLab mode=forced bytes=%d",
    #         document_name, len(pdf),
    #     )
    #     return pdf
    """Only rendering failures trigger the fallback; data collection stays upstream."""
    try:
        pdf = chromium_render()
        if not pdf or not pdf.startswith(b"%PDF-"):
            raise ValueError("Chromium returned an invalid PDF")
        _pdf_log.warning(
            "PDF generated: document=%s renderer=Chromium mode=primary bytes=%d",
            document_name, len(pdf),
        )
        return pdf
    except Exception:
        _pdf_log.exception("Chromium failed to render %s; trying ReportLab", document_name)
        pdf = reportlab_render()
        _pdf_log.warning(
            "PDF generated: document=%s renderer=ReportLab mode=fallback bytes=%d",
            document_name, len(pdf),
        )
        return pdf


def _rl_paragraph(value, style=None):
    return Paragraph(html.escape(str(value)), style or styles["ThaiNormal"])


def _rl_thai_edge_paragraph(value, style, width):
    """Wrap plain Thai text at syllable boundaries near the margin."""
    from pythainlp.tokenize import syllable_tokenize, word_tokenize
    from pythainlp.tokenize.tcc import segment as thai_clusters

    text = str(value).replace("\r\n", " ").replace("\n", " ")
    # SimpleDocTemplate's frame adds six points of padding on each side.
    frame_width = width - 12
    first_width = frame_width - style.leftIndent - style.rightIndent - style.firstLineIndent
    next_width = frame_width - style.leftIndent - style.rightIndent
    lines = []
    line = ""
    line_width = 0
    limit = first_width

    def flush():
        nonlocal line, line_width, limit
        if line.strip(" "):
            lines.append(line.rstrip(" "))
        line = ""
        line_width = 0
        limit = next_width

    for token in word_tokenize(text, engine="newmm", keep_whitespace=True):
        if token[0] in " \t\r\n":
            if line and not line.endswith(" "):
                line += " "
                line_width += pdfmetrics.stringWidth(" ", style.fontName, style.fontSize)
            continue
        token_width = pdfmetrics.stringWidth(token, style.fontName, style.fontSize)
        has_thai = any("\u0e00" <= char <= "\u0e7f" for char in token)
        if line.strip(" ") and line_width + token_width > limit and not has_thai:
            flush()
        if line_width + token_width <= limit:
            line += token
            line_width += token_width
            continue
        units = syllable_tokenize(token, engine="dict") if has_thai else [token]
        for unit in units:
            # TCCs are the last resort for a syllable wider than a full line.
            parts = (
                thai_clusters(unit) if has_thai else list(unit)
            ) if pdfmetrics.stringWidth(unit, style.fontName, style.fontSize) > next_width else [unit]
            for part in parts:
                part_width = pdfmetrics.stringWidth(part, style.fontName, style.fontSize)
                if line.strip(" ") and line_width + part_width > limit:
                    flush()
                line += part
                line_width += part_width
    if line.strip(" "):
        lines.append(line.rstrip(" "))
    wrapped_style = ParagraphStyle(
        f"{style.name}EdgeWrap", parent=style, justifyBreaks=1,
    )
    return Paragraph("<br/>".join(html.escape(part) for part in lines), wrapped_style)


def _rl_doc(output, title, *, left=55, right=55, top=25, bottom=25):
    return SimpleDocTemplate(
        output, pagesize=A4, leftMargin=left, rightMargin=right,
        topMargin=top, bottomMargin=bottom, title=title,
    )


def _rl_document_info(subject, recipient, width, style, *, date=""):
    table = Table(
        [[Paragraph(line, style)] for line in _letter_info_lines(subject, recipient, date=date)],
        colWidths=[width],
    )
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))
    return table


class _AlignedFinalApproval(Flowable):
    """Align the dean title with the approver position, splitting only between signers."""

    def __init__(self, approver, dean, width, line_height):
        super().__init__()
        self.approver = approver
        self.dean = dean
        self.width = width
        self.line_height = line_height

    def wrap(self, avail_width, avail_height):
        half_width = self.width / 2
        _, self.approver_height = self.approver.wrap(half_width, avail_height)
        _, self.dean_height = self.dean.wrap(half_width, avail_height)
        self.height = max(self.approver_height, self.line_height + self.dean_height)
        return self.width, self.height

    def draw(self):
        self.approver.drawOn(
            self.canv, self.width / 2, self.height - self.approver_height,
        )
        self.dean.drawOn(
            self.canv, 0, self.height - self.line_height - self.dean_height,
        )

    def split(self, avail_width, avail_height):
        # The dean paragraph is one cell, so its title and signature move together.
        half_width = self.width / 2
        approver_row = Table([["", self.approver]], colWidths=[half_width] * 2)
        approver_row.setStyle(TableStyle([
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        if approver_row.wrap(avail_width, avail_height)[1] > avail_height:
            return []
        dean_row = Table([[self.dean, ""]], colWidths=[half_width] * 2)
        dean_row.setStyle(TableStyle([
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        return [approver_row, dean_row]


def _render_reimbursement_with_reportlab(context):
    """The one-page letter layout shared by claims and ticket returns."""
    output = BytesIO()
    doc = _rl_doc(output, context["title"], top=16, bottom=16)
    width = doc.width
    body_style = ParagraphStyle(
        "ThaiReimbursementBody", parent=styles["ThaiNormal"],
        alignment=TA_JUSTIFY,
        firstLineIndent=70,
    )
    story = [
        _build_global_header(
            context["department_name"], context["telephone_number"],
            styles["ThaiRight"], logo_size=73,
        ),
        Spacer(1, (30 if context.get("extra_header_space") else 10) + styles["ThaiNormal"].leading),
        _rl_document_info(
            context["subject"], "คณบดีคณะเทคนิคการแพทย์",
            width, styles["ThaiNormal"],
        ), Spacer(1, 18),
    ]
    for paragraph in context["body_paragraphs"]:
        story.extend([_rl_thai_edge_paragraph(paragraph, body_style, width), Spacer(1, 8)])
    if context["items"]:
        rows = [[
            _rl_paragraph(f"{index}.", styles["ThaiCenter"]),
            _rl_paragraph(description),
            _rl_paragraph(f"{amount} บาท", styles["ThaiRight"]),
        ] for index, description, amount in context["items"]]
        items = Table(rows, colWidths=[35, 270, 80], hAlign="CENTER")
        items.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ]))
        story.extend([items, Spacer(1, 4)])
    total = Table([[
        Paragraph('<u width="0.35">รวมทั้งสิ้น</u>', styles["ThaiRight"]),
        _rl_paragraph(context["amount_text"]),
        _rl_paragraph(f"{context['amount_numeric']} บาท", styles["ThaiRight"]),
    ]], colWidths=[55, 250, 80], hAlign="CENTER")
    total.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("LEFTPADDING", (1, 0), (1, 0), 8),
    ]))
    story.extend([
        total, Spacer(1, 10),
        _rl_thai_edge_paragraph(context["reference_text"], body_style, width),
        Spacer(1, 12),
        _rl_thai_edge_paragraph(
            "จึงเรียนมาเพื่อโปรดพิจารณาอนุมัติจักเป็นพระคุณยิ่ง",
            body_style, width,
        ),
        Spacer(1, SIGNATURE_FIRST_GAP),
    ])
    approvers = context["leave_approver_signatures"]
    for index, (signer_name, signer_position) in enumerate(approvers[:-1]):
        signature = Table([["", _letter_signature_paragraph(
            signer_name, signer_position, styles["ThaiCenter"])]],
            colWidths=[width * .36, width * .64])
        if index:
            story.append(Spacer(1, SIGNATURE_NEXT_GAP))
        story.append(signature)
    if len(approvers) > 1:
        story.append(Spacer(1, SIGNATURE_NEXT_GAP))
    dean_approval = Paragraph(
        "อนุมัติ<br/><br/><br/>" + _letter_signature_markup(
            context.get("dean_name") or _get_dean_name(), "คณบดีคณะเทคนิคการแพทย์"
        ), styles["ThaiCenter"],
    )
    if approvers:
        last_approver = _letter_signature_paragraph(
            approvers[-1][0], approvers[-1][1], styles["ThaiCenter"],
        )
        story.append(_AlignedFinalApproval(
            last_approver, dean_approval, width, styles["ThaiCenter"].leading,
        ))
    else:
        story.append(Table([[dean_approval, ""]], colWidths=[width * .5] * 2))
    doc.build(story)
    return output.getvalue()


def _rl_signature_box(signature):
    label, line, name, position, date = signature
    return Paragraph(
        f"{html.escape(str(label))}<br/><br/>{html.escape(str(line))}<br/>"
        f"({html.escape(str(name))})<br/>ตำแหน่ง {html.escape(str(position))}"
        f"<br/>วันที่ {html.escape(str(date))}",
        styles["ThaiCenter"],
    )


def _render_fund_request_with_reportlab(context):
    output = BytesIO()
    doc = _rl_doc(output, context["title"], left=45, right=45, top=16, bottom=16)
    width = doc.width

    def section_heading(title):
        meta = Paragraph(
            f"เลขที่ใบเบิกเงิน {html.escape(str(context['ticket_number']))}<br/>"
            f"วันที่ {html.escape(str(context['date_thai']))}",
            styles["ThaiSmallRight"],
        )
        heading_row = Table(
            [[_rl_paragraph(title, styles["ThaiBold"]), meta]],
            colWidths=[width * .6, width * .4],
        )
        heading_row.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        return heading_row

    def section_separator():
        return HRFlowable(
            width="100%", thickness=.5, color=colors.grey,
            spaceBefore=5, spaceAfter=5, dash=[1, 2],
        )

    logo = Image(str(PDF_LOGO_PATH), width=64, height=64)
    heading = Table([[logo, Paragraph(
        "ใบยืมเงินสดย่อย/ใบเบิกเงินสดย่อย<br/>" + html.escape(str(context["department"])),
        styles["ThaiCenterBold"]), _rl_paragraph("MT-Petty Cash-02", styles["ThaiSmallRight"])]],
        colWidths=[75, width - 190, 115])
    heading.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    story = [heading, section_separator(),
             section_heading("ส่วนที่ 1 ใบยืมเงินสดย่อย"),
             Paragraph(
                 f"ข้าพเจ้า {html.escape(str(context['requester']))} "
                 f"ตำแหน่ง {html.escape(str(context['requester_position']))} "
                 "มีความประสงค์ขอยืมเงินสดย่อย<br/>"
                 f"เพื่อ{html.escape(str(context['purpose']))} มีรายละเอียดดังนี้",
                 styles["ThaiNormal"],
             ),
             Spacer(1, 5)]
    rows = [[_rl_paragraph("ลำดับ", styles["ThaiCenterBold"]),
             _rl_paragraph("รายการ", styles["ThaiCenterBold"]),
             _rl_paragraph("จำนวนเงิน (บาท)", styles["ThaiCenterBold"])]]
    rows.extend([_rl_paragraph(index, styles["ThaiCenter"]), _rl_paragraph(description),
                 _rl_paragraph(amount, styles["ThaiRight"])] for index, description, amount in context["items"])
    rows.append(["", _rl_paragraph("รวมเป็นเงินทั้งสิ้น", styles["ThaiRightBold"]),
                 _rl_paragraph(context["total_amount"], styles["ThaiRightBold"])])
    items = Table(rows, colWidths=[45, width - 165, 120], repeatRows=1)
    items.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), .5, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(items)
    signatures = Table([[_rl_signature_box(sig) for sig in context["section_one_signatures"]]],
                       colWidths=[width / 3] * 3)
    signatures.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), .5, colors.black),
                                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                                    ("TOPPADDING", (0, 0), (-1, -1), 7),
                                    ("BOTTOMPADDING", (0, 0), (-1, -1), 7)]))
    story.extend([Spacer(1, 10), signatures, section_separator(),
                  section_heading("ส่วนที่ 2 ใบเบิกเงิน"),
                  _rl_paragraph(f"เรียน  {context['head_position']}"), Spacer(1, 4)])
    def option(mark, content):
        mark_font = "DejaVuSans" if os.path.exists(DEJAVU_PATH) else "Sarabun"
        return Paragraph(f'<font name="{mark_font}">{html.escape(str(mark))}</font> '
                         + html.escape(str(content)), styles["ThaiOfficial"])
    story.extend([option(context["petty_checkbox"], context["petty_text"]), Spacer(1, 5)])
    mark_font = "DejaVuSans" if os.path.exists(DEJAVU_PATH) else "Sarabun"
    interest = (
        f'<font name="{mark_font}">{html.escape(str(context["interest_checkbox"]))}</font> '
        f'{html.escape(str(context["interest_text_before"]))} '
        f'<font name="{mark_font}">{html.escape(str(context["june_checkbox"]))}</font> '
        f'งวดเดือน มิถุนายน พ.ศ. {html.escape(str(context["period_year"]))} '
        f'<font name="{mark_font}">{html.escape(str(context["december_checkbox"]))}</font> '
        f'งวดเดือน ธันวาคม พ.ศ. {html.escape(str(context["period_year"]))} '
        f'{html.escape(str(context["interest_text_after"]))}'
    )
    story.extend([Paragraph(interest, styles["ThaiOfficial"]), Spacer(1, 10)])
    sig2 = Table([[_rl_signature_box(sig) for sig in context["section_two_signatures"]]],
                 colWidths=[width * .43] * 2, hAlign="CENTER")
    sig2.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), .5, colors.black),
                              ("VALIGN", (0, 0), (-1, -1), "TOP"),
                              ("TOPPADDING", (0, 0), (-1, -1), 7),
                              ("BOTTOMPADDING", (0, 0), (-1, -1), 7)]))
    story.extend([sig2, Spacer(1, 4), _rl_paragraph(
        "หมายเหตุ: ใบเสร็จแต่ละใบจะต้องมียอดไม่เกิน -20,000- บาท", styles["ThaiFooter"])])
    doc.build(story)
    return output.getvalue()


def _render_fnar02_with_reportlab(context):
    """Memo and boxed loan contract, following the attached FNAR02 layout."""
    content = _build_fnar02_content(context)
    output = BytesIO()
    doc = _rl_doc(output, f"บันทึกข้อความ - {content['subject']}",
                  left=45, right=45, top=35, bottom=20)
    width = doc.width
    memo_style = ParagraphStyle(
        "ThaiFnar02Memo", parent=styles["ThaiNormal"],
        alignment=TA_JUSTIFY, firstLineIndent=70,
    )
    agreement_style = ParagraphStyle(
        "ThaiFnar02Agreement", parent=styles["ThaiNormal"], firstLineIndent=45,
    )
    story = [_build_global_header(
        context["header_department_name"], context["telephone_number"],
        styles["ThaiRight"], logo_size=73,
    ),
             Spacer(1, 14 + styles["ThaiNormal"].leading),
             _rl_document_info(
                 content["subject"], content["recipient"],
                 width, styles["ThaiNormal"],
             ), Spacer(1, 18)]
    for paragraph in content["memo_paragraphs"]:
        story.extend([_rl_thai_edge_paragraph(paragraph, memo_style, width), Spacer(1, 12)])
    for index, (name, position) in enumerate(context["leave_approver_signatures"]):
        sign = Table([["", _letter_signature_paragraph(name, position, styles["ThaiCenter"])]],
                     colWidths=[width * .49, width * .51])
        story.extend([Spacer(1, SIGNATURE_FIRST_GAP - 12 if index == 0 else SIGNATURE_NEXT_GAP), sign])
    story.append(PageBreak())
    def cell(value, style=None):
        return _rl_paragraph(value, style)
    def signature(name, position="", label="ลงชื่อ", suffix=""):
        """Keep the signature rule, signer, and date in distinct aligned fields."""
        sign_rule = "." * 76
        label_width = pdfmetrics.stringWidth(label, "Sarabun", DEFAULT_FONT_SIZE) + 2
        rule_width = pdfmetrics.stringWidth(sign_rule, "Sarabun", DEFAULT_FONT_SIZE) + 2
        suffix_width = (
            pdfmetrics.stringWidth(suffix, "Sarabun", DEFAULT_FONT_SIZE) + 2
            if suffix else 0
        )
        left = Table([
            [cell(label), cell(sign_rule, styles["ThaiCenter"]), cell(suffix)],
            ["", cell(f"( {name} )", styles["ThaiCenter"]), ""],
            ["", cell(position, styles["ThaiCenter"]) if position else "", ""],
        ], colWidths=[label_width, rule_width, suffix_width], hAlign="LEFT")
        left.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        fields = Table([[
            left,
            cell(f"{content['signature_date_label']} .......................................................", styles["ThaiCenter"]),
        ]], colWidths=[300, 175], hAlign="CENTER")
        fields.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            # Reserve one handwriting line above every signature rule.
            ("TOPPADDING", (0, 0), (-1, -1), DEFAULT_LEADING),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        return fields
    contract_rows = [
        [[cell(content["contract_title"], styles["ThaiCenterBold"]),
          cell(content["contract_recipient"], styles["ThaiCenter"])],
         [cell(content["contract_number"], styles["ThaiCenter"]),
          cell(content["due_label"], styles["ThaiCenterBold"]),
          cell(content["due_date"], styles["ThaiCenter"])]],
        [[Paragraph(
            "<br/>".join(html.escape(line) for line in content["borrower_lines"]),
            styles["ThaiNormal"],
        )], ""],
        [cell(content["amount_words"], styles["ThaiCenter"]),
         cell(content["amount_digits"], styles["ThaiCenter"])],
    ]
    agreement, proposal, approval, receipt = content["sections"]
    agreement_before_break, separator, agreement_after_break = agreement["body"].partition(" ถ้าข้าพเจ้า")
    agreement_continuation_style = ParagraphStyle(
        "ThaiFnar02AgreementContinuation", parent=agreement_style, firstLineIndent=0,
    )
    agreement_paragraphs = [_rl_thai_edge_paragraph(agreement_before_break, agreement_style, width)]
    if separator:
        agreement_paragraphs.append(_rl_thai_edge_paragraph(
            "ถ้าข้าพเจ้า" + agreement_after_break, agreement_continuation_style, width,
        ))
    sections = [
        agreement_paragraphs + [signature(
            agreement["signer"], agreement["position"], agreement["signature_label"], agreement["suffix"],
        )],
        [cell(proposal["title"], styles["ThaiBold"]), cell(proposal["body"]),
         signature(proposal["signer"], proposal["position"], proposal["signature_label"], proposal["suffix"])],
        [cell(approval["title"], styles["ThaiCenterBold"]), cell(approval["body"]),
         signature(approval["signer"], approval["position"], approval["signature_label"], approval["suffix"])],
        [cell(receipt["title"], styles["ThaiCenterBold"]), cell(receipt["body"]),
         signature(receipt["signer"], receipt["position"], receipt["signature_label"], receipt["suffix"])],
    ]
    contract_rows.extend([[section, ""] for section in sections])
    contract = Table(contract_rows, colWidths=[width / 2] * 2)
    contract.setStyle(TableStyle([
        ("SPAN", (0, 1), (1, 1)), ("SPAN", (0, 3), (1, 3)),
        ("SPAN", (0, 4), (1, 4)), ("SPAN", (0, 5), (1, 5)),
        ("SPAN", (0, 6), (1, 6)),
        ("GRID", (0, 0), (-1, -1), .75, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.extend([contract, Spacer(1, 4), cell(
        content["footer"], styles["ThaiFooter"])])
    doc.build(story)
    return output.getvalue()


def generate_fnar02_pdf(ticket, approver_signatures=None):
    """Generate both FNAR02 pages, with a ReportLab fallback."""
    from pypdf import PdfReader

    fnar02_context = _build_fnar02_context(ticket, approver_signatures)
    def render_chromium():
        pdf = _render_fnar02_with_chromium(fnar02_context)
        page_count = len(PdfReader(BytesIO(pdf)).pages)
        if page_count != 2:
            raise ValueError(f"Chromium rendered {page_count} FNAR02 pages; expected exactly 2")
        return pdf

    return _render_with_reportlab_fallback(
        render_chromium,
        lambda: _render_fnar02_with_reportlab(fnar02_context),
        "FNAR02",
    )


def generate_fnar02_docx(ticket, approver_signatures=None):
    """Render the shared FNAR02 content as an editable two-page Word file."""
    from docx import Document
    from docx.enum.section import WD_SECTION
    from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE, WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt

    context = _build_fnar02_context(ticket, approver_signatures)
    content = _build_fnar02_content(context)
    document = Document()
    font_name = "TH SarabunPSK"
    normal = document.styles["Normal"]
    normal.font.name = font_name
    normal.font.size = Pt(16)
    fonts = normal._element.get_or_add_rPr().rFonts
    for kind in ("ascii", "hAnsi", "eastAsia", "cs"):
        fonts.set(qn(f"w:{kind}"), font_name)
    normal.paragraph_format.space_after = Pt(0)
    normal.paragraph_format.line_spacing = 1.15

    def set_font(run, *, bold=False, size=16):
        run.font.name = font_name
        run.font.size = Pt(size)
        run.bold = bold
        rfonts = run._element.get_or_add_rPr().rFonts
        for kind in ("ascii", "hAnsi", "eastAsia", "cs"):
            rfonts.set(qn(f"w:{kind}"), font_name)
        return run

    def paragraph(parent, text, *, align=None, indent=None, before=0, after=0, bold=False, size=16):
        p = parent.add_paragraph() if hasattr(parent, "add_paragraph") else None
        p.alignment = align
        p.paragraph_format.space_before = Cm(before)
        p.paragraph_format.space_after = Cm(after)
        if indent is not None:
            p.paragraph_format.first_line_indent = Cm(indent)
        set_font(p.add_run(str(text)), bold=bold, size=size)
        return p

    def fill_cell(cell, lines, *, align=None, bold=False):
        cell.text = ""
        p = cell.paragraphs[0]
        p.alignment = align
        for index, line in enumerate(lines):
            if index:
                p.add_run().add_break()
            set_font(p.add_run(str(line)), bold=bold)
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
        return p

    def borders(table):
        tbl_pr = table._tbl.tblPr
        edges = OxmlElement("w:tblBorders")
        for name in ("top", "left", "bottom", "right", "insideH", "insideV"):
            edge = OxmlElement(f"w:{name}")
            edge.set(qn("w:val"), "single")
            edge.set(qn("w:sz"), "6")
            edges.append(edge)
        tbl_pr.append(edges)

    section = document.sections[0]
    section.page_height, section.page_width = Cm(29.7), Cm(21)
    section.top_margin, section.bottom_margin = Cm(.78), Cm(.7)
    section.left_margin = section.right_margin = Cm(1.94)
    logo = document.add_paragraph()
    logo.alignment = WD_ALIGN_PARAGRAPH.CENTER
    logo.add_run().add_picture(str(PDF_LOGO_PATH), width=Cm(2.33))
    paragraph(document, context["header_department_name"], align=WD_ALIGN_PARAGRAPH.RIGHT)
    paragraph(document, "คณะเทคนิคการแพทย์ มหาวิทยาลัยมหิดล", align=WD_ALIGN_PARAGRAPH.RIGHT)
    paragraph(document, f"โทร.{context['telephone_number']}", align=WD_ALIGN_PARAGRAPH.RIGHT, after=.6)
    for line in ("ที่", "วันที่", f"เรื่อง   {content['subject']}", f"เรียน   {content['recipient']}"):
        paragraph(document, line)
    for index, wording in enumerate(content["memo_paragraphs"]):
        paragraph(
            document, wording, align=WD_ALIGN_PARAGRAPH.JUSTIFY, indent=2.47,
            before=.4 if index == 0 else 0, after=.42 if index < 2 else 0,
        )
    for index, (name, position) in enumerate(context["leave_approver_signatures"]):
        sign = document.add_table(rows=1, cols=2)
        sign.autofit = False
        sign.columns[0].width, sign.columns[1].width = Cm(8.7), Cm(8.4)
        fill_cell(sign.cell(0, 1), [f"({name})", position], align=WD_ALIGN_PARAGRAPH.CENTER)
        sign.cell(0, 1).paragraphs[0].paragraph_format.space_before = Cm(1.6 if index == 0 else 2.2)

    contract_section = document.add_section(WD_SECTION.NEW_PAGE)
    contract_section.page_height, contract_section.page_width = Cm(29.7), Cm(21)
    contract_section.top_margin, contract_section.bottom_margin = Cm(1.48), Cm(.5)
    contract_section.left_margin = contract_section.right_margin = Cm(1)
    contract_top_space = document.add_paragraph()
    contract_top_space.paragraph_format.line_spacing = Pt(1)
    contract_top_space.paragraph_format.space_after = Pt(0)
    contract = document.add_table(rows=7, cols=2)
    contract.autofit = False
    contract.alignment = WD_TABLE_ALIGNMENT.CENTER
    contract.columns[0].width = contract.columns[1].width = Cm(9.5)
    for row, height in zip(contract.rows, (2.5, 3.1, .65, 5.0, 4.6, 4.5, 4.05)):
        row.height = Cm(height)
        row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
    borders(contract)
    fill_cell(contract.cell(0, 0), [content["contract_title"], content["contract_recipient"]], align=WD_ALIGN_PARAGRAPH.CENTER)
    fill_cell(contract.cell(0, 1), [content["contract_number"], content["due_label"], content["due_date"]], align=WD_ALIGN_PARAGRAPH.CENTER)
    fill_cell(contract.cell(1, 0).merge(contract.cell(1, 1)), content["borrower_lines"])
    fill_cell(contract.cell(2, 0), [content["amount_words"]], align=WD_ALIGN_PARAGRAPH.CENTER)
    fill_cell(contract.cell(2, 1), [content["amount_digits"]], align=WD_ALIGN_PARAGRAPH.CENTER)
    for row_index, section_content in enumerate(content["sections"], 3):
        title = section_content["title"]
        label = section_content["signature_label"]
        name = section_content["signer"]
        position = section_content["position"]
        suffix = section_content["suffix"]
        cell = contract.cell(row_index, 0).merge(contract.cell(row_index, 1))
        fill_cell(
            cell, [title] if title else [],
            align=WD_ALIGN_PARAGRAPH.CENTER if row_index >= 5 else None,
            bold=row_index >= 5,
        )
        paragraph(cell, section_content["body"], indent=1.2, after=.1 if row_index == 3 else .35)
        signature_dots = {"ลงชื่อ": 87, "ลงชื่อผู้อนุมัติ": 76, "ลายมือชื่อ": 67}[label]
        signature_line = paragraph(
            cell,
            f"{label} {'.' * signature_dots}{' ' if label != 'ลงชื่อผู้อนุมัติ' else ''}{suffix}"
            f"\t{content['signature_date_label']} {'.' * 61}",
            before=.1 if row_index == 3 else .35,
        )
        signature_line.paragraph_format.tab_stops.add_tab_stop(Cm(11.4))
        name_paragraph = paragraph(cell, f"({name})")
        name_paragraph.paragraph_format.left_indent = Cm(2.5)
        if position:
            position_paragraph = paragraph(cell, position)
            position_paragraph.paragraph_format.left_indent = Cm(2.5)
    for row in contract.rows:
        for cell in row.cells:
            for contract_paragraph in cell.paragraphs:
                contract_paragraph.paragraph_format.line_spacing = 1.05
                for run in contract_paragraph.runs:
                    run.font.size = Pt(15)
    contract.cell(0, 0).paragraphs[0].runs[0].bold = True
    contract.cell(0, 0).paragraphs[0].runs[0].font.size = Pt(16)
    contract.cell(0, 1).paragraphs[0].runs[2].bold = True
    paragraph(document, content["footer"], align=WD_ALIGN_PARAGRAPH.CENTER, size=11)
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def _build_reimbursement_letter_html(context):
    """Build a one-page Thai reimbursement letter for Chromium printing."""
    def escaped(value):
        return html.escape(str(value), quote=True)

    paragraphs_html = "".join(
        f'<p class="government-text">{escaped(paragraph)}</p>'
        for paragraph in context["body_paragraphs"]
    )
    items_html = "".join(
        f'<tr class="text-center">'
        f'<td class="item-number">{index}.</td>'
        f'<td>{escaped(description)}</td>'
        f'<td class="amount">{escaped(amount)} บาท</td>'
        "</tr>"
        for index, description, amount in context["items"]
    )
    extra_header_class = " extra-header-space" if context.get("extra_header_space") else ""
    approvers = context["leave_approver_signatures"]
    earlier_signatures_html = "".join(
        _letter_signature_html(name, position, class_name="head-signature")
        for name, position in approvers[:-1]
    )
    last_approver_html = (
        '<section class="last-approver-row">'
        + _letter_signature_html(*approvers[-1], class_name="last-approver")
        + '</section>'
        if approvers else ""
    )

    return f"""<!doctype html>
<html lang="th">
<head>
<meta charset="utf-8">
<title>{escaped(context['title'])}</title>
<style>
  @font-face {{
    font-family: "TH Sarabun New";
    src: url("{PDF_REGULAR_FONT_DATA_URI}") format("truetype");
    font-style: normal;
    font-weight: 400;
  }}
  @font-face {{
    font-family: "TH Sarabun New";
    src: url("{PDF_BOLD_FONT_DATA_URI}") format("truetype");
    font-style: normal;
    font-weight: 700;
  }}
  @page {{ size: A4; margin: 0; }}
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; }}
  body {{
    color: #000;
    font-family: "TH Sarabun New", "TH Sarabun PSK", sans-serif;
    font-size: 16pt;
    line-height: 1.25;
  }}
  .letter-page {{
    width: 210mm;
    min-height: 297mm;
    margin: 0 auto;
    padding: 7.8mm 19.4mm;
  }}
  {_LETTERHEAD_HTML_CSS}
  {_LETTER_DOCUMENT_INFO_CSS}
  .letter-page.extra-header-space .letter-document-info {{ margin-top: 7mm; }}
  .letter-body {{
    --summary-offset: 24.7mm;
    --summary-width: 135.8mm;
    margin-top: 6.3mm;
  }}
  .government-text {{
    margin: 0 0 2.8mm;
    text-indent: 24.7mm;
    text-align: justify;
    text-justify: inter-word;
    text-align-last: left;
    word-break: normal;
    line-break: strict;
    overflow-wrap: normal;
  }}
  .letter-body .government-text:last-child {{ margin-bottom: 0; }}
  .items {{
    width: var(--summary-width);
    margin: 0 0 1.4mm var(--summary-offset);
    border-collapse: collapse;
    table-layout: fixed;
  }}
  .items tr {{ break-inside: avoid; }}
  .items td {{ padding: .7mm 0; vertical-align: top; }}
  .items .item-number {{ width: 12.3mm; text-align: left; }}
  .items .amount {{ width: 28.2mm; text-align: right; white-space: nowrap; }}
  .total-row {{
    display: grid;
    grid-template-columns: 19.5mm minmax(0, 1fr) 28.2mm;
    width: var(--summary-width);
    margin: 0 0 3.5mm var(--summary-offset);
  }}
  .total-amount {{ text-align: right; }}
  .total-amount {{ white-space: nowrap; }}
  .total-label {{ text-align: left; text-decoration: underline; text-decoration-thickness: 0.4px; text-underline-offset: 1px; }}
  .head-signature {{
    width: 50%;
    margin-top: {SIGNATURE_FIRST_GAP_MM}mm;
    margin-left: 51%;
    text-align: center;
    break-inside: avoid;
  }}
  .head-signature + .head-signature {{ margin-top: {SIGNATURE_NEXT_GAP_MM}mm; }}
  .last-approver-row {{
    display: grid;
    grid-template-columns: 50% 50%;
    margin-top: {SIGNATURE_FIRST_GAP_MM}mm;
    text-align: center;
    break-inside: avoid;
    page-break-inside: avoid;
  }}
  .head-signature + .last-approver-row {{ margin-top: {SIGNATURE_NEXT_GAP_MM}mm; }}
  .last-approver {{ grid-column: 2; }}
  .dean-approval {{
    width: 50%;
    margin-top: {SIGNATURE_FIRST_GAP_MM}mm;
    text-align: center;
    break-inside: avoid;
    page-break-inside: avoid;
  }}
  .last-approver-row + .dean-approval {{ margin-top: -1.25em; }}
  .approval-title {{ margin-bottom: 21mm; }}
</style>
</head>
<body>
<main class="letter-page{extra_header_class}">
  {_letterhead_html(context['department_name'], context['telephone_number'])}
  {_letter_document_info_html(context['subject'], 'คณบดีคณะเทคนิคการแพทย์')}
  <section class="letter-body">
    {paragraphs_html}
    <table class="items"><tbody>{items_html}</tbody></table>
    <div class="total-row">
      <span class="total-label">รวมทั้งสิ้น</span>
      <span>&nbsp;&nbsp;{escaped(context['amount_text'])}</span>
      <span class="total-amount">{escaped(context['amount_numeric'])} บาท</span>
    </div>
    <p class="government-text">{escaped(context['reference_text'])}</p>
    <p class="government-text">จึงเรียนมาเพื่อโปรดพิจารณาอนุมัติจักเป็นพระคุณยิ่ง</p>
  </section>
  {earlier_signatures_html}
  {last_approver_html}
  <section class="dean-approval">
    <div class="approval-title">อนุมัติ</div>
    {_letter_signature_html(context.get('dean_name') or _get_dean_name(), 'คณบดีคณะเทคนิคการแพทย์')}
  </section>
</main>
</body>
</html>"""


def _build_petty_claim_context(claim, claim_type="1"):
    """
    สร้างเอกสาร PDF สำหรับรายการขออนุมัติเบิกค่าใช้จ่ายของ petty cash claim
    โดยยึดรูปแบบหน้าเดียวตามเอกสารตัวอย่าง:
    - ส่วนหัวกึ่งกลาง + ข้อมูลหน่วยงานชิดขวา
    - ข้อมูลหนังสือ / วันที่ / เรื่อง / เรียน
    - เนื้อความหนังสือราชการ
    - ตารางรายการแบบไม่มีเส้น
    - ส่วนลงนามท้ายหน้า
    """
    from .views import get_department_data_service

    if claim_type not in ("1", "2"):
        raise ValueError("Unsupported petty claim type")
    no_approval_letter = claim_type == "2"

    fund_request = getattr(claim, "fund_request", None)
    setting = getattr(claim, "setting", None)
    if setting is None:
        setting = db.session.query(PettyCashSetting).get(getattr(claim, "petty_cash_setting_id", None))
    requester = getattr(claim, "user", None) or _get_user_by_id(getattr(claim, "user_id", None))

    requester_org = getattr(getattr(requester, "personal_info", None), "org", None)
    fund_request_org = getattr(fund_request, "org", None) or db.session.query(Org).get(getattr(fund_request, "org_id", None))
    setting_org = getattr(setting, "org", None)
    department_name = (
        getattr(setting_org, "name", None)
        or getattr(fund_request_org, "name", None)
        or getattr(requester_org, "name", None)
        or (getattr(setting, "department_name", None) or "").strip()
        or (getattr(fund_request, "department_name", None) or "").strip()
        or (getattr(requester, "department", None) or "").strip()
        or PDF_BLANK
    )

    borrowing_ticket = getattr(fund_request, "borrowing_ticket", None) if fund_request else None
    signer_staff_id = (
        getattr(fund_request, "requester_id", None)
        or getattr(claim, "user_id", None)
    )
    approver_signatures = _get_leave_approver_signatures(
        staff_account_id=signer_staff_id
    )

    requester_name = (
        getattr(requester, "name", None)
        or getattr(requester, "fullname", None)
        or getattr(claim, "requester_name", None)
        or getattr(fund_request, "requester_name", None)
        or PDF_BLANK
    )

    requester_position = (
        getattr(requester, "position", None)
        or getattr(claim, "requester_position", None)
        or getattr(fund_request, "requester_position", None)
        or PDF_BLANK
    )

    request_purpose = (
        getattr(fund_request, "purpose", None)
        or getattr(fund_request, "claim_name", None)
        or PDF_BLANK
    )
    subject_text = (f"ขออนุมัติเบิกค่าใช้จ่ายในการดำเนินงาน")

    claim_items = list(getattr(claim, "items", None) or [])
    display_items = [
        item for item in claim_items
        if str(getattr(item, "category_type", "")).strip() != "6"
    ]

    amount_value = sum(
        (Decimal(str(getattr(item, "amount", 0) or 0)) for item in display_items),
        Decimal("0.00"),
    )
    amount_numeric = f"{amount_value:,.2f}" if amount_value else PDF_BLANK
    amount_text = bahttext(amount_value) if amount_value else PDF_BLANK

    bank_account_info = None
    request_account_number = getattr(borrowing_ticket, "account_number", None) if borrowing_ticket else None
    if request_account_number:
        bank_account_info = _get_bank_account_info_for_account_number(request_account_number)
    if not bank_account_info:
        bank_account_info = _get_bank_account_info_for_petty_cash_setting(setting)

    setting_account_number = (
        getattr(bank_account_info, "account_number", None)
        or getattr(setting, "account_number", None)
        or ""
    )

    account_number = (
        (request_account_number or "").strip()
        or setting_account_number.strip()
        or (_pdf_text(bank_account_info.account_number) if bank_account_info else PDF_BLANK)
    )
    account_name = (
        bank_account_info.thai_name
        if bank_account_info and bank_account_info.thai_name
        else PDF_BLANK
    )

    fiscal_year_label = _format_fiscal_year_for_pdf(getattr(claim, "fiscal_year", None))
    reference_number = getattr(claim, "reference_number", None) or PDF_BLANK
    reference_date = getattr(claim, "reference_date", None)
    reference_date_label = reference_date_long(reference_date) if reference_date else PDF_BLANK
    product_name = getattr(getattr(claim, "product_code", None), "id", None) or PDF_BLANK
    cost_center_label = getattr(getattr(claim, "cost_center", None), "id", None) or PDF_BLANK
    mission_label = getattr(getattr(claim, "iocode", None), "id", None) or PDF_BLANK

    dept_service_data = get_department_data_service(department_name) or {}
    org = getattr(getattr(requester, "personal_info", None), "org", None)
    telephone_number = _pdf_telephone_number(
        getattr(org, "phone_number", None)
        or dept_service_data.get("telephone_number")
        or dept_service_data.get("phone_number")
        or PDF_BLANK
    )

    body_1 = (
        f"ตามหนังสือที่ {reference_number} ลงวันที่ {reference_date_label} ซึ่งคณะได้อนุมัติให้เบิกค่าใช้จ่ายในการดำเนินงานนั้น"
    )
    body_2 = (
        f"ในการนี้ {department_name}ได้ดำเนินการตามวัตถุประสงค์ดังกล่าวเสร็จสิ้นแล้ว จึงขออนุมัติเบิกค่าใช้จ่าย ในการ{request_purpose} เป็นจำนวนเงินรวม {amount_numeric} บาท ({amount_text}) โดยมี {requester_name} ตำแหน่ง {requester_position} เป็นผู้ยื่นเรื่อง โดยมีรายละเอียดดังนี้"
    )

    ref_text = (
        f"โดยเบิกจากเงินปีงบประมาณ {fiscal_year_label} ผลผลิต {product_name} รหัสศูนย์ต้นทุน {cost_center_label} รหัสใบสั่งงานภายใน {mission_label} "
        f"เอกสารฉบับนี้ส่งคืนบัญชี {account_name} เลขที่บัญชี {account_number} เพื่อทำการขอเบิกเงินเข้าบัญชีเงินสดย่อยของหน่วยงานต่อไป ดังรายละเอียดตามเอกสารที่แนบมาพร้อมนี้"
    )
    if no_approval_letter:
        body_paragraphs = [
            f"ด้วย{department_name} คณะเทคนิคการแพทย์ มีความประสงค์ดำเนินการ {request_purpose} โดยจะมีค่าใช้จ่ายในการดำเนินการ ดังนี้"
        ]
        ref_text = (
            f"ในการนี้\u00a0จึงเรียนมาเพื่อโปรดพิจารณาอนุมัติในหลักการค่าใช้จ่ายในการ{request_purpose} จำนวน {amount_numeric} บาท ({amount_text}) จากเงินรายได้คณะฯ "
            f"ประจำปีงบประมาณ {fiscal_year_label} ผลผลิต {product_name} รหัสศูนย์ต้นทุน {cost_center_label} รหัสใบสั่งงานภายใน {mission_label} "
            f"เอกสารฉบับนี้ส่งคืนบัญชี {account_name} เลขที่บัญชี {account_number} เพื่อทำการขอเบิกเงินเข้าบัญชีเงินสดย่อยของหน่วยงานต่อไป ดังรายละเอียดตามเอกสารที่แนบมาพร้อมนี้"
        )
    else:
        body_paragraphs = [body_1, body_2]

    return {
        "title": "Petty Claim Request",
        "department_name": department_name,
        "telephone_number": telephone_number,
        "subject": subject_text,
        "body_paragraphs": body_paragraphs,
        "items": [
            (
                index,
                getattr(item, "description", None) or PDF_BLANK,
                _pdf_amount(getattr(item, "amount", None)),
            )
            for index, item in enumerate(display_items, 1)
        ],
        "amount_text": amount_text,
        "amount_numeric": amount_numeric,
        "reference_text": ref_text,
        "leave_approver_signatures": approver_signatures,
        "extra_header_space": no_approval_letter,
        "dean_name": _get_dean_name(),
    }


def generate_petty_claim(claim, claim_type="1"):
    """Render the petty-cash claim PDF from its shared document content."""
    if not claim:
        return b""
    document_context = _build_petty_claim_context(claim, claim_type)
    return _render_with_reportlab_fallback(
        lambda: _render_html_with_chromium(_build_reimbursement_letter_html(document_context)),
        lambda: _render_reimbursement_with_reportlab(document_context),
        "petty claim",
    )


generate_petty_claim_pdf = generate_petty_claim


def generate_petty_claim_docx(claim, claim_type="1", template_path=None):
    """Create an editable petty-cash claim using the supplied Word template."""
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt
    from docx.oxml.ns import qn

    if not claim:
        return b""
    context = _build_petty_claim_context(claim, claim_type)
    body = context["body_paragraphs"]
    items = context["items"]
    approvers = context["leave_approver_signatures"]
    path = template_path or os.path.join(APP_STATIC_DIR, "docs", "petty_cash_claim_template.docx")
    document = Document(path)
    if not document.tables:
        raise ValueError("Petty claim Word template must contain an item table")
    item_table = document.tables[0]
    # The template's paragraph order mirrors the PDF letter: body paragraph(s),
    # item table, then the reference paragraph. Set these explicitly so claim
    # type 2 does not accidentally duplicate its single PDF body paragraph.
    paragraphs = document.paragraphs
    if len(paragraphs) < 15:
        raise ValueError("Petty claim Word template is missing letter paragraphs")
    paragraphs[1].text = context["department_name"]
    paragraphs[2].text = "คณะเทคนิคการแพทย์ มหาวิทยาลัยมหิดล"
    paragraphs[3].text = f"โทร.{context['telephone_number']}"
    paragraphs[7].text = f"เรื่อง   {context['subject']}"
    paragraphs[8].text = "เรียน   คณบดีคณะเทคนิคการแพทย์"
    paragraphs[9].text = body[0]
    paragraphs[10].text = body[1] if len(body) > 1 else ""
    paragraphs[11].text = context["reference_text"]
    paragraphs[11].paragraph_format.first_line_indent = Cm(2.47)
    paragraphs[12].text = "จึงเรียนมาเพื่อโปรดพิจารณาอนุมัติจักเป็นพระคุณยิ่ง"
    # Replace the template's tab-positioned signature text with a borderless
    # two-column layout: approvers occupy the right half and the dean the left.
    signature_table = document.add_table(rows=max(1, len(approvers)), cols=2)
    signature_table.autofit = False
    signature_table.alignment = WD_TABLE_ALIGNMENT.CENTER
    section = document.sections[0]
    half_width = (section.page_width - section.left_margin - section.right_margin) // 2
    for column in signature_table.columns:
        column.width = half_width
    for row in signature_table.rows:
        for cell in row.cells:
            cell.width = half_width
    for index, (name, position) in enumerate(approvers):
        paragraph = signature_table.rows[index].cells[1].paragraphs[0]
        paragraph.text = f"({name})\n{position}"
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        paragraph.paragraph_format.space_before = Cm(1.6 if index == 0 else 2.2)
    dean_cell = signature_table.rows[-1].cells[0]
    dean_title = dean_cell.paragraphs[0]
    dean_title.text = "\nอนุมัติ" if approvers else "อนุมัติ"
    dean_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    dean_title.paragraph_format.space_before = Cm(1.6 if len(approvers) <= 1 else 2.2)
    dean_signature = dean_cell.add_paragraph(
        f"({context['dean_name']})\nคณบดีคณะเทคนิคการแพทย์"
    )
    dean_signature.alignment = WD_ALIGN_PARAGRAPH.CENTER
    dean_signature.paragraph_format.space_before = Cm(2.1)
    dean_signature.paragraph_format.keep_together = True
    paragraphs[12]._p.addnext(signature_table._tbl)
    for paragraph in paragraphs[13:15]:
        paragraph._element.getparent().remove(paragraph._element)
    for paragraph in paragraphs[15:]:
        if not paragraph.text.strip() and not paragraph._p.xpath(".//w:drawing"):
            paragraph._element.getparent().remove(paragraph._element)
    table = item_table
    # The supplied template has three sample item rows. Add rows when the
    # claim contains more items, keeping the final row reserved for the total.
    while len(table.rows) - 1 < len(items):
        total_row_xml = table.rows[-1]._tr
        new_row = table.add_row()
        total_row_xml.addprevious(new_row._tr)
    while len(table.rows) - 1 > len(items):
        table._tbl.remove(table.rows[-2]._tr)
    for index, row in enumerate(table.rows[:-1]):
        item = items[index] if index < len(items) else None
        row.cells[0].text = f"{item[0]}. {item[1]}" if item else f"{index + 1}. {PDF_BLANK}"
        row.cells[1].text = item[2] if item else PDF_BLANK
        row.cells[2].text = "บาท"
    total_row = table.rows[-1].cells
    total_label = total_row[0].paragraphs[0]
    total_label.clear()
    total_label.add_run("รวมทั้งสิ้น").underline = True
    total_label.add_run(f"   {context['amount_text']}")
    total_row[1].text = context["amount_numeric"]
    total_row[2].text = "บาท"
    # Apply the same Thai font to every editable text run, including text that
    # was inserted into table cells. This prevents Word font fallback on any
    # part of the document.
    word_font_name = "TH SarabunPSK"

    def apply_word_font(run):
        run.font.name = word_font_name
        run.font.size = Pt(16)
        run._element.get_or_add_rPr().rFonts.set(qn("w:ascii"), word_font_name)
        run._element.get_or_add_rPr().rFonts.set(qn("w:hAnsi"), word_font_name)
        run._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), word_font_name)
        run._element.get_or_add_rPr().rFonts.set(qn("w:cs"), word_font_name)

    normal_style = document.styles["Normal"]
    normal_style.font.name = word_font_name
    normal_style.font.size = Pt(16)
    normal_fonts = normal_style._element.get_or_add_rPr().rFonts
    normal_fonts.set(qn("w:eastAsia"), word_font_name)
    normal_fonts.set(qn("w:cs"), word_font_name)
    for paragraph in document.paragraphs:
        for run in paragraph.runs:
            apply_word_font(run)
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    for run in paragraph.runs:
                        apply_word_font(run)
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def generate_ticket_return(return_detail):
    """สร้างหนังสือส่งใช้เงินยืมจาก CashAdvanceBorrowingTicket โดยเฉพาะ."""
    if not return_detail:
        return b""

    ticket = getattr(return_detail, "borrowing_ticket", None)
    if not ticket:
        return b""

    from .views import get_department_data_service

    borrower = getattr(ticket, "borrower_user", None)
    borrower_org = getattr(getattr(borrower, "personal_info", None), "org", None)
    department_name = getattr(borrower_org, "name", None) or getattr(borrower, "department", None)
    department_name = department_name or PDF_BLANK
    ticket_number = getattr(ticket, "number", None) or PDF_BLANK
    request_purpose = getattr(ticket, "borrowing_ticket_purpose", None) or PDF_BLANK
    return_items = [
        item for item in (getattr(return_detail, "receipt_items", None) or [])
        if not getattr(item, "is_cash", False)
    ]
    amount_value = sum(
        (Decimal(str(item.amount or 0)) for item in return_items),
        Decimal("0.00"),
    )
    amount_numeric = f"{amount_value:,.2f}" if amount_value else PDF_BLANK
    amount_text = bahttext(amount_value) if amount_value else PDF_BLANK

    fiscal_year_label = _format_fiscal_year_for_pdf(getattr(return_detail, "fiscal_year", None))
    reference_number = getattr(ticket, "aip_ref_no", None) or getattr(return_detail, "reference_number", None) or PDF_BLANK
    reference_date = getattr(ticket, "aip_ref_date", None) or getattr(return_detail, "reference_date", None)
    reference_date_label = get_thai_month_year(reference_date) if reference_date else PDF_BLANK
    product_name = getattr(getattr(return_detail, "product_code", None), "name", None) or PDF_BLANK
    cost_center_label = getattr(getattr(return_detail, "cost_center", None), "id", None) or PDF_BLANK
    mission_label = getattr(getattr(return_detail, "iocode", None), "id", None) or PDF_BLANK

    dept_service_data = get_department_data_service(department_name) or {}
    telephone_number = _pdf_telephone_number(
        getattr(borrower_org, "phone_number", None)
        or dept_service_data.get("telephone_number")
        or dept_service_data.get("phone_number")
        or PDF_BLANK
    )
    approver_signatures = _get_leave_approver_signatures(ticket)
    document_context = {
        "title": "Ticket Return Request",
        "department_name": department_name,
        "telephone_number": telephone_number,
        "subject": f"ขออนุมัติเบิกจ่ายพร้อมส่งใช้เงินยืม บย. {ticket_number}",
        "body_paragraphs": [
            f"ตามหนังสือที่ {reference_number} ลงวันที่ {reference_date_label} ซึ่งคณะได้อนุมัติให้ {request_purpose} นั้น",
            f"ในการนี้ {department_name}ดำเนินการดังกล่าวเสร็จสิ้นแล้ว จึงขออนุมัติเบิกค่าใช้จ่าย ในการ{request_purpose} โดยขออนุมัติเบิกค่าใช้จ่ายสำหรับการจัด โครงการดังกล่าว เป็นจำนวน {amount_numeric} บาท ({amount_text}) โดยมีรายละเอียดดังนี้",
        ],
        "items": [
            (
                index,
                getattr(item, "description", None) or PDF_BLANK,
                _pdf_amount(getattr(item, "amount", None)),
            )
            for index, item in enumerate(return_items, 1)
        ],
        "amount_text": amount_text,
        "amount_numeric": amount_numeric,
        "reference_text": (
            f"โดยเบิกจากเงินปีงบประมาณ {fiscal_year_label} ผลผลิต {product_name} รหัสศูนย์ต้นทุน {cost_center_label} รหัสใบสั่งงานภายใน {mission_label} "
            f"เอกสารฉบับนี้ส่งคืนบัญชีเงินยืม บย.{ticket_number} เพื่อทำการขอเบิกเงินคืนต่อไป ดังรายละเอียดตาม เอกสารที่แนบมาพร้อมนี้"
        ),
        "leave_approver_signatures": approver_signatures,
    }
    return _render_with_reportlab_fallback(
        lambda: _render_html_with_chromium(_build_reimbursement_letter_html(document_context)),
        lambda: _render_reimbursement_with_reportlab(document_context),
        "ticket return",
    )


generate_ticket_return_pdf = generate_ticket_return


def _build_fund_request_html(context):
    """Build the MT-Petty Cash-02 form for Playwright Chromium."""
    def escaped(value):
        return html.escape(str(value), quote=True)

    item_rows = "".join(
        "<tr>"
        f'<td class="center">{escaped(index)}</td>'
        f"<td>{escaped(description)}</td>"
        f'<td class="amount">{escaped(amount)}</td>'
        "</tr>"
        for index, description, amount in context["items"]
    )

    def signature_cells(signatures):
        return "".join(
            '<div class="signature-cell">'
            f"<div>{escaped(label)}</div><div class=\"signature-space\"></div>"
            f"<div>{escaped(signature_line)}</div><div>(&nbsp;{escaped(name)}&nbsp;)</div>"
            f"<div>ตำแหน่ง {escaped(position)}</div><div>วันที่ {escaped(date)}</div>"
            "</div>"
            for label, signature_line, name, position, date in signatures
        )

    separator_dots = "." * 260

    return f"""<!doctype html>
<html lang="th">
<head>
<meta charset="utf-8">
<title>{escaped(context['title'])}</title>
<style>
  @font-face {{ font-family: "TH Sarabun New"; src: url("{PDF_REGULAR_FONT_DATA_URI}") format("truetype"); font-weight: 400; }}
  @font-face {{ font-family: "TH Sarabun New"; src: url("{PDF_BOLD_FONT_DATA_URI}") format("truetype"); font-weight: 700; }}
  @font-face {{ font-family: "DejaVu Sans"; src: url("{PDF_CHECKBOX_FONT_DATA_URI}") format("truetype"); }}
  @page {{ size: A4; margin: 0; }}
  :root {{ --form-border: .5px solid #8c8c8c; }}
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; }}
  body {{ font-family: "TH Sarabun New", sans-serif; font-size: 16pt; line-height: 1.12; color: #000; }}
  .page {{ width: 210mm; min-height: 297mm; padding: 5.6mm 15.9mm; margin: 0 auto; }}
  .form-header {{ display: grid; grid-template-columns: 24mm 1fr 36mm; align-items: center; }}
  .logo {{ width: 24.7mm; height: 24.7mm; object-fit: contain; }}
  .form-title {{ text-align: center; font-weight: 700; }}
  .form-code {{ text-align: right; font-size: 13pt; align-self: start; }}
  .dotted-separator {{
    height: 1.5mm;
    margin: 2mm 0;
    overflow: hidden;
    white-space: nowrap;
    font-size: 10pt;
    line-height: .6mm;
    letter-spacing: .25mm;
  }}
  .section-heading {{ display: grid; grid-template-columns: 1fr auto; align-items: start; margin-bottom: .8mm; }}
  .section-meta {{ text-align: right; font-size: 13pt; line-height: 1.2; }}
  .section-body {{ margin-bottom: 1.3mm; }}
  table {{ width: 100%; border-collapse: collapse; table-layout: fixed; }}
  th, td {{ border: var(--form-border); padding: 1mm 1.2mm; vertical-align: middle; }}
  th {{ text-align: center; font-weight: 700; }}
  .item-number {{ width: 17mm; }}
  .item-amount {{ width: 42mm; }}
  .center {{ text-align: center; }}
  .amount {{ text-align: right; white-space: nowrap; }}
  .total-label {{ text-align: right; font-weight: 700; }}
  .signature-grid {{ display: grid; border: var(--form-border); border-right: 0; margin-top: 5mm; break-inside: avoid; }}
  .signature-grid.three {{ grid-template-columns: 1fr 1fr 1.2fr; }}
  .signature-grid.two {{ grid-template-columns: 1fr 1fr; width: 87%; margin-left: auto; margin-right: auto; }}
  .signature-cell {{ border-right: var(--form-border); padding: 1.4mm; text-align: center; min-height: 32mm; }}
  .signature-space {{ height: 6mm; }}
  .section-two {{ margin-top: 1mm; }}
  .recipient {{ margin: 0 0 1mm; }}
  .option {{ margin: 0 0 1mm; text-indent: 24.7mm; text-align: justify; text-justify: inter-word; line-break: strict; }}
  .checkbox {{ font-family: "DejaVu Sans", sans-serif; text-indent: 0; }}
  .footer-note {{ margin-top: 1.5mm; font-size: 11pt; line-height: 1; text-align: center; }}
</style>
</head>
<body>
<main class="page">
  <header class="form-header">
    <img class="logo" src="{PDF_LOGO_DATA_URI}" alt="ตรามหาวิทยาลัยมหิดล">
    <div class="form-title">ใบยืมเงินสดย่อย/ใบเบิกเงินสดย่อย<br>{escaped(context['department'])}</div>
    <div class="form-code">MT-Petty Cash-02</div>
  </header>
  <div class="dotted-separator">{separator_dots}</div>
  <section>
    <div class="section-heading"><strong>ส่วนที่ 1 ใบยืมเงินสดย่อย</strong><div class="section-meta">เลขที่ใบเบิกเงิน {escaped(context['ticket_number'])}<br>วันที่ {escaped(context['date_thai'])}</div></div>
    <div class="section-body">ข้าพเจ้า {escaped(context['requester'])} ตำแหน่ง {escaped(context['requester_position'])} มีความประสงค์ขอยืมเงินสดย่อย<br>เพื่อ{escaped(context['purpose'])} มีรายละเอียดดังนี้</div>
    <table>
      <thead><tr><th class="item-number">ลำดับ</th><th>รายการ</th><th class="item-amount">จำนวนเงิน (บาท)</th></tr></thead>
      <tbody>{item_rows}<tr><td class="total-label" colspan="2">รวมเป็นเงินทั้งสิ้น</td><td class="amount"><strong>{escaped(context['total_amount'])}</strong></td></tr></tbody>
    </table>
    <div class="signature-grid three">{signature_cells(context['section_one_signatures'])}</div>
  </section>
  <div class="dotted-separator">{separator_dots}</div>
  <section class="section-two">
    <div class="section-heading"><strong>ส่วนที่ 2 ใบเบิกเงิน</strong><div class="section-meta">เลขที่ใบเบิกเงิน {escaped(context['ticket_number'])}<br>วันที่ {escaped(context['date_thai'])}</div></div>
    <p class="recipient"><strong>เรียน</strong>&nbsp;&nbsp;{escaped(context['head_position'])}</p>
    <p class="option"><span class="checkbox">{escaped(context['petty_checkbox'])}</span> {escaped(context['petty_text'])}</p>
    <p class="option"><span class="checkbox">{escaped(context['interest_checkbox'])}</span> {escaped(context['interest_text_before'])}&nbsp;<span class="checkbox">{escaped(context['june_checkbox'])}</span> งวดเดือน มิถุนายน พ.ศ. {escaped(context['period_year'])}&nbsp;<span class="checkbox">{escaped(context['december_checkbox'])}</span> งวดเดือน ธันวาคม พ.ศ. {escaped(context['period_year'])}<br>{escaped(context['interest_text_after'])}</p>
    <div class="signature-grid two">{signature_cells(context['section_two_signatures'])}</div>
    <div class="footer-note">หมายเหตุ: ใบเสร็จแต่ละใบจะต้องมียอดไม่เกิน -20,000- บาท</div>
  </section>
</main>
</body>
</html>"""


def generate_fund_request_pdf(fund_request):
    """Generate the MT-Petty Cash-02 form with Playwright Chromium."""
    form_type = str(fund_request.form_type or "")
    is_interest_form = form_type == FUND_REQUEST_FORM_INTEREST
    is_borrowing_form = form_type == FUND_REQUEST_FORM_BORROWING_TICKET
    borrowing_ticket = getattr(fund_request, "borrowing_ticket", None)

    date_thai = (
        get_thai_month_year(fund_request.request_date)
        if getattr(fund_request, "request_date", None)
        else PDF_BLANK
    )
    requester_user = _get_user_by_id(getattr(fund_request, "requester_id", None))
    requester = getattr(requester_user, "name", "") or PDF_BLANK
    requester_pos = getattr(requester_user, "position", "") or PDF_BLANK
    purpose = fund_request.purpose or PDF_BLANK
    ticket_number = fund_request.ticket_number or PDF_BLANK

    if is_borrowing_form and borrowing_ticket:
        requester = borrowing_ticket.borrower_name or requester
        requester_user = getattr(borrowing_ticket, "borrower_user", None) or _get_user_by_id(getattr(borrowing_ticket, "borrower_id", None))
        requester_pos = getattr(requester_user, "position", "") or requester_pos
        purpose = f"เบิกเงินยืมผ่านบัญชีเงินสดย่อยตามใบยืมเงิน บ.ย. {_pdf_text(borrowing_ticket.number)}"

    # Resolve the organization by its stable ID; department_name is legacy display data.
    org = db.session.query(Org).get(getattr(fund_request, "org_id", None))
    dept_lookup = getattr(fund_request, "org_id", None) or getattr(org, "name", None)
    dept_info = get_department_info_from_api(dept_lookup)
    head_name, head_position = _get_head_signature(fund_request=fund_request)
    request_setting = getattr(fund_request, "petty_cash_setting", None)
    if request_setting is None and getattr(fund_request, "petty_cash_setting_id", None):
        request_setting = db.session.query(PettyCashSetting).get(fund_request.petty_cash_setting_id)
    custodian_user = _get_user_by_id(getattr(request_setting, "custodian_id", None))
    custodian_name = _pdf_text(
        getattr(custodian_user, "name", None)
        or getattr(custodian_user, "fullname", None)
        or dept_info.get("custodian")
    )
    custodian_position = _pdf_text(
        getattr(custodian_user, "position", None)
        or dept_info.get("position")
    )

    creator_id = getattr(fund_request, "creator_id", None)
    requester_id = getattr(fund_request, "requester_id", None)
    custodian_id = getattr(request_setting, "custodian_id", None)
    confirmed_by_id = getattr(fund_request, "confirmed_by_id", None)
    approved_by_id = getattr(fund_request, "approved_by_id", None)
    created_at = getattr(fund_request, "created_at", None)
    confirmed_at = getattr(fund_request, "confirmed_at", None)
    approved_at = getattr(fund_request, "approved_at", None)

    creator_user = (
        getattr(fund_request, "creator", None)
        or _get_user_by_id(creator_id)
    )
    confirmed_user = (
        getattr(fund_request, "confirmed_by", None)
        or _get_user_by_id(confirmed_by_id)
    )
    approved_user = (
        getattr(fund_request, "approved_by", None)
        or _get_user_by_id(approved_by_id)
    )

    requester_signature_user = None
    requester_signed_at = None
    if creator_id == requester_id and created_at:
        requester_signature_user = creator_user
        requester_signed_at = created_at
    elif confirmed_by_id == requester_id and confirmed_at:
        requester_signature_user = confirmed_user
        requester_signed_at = confirmed_at

    custodian_signature_user = None
    custodian_signed_at = None
    if creator_id == custodian_id and created_at:
        custodian_signature_user = creator_user
        custodian_signed_at = created_at
    elif confirmed_by_id == custodian_id and confirmed_at:
        custodian_signature_user = confirmed_user
        custodian_signed_at = confirmed_at

    approver_signature_user = approved_user if approved_by_id and approved_at else None

    def signature_date(value):
        if not value:
            return "................................................."
        date_value = value.date() if isinstance(value, datetime) else value
        return get_thai_month_year(date_value)

    requester_signature_date = signature_date(requester_signed_at)
    custodian_signature_date = signature_date(custodian_signed_at)
    approver_signature_date = signature_date(
        approved_at if approver_signature_user is not None else None
    )
    signature_placeholder = "......................................................."
    requester_signature_line = (
        _thai_signature_name(requester_signature_user) or signature_placeholder
    )
    custodian_signature_line = (
        _thai_signature_name(custodian_signature_user) or signature_placeholder
    )
    head_signature_line = (
        _thai_signature_name(approver_signature_user) or signature_placeholder
    )

    amount_source = fund_request.amount
    if amount_source is None and borrowing_ticket:
        amount_source = borrowing_ticket.required_budget
    amount_val = float(amount_source) if amount_source is not None else None
    amount_str = _pdf_amount(amount_val)
    amount_text_th = bahttext(amount_val) if amount_val is not None else PDF_BLANK

    dept_display = getattr(org, "name", None) or missing_department_notice()
    items = fund_request.items if hasattr(fund_request, 'items') and fund_request.items else []
    item_rows = []
    total_amount = Decimal("0.00")
    has_total_amount = False

    if is_borrowing_form and not items and borrowing_ticket:
        ticket_no = getattr(borrowing_ticket, "number", None) or PDF_BLANK
        ticket_amount = borrowing_ticket.required_budget
        if ticket_amount is None:
            ticket_amount = amount_val
        item_rows.append((
            "1",
            f"เบิกเงินยืมผ่านบัญชีเงินสดย่อยตามใบยืมเงิน บ.ย. {ticket_no}",
            _pdf_amount(ticket_amount),
        ))
        total_amount = Decimal(str(ticket_amount)) if ticket_amount is not None else Decimal("0.00")
        has_total_amount = ticket_amount is not None
    elif not is_interest_form and items:
        for idx, item in enumerate(items, 1):
            amt = Decimal(str(item.amount or 0))
            total_amount += amt
            has_total_amount = has_total_amount or item.amount is not None
            item_rows.append((
                str(idx),
                item.description or PDF_BLANK,
                _pdf_amount(item.amount),
            ))
    else:
        item_rows.append((PDF_BLANK, PDF_BLANK, PDF_BLANK))

    dept_name = getattr(org, "name", None) or missing_department_notice()
    today = datetime.now().date()
    current_fiscal_year = today.year + 1 if today.month >= 10 else today.year
    setting = (
        db.session.query(PettyCashSetting)
        .filter_by(org_id=getattr(org, "id", None), fiscal_year=current_fiscal_year, valid=True)
        .first()
    )
    request_account_number = (
        getattr(borrowing_ticket, "account_number", None)
        or getattr(setting, "account_number", None)
        or ""
    )
    bank_account_info = _get_bank_account_info_for_account_number(request_account_number)
    acc_num = (
        bank_account_info.account_number
        if bank_account_info and bank_account_info.account_number
        else (request_account_number or PDF_BLANK)
    )
    acc_name = (
        bank_account_info.thai_name
        if bank_account_info and bank_account_info.thai_name
        else PDF_BLANK
    )
    chk_box = "☐"
    chk_box_checked = "☑"

    if not is_interest_form:
        box_petty_cash = chk_box_checked
        p_dept_1 = dept_name
        p_acc_1 = acc_num
        p_amt_str_1 = f"-{amount_str}-" if amount_str.strip() else PDF_BLANK
        p_amt_text_1 = amount_text_th
        p_borrow_no = ticket_number
        if is_borrowing_form:
            approval_document_date = (
                getattr(borrowing_ticket, "borrowing_approval_date", None)
                if borrowing_ticket else None
            )
            p_borrow_date = get_thai_month_year(approval_document_date)
        else:
            p_borrow_date = date_thai
        p_borrower_name = requester

        box_interest = chk_box
        box_june = chk_box
        box_dec = chk_box
        p_period_yr = date_thai.split()[-1] if date_thai.strip() else today.year + 543 # current year if none
        p_dept_2 = dept_name
        p_acc_2 = ".................."
        p_amt_str_2 = ".................."
        p_amt_text_2 = ".................."

    else:
        box_petty_cash = chk_box
        p_dept_1 = ".................."
        p_acc_1 = acc_num
        p_amt_str_1 = ".................."
        p_amt_text_1 = ".................."
        p_borrow_no = ticket_number
        p_borrow_date = ".................."
        p_borrower_name = ".................."

        # ส่วนดอกเบี้ยเติมข้อมูลจริง
        box_interest = chk_box_checked

        # รองรับทั้งค่าเก่าแบบ "มิถุนายน พ.ศ. 2567" และค่าใหม่แบบ "06/2567"
        period_value = str(fund_request.period_year or "")
        period_label = _format_interest_period_label(period_value)

        # เช็คการติ๊กเลือกงวด
        box_june = chk_box_checked if period_value.startswith("06/") or "มิถุนายน" in period_label else chk_box
        box_dec = chk_box_checked if period_value.startswith("12/") or "ธันวาคม" in period_label else chk_box

        # สกัดเฉพาะเลขปี พ.ศ. ออกมาจากสตริง (เช่น "2567")
        year_match = re.search(r'\d{4}', period_label or period_value)
        p_period_yr = year_match.group(0) if year_match else today.year + 543 # current year if none

        p_dept_2 = dept_name
        p_acc_2 = acc_num
        p_amt_str_2 = f"-{amount_str}-" if amount_str.strip() else PDF_BLANK
        p_amt_text_2 = amount_text_th

    context = {
        "title": f"MT-Petty-Cash-02_{fund_request.ticket_number}",
        "department": dept_display,
        "ticket_number": ticket_number,
        "date_thai": date_thai,
        "requester": requester,
        "requester_position": requester_pos,
        "purpose": purpose if not is_interest_form else PDF_BLANK,
        "items": item_rows,
        "total_amount": _pdf_amount(total_amount if has_total_amount else None),
        "section_one_signatures": [
            ("ลงชื่อผู้ขอยืม", requester_signature_line, requester, requester_pos, requester_signature_date),
            ("ลงชื่อผู้เก็บรักษาเงินสดย่อย", custodian_signature_line, custodian_name, custodian_position, custodian_signature_date),
            ("ลงชื่อผู้อนุมัติ", head_signature_line, head_name, head_position, approver_signature_date),
        ],
        "head_position": head_position,
        "petty_checkbox": box_petty_cash,
        "petty_text": (
            f"ขออนุมัติเบิกเงินสดย่อยจากบัญชี{acc_name} เลขที่บัญชี {p_acc_1} "
            f"เป็นจำนวนเงิน {p_amt_str_1} บาท ({p_amt_text_1}) ตามใบยืมเงินสดย่อยเลขที่ "
            f"{p_borrow_no} ลงวันที่ {p_borrow_date} โดยมี {p_borrower_name} เป็นผู้ยืม"
        ),
        "interest_checkbox": box_interest,
        "june_checkbox": box_june,
        "december_checkbox": box_dec,
        "period_year": p_period_yr,
        "interest_text_before": "ขออนุมัติเบิกดอกเบี้ย",
        "interest_text_after": (
            f"จากบัญชี {p_dept_2} เลขที่บัญชี {p_acc_1} ชื่อบัญชี {acc_name} "
            f"เป็นจำนวนเงิน {p_amt_str_2} บาท ({p_amt_text_2}) และขออนุมัตินำส่งดอกเบี้ย"
            "เข้าเป็นเงินรายได้คณะฯ โอนเข้าบัญชี เลขที่ 016-300-325-6 ชื่อบัญชีมหาวิทยาลัยมหิดล"
        ),
        "section_two_signatures": [
            ("ลงชื่อผู้เก็บรักษาเงินสดย่อย", custodian_signature_line, custodian_name, custodian_position, custodian_signature_date),
            ("ลงชื่อผู้อนุมัติ", head_signature_line, head_name, head_position, approver_signature_date),
        ],
    }
    return _render_with_reportlab_fallback(
        lambda: _render_html_with_chromium(_build_fund_request_html(context)),
        lambda: _render_fund_request_with_reportlab(context),
        "fund request",
    )


def generate_petty_cash_ledger_pdf(*, setting, month_start, ledger_items):
    """Render the existing 17-column monthly ledger as landscape A4 pages."""
    from reportlab.lib.pagesizes import landscape
    from reportlab.platypus import LongTable
    from decimal import Decimal

    ledger_items = list(ledger_items)

    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=landscape(A4), leftMargin=20,
                            rightMargin=20, topMargin=60, bottomMargin=28)
    body = ParagraphStyle("LedgerBody", fontName="Sarabun", fontSize=9,
                          leading=11, wordWrap="CJK")
    center = ParagraphStyle("LedgerCenter", parent=body, alignment=TA_CENTER)
    right = ParagraphStyle("LedgerRight", parent=body, alignment=TA_RIGHT)
    header = ParagraphStyle("LedgerHeader", parent=center, fontName="SarabunBold")

    def cell(value, style=body):
        return Paragraph(_pdf_text(value), style)

    def heading(value):
        return Paragraph(value, header)

    def amount(row, key):
        value = row.get(key) or 0
        return cell(f"{value:,.2f}" if value > 0 else PDF_BLANK, right)

    rows = [
        [heading(text) for text in [
            "(1)<br/>เดือน / ปี", "(2)<br/>วันที่", "(3)<br/>รายการ",
            "(4)<br/>เลขที่หนังสืออนุมัติเบิกค่าใช้จ่าย", "(5)<br/>เงินฝากธนาคาร", "",
            "(6)<br/>เงินสด", "", "(7-11)<br/>รายละเอียดรายจ่ายต่าง ๆ", "", "", "", "", "",
            "(12)<br/>โอนคืนบัญชีหน่วย", "(13)<br/>ยอดเงินคงเหลือ", "วันที่ส่งเอกสารเบิก"]],
        [heading(text) for text in ["", "", "", "", "รับ", "จ่าย", "รับ", "จ่าย",
            f"(7)<br/>{CATEGORY_LABELS[1]}", f"(8)<br/>{CATEGORY_LABELS[2]}", f"(9)<br/>{CATEGORY_LABELS[3]}",
            f"(10)<br/>{CATEGORY_LABELS[4]}", f"(11)<br/>{CATEGORY_LABELS[5]}", "", "", "", ""]],
        [heading(text) for text in ["", "", "", "", "", "", "", "", "", "", "", "",
                                   "รายการ", "จำนวนเงิน", "", "", ""]],
    ]
    commands = [
        ("GRID", (0, 0), (-1, -1), 0.4, colors.black),
        ("BACKGROUND", (0, 0), (-1, 2), colors.HexColor("#f0f1f2")),
        ("VALIGN", (0, 0), (-1, 2), "MIDDLE"),
        ("VALIGN", (0, 3), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("SPAN", (4, 0), (5, 0)), ("SPAN", (6, 0), (7, 0)),
        ("SPAN", (8, 0), (13, 0)), ("SPAN", (12, 1), (13, 1)),
    ]
    commands += [("SPAN", (col, 0), (col, 2)) for col in [0, 1, 2, 3, 14, 15, 16]]
    commands += [("SPAN", (col, 1), (col, 2)) for col in range(4, 12)]
    for row in ledger_items:
        receipt_date = row.get("receipt_date")
        created_at = row.get("created_at")
        balance = row.get("running_balance")
        rows.append([
            cell(receipt_date.strftime("%m/%Y") if receipt_date else PDF_BLANK, center),
            cell(1 if row.get("is_opening_row") else receipt_date.day if receipt_date else PDF_BLANK, center),
            cell(row.get("description")), cell(row.get("doc_number") or PDF_BLANK),
            amount(row, "bank_income"), amount(row, "bank_expense"), "", "",
            *[amount(row, key) for key in ["cat_7", "cat_8", "cat_9", "cat_10"]],
            cell(row.get("custom_category") or PDF_BLANK), amount(row, "cat_11"), amount(row, "cat_12"),
            cell(f"{_pdf_amount(balance)}" if balance is not None else PDF_BLANK, right),
            cell(created_at.strftime("%d/%m/%Y") if created_at else PDF_BLANK, center),
        ])
    if len(rows) == 3:
        rows.append([cell(PDF_BLANK, center)] + [""] * 16)
        commands.append(("SPAN", (0, 3), (-1, 3)))
    widths = [33, 23, 100, 63, 49, 49, 28, 28, 44, 44, 44, 46, 56, 44, 47, 53, 50]
    widths = [width * doc.width / sum(widths) for width in widths]
    # Include the opening balance, exactly as displayed in the bank receipt column.
    total_income = sum((Decimal(str(row.get("bank_income") or 0)) for row in ledger_items), Decimal("0"))
    total_expense = sum((Decimal(str(row.get("bank_expense") or 0)) for row in ledger_items), Decimal("0"))
    totals = [""] * 17
    totals[3] = cell("รวมทั้งสิ้น", right)
    totals[4] = cell(f"{total_income:,.2f}", right)
    totals[5] = cell(f"{total_expense:,.2f}", right)
    totals[15] = cell(f"{total_income - total_expense:,.2f}", right)
    totals_table = Table([totals], colWidths=widths)
    totals_table.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    department = str(setting.department_name or PDF_BLANK)
    info = get_department_info_from_api(setting.department_name)
    custodian_name = str(info.get("custodian") or PDF_BLANK)
    custodian_position = str(info.get("position") or PDF_BLANK)
    head_name, head_position = _get_head_signature(setting=setting)
    signature_style = ParagraphStyle("LedgerSignature", parent=center, fontSize=11, leading=14)
    dotted_line = ".......................................................<br/>"
    signatures = Table([[
        Paragraph(dotted_line + f"({custodian_name})<br/>ตำแหน่ง {custodian_position} - ผู้เก็บรักษาเงินสดย่อย{department}", signature_style),
        Paragraph(dotted_line + f"({head_name})<br/>ตำแหน่ง {head_position}", signature_style),
        Paragraph(dotted_line + "(&nbsp;" + "&nbsp;" * 55 + ")<br/>ตำแหน่ง นักวิชาการเงินและบัญชี", signature_style),
    ]], colWidths=[doc.width * 0.38, doc.width * 0.30, doc.width * 0.32])
    signatures.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 28),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 12),
    ]))
    # Keep totals and all signatures on the final ledger page, outside the grid.
    commands[0] = ("GRID", (0, 0), (-1, len(rows) - 1), 0.4, colors.black)
    footer_index = len(rows)
    rows.append([[totals_table, signatures]] + [""] * 16)
    commands.extend([
        ("SPAN", (0, footer_index), (-1, footer_index)),
        ("NOSPLIT", (0, footer_index), (-1, footer_index)),
        ("LEFTPADDING", (0, footer_index), (-1, footer_index), 0),
        ("RIGHTPADDING", (0, footer_index), (-1, footer_index), 0),
        ("TOPPADDING", (0, footer_index), (-1, footer_index), 0),
        ("BOTTOMPADDING", (0, footer_index), (-1, footer_index), 0),
    ])
    table = LongTable(rows, colWidths=widths, repeatRows=3, splitByRow=1, splitInRow=1)
    table.setStyle(TableStyle(commands))

    def page_header(canvas, document):
        canvas.saveState()
        width, height = landscape(A4)
        title_style = ParagraphStyle("LedgerTitle", parent=center, fontSize=12, leading=14)
        month_label = get_thai_month_year(month_start).split(" ", 1)[1]
        title = Paragraph(
            "<b>ทะเบียนคุมเงินสดย่อย</b><br/>"
            f"{setting.department_name or PDF_BLANK} ประจำเดือน "
            f"{month_label}", title_style)
        _, title_height = title.wrap(document.width, 40)
        title.drawOn(canvas, document.leftMargin, height - 18 - title_height)
        canvas.setFont("Sarabun", 9)
        canvas.drawRightString(width - 20, height - 12, "MT-Petty Cash-003")
        canvas.drawRightString(width - 20, 14, f"หน้า {document.page}")
        canvas.restoreState()

    doc.build([table], onFirstPage=page_header, onLaterPages=page_header)
    return output.getvalue()


def append_petty_cash_monthly_attachments(report_pdf, *, setting, month_start,
                                         ledger_items, fund_requests):
    """Keep the report intact, then append the ledger and each month's request."""
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    def append(data):
        reader = PdfReader(BytesIO(data))
        for page in reader.pages:
            writer.add_page(page)

    append(report_pdf)
    append(generate_petty_cash_ledger_pdf(setting=setting, month_start=month_start,
                                          ledger_items=ledger_items))
    # Defend the public helper against accidentally attaching other months.
    monthly_requests = [fr for fr in fund_requests if fr.request_date
                        and (fr.request_date.year, fr.request_date.month)
                        == (month_start.year, month_start.month)]
    for fund_request in sorted(monthly_requests, key=lambda fr: (fr.request_date, fr.id)):
        append(generate_fund_request_pdf(fund_request))
    writer.add_metadata({"/Title": f"Petty Cash Monthly Report {month_start:%Y-%m}"})
    output = BytesIO()
    writer.write(output)
    writer.close()
    return output.getvalue()


def build_reminder_letter(
    ticket, *, target_date, remaining_amount, dean_name=None,
    header_department_name=None, header_telephone=None,
):
    """Capture the values shown in one overdue borrowing reminder."""
    amount = Decimal(str(remaining_amount)).quantize(Decimal("0.01"))
    if not ticket.due_date or ticket.due_date >= target_date or amount <= 0:
        raise ValueError("Only overdue tickets with an outstanding balance can be printed")
    number = (ticket.number or "").strip()
    borrower_name = (ticket.borrower_name or "").strip()
    if not number or not borrower_name:
        raise ValueError(f"Ticket {ticket.id} has no number or borrower name")
    if not header_department_name:
        borrower_org = getattr(
            getattr(getattr(ticket, "borrower_user", None), "personal_info", None),
            "org", None,
        )
        header_org = getattr(borrower_org, "parent", None) or borrower_org
        header_department_name = getattr(header_org, "name", None) or PDF_BLANK
        header_telephone = (
            getattr(borrower_org, "phone_number", None)
            or getattr(header_org, "phone_number", None)
        )
    approval_date = ticket.borrowing_approval_date
    if approval_date:
        date_phrase = f"ลงวันที่ {thai_long_date(approval_date)}"
    else:
        # An imported ticket's approved_at is the payment date, not the
        # contract date requested by the reference letter.
        date_phrase = f"ลงวันที่ {PDF_BLANK}"
    return {
        "ticket_number": number,
        "borrower_name": borrower_name,
        "date_phrase": date_phrase,
        "due_date": thai_long_date(ticket.due_date),
        "target_date": thai_long_date(target_date),
        "overdue_days": (target_date - ticket.due_date).days,
        "remaining_amount": amount,
        "amount_text": bahttext(amount),
        "dean_name": (dean_name or "").strip(),
        "header_department_name": header_department_name,
        "telephone_number": _pdf_telephone_number(header_telephone or PDF_BLANK),
    }


def _overdue_reminder_paragraphs(letter):
    """Preserve the reference letter's wording, bold runs and underline."""
    e = lambda value: html.escape(str(value), quote=True)
    return (
        "ตามที่ คณะเทคนิคการแพทย์ ได้มีการจ่ายเงินยืมตามสัญญาการยืมเงินเลขที่ "
        f"{e(letter['ticket_number'])} {e(letter['date_phrase'])} "
        f"ซึ่งได้ครบกำหนดส่งคืนเมื่อวันที่ {e(letter['due_date'])} แล้วนั้น",
        "บัดนี้ได้ล่วงเลยกำหนดระยะเวลาการส่งคืนเงินดังกล่าว ณ วันที่ "
        f"{e(letter['target_date'])} เป็น<b>ระยะเวลา {letter['overdue_days']} วัน</b> "
        "ตามสัญญาที่ท่านลงนามไว้ (ตามเอกสารแนบ) โดยมียอดคงค้าง "
        f"เป็นจำนวนเงินรวมทั้งสิ้น {letter['remaining_amount']:,.2f} บาท "
        f"({e(letter['amount_text'])})",
        "ทางคณะเทคนิคการแพทย์ จึงใคร่ขอให้ท่านโปรดส่งคืนภายใน 15 วันหลังจากได้รับหนังสือฉบับนี้ "
        "หากไม่สามารถคืนภายใน 60 วัน หลังครบกำหนดตามสัญญา ต้องทำ"
        "<u width=\"0.35\">หนังสือชี้แจงเหตุผลที่ชัดเจนและส่งล่วงหน้า 7 วัน</u> "
        "<b>หากไม่ดำเนินการตามกำหนด คณะฯ จะดำเนินการหักเงินเดือน ค่าจ้าง เบี้ยหวัด "
        "บำเหน็จ บำนาญ หรือเงินอื่นใดตามที่ท่านได้ลงนามในสัญญาการยืมเงิน</b> "
        "ทั้งนี้หากท่านดำเนินการส่งใช้เงินยืมแล้วในระหว่างการจัดส่งหนังสือฉบับนี้ "
        "ต้องขออภัยมา ณ โอกาสนี้",
        "จึงเรียนมาเพื่อโปรดดำเนินการด้วย จักเป็นพระคุณยิ่ง",
    )


def _build_overdue_reminders_html(letters):
    """Lay out the source letter on A4 using the existing PDF assets."""
    pages = []
    for letter in letters:
        paragraphs = _overdue_reminder_paragraphs(letter)
        pages.append(f"""
<main class="letter-page">
  {_letterhead_html(letter['header_department_name'], letter['telephone_number'])}
  {_letter_document_info_html('ขอความอนุเคราะห์เร่งรัดการส่งใช้เงินยืม', letter['borrower_name'], date=letter['target_date'])}
  <section class="letter-body">
    <p>{paragraphs[0]}</p>
    <p>{paragraphs[1]}</p>
    <p>{paragraphs[2]}</p>
    <p class="government-text">{paragraphs[3]}</p>
    {_letter_signature_html(letter['dean_name'] or '................................................', 'คณบดีคณะเทคนิคการแพทย์', class_name='signature')}
  </section>
</main>""")
    return f"""<!doctype html>
<html lang="th"><head><meta charset="utf-8"><title>หนังสือเร่งรัดการส่งใช้เงินยืม</title>
<style>
@font-face {{ font-family: SarabunPDF; src: url("{PDF_REGULAR_FONT_DATA_URI}") format("truetype"); font-weight: 400; }}
@font-face {{ font-family: SarabunPDF; src: url("{PDF_BOLD_FONT_DATA_URI}") format("truetype"); font-weight: 700; }}
@page {{ size: A4; margin: 0; }}
* {{ box-sizing: border-box; }}
html, body {{ margin: 0; padding: 0; color: #000; font-family: SarabunPDF, sans-serif; }}
  .letter-page {{ width: 210mm; min-height: 297mm; break-after: page; page-break-after: always; padding: 7.8mm 19.4mm; font-size: 15.5pt; line-height: 1.28; }}
.letter-page:last-child {{ break-after: auto; page-break-after: auto; }}
{_LETTERHEAD_HTML_CSS}
{_LETTER_DOCUMENT_INFO_CSS}
.letter-body {{ margin: 4mm .6mm 0; text-align: justify; text-justify: inter-word; }}
.letter-body p {{ margin: 0 0 2.1mm; text-indent: 25mm; }}
.letter-body .government-text {{ margin-bottom: 0; }}
.letter-body b {{ font-weight: 700; }}
.letter-body u {{ text-decoration: underline; text-decoration-thickness: 0.4px; text-underline-offset: 1px; }}
.signature {{ margin-top: {SIGNATURE_FIRST_GAP_MM}mm; margin-left: 51%; text-align: center; line-height: 1.3; break-inside: avoid; }}
</style></head><body>{''.join(pages)}</body></html>"""


def _render_overdue_reminders_with_reportlab(letters):
    """Fallback when Chromium is unavailable, retaining source emphasis."""
    pdfmetrics.registerFontFamily("Sarabun", normal="Sarabun", bold="SarabunBold")
    output = BytesIO()
    doc = SimpleDocTemplate(
        output, pagesize=A4, leftMargin=68, rightMargin=50,
        topMargin=16, bottomMargin=38,
        title="หนังสือเร่งรัดการส่งใช้เงินยืม",
    )
    # Do not use CJK wrapping here. ReportLab treats many CJK-split lines as
    # hard breaks, which prevents TA_JUSTIFY from distributing word spacing.
    # The regular wrapper can handle the Thai spaces in these paragraphs and
    # allows justification to work on every non-final line.
    normal = ParagraphStyle("OverdueNormal", fontName="Sarabun", fontSize=15.5, leading=21)
    center = ParagraphStyle("OverdueCenter", parent=normal, alignment=TA_CENTER)
    body = ParagraphStyle("OverdueBody", parent=normal, alignment=TA_JUSTIFY, firstLineIndent=70, spaceAfter=8)
    closing_style = ParagraphStyle("OverdueClosing", parent=body, spaceAfter=0)
    story = []
    for index, letter in enumerate(letters):
        if index:
            story.append(PageBreak())
        story.extend([
            _build_global_header(
                letter["header_department_name"],
                letter["telephone_number"],
                styles["ThaiRight"],
                logo_size=73,
            ),
            Spacer(1, 13 + normal.leading),
        ])
        story.extend([
            _rl_document_info(
                "ขอความอนุเคราะห์เร่งรัดการส่งใช้เงินยืม",
                letter["borrower_name"], doc.width, normal,
                date=letter["target_date"],
            ),
            Spacer(1, 17),
        ])
        paragraphs = _overdue_reminder_paragraphs(letter)
        for index, paragraph in enumerate(paragraphs):
            story.append(Paragraph(paragraph, closing_style if index == len(paragraphs) - 1 else body))
        story.append(Spacer(1, SIGNATURE_FIRST_GAP))
        story.append(_letter_signature_paragraph(
            letter["dean_name"] or "................................................",
            "คณบดีคณะเทคนิคการแพทย์", center,
        ))
    doc.build(story)
    return output.getvalue()


def generate_overdue_reminders_pdf(letters):
    """Create a combined PDF with one reminder page per overdue ticket."""
    if not letters:
        raise ValueError("No overdue letters to generate")
    return _render_with_reportlab_fallback(
        lambda: _render_html_with_chromium(_build_overdue_reminders_html(letters)),
        lambda: _render_overdue_reminders_with_reportlab(letters),
        "overdue borrowing reminders",
    )
