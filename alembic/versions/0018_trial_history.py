"""The free trial's end and the extra drops, kept on the shop for good.

The offer of extra drops with a first Weekly, Monthly or Bundle plan used to read the trial's end
from plan_ends, which the next plan overwrites: a shop that bought a Daily plan first lost it.

Shops from before this change: a shop still on its trial ends when its plan does. A shop past it
started its trial when it was approved (reviewed_at), so it ended TRIAL_DAYS later. A trial shop
that has already started a Weekly, Monthly or Bundle plan counts as having had its extra drops
(it either got them or bought after the offer), so nobody gets them twice.

Revision ID: 0018
Revises: 0017
"""

import sqlalchemy as sa

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

TRIAL_DAYS = 5  # plans.TRIAL_DAYS when this was written
LONGER = ("weekly_bronze", "weekly_silver", "weekly_gold", "monthly_bronze", "monthly_silver", "monthly_gold",
          "bundle")  # fmt: skip


def upgrade() -> None:
    op.add_column("merchants", sa.Column("trial_ends", sa.DateTime(timezone=True), nullable=True))
    op.add_column("merchants", sa.Column("trial_extra_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE merchants SET trial_ends = plan_ends WHERE plan = 'trial'")
    op.execute(
        f"UPDATE merchants SET trial_ends = reviewed_at + interval '{TRIAL_DAYS} days' "
        "WHERE trial_at IS NOT NULL AND trial_ends IS NULL AND reviewed_at IS NOT NULL "
        "AND plan IS NOT NULL AND plan <> 'trial'"
    )
    longer = ", ".join(repr(key) for key in LONGER)
    op.execute(
        "UPDATE merchants m SET trial_extra_at = first.starts_at FROM ("
        "  SELECT merchant_id, min(starts_at) AS starts_at FROM plan_requests"
        f"  WHERE status = 'APPROVED' AND starts_at IS NOT NULL AND plan IN ({longer})"
        "  GROUP BY merchant_id"
        ") first "
        "WHERE m.id = first.merchant_id AND m.trial_ends IS NOT NULL AND first.starts_at >= m.trial_at"
    )


def downgrade() -> None:
    op.drop_column("merchants", "trial_extra_at")
    op.drop_column("merchants", "trial_ends")
