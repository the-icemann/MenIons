"""The ID of the person behind each shop: its owner or a representative (app/bots/shop_id.py).

Shops from before this change have none: they're asked from the menu.

Revision ID: 0019
Revises: 0018
"""

import sqlalchemy as sa

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

COLUMNS = (
    ("id_role", sa.String(16)),
    ("id_name", sa.Text()),
    ("id_type", sa.String(8)),
    ("id_number", sa.String(32)),
    ("id_photo", sa.Text()),
    ("id_given_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    for name, kind in COLUMNS:
        op.add_column("merchants", sa.Column(name, kind, nullable=True))
    op.create_check_constraint(op.f("ck_merchants_id_role"), "merchants", "id_role IN ('owner', 'representative')")
    op.create_check_constraint(op.f("ck_merchants_id_type"), "merchants", "id_type IN ('nin', 'other')")


def downgrade() -> None:
    op.drop_constraint(op.f("ck_merchants_id_type"), "merchants", type_="check")
    op.drop_constraint(op.f("ck_merchants_id_role"), "merchants", type_="check")
    for name, _ in reversed(COLUMNS):
        op.drop_column("merchants", name)
