"""Add the append-only Champion Paper exit journal.

The journal records deterministic exit state transitions and commands. Existing
outbox and order-attempt tables remain the authority for dispatch crash recovery.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007_m2_paper_exit_journal"
down_revision = "0006_m2_unattended_checkpoint"
branch_labels = None
depends_on = None

JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.create_table(
        "paper_exit_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "trade_plan_id",
            sa.Uuid(),
            sa.ForeignKey("trade_plans.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("plan_decision_hash", sa.String(64), nullable=False),
        sa.Column("event_version", sa.Integer(), nullable=False),
        sa.Column("phase", sa.String(40), nullable=False),
        sa.Column("previous_exit_hash", sa.String(64)),
        sa.Column("exit_hash", sa.String(64), nullable=False),
        sa.Column("transition_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("exit_snapshot", JSONB, nullable=False),
        sa.Column("command_hashes", JSONB, nullable=False),
        sa.Column("action_hashes", JSONB, nullable=False),
        sa.Column("discrepancy_codes", JSONB, nullable=False),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("trade_plan_id", "event_version"),
        sa.UniqueConstraint("trade_plan_id", "exit_hash"),
        sa.CheckConstraint("event_version > 0", name="ck_paper_exit_events_version"),
        sa.CheckConstraint(
            "phase IN ('AWAITING_ENTRY_TERMINAL', 'ENTRY_CANCEL_PENDING', "
            "'INITIAL_PROTECTION', 'FIRST_REDUCTION_PENDING', 'RUNNER', "
            "'RUNNER_STOP_PENDING', 'FULL_EXIT_PENDING', "
            "'PROTECTIVE_EXIT_PENDING', 'CLOSED', 'QUARANTINED')",
            name="ck_paper_exit_events_phase",
        ),
    )
    op.create_index(
        "ix_paper_exit_events_recovery",
        "paper_exit_events",
        ["trade_plan_id", "event_version"],
    )

    op.create_table(
        "paper_exit_commands",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "exit_event_id",
            sa.Uuid(),
            sa.ForeignKey("paper_exit_events.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "trade_plan_id",
            sa.Uuid(),
            sa.ForeignKey("trade_plans.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("command_id", sa.String(48), nullable=False, unique=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("command_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("command_snapshot", JSONB, nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("required_protective_release_quantity", sa.Integer(), nullable=False),
        sa.Column("maximum_aggregate_sell_quantity", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("quantity > 0", name="ck_paper_exit_commands_quantity"),
        sa.CheckConstraint(
            "required_protective_release_quantity >= 0",
            name="ck_paper_exit_commands_protective_release",
        ),
        sa.CheckConstraint(
            "maximum_aggregate_sell_quantity >= 0",
            name="ck_paper_exit_commands_aggregate_sell",
        ),
        sa.CheckConstraint(
            "kind IN ('CANCEL_ENTRY_REMAINDER', 'FIRST_REDUCTION', "
            "'RAISE_RUNNER_STOP', 'EMERGENCY_EXIT', 'EVENT_EXIT', 'TIME_EXIT')",
            name="ck_paper_exit_commands_kind",
        ),
    )
    op.create_index(
        "ix_paper_exit_commands_plan_time",
        "paper_exit_commands",
        ["trade_plan_id", "created_at"],
    )

    op.create_table(
        "paper_exit_actions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "exit_command_id",
            sa.Uuid(),
            sa.ForeignKey("paper_exit_commands.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "trade_plan_id",
            sa.Uuid(),
            sa.ForeignKey("trade_plans.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("action_sequence", sa.Integer(), nullable=False),
        sa.Column("action_id", sa.String(48), nullable=False, unique=True),
        sa.Column("action_kind", sa.String(40), nullable=False),
        sa.Column("command_id", sa.String(48), nullable=False),
        sa.Column("action_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("action_snapshot", JSONB, nullable=False),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("exit_command_id", "action_sequence"),
        sa.CheckConstraint(
            "action_sequence > 0", name="ck_paper_exit_actions_positive_sequence"
        ),
        sa.CheckConstraint(
            "action_kind IN ('CANCEL_ORDER', 'SUBMIT_MARKET_SELL', "
            "'SUBMIT_STOP_SELL')",
            name="ck_paper_exit_actions_kind",
        ),
    )
    op.create_index(
        "ix_paper_exit_actions_plan_sequence",
        "paper_exit_actions",
        ["trade_plan_id", "created_at", "action_sequence"],
    )

    op.create_table(
        "paper_exit_dispatches",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "exit_action_id",
            sa.Uuid(),
            sa.ForeignKey("paper_exit_actions.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "order_intent_id",
            sa.Uuid(),
            sa.ForeignKey("order_intents.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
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
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_paper_exit_dispatches_created",
        "paper_exit_dispatches",
        ["created_at", "id"],
    )

    for table_name in (
        "paper_exit_events",
        "paper_exit_commands",
        "paper_exit_actions",
        "paper_exit_dispatches",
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
    raise RuntimeError("0007 is forward-only because downgrade would destroy Paper exit evidence.")
