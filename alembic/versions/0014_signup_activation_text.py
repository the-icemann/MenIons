"""Sign-ups keep the whole activation message from Kapso's Open WhatsApp link, not only a short code.

Revision ID: 0014
Revises: 0013
"""

import sqlalchemy as sa

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("signups", "code", type_=sa.Text(), existing_type=sa.String(12), existing_nullable=True)


def downgrade() -> None:
    op.execute("UPDATE signups SET code = left(code, 12)")
    op.alter_column("signups", "code", type_=sa.String(12), existing_type=sa.Text(), existing_nullable=True)
