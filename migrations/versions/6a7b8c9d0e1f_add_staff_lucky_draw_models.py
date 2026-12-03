"""Add staff lucky draw data models.

Revision ID: 6a7b8c9d0e1f
Revises: 5af6cd889b66
Create Date: 2026-11-30 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '6a7b8c9d0e1f'
down_revision = '5af6cd889b66'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'staff_lucky_draw_rounds',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('status', sa.String(length=16), server_default='draft', nullable=False),
        sa.Column('created_by_id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("status IN ('draft', 'open', 'closed')", name='ck_staff_lucky_draw_round_status'),
        sa.ForeignKeyConstraint(['created_by_id'], ['staff_account.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_table(
        'staff_lucky_draw_prizes',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('round_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('quantity', sa.Integer(), nullable=False),
        sa.CheckConstraint('quantity > 0', name='ck_staff_lucky_draw_prize_quantity_positive'),
        sa.ForeignKeyConstraint(['round_id'], ['staff_lucky_draw_rounds.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('round_id', 'id', name='uq_staff_lucky_draw_prize_round_id'),
    )
    op.create_index('ix_staff_lucky_draw_prizes_round_id', 'staff_lucky_draw_prizes', ['round_id'])
    op.create_table(
        'staff_lucky_draw_entries',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('round_id', sa.Integer(), nullable=False),
        sa.Column('prize_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('drawn_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['prize_id'], ['staff_lucky_draw_prizes.id']),
        sa.ForeignKeyConstraint(['round_id'], ['staff_lucky_draw_rounds.id']),
        sa.ForeignKeyConstraint(
            ['round_id', 'prize_id'],
            ['staff_lucky_draw_prizes.round_id', 'staff_lucky_draw_prizes.id'],
            name='fk_staff_lucky_draw_entry_round_prize',
        ),
        sa.ForeignKeyConstraint(['user_id'], ['staff_account.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('round_id', 'user_id', name='uq_staff_lucky_draw_round_user'),
    )
    op.create_index('ix_staff_lucky_draw_entries_round_id', 'staff_lucky_draw_entries', ['round_id'])
    op.create_index('ix_staff_lucky_draw_entries_prize_id', 'staff_lucky_draw_entries', ['prize_id'])
    op.create_index('ix_staff_lucky_draw_entries_user_id', 'staff_lucky_draw_entries', ['user_id'])


def downgrade():
    op.drop_index('ix_staff_lucky_draw_entries_user_id', table_name='staff_lucky_draw_entries')
    op.drop_index('ix_staff_lucky_draw_entries_prize_id', table_name='staff_lucky_draw_entries')
    op.drop_index('ix_staff_lucky_draw_entries_round_id', table_name='staff_lucky_draw_entries')
    op.drop_table('staff_lucky_draw_entries')
    op.drop_index('ix_staff_lucky_draw_prizes_round_id', table_name='staff_lucky_draw_prizes')
    op.drop_table('staff_lucky_draw_prizes')
    op.drop_table('staff_lucky_draw_rounds')
