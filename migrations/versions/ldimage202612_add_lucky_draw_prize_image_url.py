"""Add image URL to Lucky Draw prizes.

Revision ID: ldimage202612
Revises: ldvalue202612
Create Date: 2026-12-09 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'ldimage202612'
down_revision = 'ldvalue202612'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('staff_lucky_draw_prizes', sa.Column('image_url', sa.String(length=2048), nullable=True))


def downgrade():
    op.drop_column('staff_lucky_draw_prizes', 'image_url')
