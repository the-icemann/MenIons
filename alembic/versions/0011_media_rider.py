"""Which rider took each parcel photo: a job can change hands.

Revision ID: 0011
Revises: 0010
"""

import sqlalchemy as sa

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("media", sa.Column("rider_id", sa.Integer(), nullable=True))
    op.create_foreign_key("fk_media_rider_id_riders", "media", "riders", ["rider_id"], ["id"])


def downgrade() -> None:
    op.drop_constraint("fk_media_rider_id_riders", "media", type_="foreignkey")
    op.drop_column("media", "rider_id")
