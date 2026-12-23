"""allow empty dates for EduQA course sessions

Revision ID: eduqa20261215
Revises: b2c3d4e5f6a7, pi20261214
Create Date: 2026-12-15

"""
from alembic import op


revision = 'eduqa20261215'
down_revision = ('b2c3d4e5f6a7', 'pi20261214')
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('eduqa_course_sessions', schema=None) as batch_op:
        batch_op.alter_column('start', nullable=True)
        batch_op.alter_column('end', nullable=True)


def downgrade():
    with op.batch_alter_table('eduqa_course_sessions', schema=None) as batch_op:
        batch_op.alter_column('start', nullable=False)
        batch_op.alter_column('end', nullable=False)
