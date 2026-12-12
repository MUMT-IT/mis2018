"""Add a per-person prize limit to Lucky Draw rounds.

Revision ID: ldlimit202612
Revises: p9q8r7s6t5u4
Create Date: 2026-12-12 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'ldlimit202612'
down_revision = 'p9q8r7s6t5u4'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'staff_lucky_draw_rounds',
        sa.Column('max_prizes_per_person', sa.Integer(), nullable=False, server_default='1'),
    )


def downgrade():
    op.drop_column('staff_lucky_draw_rounds', 'max_prizes_per_person')
