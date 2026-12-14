"""Where a parcel is when it has already left the shop: at our office, or with another rider.

Orders whose delivery failed before this are taken to be at the office, where riders bring them.

Revision ID: 0010
Revises: 0009
"""

import sqlalchemy as sa

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("collect_from", sa.String(24), nullable=True))
    op.execute(
        "UPDATE orders SET collect_from = 'office' WHERE status = 'FAILED' OR (status IN ('READY', 'ASSIGNED') "
        "AND id IN (SELECT order_id FROM order_events WHERE kind = 'transition' AND to_status = 'PICKED_UP'))"
    )


def downgrade() -> None:
    op.drop_column("orders", "collect_from")
