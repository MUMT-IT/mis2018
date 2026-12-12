"""Add participant instructions to Lucky Draw rounds.

Revision ID: ldinst202612
Revises: ldmsg202612
Create Date: 2026-12-12 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'ldinst202612'
down_revision = 'ldmsg202612'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'staff_lucky_draw_rounds',
        sa.Column('participant_instruction', sa.Text(), nullable=False, server_default=''),
    )


def downgrade():
    op.drop_column('staff_lucky_draw_rounds', 'participant_instruction')
