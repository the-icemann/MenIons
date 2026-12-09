"""The dashboard's security trace: who signed in, failed to, signed out, and what they decided.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-07 14:30:00
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('admin_events',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('email', sa.String(length=254), nullable=True),
    sa.Column('kind', sa.String(length=32), nullable=False),
    sa.Column('ip', sa.String(length=64), nullable=True),
    sa.Column('user_agent', sa.String(length=300), nullable=True),
    sa.Column('detail', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_admin_events'))
    )
    op.create_index(op.f('ix_admin_events_at'), 'admin_events', ['at'], unique=False)
    op.create_index(op.f('ix_admin_events_email'), 'admin_events', ['email'], unique=False)
    op.create_index(op.f('ix_admin_events_kind'), 'admin_events', ['kind'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_admin_events_kind'), table_name='admin_events')
    op.drop_index(op.f('ix_admin_events_email'), table_name='admin_events')
    op.drop_index(op.f('ix_admin_events_at'), table_name='admin_events')
    op.drop_table('admin_events')
