"""A failed parcel's trail: the rider's GPS arrival at the customer's, the parcel's way back to the
shop, and the office's review of the failure (which can give the drop back).

Revision ID: 0016
Revises: 0015
"""

import sqlalchemy as sa

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

OLD_KINDS = ("transition", "drop_code_wrong", "drop_code_reset")
NEW_KINDS = (*OLD_KINDS, "arrived", "parcel_return", "failure_review")
RETURN_STEPS = ("with_rider", "dropped_off", "received", "shop_collects", "we_return", "back_with_shop", "redelivery")
REVIEWS = ("drop_returned", "drop_kept")


def _in(column: str, values) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.add_column("orders", sa.Column("parcel_return", sa.String(16), nullable=True))
    op.add_column("orders", sa.Column("failure_review", sa.String(16), nullable=True))
    op.create_index(op.f("ix_orders_parcel_return"), "orders", ["parcel_return"])
    # Plain SQL, named in full: the metadata's naming convention would add the prefix again.
    op.execute(f"ALTER TABLE orders ADD CONSTRAINT ck_orders_parcel_return CHECK ({_in('parcel_return', RETURN_STEPS)})")
    op.execute(f"ALTER TABLE orders ADD CONSTRAINT ck_orders_failure_review CHECK ({_in('failure_review', REVIEWS)})")
    # Failed parcels already out there: the rider is taken to still have them.
    op.execute("UPDATE orders SET parcel_return = 'with_rider' WHERE status = 'FAILED'")

    op.add_column("check_ins", sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id"), nullable=True))
    op.add_column("check_ins", sa.Column("distance_m", sa.Integer(), nullable=True))
    op.create_index(op.f("ix_check_ins_order_id"), "check_ins", ["order_id"])

    op.execute("ALTER TABLE order_events DROP CONSTRAINT ck_order_events_kind")
    op.execute(f"ALTER TABLE order_events ADD CONSTRAINT ck_order_events_kind CHECK ({_in('kind', NEW_KINDS)})")


def downgrade() -> None:
    # order_events is append-only (a trigger): the new kinds can't be deleted, so the old rule
    # can only come back on a database that never used them.
    op.execute("ALTER TABLE order_events DROP CONSTRAINT ck_order_events_kind")
    op.execute(f"ALTER TABLE order_events ADD CONSTRAINT ck_order_events_kind CHECK ({_in('kind', OLD_KINDS)})")
    op.drop_index(op.f("ix_check_ins_order_id"), table_name="check_ins")
    op.drop_column("check_ins", "distance_m")
    op.drop_column("check_ins", "order_id")
    op.execute("ALTER TABLE orders DROP CONSTRAINT ck_orders_failure_review")
    op.execute("ALTER TABLE orders DROP CONSTRAINT ck_orders_parcel_return")
    op.drop_index(op.f("ix_orders_parcel_return"), table_name="orders")
    op.drop_column("orders", "failure_review")
    op.drop_column("orders", "parcel_return")
