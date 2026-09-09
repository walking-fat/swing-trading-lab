"""Retain already-read broker marks; historical observations remain unknown."""

import sqlalchemy as sa
from alembic import op

revision = "0030_position_marks"
down_revision = "0029_owner_paper_research"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("paper_position_snapshot_items", sa.Column("current_price", sa.Numeric(28, 8)))
    op.add_column("paper_position_snapshot_items", sa.Column("market_value", sa.Numeric(28, 8)))


def downgrade() -> None:
    raise RuntimeError("Forward-only: retained broker observations must not be destroyed.")
