"""Persist pending ComHealth ThaiD authentication requests.

Revision ID: b3c4d5e6f7a8
Revises: a2b3c4d5e6f7
Create Date: 2026-12-19
"""

from alembic import op
import sqlalchemy as sa


revision = 'b3c4d5e6f7a8'
down_revision = 'a2b3c4d5e6f7'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'comhealth_thaid_auth_requests',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('correlation_id', sa.String(length=128), nullable=False),
        sa.Column(
            'customer_id',
            sa.Integer(),
            sa.ForeignKey('comhealth_customers.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint('correlation_id', name='uq_comhealth_thaid_auth_requests_correlation_id'),
    )


def downgrade():
    op.drop_table('comhealth_thaid_auth_requests')
