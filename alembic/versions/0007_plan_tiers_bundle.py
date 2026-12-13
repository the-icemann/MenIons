"""December 2026 plans: Monthly Bronze, Silver and Gold, and the No-Expiry Bundle.

The single "monthly" plan becomes "monthly_bronze": shops on it keep their current drops and
end date, and past payments keep their amounts.

Revision ID: 0007
Revises: 0006
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

NEW = ("daily_bronze", "daily_silver", "daily_gold", "weekly_bronze", "weekly_silver", "weekly_gold",
       "monthly_bronze", "monthly_silver", "monthly_gold", "bundle")  # fmt: skip
OLD = ("daily_bronze", "daily_silver", "daily_gold", "weekly_bronze", "weekly_silver", "weekly_gold", "monthly")


def _check(keys) -> str:
    return f"plan IN ({', '.join(repr(k) for k in keys)})"


def upgrade() -> None:
    for table in ("merchants", "plan_requests"):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT ck_{table}_plan")
        op.execute(f"UPDATE {table} SET plan = 'monthly_bronze' WHERE plan = 'monthly'")
        # Plain SQL, named in full: the metadata's naming convention would add the prefix again.
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_plan CHECK ({_check(NEW)})")


def downgrade() -> None:
    # Only the old plans fit the old rule: the new tiers and the bundle fold back into "monthly".
    for table in ("merchants", "plan_requests"):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT ck_{table}_plan")
        op.execute(f"UPDATE {table} SET plan = 'monthly' WHERE plan IN ('monthly_bronze', 'monthly_silver', "
                   "'monthly_gold', 'bundle')")  # fmt: skip
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_plan CHECK ({_check(OLD)})")
