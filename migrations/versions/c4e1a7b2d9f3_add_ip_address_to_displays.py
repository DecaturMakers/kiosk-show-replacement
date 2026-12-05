"""Add ip_address column to displays table

Revision ID: c4e1a7b2d9f3
Revises: 98e37a0eed25
Create Date: 2026-12-05 12:00:00.000000

This migration adds the nullable ip_address column to the displays table.
It records the client IP address of the display as seen by the server on
its most recent check-in (page load or heartbeat). 45 characters is enough
for any IPv6 address, including IPv4-mapped forms.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c4e1a7b2d9f3'
down_revision = '98e37a0eed25'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('displays', schema=None) as batch_op:
        batch_op.add_column(sa.Column('ip_address', sa.String(length=45), nullable=True))


def downgrade():
    with op.batch_alter_table('displays', schema=None) as batch_op:
        batch_op.drop_column('ip_address')
