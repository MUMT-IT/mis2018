"""Build the billing workbook from checked-in ComHealth records."""
import io
import re
from decimal import Decimal

import xlsxwriter


# Fixed test headings and government codes follow the supplied workbook.
STANDARD_TESTS = [
    ('32204', 'GLU : Glucose', ('GTT2', 'GLU', 'GLUCOSE')),
    ('32201', 'BUN', ('BUN',)),
    ('32202', 'CRE : Creatinine', ('CRE', 'CREATININE')),
    ('32501', 'Chol : Total Cholesterol', ('CHO', 'CHOL', 'CHOLESTEROL')),
    ('32502', 'TG : Triglyceride', ('TG', 'TRIGLYCERIDE')),
    ('32205', 'UA : Uric Acid', ('UA', 'URICACID')),
    ('32310', 'AST : SGOT', ('AST', 'SGOT')),
    ('32311', 'ALT : SGPT', ('ALT', 'SGPT')),
    ('32309', 'ALK : Alkaline Phosphatase', ('ALK', 'ALP', 'ALKALINEPHOSPHATASE')),
    ('30101', 'CBC', ('CBC',)),
    ('31001', 'Urine Analysis', ('U1', 'UAURINE', 'URINE', 'URINEANALYSIS', 'URINALYSIS')),
    ('รหัส 31201,รหัส 31203', 'Stool : Parasite,Occult Blood', ('SXM7', 'OCBL', 'STOOL', 'STOOLPARASITE', 'STOOLOCCULTBLOOD')),
    ('', 'X-ray', ('XRAY', 'CHESTXRAY', 'CXR')),
    ('HDL-C', 'HDLC', ('HDLC',)),
    ('LDL-C (Calculated)', 'LDL2', ('LDL2',)),
]
HEADERS = ['ลำดับ', 'LAB', 'คำนำหน้า', 'ชื่อ-นามสกุล', 'อายุ', 'บัตรประชาชน',
           'รหัสพนักงาน', 'สำนัก', 'กอง', 'แผนก', 'สถานะภาพ', 'note']


def _key(value):
    return re.sub(r'[^A-Z0-9]', '', str(value or '').upper())


def _standard_index(test):
    gov = _key(test.gov_code)
    code = _key(test.code)
    # Codes identify a test more precisely than the descriptive name.
    for i, (gov_codes, _, aliases) in enumerate(STANDARD_TESTS):
        if gov and gov in (('31201', '31203') if i == 11 else (_key(gov_codes),)):
            return i
        if code and code in aliases:
            return i
    return None


def build_billing_workbook(service, records, frozen_prices, citizen_id, receipt_codes, receipt_link):
    """Return workbook bytes; frozen_prices=None means legacy current prices."""
    extra_tests = {}
    for record in records:
        for item in record.ordered_tests:
            if item.test and _standard_index(item.test) is None:
                extra_tests[item.test.id] = item.test
    extras = sorted(extra_tests.values(), key=lambda t: ((t.name or '').casefold(), t.id))
    extra_positions = {test.id: i for i, test in enumerate(extras)}
    grouped = {}
    for record in records:
        customer = record.customer
        label = customer.emptype.name if customer and customer.emptype and customer.emptype.name else 'ไม่ระบุประเภท'
        grouped.setdefault(label, []).append(record)
    output = io.BytesIO()
    workbook = xlsxwriter.Workbook(output, {'in_memory': True, 'strings_to_formulas': False, 'strings_to_urls': False})
    header = workbook.add_format({'bold': True, 'bg_color': '#DCE6F1', 'border': 1, 'text_wrap': True, 'valign': 'vcenter'})
    cell = workbook.add_format({'border': 1, 'valign': 'top'})
    money = workbook.add_format({'border': 1, 'num_format': '#,##0.00', 'valign': 'top'})
    paid_money = workbook.add_format({'border': 1, 'num_format': '#,##0.00', 'font_color': '#0000FF', 'valign': 'top'})
    link = workbook.add_format({'border': 1, 'font_color': '#0563C1', 'underline': 1, 'valign': 'top'})
    title = workbook.add_format({'bold': True, 'font_size': 12})
    used_names = {'alldata'}

    def sheet_name(name):
        base = re.sub(r'[\[\]:*?/\\\x00-\x1f]', ' ', name).strip(" '") or 'ไม่ระบุประเภท'
        base = base[:31].strip(" '") or 'ประเภท'
        candidate, number = base, 2
        while candidate.casefold() in used_names:
            suffix = ' ({})'.format(number)
            candidate = base[:31-len(suffix)].rstrip(" '") + suffix
            number += 1
        used_names.add(candidate.casefold())
        return candidate

    def write_sheet(name, rows):
        sheet = workbook.add_worksheet(name)
        sheet.freeze_panes(3, 4)
        sheet.set_column(0, 0, 8); sheet.set_column(1, 2, 16); sheet.set_column(3, 3, 30)
        sheet.set_column(4, len(HEADERS) - 1, 16)
        sheet.set_column(len(HEADERS), len(HEADERS) + len(STANDARD_TESTS) + len(extras), 18)
        sheet.set_row(2, 42)
        sheet.write_string(0, 0, service.location or '', title)
        if service.date:
            sheet.write_string(0, 2, '{:02d}/{:02d}/{}'.format(service.date.day, service.date.month, service.date.year + 543))
        sheet.write_string(0, 4, 'ราคาตรึงของรอบ' if frozen_prices is not None else 'รอบเก่า: ใช้ราคาปัจจุบัน')
        columns = HEADERS + [item[1] for item in STANDARD_TESTS] + [test.code or test.name or str(test.id) for test in extras]
        columns.append('เลขที่ใบเสร็จ')
        for i, (_, _, _) in enumerate(STANDARD_TESTS):
            sheet.write_string(1, len(HEADERS) + i, STANDARD_TESTS[i][0], header)
        for i, test in enumerate(extras):
            sheet.write_string(1, len(HEADERS) + len(STANDARD_TESTS) + i, test.name or '', header)
        for col, heading in enumerate(columns):
            sheet.write_string(2, col, heading, header)
        sheet.autofilter(2, 0, max(2, len(rows) + 2), len(columns) - 1)
        for row_num, record in enumerate(rows, 1):
            customer = record.customer
            dept = customer.dept.name if customer and customer.dept else ''
            division = customer.division.name if customer and customer.division else ''
            values = [row_num, record.labno or '', customer.title or '' if customer else '',
                      ' '.join(filter(None, [customer.firstname, customer.lastname])) if customer else '',
                      customer.age_years if customer else None, citizen_id(customer),
                      customer.emp_id or '' if customer else '', dept, division, customer.unit or '' if customer else '',
                      customer.emptype.name if customer and customer.emptype else '', record.note or '']
            test_values = [None] * (len(STANDARD_TESTS) + len(extras))
            paid_item_ids = {invoice.test_item_id for receipt in record.receipts
                             if receipt.paid and not receipt.cancelled
                             for invoice in receipt.invoices if invoice.billed}
            payment_states = [set() for _ in test_values]
            for item in record.ordered_tests:
                if not item.test:
                    continue
                idx = _standard_index(item.test)
                if idx is None:
                    idx = len(STANDARD_TESTS) + extra_positions[item.test.id]
                value = Decimal(str(frozen_prices[item.id] if frozen_prices is not None else (item.price or 0)))
                test_values[idx] = (test_values[idx] or Decimal(0)) + value
                payment_states[idx].add(item.id in paid_item_ids)
            values.extend(test_values)
            codes = receipt_codes(record)
            paid_total = sum((Decimal(str(receipt.paid_amount or 0)) for receipt in record.receipts
                              if receipt.paid and not receipt.cancelled), Decimal(0))
            values.append('{} (เงินที่ได้ {:,.2f} บาท)'.format(codes, paid_total) if codes else '')
            url = receipt_link(record)
            for col, value in enumerate(values):
                if col == len(values) - 1 and value and url:
                    sheet.write_url(row_num + 2, col, url, link, string=str(value))
                elif value is None or value == '':
                    sheet.write_blank(row_num + 2, col, None, cell)
                elif isinstance(value, (int, float, Decimal)):
                    if len(HEADERS) <= col < len(HEADERS) + len(test_values):
                        states = payment_states[col - len(HEADERS)]
                        sheet.write_number(row_num + 2, col, float(value), paid_money if states == {True} else money)
                        if states == {True, False}:
                            sheet.write_comment(row_num + 2, col, 'ยอดรวมมีทั้งรายการที่จ่ายแล้วและรายการที่ยังไม่จ่าย')
                    else:
                        sheet.write_number(row_num + 2, col, float(value), cell)
                else:
                    sheet.write_string(row_num + 2, col, str(value), cell)

    for label, group in sorted(grouped.items()):
        write_sheet(sheet_name(label), group)
    write_sheet('AllData', records)
    workbook.close()
    output.seek(0)
    return output
