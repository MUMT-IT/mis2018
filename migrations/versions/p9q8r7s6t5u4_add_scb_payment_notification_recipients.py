"""Add configurable SCB payment notification recipients."""

from alembic import op
import sqlalchemy as sa


revision = "p9q8r7s6t5u4"
down_revision = "dad03aac723b"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "scb_payment_notification_recipients",
        sa.Column("staff_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.ForeignKeyConstraint(["staff_id"], ["staff_account.id"]),
        sa.PrimaryKeyConstraint("staff_id"),
    )
    op.execute(
        sa.text(
            "INSERT INTO scb_payment_notification_recipients (staff_id) "
            "SELECT id FROM staff_account WHERE lower(email) = :email"
        ).bindparams(email="pichayasini.jit@mahidol.ac.th")
    )


def downgrade():
    op.drop_table("scb_payment_notification_recipients")
