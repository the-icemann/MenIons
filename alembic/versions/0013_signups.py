"""Sign-ups from menions.com, activated by hand on Kapso's sandbox (app/signups.py).

Revision ID: 0013
Revises: 0012
"""

import sqlalchemy as sa

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "signups",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("phone", sa.String(16), nullable=False),
        sa.Column("shop_name", sa.Text(), nullable=True),
        sa.Column("sells", sa.Text(), nullable=True),
        sa.Column("area", sa.Text(), nullable=True),
        sa.Column("status", sa.String(12), nullable=False, server_default="NEW"),
        sa.Column("code", sa.String(12), nullable=True),
        sa.Column("agreed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("handled_by", sa.Text(), nullable=True),
        sa.Column("handled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('shop', 'rider')", name=op.f("ck_signups_kind")),
        sa.CheckConstraint("status IN ('NEW', 'CODE_SENT', 'ACTIVATED', 'DISMISSED')", name=op.f("ck_signups_status")),
    )
    op.create_index(op.f("ix_signups_phone"), "signups", ["phone"])
    op.create_index(op.f("ix_signups_status"), "signups", ["status"])


def downgrade() -> None:
    op.drop_table("signups")
