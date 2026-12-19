"""The free trial: 5 drops for 5 days, once per shop, started when the shop is approved.

Revision ID: 0015
Revises: 0014
"""

import sqlalchemy as sa

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

OLD = ("daily_bronze", "daily_silver", "daily_gold", "weekly_bronze", "weekly_silver", "weekly_gold",
       "monthly_bronze", "monthly_silver", "monthly_gold", "bundle")  # fmt: skip
NEW = (*OLD, "trial")


def _check(keys) -> str:
    return f"plan IN ({', '.join(repr(k) for k in keys)})"


def _replace_checks(keys) -> None:
    for table in ("merchants", "plan_requests"):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT ck_{table}_plan")
        # Plain SQL, named in full: the metadata's naming convention would add the prefix again.
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_plan CHECK ({_check(keys)})")


def upgrade() -> None:
    op.add_column("merchants", sa.Column("trial_at", sa.DateTime(timezone=True), nullable=True))
    _replace_checks(NEW)


def downgrade() -> None:
    # A shop still on its trial has no plan under the old rule.
    op.execute("UPDATE merchants SET plan = NULL, plan_starts = NULL, plan_ends = NULL, drops_left = NULL "
               "WHERE plan = 'trial'")  # fmt: skip
    _replace_checks(OLD)
    op.drop_column("merchants", "trial_at")
