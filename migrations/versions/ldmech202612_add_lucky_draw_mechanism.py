"""Add a selectable Lucky Draw prize selection mechanism.

Revision ID: ldmech202612
Revises: ldinst202612
Create Date: 2026-12-12 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'ldmech202612'
down_revision = 'ldinst202612'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'staff_lucky_draw_rounds',
        sa.Column('draw_mechanism', sa.String(length=32), nullable=False, server_default='random'),
    )


def downgrade():
    op.drop_column('staff_lucky_draw_rounds', 'draw_mechanism')
