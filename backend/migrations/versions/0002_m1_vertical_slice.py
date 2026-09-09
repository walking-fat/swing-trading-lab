"""Add normalized ingestion, reproducible evaluation, research, and audit safety.

This is a forward-only migration. Its downgrade intentionally refuses to drop
audit or decision data.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002_m1_vertical_slice"
down_revision = "0001_m1_foundation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_sessions",
        sa.Column("session_date", sa.Date(), primary_key=True),
        sa.Column("open_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("close_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("calendar_version", sa.String(64), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("close_at > open_at", name="ck_market_sessions_positive_window"),
    )
    op.create_table(
        "universe_memberships",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("instrument_id", sa.Uuid(), sa.ForeignKey("instruments.id"), nullable=False),
        sa.Column("universe", sa.String(64), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_through", sa.Date()),
        sa.Column("review_status", sa.String(24), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("instrument_id", "universe", "effective_from"),
        sa.CheckConstraint(
            "effective_through IS NULL OR effective_through >= effective_from",
            name="ck_universe_memberships_date_order",
        ),
    )
    op.create_index(
        "ix_universe_memberships_active",
        "universe_memberships",
        ["universe", "effective_from", "effective_through"],
    )
    op.create_table(
        "raw_provider_payloads",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("endpoint", sa.String(128), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.UniqueConstraint("provider", "content_hash"),
    )
    op.create_table(
        "feature_snapshots",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("instrument_id", sa.Uuid(), sa.ForeignKey("instruments.id"), nullable=False),
        sa.Column(
            "strategy_version_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_versions.id"),
            nullable=False,
        ),
        sa.Column("signal_session", sa.Date(), nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("features", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("instrument_id", "strategy_version_id", "signal_session"),
    )
    op.create_table(
        "strategy_evaluations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("instrument_id", sa.Uuid(), sa.ForeignKey("instruments.id"), nullable=False),
        sa.Column(
            "strategy_version_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_versions.id"),
            nullable=False,
        ),
        sa.Column("signal_session", sa.Date(), nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("decision_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("selected_pivot_session", sa.Date()),
        sa.Column("rejection_reasons", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("decision_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("instrument_id", "strategy_version_id", "signal_session"),
        sa.CheckConstraint(
            "status IN ('ACCEPTED', 'REJECTED', 'CAPACITY_SKIPPED', 'QUARANTINED')",
            name="ck_strategy_evaluations_status",
        ),
    )
    op.create_table(
        "research_packets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("instrument_id", sa.Uuid(), sa.ForeignKey("instruments.id"), nullable=False),
        sa.Column("schema_version", sa.String(16), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column("reasoning_effort", sa.String(16), nullable=False),
        sa.Column("prompt_version", sa.String(32), nullable=False),
        sa.Column("source_set_hash", sa.String(64), nullable=False),
        sa.Column("packet_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("packet", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("input_tokens >= 0", name="ck_research_packets_input_tokens"),
        sa.CheckConstraint("output_tokens >= 0", name="ck_research_packets_output_tokens"),
    )
    op.create_table(
        "portfolios",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("portfolio_key", sa.String(64), nullable=False, unique=True),
        sa.Column("environment", sa.String(16), nullable=False),
        sa.Column("broker", sa.String(32), nullable=False),
        sa.Column("execution_mode", sa.String(32), nullable=False),
        sa.Column("policy_version", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "cash_ledger_entries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("portfolio_id", sa.Uuid(), sa.ForeignKey("portfolios.id"), nullable=False),
        sa.Column("category", sa.String(24), nullable=False),
        sa.Column("amount", sa.Numeric(20, 8), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settlement_date", sa.Date()),
        sa.Column("reference_type", sa.String(32), nullable=False),
        sa.Column("reference_id", sa.Uuid()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_cash_ledger_portfolio_effective",
        "cash_ledger_entries",
        ["portfolio_id", "effective_at"],
    )
    op.create_table(
        "quote_observations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("instrument_id", sa.Uuid(), sa.ForeignKey("instruments.id"), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("feed", sa.String(32), nullable=False),
        sa.Column("bid", sa.Numeric(20, 8), nullable=False),
        sa.Column("ask", sa.Numeric(20, 8), nullable=False),
        sa.Column("last", sa.Numeric(20, 8), nullable=False),
        sa.Column("quote_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trade_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("conditions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint("ask > bid AND bid > 0", name="ck_quote_observations_valid_book"),
        sa.CheckConstraint("last > 0", name="ck_quote_observations_positive_last"),
    )
    op.create_index(
        "ix_quote_observations_instrument_time",
        "quote_observations",
        ["instrument_id", "ingested_at"],
    )
    op.create_table(
        "positions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("portfolio_id", sa.Uuid(), sa.ForeignKey("portfolios.id"), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), sa.ForeignKey("instruments.id"), nullable=False),
        sa.Column("quantity", sa.Numeric(20, 8), nullable=False),
        sa.Column("average_entry", sa.Numeric(20, 8), nullable=False),
        sa.Column("source", sa.String(24), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("raw_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.UniqueConstraint("portfolio_id", "instrument_id", "source"),
        sa.CheckConstraint("quantity >= 0", name="ck_positions_nonnegative_quantity"),
        sa.CheckConstraint("average_entry >= 0", name="ck_positions_nonnegative_entry"),
    )
    op.create_table(
        "reconciliation_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("portfolio_id", sa.Uuid(), sa.ForeignKey("portfolios.id"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("is_complete", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("discrepancies", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("actions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    )
    op.create_table(
        "outbox_actions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("action_type", sa.String(64), nullable=False),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("leased_until", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("attempt >= 0", name="ck_outbox_actions_nonnegative_attempt"),
    )
    op.create_index(
        "ix_outbox_actions_claim", "outbox_actions", ["state", "available_at", "leased_until"]
    )

    for table_name, column_name in (
        ("signals", "decision_snapshot"),
        ("order_intents", "request_snapshot"),
        ("broker_orders", "raw_snapshot"),
        ("job_runs", "result"),
        ("audit_events", "event_data"),
    ):
        op.alter_column(
            table_name,
            column_name,
            existing_type=sa.JSON(),
            type_=postgresql.JSONB(astext_type=sa.Text()),
            postgresql_using=f"{column_name}::jsonb",
        )

    op.add_column(
        "signals",
        sa.Column("setup_key", sa.String(192), nullable=True),
    )
    op.add_column("signals", sa.Column("decision_hash", sa.String(64), nullable=True))
    op.create_unique_constraint("uq_signals_setup_key", "signals", ["setup_key"])
    op.create_unique_constraint("uq_signals_decision_hash", "signals", ["decision_hash"])

    op.add_column(
        "daily_bars",
        sa.Column("raw_payload_id", sa.Uuid(), sa.ForeignKey("raw_provider_payloads.id")),
    )
    op.add_column(
        "daily_bars",
        sa.Column("quality_status", sa.String(24), nullable=False, server_default="VALID"),
    )
    op.add_column(
        "daily_bars",
        sa.Column("is_complete", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.create_check_constraint(
        "ck_daily_bars_ohlc",
        "daily_bars",
        'open > 0 AND high > 0 AND low > 0 AND close > 0 AND volume >= 0 '
        'AND high >= open AND high >= close AND high >= low '
        'AND low <= open AND low <= close',
    )

    op.add_column("trade_plans", sa.Column("decision_hash", sa.String(64), nullable=True))
    op.add_column("trade_plans", sa.Column("planned_risk", sa.Numeric(20, 8), nullable=True))
    op.add_column("trade_plans", sa.Column("maximum_notional", sa.Numeric(20, 8), nullable=True))
    op.add_column(
        "trade_plans",
        sa.Column("exit_lifecycle", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "trade_plans",
        sa.Column("decision_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "trade_plans",
        sa.Column("research_packet_id", sa.Uuid(), sa.ForeignKey("research_packets.id")),
    )
    op.create_unique_constraint("uq_trade_plans_decision_hash", "trade_plans", ["decision_hash"])
    op.create_check_constraint("ck_trade_plans_positive_quantity", "trade_plans", "quantity > 0")
    op.create_check_constraint(
        "ck_trade_plans_entry_boundary",
        "trade_plans",
        "initial_stop < entry_trigger AND entry_trigger <= maximum_entry",
    )
    op.create_check_constraint(
        "ck_trade_plans_validity_window", "trade_plans", "valid_from < expires_at"
    )
    op.create_index(
        "uq_trade_plans_one_champion_active",
        "trade_plans",
        ["portfolio"],
        unique=True,
        postgresql_where=sa.text(
            "portfolio = 'CHAMPION_PAPER' AND state IN "
            "('PUBLISHED_NO_SUBMISSION', 'ACTIVE', 'SUBMITTING', 'ACKNOWLEDGED', "
            "'PARTIALLY_FILLED', 'FILLED', 'PROTECTED')"
        ),
    )

    op.add_column(
        "audit_events", sa.Column("idempotency_key", sa.String(192), nullable=True)
    )
    op.execute("UPDATE audit_events SET idempotency_key = 'legacy:' || id::text")
    op.alter_column(
        "audit_events", "idempotency_key", existing_type=sa.String(192), nullable=False
    )
    op.create_unique_constraint(
        "uq_audit_events_idempotency_key", "audit_events", ["idempotency_key"]
    )
    op.create_index("ix_daily_bars_session_date", "daily_bars", ["session_date"])
    op.create_index("ix_audit_events_entity", "audit_events", ["entity_type", "entity_id"])
    op.execute(
        """
        CREATE FUNCTION prevent_audit_event_mutation() RETURNS trigger AS $$
        BEGIN
          RAISE EXCEPTION 'audit_events are append-only';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_events_append_only
        BEFORE UPDATE OR DELETE ON audit_events
        FOR EACH ROW EXECUTE FUNCTION prevent_audit_event_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_events_no_truncate
        BEFORE TRUNCATE ON audit_events
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_audit_event_mutation()
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "0002 is forward-only because downgrade would destroy lineage, decisions, and audit data."
    )
