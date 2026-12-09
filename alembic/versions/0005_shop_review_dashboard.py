"""Shop review before a new shop's plan starts, and the web dashboard.

- merchants.status gains REJECTED
- merchants.sample_photos, held_request_id, reviewed_at, reviewed_by, review_note
- admin_users, admin_sessions: Google sign-in plus an authenticator code
- app_settings: small values set from the dashboard (the Kapso inbox address)

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-01 12:00:00
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(op.f('ck_merchants_status'), 'merchants', type_='check')
    op.create_check_constraint(
        op.f('ck_merchants_status'), 'merchants', "status IN ('PENDING', 'ACTIVE', 'SUSPENDED', 'REJECTED')"
    )
    op.add_column('merchants', sa.Column(
        'sample_photos', postgresql.JSONB(astext_type=sa.Text()), server_default='[]', nullable=False))
    op.add_column('merchants', sa.Column('held_request_id', sa.Integer(), nullable=True))
    op.add_column('merchants', sa.Column('reviewed_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('merchants', sa.Column('reviewed_by', sa.Text(), nullable=True))
    op.add_column('merchants', sa.Column('review_note', sa.Text(), nullable=True))
    op.create_foreign_key(op.f('fk_merchants_held_request_id_plan_requests'), 'merchants', 'plan_requests',
                          ['held_request_id'], ['id'])

    op.create_table('admin_users',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('email', sa.String(length=254), nullable=False),
    sa.Column('totp_secret', sa.String(length=64), nullable=True),
    sa.Column('totp_enabled_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('totp_last_step', sa.BigInteger(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('last_login_at', sa.DateTime(timezone=True), nullable=True),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_admin_users')),
    sa.UniqueConstraint('email', name=op.f('uq_admin_users_email'))
    )
    op.create_table('admin_sessions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('token_hash', sa.String(length=64), nullable=False),
    sa.Column('admin_id', sa.Integer(), nullable=False),
    sa.Column('csrf_token', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('mfa_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('failed_codes', sa.Integer(), server_default='0', nullable=False),
    sa.ForeignKeyConstraint(['admin_id'], ['admin_users.id'], name=op.f('fk_admin_sessions_admin_id_admin_users'),
                            ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_admin_sessions')),
    sa.UniqueConstraint('token_hash', name=op.f('uq_admin_sessions_token_hash'))
    )
    op.create_index(op.f('ix_admin_sessions_admin_id'), 'admin_sessions', ['admin_id'], unique=False)
    op.create_table('app_settings',
    sa.Column('key', sa.String(length=64), nullable=False),
    sa.Column('value', sa.Text(), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('key', name=op.f('pk_app_settings'))
    )


def downgrade() -> None:
    op.drop_table('app_settings')
    op.drop_index(op.f('ix_admin_sessions_admin_id'), table_name='admin_sessions')
    op.drop_table('admin_sessions')
    op.drop_table('admin_users')
    op.drop_constraint(op.f('fk_merchants_held_request_id_plan_requests'), 'merchants', type_='foreignkey')
    op.drop_column('merchants', 'review_note')
    op.drop_column('merchants', 'reviewed_by')
    op.drop_column('merchants', 'reviewed_at')
    op.drop_column('merchants', 'held_request_id')
    op.drop_column('merchants', 'sample_photos')
    op.execute("UPDATE merchants SET status = 'SUSPENDED' WHERE status = 'REJECTED'")
    op.drop_constraint(op.f('ck_merchants_status'), 'merchants', type_='check')
    op.create_check_constraint(op.f('ck_merchants_status'), 'merchants', "status IN ('PENDING', 'ACTIVE', 'SUSPENDED')")
