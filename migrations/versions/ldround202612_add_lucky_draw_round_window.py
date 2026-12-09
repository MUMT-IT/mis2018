"""Add start and end date-time to Lucky Draw rounds.

Revision ID: ldround202612
Revises: ldimage202612
Create Date: 2026-12-09 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'ldround202612'
down_revision = 'ldimage202612'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('staff_lucky_draw_rounds', sa.Column('start_at', sa.DateTime(timezone=False), nullable=True))
    op.add_column('staff_lucky_draw_rounds', sa.Column('end_at', sa.DateTime(timezone=False), nullable=True))


def downgrade():
    op.drop_column('staff_lucky_draw_rounds', 'end_at')
    op.drop_column('staff_lucky_draw_rounds', 'start_at')
