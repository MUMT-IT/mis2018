"""Add PID to ComHealth customers.

Revision ID: a2b3c4d5e6f7
Revises: eduqa20261215
Create Date: 2026-12-18
"""

from alembic import op
import sqlalchemy as sa


revision = 'a2b3c4d5e6f7'
down_revision = 'eduqa20261215'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'comhealth_customers',
        sa.Column('pid', sa.String(length=13), nullable=True),
    )
    op.add_column(
        'comhealth_customers',
        sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        'ix_comhealth_customers_pid',
        'comhealth_customers',
        ['pid'],
        unique=True,
    )


def downgrade():
    op.drop_index('ix_comhealth_customers_pid', table_name='comhealth_customers')
    op.drop_column('comhealth_customers', 'verified_at')
    op.drop_column('comhealth_customers', 'pid')
