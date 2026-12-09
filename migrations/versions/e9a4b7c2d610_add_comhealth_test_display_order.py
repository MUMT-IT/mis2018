"""Add display order to Comhealth tests.

Revision ID: e9a4b7c2d610
Revises: c7e1f2a3b4d5
"""
from alembic import op
import sqlalchemy as sa


revision = 'e9a4b7c2d610'
down_revision = 'c7e1f2a3b4d5'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('comhealth_tests', sa.Column(
        'display_order', sa.Integer(), nullable=False, server_default='0'
    ))


def downgrade():
    op.drop_column('comhealth_tests', 'display_order')
