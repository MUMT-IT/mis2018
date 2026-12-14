"""Track deliveries of scheduled procurement inspection reminders."""

from alembic import op
import sqlalchemy as sa

revision = 'pi20261214'
down_revision = 'ldmech202612'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'procurement_plan_inspection_reminders',
        sa.Column('plan_id', sa.Integer(), sa.ForeignKey('procurement_plans.id', ondelete='CASCADE'),
                  primary_key=True),
        sa.Column('inspection_date', sa.Date(), primary_key=True),
        sa.Column('staff_id', sa.Integer(), primary_key=True),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade():
    op.drop_table('procurement_plan_inspection_reminders')
