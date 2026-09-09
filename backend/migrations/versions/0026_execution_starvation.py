"""Add bounded immutable evidence for Paper execution-starvation review."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0026_execution_starvation"
down_revision = "0025_paper_strategy_runtime"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "paper_plan_execution_observation_buckets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "trade_plan_id",
            sa.Uuid(),
            sa.ForeignKey("trade_plans.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("plan_decision_hash", sa.String(64), nullable=False),
        sa.Column("strategy_id", sa.String(64), nullable=False),
        sa.Column("strategy_version", sa.String(32), nullable=False),
        sa.Column("symbol", sa.String(16), nullable=False),
        sa.Column("market_session", sa.Date(), nullable=False),
        sa.Column("bucket_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("bucket_ended_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expected_window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expected_window_ended_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_cycle_received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_cycle_received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_provider_quote_at", sa.DateTime(timezone=True)),
        sa.Column("last_provider_quote_at", sa.DateTime(timezone=True)),
        sa.Column("observation_count", sa.Integer(), nullable=False),
        sa.Column("valid_quote_count", sa.Integer(), nullable=False),
        sa.Column("max_receive_gap_seconds", sa.Numeric(10, 3), nullable=False),
        sa.Column("minimum_bid", sa.Numeric(20, 8)),
        sa.Column("maximum_ask", sa.Numeric(20, 8)),
        sa.Column("minimum_last", sa.Numeric(20, 8)),
        sa.Column("maximum_last", sa.Numeric(20, 8)),
        sa.Column("outcome_counts", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("reason_counts", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("gate_healthy_counts", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("checkpoint_hashes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("observation_chain_hash", sa.String(64), nullable=False),
        sa.Column("bucket_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("reason_codes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "trade_plan_id",
            "market_session",
            "bucket_started_at",
            name="uq_paper_plan_execution_observation_bucket",
        ),
        sa.CheckConstraint("plan_decision_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("observation_chain_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("bucket_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("bucket_started_at < bucket_ended_at"),
        sa.CheckConstraint("expected_window_started_at < expected_window_ended_at"),
        sa.CheckConstraint("expected_window_started_at >= bucket_started_at"),
        sa.CheckConstraint("expected_window_ended_at <= bucket_ended_at"),
        sa.CheckConstraint("first_cycle_received_at <= last_cycle_received_at"),
        sa.CheckConstraint("observation_count > 0"),
        sa.CheckConstraint("valid_quote_count BETWEEN 0 AND observation_count"),
        sa.CheckConstraint("max_receive_gap_seconds >= 0"),
    )
    op.create_index(
        "ix_paper_plan_execution_observation_session",
        "paper_plan_execution_observation_buckets",
        ["strategy_id", "strategy_version", "market_session", "trade_plan_id"],
    )
    op.create_table(
        "paper_execution_starvation_assessments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "strategy_version_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_versions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("strategy_id", sa.String(64), nullable=False),
        sa.Column("strategy_version", sa.String(32), nullable=False),
        sa.Column("parameter_hash", sa.String(64), nullable=False),
        sa.Column("window_ended_on", sa.Date(), nullable=False),
        sa.Column("window_sessions", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("reason_codes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("metrics", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source_plan_hashes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source_bucket_hashes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "source_activity_hashes", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("evidence_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("promotable", sa.Boolean(), nullable=False),
        sa.Column("paper_authority", sa.Boolean(), nullable=False),
        sa.Column("live_authority", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "strategy_id",
            "strategy_version",
            "window_ended_on",
            "window_sessions",
            name="uq_paper_execution_starvation_window",
        ),
        sa.CheckConstraint("window_sessions IN (5, 10)"),
        sa.CheckConstraint(
            "status IN ('DAY5_DIAGNOSTIC', 'DAY10_STARVATION', 'NOT_STARVED', 'NOT_ASSESSABLE')"
        ),
        sa.CheckConstraint("evidence_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("parameter_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("promotable = false"),
        sa.CheckConstraint("paper_authority = false"),
        sa.CheckConstraint("live_authority = false"),
    )
    op.create_index(
        "ix_paper_execution_starvation_assessment_created",
        "paper_execution_starvation_assessments",
        ["created_at", "status"],
    )
    for table in (
        "paper_plan_execution_observation_buckets",
        "paper_execution_starvation_assessments",
    ):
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
    raise RuntimeError("0026 is forward-only because execution-starvation evidence is immutable.")
