"""Add LINE notices and support multiple Lucky Draws per participant.

Revision ID: ldnotify202612
Revises: ldlimit202612
Create Date: 2026-12-12 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'ldnotify202612'
down_revision = 'ldlimit202612'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'staff_lucky_draw_rounds',
        sa.Column('notify_participants_by_line', sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    with op.batch_alter_table('staff_lucky_draw_entries') as batch_op:
        batch_op.drop_constraint('uq_staff_lucky_draw_round_user', type_='unique')


def downgrade():
    with op.batch_alter_table('staff_lucky_draw_entries') as batch_op:
        batch_op.create_unique_constraint('uq_staff_lucky_draw_round_user', ['round_id', 'user_id'])
    op.drop_column('staff_lucky_draw_rounds', 'notify_participants_by_line')
