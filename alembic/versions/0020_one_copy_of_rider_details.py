"""Riders work on Menions bikes only, and their details are kept once.

No own motorbikes: riders.plate, riders.own_bike and rider_applications.plate go (a plate belongs
to the bike: bikes.plate). An approved application hands the permit, NIN, home area and guarantor
to the rider and keeps none of them; a rider missing one of them gets it from their latest
approved application first, so nothing is lost.

Revision ID: 0020
Revises: 0019
"""

import sqlalchemy as sa

from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

MOVED = ("permit_number", "national_id", "home_area", "guarantor_name", "guarantor_phone")


def upgrade() -> None:
    fill = ", ".join(f"{c} = COALESCE(riders.{c}, latest.{c})" for c in MOVED)
    picked = ", ".join(MOVED)
    op.execute(
        f"""
        UPDATE riders SET {fill}
        FROM (
            SELECT DISTINCT ON (phone) phone, {picked}
            FROM rider_applications WHERE status = 'APPROVED'
            ORDER BY phone, id DESC
        ) AS latest
        WHERE latest.phone = riders.phone
        """
    )
    cleared = ", ".join(f"{c} = NULL" for c in MOVED)
    op.execute(
        f"""
        UPDATE rider_applications SET {cleared}
        WHERE status = 'APPROVED' AND EXISTS (SELECT 1 FROM riders WHERE riders.phone = rider_applications.phone)
        """
    )
    op.drop_column("rider_applications", "plate")
    op.drop_column("riders", "own_bike")
    op.drop_column("riders", "plate")


def downgrade() -> None:
    # The plates and the copies on approved applications are not brought back.
    op.add_column("riders", sa.Column("plate", sa.String(16), nullable=True))
    op.add_column("riders", sa.Column("own_bike", sa.Boolean(), server_default="false", nullable=False))
    op.add_column("rider_applications", sa.Column("plate", sa.String(16), nullable=True))
