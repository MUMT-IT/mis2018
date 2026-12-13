"""Add an editable LINE message template to Lucky Draw rounds.

Revision ID: ldmsg202612
Revises: ldnotify202612
Create Date: 2026-12-12 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'ldmsg202612'
down_revision = 'ldnotify202612'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'staff_lucky_draw_rounds',
        sa.Column(
            'line_message_template',
            sa.Text(),
            nullable=False,
            server_default='ประกาศผล Lucky Draw: {round_name}\nผู้ได้รับรางวัล: {winner}\nรางวัล: {prize_name}',
        ),
    )


def downgrade():
    op.drop_column('staff_lucky_draw_rounds', 'line_message_template')
