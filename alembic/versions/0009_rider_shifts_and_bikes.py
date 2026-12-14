"""Riders on their own motorbike, bikes out for repair, problems reported during a shift, and
whether a shift's check-in was made at the office.

Riders who already had a number plate of their own and no company bike keep working: they are
marked as allowed to ride their own.

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("riders", sa.Column("own_bike", sa.Boolean(), server_default="false", nullable=False))
    op.execute("UPDATE riders SET own_bike = true WHERE active AND plate IS NOT NULL AND bike_id IS NULL")
    op.add_column("bikes", sa.Column("repair_since", sa.DateTime(timezone=True), nullable=True))
    op.add_column("bikes", sa.Column("repair_note", sa.Text(), nullable=True))
    op.add_column("bikes", sa.Column("repair_by", sa.Text(), nullable=True))
    op.add_column("check_ins", sa.Column("at_office", sa.Boolean(), nullable=True))
    # Plain SQL, named in full: the metadata's naming convention would add the prefix again.
    op.execute("ALTER TABLE bike_checks DROP CONSTRAINT ck_bike_checks_kind")
    op.execute(
        "ALTER TABLE bike_checks ADD CONSTRAINT ck_bike_checks_kind CHECK (kind IN ('return', 'receive', 'problem'))"
    )


def downgrade() -> None:
    op.execute("DELETE FROM bike_photos WHERE bike_check_id IN (SELECT id FROM bike_checks WHERE kind = 'problem')")
    op.execute("DELETE FROM bike_checks WHERE kind = 'problem'")
    op.execute("ALTER TABLE bike_checks DROP CONSTRAINT ck_bike_checks_kind")
    op.execute("ALTER TABLE bike_checks ADD CONSTRAINT ck_bike_checks_kind CHECK (kind IN ('return', 'receive'))")
    op.drop_column("check_ins", "at_office")
    for column in ("repair_by", "repair_note", "repair_since"):
        op.drop_column("bikes", column)
    op.drop_column("riders", "own_bike")
