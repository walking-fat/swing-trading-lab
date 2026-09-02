"""Add the append-only M2 Paper execution and reconciliation journal.

The M1 tables remain intact for forward compatibility. M2 records every
submission attempt and broker observation as a new immutable fact so a timeout,
restart, or stale provider response can never overwrite newer broker truth.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003_m2_paper_execution_journal"
down_revision = "0002_m1_vertical_slice"
branch_labels = None
depends_on = None


JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.add_column("order_intents", sa.Column("request_hash", sa.String(64), nullable=True))
    op.add_column("order_intents", sa.Column("client_order_id", sa.String(48), nullable=True))
    op.execute(
        """
        UPDATE order_intents
        SET request_hash = md5(request_snapshot::text) || md5('m2:' || request_snapshot::text)
        WHERE request_hash IS NULL
        """
    )
    op.alter_column(
        "order_intents",
        "request_hash",
        existing_type=sa.String(64),
        nullable=False,
    )
    op.create_unique_constraint(
        "uq_order_intents_client_order_id", "order_intents", ["client_order_id"]
    )

    op.create_table(
        "order_intent_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "order_intent_id",
            sa.Uuid(),
            sa.ForeignKey("order_intents.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("event_version", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=False),
        sa.Column("event_hash", sa.String(64), nullable=False),
        sa.Column("event_data", JSONB, nullable=False),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("order_intent_id", "event_version"),
        sa.CheckConstraint("event_version > 0", name="ck_order_intent_events_positive_version"),
        sa.CheckConstraint(
            "state IN ('PROPOSED', 'RISK_ACCEPTED', 'OUTBOXED', 'SUBMITTING', "
            "'ACKNOWLEDGED', 'PARTIALLY_FILLED', 'FILLED', 'PROTECTED', 'CLOSED', "
            "'REJECTED', 'EXPIRED', 'CANCELED', 'UNKNOWN', 'QUARANTINED')",
            name="ck_order_intent_events_state",
        ),
    )
    op.create_index(
        "ix_order_intent_events_latest",
        "order_intent_events",
        ["order_intent_id", "event_version"],
    )

    op.create_table(
        "paper_order_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "order_intent_id",
            sa.Uuid(),
            sa.ForeignKey("order_intents.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("client_order_id", sa.String(48), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("request_snapshot", JSONB, nullable=False),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("prepared_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("order_intent_id", "attempt_number"),
        sa.CheckConstraint("attempt_number > 0", name="ck_paper_order_attempts_positive_number"),
    )
    op.create_index(
        "ix_paper_order_attempts_intent",
        "paper_order_attempts",
        ["order_intent_id", "attempt_number"],
    )

    op.create_table(
        "paper_order_attempt_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "attempt_id",
            sa.Uuid(),
            sa.ForeignKey("paper_order_attempts.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("event_sequence", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("event_hash", sa.String(64), nullable=False),
        sa.Column("event_data", JSONB, nullable=False),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("attempt_id", "event_sequence"),
        sa.CheckConstraint(
            "event_sequence > 0", name="ck_paper_order_attempt_events_positive_sequence"
        ),
        sa.CheckConstraint(
            "event_type IN ('SENT', 'ACKNOWLEDGED', 'REJECTED', 'UNKNOWN', 'ERROR', "
            "'LOOKUP_CONFIRMED_ORDER', 'LOOKUP_CONFIRMED_ABSENT')",
            name="ck_paper_order_attempt_events_type",
        ),
    )
    op.create_index(
        "ix_paper_order_attempt_events_latest",
        "paper_order_attempt_events",
        ["attempt_id", "event_sequence"],
    )

    op.create_table(
        "paper_order_observations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "order_intent_id",
            sa.Uuid(),
            sa.ForeignKey("order_intents.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("broker", sa.String(32), nullable=False),
        sa.Column("broker_order_id", sa.String(128), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("side", sa.String(8), nullable=False),
        sa.Column("order_type", sa.String(32), nullable=False),
        sa.Column("requested_quantity", sa.Numeric(20, 8), nullable=False),
        sa.Column("cumulative_filled_quantity", sa.Numeric(20, 8), nullable=False),
        sa.Column("limit_price", sa.Numeric(20, 8)),
        sa.Column("stop_price", sa.Numeric(20, 8)),
        sa.Column("broker_updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observation_quality", sa.String(16), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("raw_snapshot", JSONB, nullable=False),
        sa.UniqueConstraint("broker", "broker_order_id", "content_hash"),
        sa.CheckConstraint("side IN ('BUY', 'SELL')", name="ck_paper_order_observations_side"),
        sa.CheckConstraint(
            "requested_quantity > 0", name="ck_paper_order_observations_positive_quantity"
        ),
        sa.CheckConstraint(
            "cumulative_filled_quantity >= 0 AND "
            "cumulative_filled_quantity <= requested_quantity",
            name="ck_paper_order_observations_fill_range",
        ),
        sa.CheckConstraint(
            "limit_price IS NULL OR limit_price > 0",
            name="ck_paper_order_observations_positive_limit",
        ),
        sa.CheckConstraint(
            "stop_price IS NULL OR stop_price > 0",
            name="ck_paper_order_observations_positive_stop",
        ),
        sa.CheckConstraint(
            "observation_quality IN ('CURRENT', 'STALE', 'CONFLICT')",
            name="ck_paper_order_observations_quality",
        ),
    )
    op.create_index(
        "ix_paper_order_observations_latest",
        "paper_order_observations",
        ["broker", "broker_order_id", "broker_updated_at"],
    )
    op.create_index(
        "ix_paper_order_observations_intent",
        "paper_order_observations",
        ["order_intent_id", "observed_at"],
    )

    op.create_table(
        "paper_fill_observations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "order_intent_id",
            sa.Uuid(),
            sa.ForeignKey("order_intents.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("broker", sa.String(32), nullable=False),
        sa.Column("broker_order_id", sa.String(128), nullable=False),
        sa.Column("broker_fill_id", sa.String(128), nullable=False),
        sa.Column("quantity", sa.Numeric(20, 8), nullable=False),
        sa.Column("price", sa.Numeric(20, 8), nullable=False),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("raw_snapshot", JSONB, nullable=False),
        sa.UniqueConstraint("broker", "broker_fill_id"),
        sa.CheckConstraint("quantity > 0", name="ck_paper_fill_observations_positive_quantity"),
        sa.CheckConstraint("price > 0", name="ck_paper_fill_observations_positive_price"),
    )
    op.create_index(
        "ix_paper_fill_observations_intent_time",
        "paper_fill_observations",
        ["order_intent_id", "executed_at"],
    )

    op.create_table(
        "paper_position_snapshots",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "portfolio_id",
            sa.Uuid(),
            sa.ForeignKey("portfolios.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("broker", sa.String(32), nullable=False),
        sa.Column("is_complete", sa.Boolean(), nullable=False),
        sa.Column("broker_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("raw_snapshot", JSONB, nullable=False),
        sa.UniqueConstraint("portfolio_id", "broker", "content_hash"),
        sa.UniqueConstraint("id", "portfolio_id"),
    )
    op.create_index(
        "ix_paper_position_snapshots_latest",
        "paper_position_snapshots",
        ["portfolio_id", "broker_observed_at"],
    )
    op.create_table(
        "paper_position_snapshot_items",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "snapshot_id",
            sa.Uuid(),
            sa.ForeignKey("paper_position_snapshots.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "instrument_id",
            sa.Uuid(),
            sa.ForeignKey("instruments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("quantity", sa.Numeric(20, 8), nullable=False),
        sa.Column("average_entry", sa.Numeric(20, 8), nullable=False),
        sa.Column("available_quantity", sa.Numeric(20, 8), nullable=False),
        sa.UniqueConstraint("snapshot_id", "instrument_id"),
        sa.CheckConstraint("quantity >= 0", name="ck_paper_position_items_nonnegative_quantity"),
        sa.CheckConstraint(
            "average_entry >= 0", name="ck_paper_position_items_nonnegative_entry"
        ),
        sa.CheckConstraint(
            "available_quantity >= 0 AND available_quantity <= quantity",
            name="ck_paper_position_items_available_range",
        ),
    )

    op.create_table(
        "paper_position_reconciliations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "portfolio_id",
            sa.Uuid(),
            nullable=False,
        ),
        sa.Column(
            "observed_snapshot_id",
            sa.Uuid(),
            nullable=False,
        ),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("expected_hash", sa.String(64), nullable=False),
        sa.Column("record_hash", sa.String(64), nullable=False),
        sa.Column("expected_positions", JSONB, nullable=False),
        sa.Column("discrepancies", JSONB, nullable=False),
        sa.Column("actions", JSONB, nullable=False),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["portfolio_id"], ["portfolios.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["observed_snapshot_id", "portfolio_id"],
            ["paper_position_snapshots.id", "paper_position_snapshots.portfolio_id"],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "status IN ('CLEAR', 'MISMATCH', 'INCOMPLETE', 'QUARANTINED')",
            name="ck_paper_position_reconciliations_status",
        ),
    )
    op.create_index(
        "ix_paper_position_reconciliations_latest",
        "paper_position_reconciliations",
        ["portfolio_id", "reconciled_at"],
    )

    op.create_table(
        "circuit_breaker_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("scope_type", sa.String(32), nullable=False),
        sa.Column("scope_key", sa.String(128), nullable=False),
        sa.Column("breaker_type", sa.String(64), nullable=False),
        sa.Column("event_version", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=False),
        sa.Column("event_hash", sa.String(64), nullable=False),
        sa.Column("evidence", JSONB, nullable=False),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("scope_type", "scope_key", "breaker_type", "event_version"),
        sa.CheckConstraint("event_version > 0", name="ck_circuit_breaker_events_version"),
        sa.CheckConstraint(
            "state IN ('OPEN', 'HALF_OPEN', 'CLOSED')",
            name="ck_circuit_breaker_events_state",
        ),
    )
    op.create_index(
        "ix_circuit_breaker_events_latest",
        "circuit_breaker_events",
        ["scope_type", "scope_key", "breaker_type", "event_version"],
    )

    op.execute(
        """
        CREATE FUNCTION prevent_m2_journal_mutation() RETURNS trigger AS $$
        BEGIN
          RAISE EXCEPTION 'M2 execution journal rows are append-only';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    for table_name in (
        "order_intents",
        "order_intent_events",
        "paper_order_attempts",
        "paper_order_attempt_events",
        "paper_order_observations",
        "paper_fill_observations",
        "paper_position_snapshots",
        "paper_position_snapshot_items",
        "paper_position_reconciliations",
        "circuit_breaker_events",
    ):
        op.execute(
            f"""
            CREATE TRIGGER {table_name}_append_only
            BEFORE UPDATE OR DELETE ON {table_name}
            FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()
            """
        )
        op.execute(
            f"""
            CREATE TRIGGER {table_name}_no_truncate
            BEFORE TRUNCATE ON {table_name}
            FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()
            """
        )


def downgrade() -> None:
    raise RuntimeError(
        "0003 is forward-only because downgrade would destroy Paper execution evidence."
    )
