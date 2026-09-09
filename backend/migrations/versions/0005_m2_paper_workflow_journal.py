"""Add durable Paper workflow dispatch and report read models.

All rows are immutable journal facts. Broker calls occur only after the
transaction that creates the dispatch, outbox action, and attempt commits.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0005_m2_paper_workflow_journal"
down_revision = "0004_m2_worker_recovery"
branch_labels = None
depends_on = None

JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.drop_constraint("ck_order_intent_events_state", "order_intent_events", type_="check")
    op.create_check_constraint(
        "ck_order_intent_events_state",
        "order_intent_events",
        "state IN ('PROPOSED', 'RISK_ACCEPTED', 'OUTBOXED', 'SUBMITTING', "
        "'ACKNOWLEDGED', 'PARTIALLY_FILLED', 'FILLED', 'PROTECTED', 'CANCEL_PENDING', "
        "'CLOSED', 'REJECTED', 'EXPIRED', 'CANCELED', 'UNKNOWN', 'QUARANTINED')",
    )
    op.create_table(
        "paper_dispatches",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "trade_plan_id",
            sa.Uuid(),
            sa.ForeignKey("trade_plans.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "order_intent_id",
            sa.Uuid(),
            sa.ForeignKey("order_intents.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "attempt_id",
            sa.Uuid(),
            sa.ForeignKey("paper_order_attempts.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "outbox_action_id",
            sa.Uuid(),
            sa.ForeignKey("outbox_actions.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("command_kind", sa.String(40), nullable=False),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("command_hash", sa.String(64), nullable=False),
        sa.Column("command_snapshot", JSONB, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "command_kind IN ('SUBMIT_ENTRY', 'CANCEL_ENTRY_REMAINDER', "
            "'ENSURE_PROTECTIVE_STOP', 'RECONCILE')",
            name="ck_paper_dispatches_command_kind",
        ),
    )
    op.create_index(
        "ix_paper_dispatches_intent_created",
        "paper_dispatches",
        ["order_intent_id", "created_at"],
    )

    op.create_table(
        "paper_account_observations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "portfolio_id",
            sa.Uuid(),
            sa.ForeignKey("portfolios.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("broker", sa.String(32), nullable=False),
        sa.Column("is_complete", sa.Boolean(), nullable=False),
        sa.Column("cash", sa.Numeric(20, 8), nullable=False),
        sa.Column("equity", sa.Numeric(20, 8), nullable=False),
        sa.Column("non_marginable_buying_power", sa.Numeric(20, 8), nullable=False),
        sa.Column("trading_blocked", sa.Boolean(), nullable=False),
        sa.Column("account_blocked", sa.Boolean(), nullable=False),
        sa.Column("trade_suspended_by_user", sa.Boolean(), nullable=False),
        sa.Column("broker_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.UniqueConstraint("portfolio_id", "broker", "content_hash"),
        sa.CheckConstraint(
            "cash >= 0 AND equity >= 0 AND non_marginable_buying_power >= 0",
            name="ck_paper_account_observations_nonnegative",
        ),
    )
    op.create_index(
        "ix_paper_account_observations_latest",
        "paper_account_observations",
        ["portfolio_id", "broker_observed_at"],
    )

    op.create_table(
        "paper_execution_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "order_intent_id",
            sa.Uuid(),
            sa.ForeignKey("order_intents.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("plan_decision_hash", sa.String(64), nullable=False),
        sa.Column("event_version", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("execution_hash", sa.String(64), nullable=False),
        sa.Column("execution_snapshot", JSONB, nullable=False),
        sa.Column("discrepancy_codes", JSONB, nullable=False),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("order_intent_id", "event_version"),
        sa.CheckConstraint("event_version > 0", name="ck_paper_execution_events_version"),
        sa.CheckConstraint(
            "state IN ('PUBLISHED', 'SUBMISSION_PENDING', 'SUBMISSION_UNCERTAIN', "
            "'SUBMITTED', 'PARTIALLY_FILLED', 'FILLED', 'CANCEL_PENDING', 'CANCELED', "
            "'REJECTED', 'EXPIRED', 'KILLED', 'QUARANTINED')",
            name="ck_paper_execution_events_state",
        ),
    )
    op.create_index(
        "ix_paper_execution_events_latest",
        "paper_execution_events",
        ["order_intent_id", "event_version"],
    )

    op.create_table(
        "paper_execution_reviews",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("plan_decision_hash", sa.String(64), nullable=False),
        sa.Column("report_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("report", JSONB, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_paper_execution_reviews_plan_time",
        "paper_execution_reviews",
        ["plan_decision_hash", "recorded_at"],
    )

    op.create_table(
        "paper_reconciliation_reports",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("plan_decision_hash", sa.String(64), nullable=False),
        sa.Column("report_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("report", JSONB, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_paper_reconciliation_reports_plan_time",
        "paper_reconciliation_reports",
        ["plan_decision_hash", "recorded_at"],
    )

    for table_name in (
        "paper_dispatches",
        "paper_account_observations",
        "paper_execution_events",
        "paper_execution_reviews",
        "paper_reconciliation_reports",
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
        "0005 is forward-only because downgrade would destroy Paper workflow evidence."
    )
