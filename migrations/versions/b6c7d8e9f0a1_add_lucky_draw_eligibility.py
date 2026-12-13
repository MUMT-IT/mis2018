"""Add per-round Lucky Draw eligibility.

Revision ID: b6c7d8e9f0a1
Revises: z3d4e5f6a7b8
Create Date: 2026-12-09 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'b6c7d8e9f0a1'
down_revision = 'c521c25443c2'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'staff_lucky_draw_eligibility',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('round_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('is_eligible', sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.ForeignKeyConstraint(['round_id'], ['staff_lucky_draw_rounds.id']),
        sa.ForeignKeyConstraint(['user_id'], ['staff_account.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('round_id', 'user_id', name='uq_staff_lucky_draw_eligibility_round_user'),
    )
    op.create_index('ix_staff_lucky_draw_eligibility_round_id', 'staff_lucky_draw_eligibility', ['round_id'])
    op.create_index('ix_staff_lucky_draw_eligibility_user_id', 'staff_lucky_draw_eligibility', ['user_id'])


def downgrade():
    op.drop_index('ix_staff_lucky_draw_eligibility_user_id', table_name='staff_lucky_draw_eligibility')
    op.drop_index('ix_staff_lucky_draw_eligibility_round_id', table_name='staff_lucky_draw_eligibility')
    op.drop_table('staff_lucky_draw_eligibility')
