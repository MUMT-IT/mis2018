"""Add an editable return number to cash advance return details.

Revision ID: a4e6b8c0d2f4
Revises: 5af6cd889b66
"""

from alembic import op
import sqlalchemy as sa


revision = "a4e6b8c0d2f4"
down_revision = "5af6cd889b66"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "cash_advance_return_details",
        sa.Column("return_number", sa.String(length=255), nullable=True),
    )


def downgrade():
    op.drop_column("cash_advance_return_details", "return_number")
