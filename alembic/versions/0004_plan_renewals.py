"""Plan renewals: early renewals that start when the current plan ends, thank-you drops,
and the renewal reminders sent.

- merchants.queued_request_id: a paid renewal waiting for the current plan to end
- merchants.bonus_drops_given / _left / _until: thank-you drops after a Monthly renewal
- orders.drop_kind: whether the order used a plan drop or a thank-you drop (backfilled "plan")
- plan_requests.starts_at: when the plan a payment bought starts (backfilled from approved_at)
- plan_notices: each reminder sent, once per merchant, kind and plan period

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-30 19:41:15.890383
"""
import sqlalchemy as sa

from alembic import op


revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('plan_notices',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('merchant_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=16), nullable=False),
    sa.Column('plan_starts', sa.DateTime(timezone=True), nullable=False),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['merchant_id'], ['merchants.id'], name=op.f('fk_plan_notices_merchant_id_merchants')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_plan_notices')),
    sa.UniqueConstraint('merchant_id', 'kind', 'plan_starts', name=op.f('uq_plan_notices_merchant_id_kind_plan_starts'))
    )
    op.create_index(op.f('ix_plan_notices_merchant_id'), 'plan_notices', ['merchant_id'], unique=False)
    op.add_column('merchants', sa.Column('queued_request_id', sa.Integer(), nullable=True))
    op.add_column('merchants', sa.Column('bonus_drops_given', sa.Integer(), server_default='0', nullable=False))
    op.add_column('merchants', sa.Column('bonus_drops_left', sa.Integer(), server_default='0', nullable=False))
    op.add_column('merchants', sa.Column('bonus_drops_until', sa.DateTime(timezone=True), nullable=True))
    op.create_foreign_key(op.f('fk_merchants_queued_request_id_plan_requests'), 'merchants', 'plan_requests', ['queued_request_id'], ['id'])
    op.add_column('orders', sa.Column('drop_kind', sa.String(length=8), nullable=True))
    op.add_column('plan_requests', sa.Column('starts_at', sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(op.f('ck_merchants_bonus_drops_left_not_negative'), 'merchants', 'bonus_drops_left >= 0')
    op.execute("UPDATE plan_requests SET starts_at = approved_at WHERE status IN ('APPROVED', 'REFUNDED')")
    op.execute("UPDATE orders SET drop_kind = 'plan' WHERE drop_used")


def downgrade() -> None:
    op.drop_constraint(op.f('ck_merchants_bonus_drops_left_not_negative'), 'merchants', type_='check')
    op.drop_column('plan_requests', 'starts_at')
    op.drop_column('orders', 'drop_kind')
    op.drop_constraint(op.f('fk_merchants_queued_request_id_plan_requests'), 'merchants', type_='foreignkey')
    op.drop_column('merchants', 'bonus_drops_until')
    op.drop_column('merchants', 'bonus_drops_left')
    op.drop_column('merchants', 'bonus_drops_given')
    op.drop_column('merchants', 'queued_request_id')
    op.drop_index(op.f('ix_plan_notices_merchant_id'), table_name='plan_notices')
    op.drop_table('plan_notices')
