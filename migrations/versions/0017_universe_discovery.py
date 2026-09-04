"""Add immutable broad-market discovery runs and non-executable nominations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0017_universe_discovery"
down_revision = "0016_notification_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "universe_discovery_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("discovery_version", sa.String(64), nullable=False),
        sa.Column("signal_session", sa.Date(), nullable=False),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column("source_status", sa.String(16), nullable=False),
        sa.Column("source_count", sa.Integer(), nullable=False),
        sa.Column("eligible_before_limit", sa.Integer(), nullable=False),
        sa.Column("nomination_count", sa.Integer(), nullable=False),
        sa.Column(
            "exclusion_counts",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("source_content_hash", sa.String(64), nullable=False),
        sa.Column(
            "source_payload_id",
            sa.Uuid(),
            sa.ForeignKey("raw_provider_payloads.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("discovery_version", "signal_session"),
        sa.CheckConstraint("source = 'MASSIVE_FULL_MARKET_SNAPSHOT'"),
        sa.CheckConstraint("source_status IN ('OK', 'DELAYED')"),
        sa.CheckConstraint("source_count BETWEEN 1000 AND 20000"),
        sa.CheckConstraint("eligible_before_limit >= nomination_count"),
        sa.CheckConstraint("nomination_count BETWEEN 0 AND 100"),
        sa.CheckConstraint("source_content_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("complete = true"),
    )
    op.create_table(
        "universe_nominations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "discovery_run_id",
            sa.Uuid(),
            sa.ForeignKey("universe_discovery_runs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("symbol", sa.String(16), nullable=False),
        sa.Column("liquidity_rank", sa.Integer(), nullable=False),
        sa.Column("close", sa.Numeric(20, 8), nullable=False),
        sa.Column("volume", sa.Numeric(24, 4), nullable=False),
        sa.Column("dollar_volume", sa.Numeric(28, 8), nullable=False),
        sa.Column("status", sa.String(48), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("discovery_run_id", "symbol"),
        sa.UniqueConstraint("discovery_run_id", "liquidity_rank"),
        sa.CheckConstraint("liquidity_rank BETWEEN 1 AND 100"),
        sa.CheckConstraint("close >= 10"),
        sa.CheckConstraint("volume >= 0"),
        sa.CheckConstraint("dollar_volume >= 50000000"),
        sa.CheckConstraint(
            "status = 'NOMINATED_PROFILE_AND_HISTORY_PENDING'"
        ),
    )
    op.create_index(
        "ix_universe_nominations_review",
        "universe_nominations",
        ["status", "created_at", "liquidity_rank"],
    )
    for table in ("universe_discovery_runs", "universe_nominations"):
        op.execute(
            f"""
            CREATE TRIGGER {table}_append_only
            BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()
            """
        )
        op.execute(
            f"""
            CREATE TRIGGER {table}_no_truncate
            BEFORE TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()
            """
        )


def downgrade() -> None:
    raise RuntimeError(
        "0017 is forward-only because downgrade would destroy discovery evidence."
    )
