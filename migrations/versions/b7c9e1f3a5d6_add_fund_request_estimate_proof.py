"""Add estimate proof fields to petty cash fund requests.

Revision ID: b7c9e1f3a5d6
Revises: a4e6b8c0d2f4
"""

from alembic import op
import sqlalchemy as sa


revision = "b7c9e1f3a5d6"
down_revision = "a4e6b8c0d2f4"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "petty_cash_fund_requests",
        sa.Column("estimate_proof_reference", sa.String(length=500), nullable=True),
    )
    op.add_column(
        "petty_cash_fund_requests",
        sa.Column("estimate_proof_filename", sa.String(length=255), nullable=True),
    )


def downgrade():
    op.drop_column("petty_cash_fund_requests", "estimate_proof_filename")
    op.drop_column("petty_cash_fund_requests", "estimate_proof_reference")
