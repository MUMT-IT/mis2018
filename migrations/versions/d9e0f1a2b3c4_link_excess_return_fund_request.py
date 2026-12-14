"""Link a category-six excess return to its actual withdrawn fund request.

Revision ID: d9e0f1a2b3c4
Revises: c8d9e0f1a2b3
"""

from alembic import op
import sqlalchemy as sa


revision = "d9e0f1a2b3c4"
down_revision = "c8d9e0f1a2b3"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "petty_cash_claim_details",
        sa.Column("excess_return_fund_request_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_claim_excess_return_request", "petty_cash_claim_details",
        "petty_cash_fund_requests", ["excess_return_fund_request_id"], ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_claim_excess_return_request", "petty_cash_claim_details",
        ["excess_return_fund_request_id"],
    )


def downgrade():
    op.drop_constraint("uq_claim_excess_return_request", "petty_cash_claim_details", type_="unique")
    op.drop_constraint("fk_claim_excess_return_request", "petty_cash_claim_details", type_="foreignkey")
    op.drop_column("petty_cash_claim_details", "excess_return_fund_request_id")
