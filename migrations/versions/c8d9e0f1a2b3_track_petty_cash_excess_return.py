"""Track review and withdrawal of excess category-six cash returns.

Revision ID: c8d9e0f1a2b3
Revises: b7c9e1f3a5d6
"""

from alembic import op
import sqlalchemy as sa


revision = "c8d9e0f1a2b3"
down_revision = "b7c9e1f3a5d6"
branch_labels = None
depends_on = None


def upgrade():
    table = "petty_cash_claim_details"
    op.add_column(table, sa.Column("excess_reviewed_at", sa.DateTime(), nullable=True))
    op.add_column(table, sa.Column("excess_reviewed_by_id", sa.Integer(), nullable=True))
    op.add_column(table, sa.Column("excess_withdrawn_amount", sa.Numeric(12, 2), nullable=False, server_default="0"))
    op.add_column(table, sa.Column("excess_withdrawn_at", sa.Date(), nullable=True))
    op.create_foreign_key("fk_petty_cash_claim_excess_reviewer", table, "staff_account", ["excess_reviewed_by_id"], ["id"])


def downgrade():
    table = "petty_cash_claim_details"
    op.drop_constraint("fk_petty_cash_claim_excess_reviewer", table, type_="foreignkey")
    for column in ("excess_withdrawn_at", "excess_withdrawn_amount", "excess_reviewed_by_id", "excess_reviewed_at"):
        op.drop_column(table, column)
