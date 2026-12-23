from datetime import datetime, timedelta

import click
import pytz
from flask import current_app
from flask_mail import Message

from app.url_utils import external_url


def register_commands(app):
    @app.cli.command('send-procurement-inspection-reminders')
    @click.option('--dry-run', is_flag=True, help='Count eligible reminders without sending.')
    def send_inspection_reminders(dry_run):
        from app.main import db, mail
        from app.procurement.models import ProcurementPlan, ProcurementPlanInspectionReminder

        today = datetime.now(pytz.timezone('Asia/Bangkok')).date()
        inspection_date = today + timedelta(days=5)
        candidates = ProcurementPlan.query.filter_by(inspection_date=inspection_date).filter(
            ProcurementPlan.responsible_staff_id.isnot(None),
        )
        plan_ids = [plan_id for (plan_id,) in candidates.with_entities(ProcurementPlan.id)]
        dry_run = dry_run or current_app.debug or current_app.config.get('MAIL_SUPPRESS_SEND')
        count = 0
        failures = 0
        for plan_id in plan_ids:
            try:
                query = candidates.filter_by(id=plan_id)
                # Verify the current date and assignment under the same lock used for delivery.
                plan = (query if dry_run else query.with_for_update()).one_or_none()
                if plan is None:
                    continue
                staff = plan.responsible_staff
                email = (staff.email or '').strip() if staff else ''
                if not email:
                    current_app.logger.warning('Missing inspection reminder email for plan %s', plan_id)
                    continue
                if '@' not in email:
                    email = f'{email}@mahidol.ac.th'
                key = (plan.id, inspection_date, staff.id)
                if db.session.get(ProcurementPlanInspectionReminder, key) is not None:
                    continue
                if not dry_run:
                    body = (
                        'เรียน เจ้าหน้าที่พัสดุที่รับผิดชอบ\n\n'
                        f'รายการจัดซื้อจัดจ้าง: {plan.item or "-"}\n'
                        f'ปีงบประมาณ: {plan.fiscal_year}\n'
                        f'กำหนดตรวจรับ: {inspection_date:%d/%m/%Y}'
                    )
                    if current_app.config.get('PUBLIC_BASE_URL'):
                        plan_url = external_url('procurement.procurement_plan_detail', plan_id=plan.id)
                        body += f'\n\nดูรายละเอียดแผนจัดซื้อจัดจ้างได้ที่\n{plan_url}'
                    mail.send(Message(
                        subject='แจ้งเตือนกำหนดตรวจรับพัสดุในอีก 5 วัน',
                        recipients=[email],
                        body=body,
                    ))
                    db.session.add(ProcurementPlanInspectionReminder(
                        plan_id=plan.id, inspection_date=inspection_date, staff_id=staff.id,
                    ))
                    db.session.commit()
                count += 1
            except Exception:
                failures += 1
                current_app.logger.exception('Inspection reminder failed for plan %s', plan_id)
            finally:
                db.session.rollback()

        action = 'Eligible' if dry_run else 'Sent'
        click.echo(f'{action} inspection reminders for {inspection_date}: {count}')
        if failures:
            raise click.ClickException(f'{failures} inspection reminders failed.')
