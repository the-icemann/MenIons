"""Orders whose delivery location is outside Kampala's five divisions: refused, or waiting for an
owner or admin to decide (app/service_area.py).

Revision ID: 0012
Revises: 0011
"""

import sqlalchemy as sa

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("area_check", sa.String(8), nullable=True))
    op.create_check_constraint(
        op.f("ck_orders_area_check"), "orders", "area_check IN ('review', 'allowed', 'refused', 'outside')"
    )
    op.create_index(op.f("ix_orders_area_check"), "orders", ["area_check"])


def downgrade() -> None:
    op.drop_index(op.f("ix_orders_area_check"), "orders")
    op.drop_constraint(op.f("ck_orders_area_check"), "orders", type_="check")
    op.drop_column("orders", "area_check")
