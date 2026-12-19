"""Dashboard notifications: an alert stays open until someone marks it handled.

Alerts from before this change are older than anyone will act on, except the last week's: those
stay open; older ones start out handled ("before notifications").

Revision ID: 0017
Revises: 0016
"""

import sqlalchemy as sa

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("admin_alerts", sa.Column("resolved_at", sa.DateTime(timezone=True)))
    op.add_column("admin_alerts", sa.Column("resolved_by", sa.String(254)))
    op.create_index("ix_admin_alerts_open", "admin_alerts", ["id"], postgresql_where=sa.text("resolved_at IS NULL"))
    op.execute(
        "UPDATE admin_alerts SET resolved_at = now(), resolved_by = 'before notifications' "
        "WHERE at < now() - interval '7 days'"
    )


def downgrade() -> None:
    op.drop_index("ix_admin_alerts_open", table_name="admin_alerts")
    op.drop_column("admin_alerts", "resolved_by")
    op.drop_column("admin_alerts", "resolved_at")
