"""Add value to Lucky Draw prizes.

Revision ID: ldvalue202612
Revises: b6c7d8e9f0a1
Create Date: 2026-12-09 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'ldvalue202612'
down_revision = 'b6c7d8e9f0a1'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('staff_lucky_draw_prizes', sa.Column('value', sa.Numeric(12, 2), nullable=True))


def downgrade():
    op.drop_column('staff_lucky_draw_prizes', 'value')
