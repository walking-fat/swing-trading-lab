"""Add append-only daily-bar revision evidence.

Providers can legitimately revise a complete daily aggregate after its first
publication. This journal preserves every distinct raw revision and its
normalized fact values without mutating the first-seen daily bar.
"""

import sqlalchemy as sa
from alembic import op

revision = "0010_ps038_daily_bar_revisions"
down_revision = "0009_ps026_order_semantics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "daily_bar_revisions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "instrument_id",
            sa.Uuid(),
            sa.ForeignKey("instruments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("adjustment_basis", sa.String(64), nullable=False),
        sa.Column("open", sa.Numeric(20, 8), nullable=False),
        sa.Column("high", sa.Numeric(20, 8), nullable=False),
        sa.Column("low", sa.Numeric(20, 8), nullable=False),
        sa.Column("close", sa.Numeric(20, 8), nullable=False),
        sa.Column("volume", sa.Numeric(24, 4), nullable=False),
        sa.Column("provider_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("raw_content_hash", sa.String(64), nullable=False),
        sa.Column(
            "raw_payload_id",
            sa.Uuid(),
            sa.ForeignKey("raw_provider_payloads.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "instrument_id",
            "session_date",
            "provider",
            "adjustment_basis",
            "raw_content_hash",
            name="uq_daily_bar_revisions_identity_hash",
        ),
        sa.CheckConstraint(
            "open > 0 AND high > 0 AND low > 0 AND close > 0 AND volume >= 0 "
            "AND high >= open AND high >= close AND high >= low "
            "AND low <= open AND low <= close",
            name="ck_daily_bar_revisions_ohlcv",
        ),
        sa.CheckConstraint(
            "raw_content_hash ~ '^[0-9a-f]{64}$'",
            name="ck_daily_bar_revisions_content_hash",
        ),
        sa.CheckConstraint(
            "length(provider) > 0",
            name="ck_daily_bar_revisions_provider",
        ),
        sa.CheckConstraint(
            "length(adjustment_basis) > 0",
            name="ck_daily_bar_revisions_adjustment_basis",
        ),
    )
    op.create_index(
        "ix_daily_bar_revisions_identity_observed",
        "daily_bar_revisions",
        [
            "instrument_id",
            "session_date",
            "provider",
            "adjustment_basis",
            "observed_at",
        ],
    )
    op.execute(
        """
        CREATE TRIGGER daily_bar_revisions_append_only
        BEFORE UPDATE OR DELETE ON daily_bar_revisions
        FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER daily_bar_revisions_no_truncate
        BEFORE TRUNCATE ON daily_bar_revisions
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "0010 is forward-only because downgrade would destroy daily-bar revision evidence."
    )
