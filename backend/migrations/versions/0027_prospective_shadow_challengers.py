"""Add immutable prospective Shadow Challenger evidence and verdicts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0027_shadow_challengers"
down_revision = "0026_execution_starvation"
branch_labels = None
depends_on = None


JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.create_table(
        "paper_shadow_challenger_programs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "hypothesis_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_hypotheses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "source_trial_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_trials.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("strategy_id", sa.String(64), nullable=False),
        sa.Column("base_strategy_version", sa.String(32), nullable=False),
        sa.Column("base_parameter_hash", sa.String(64), nullable=False),
        sa.Column("challenger_parameter_hash", sa.String(64), nullable=False),
        sa.Column("challenger_parameters", JSONB, nullable=False),
        sa.Column("risk_envelope_hash", sa.String(64), nullable=False),
        sa.Column("universe_release_hash", sa.String(64), nullable=False),
        sa.Column("market_calendar_hash", sa.String(64), nullable=False),
        sa.Column("planning_policy_hash", sa.String(64), nullable=False),
        sa.Column("historical_evidence_hash", sa.String(64), nullable=False),
        sa.Column("initial_checkpoint_hash", sa.String(64), nullable=False),
        sa.Column("initial_equity", sa.Numeric(20, 8), nullable=False),
        sa.Column("initial_cash", sa.Numeric(20, 8), nullable=False),
        sa.Column("initial_buying_power", sa.Numeric(20, 8), nullable=False),
        sa.Column("holdout_started_on", sa.Date(), nullable=False),
        sa.Column("holdout_planning_ends_on", sa.Date(), nullable=False),
        sa.Column("frozen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("program_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("paper_authority", sa.Boolean(), nullable=False),
        sa.Column("live_authority", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("hypothesis_id", "source_trial_id", name="uq_shadow_program_source"),
        sa.CheckConstraint("base_parameter_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("challenger_parameter_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("risk_envelope_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("universe_release_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("market_calendar_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("planning_policy_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("historical_evidence_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("initial_checkpoint_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint(
            "initial_equity > 0 AND initial_cash >= 0 AND initial_buying_power >= 0"
        ),
        sa.CheckConstraint("program_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("holdout_planning_ends_on >= holdout_started_on"),
        sa.CheckConstraint("state IN ('FROZEN', 'COMPLETE', 'REJECTED', 'INCOMPLETE')"),
        sa.CheckConstraint("paper_authority = false"),
        sa.CheckConstraint("live_authority = false"),
    )
    op.create_table(
        "paper_shadow_challenger_evaluations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "program_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_programs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("cohort", sa.String(16), nullable=False),
        sa.Column(
            "instrument_id",
            sa.Uuid(),
            sa.ForeignKey("instruments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("symbol", sa.String(16), nullable=False),
        sa.Column("signal_session", sa.Date(), nullable=False),
        sa.Column("parameter_hash", sa.String(64), nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("decision_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("decision_snapshot", JSONB, nullable=False),
        sa.Column("source_bar_hashes", JSONB, nullable=False),
        sa.Column("universe_release_hash", sa.String(64), nullable=False),
        sa.Column("market_calendar_hash", sa.String(64), nullable=False),
        sa.Column("paper_authority", sa.Boolean(), nullable=False),
        sa.Column("live_authority", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "program_id",
            "cohort",
            "instrument_id",
            "signal_session",
            name="uq_shadow_evaluation_identity",
        ),
        sa.CheckConstraint("cohort IN ('BASE', 'CHALLENGER')"),
        sa.CheckConstraint("parameter_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("input_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("decision_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("universe_release_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("market_calendar_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("status IN ('ACCEPTED', 'REJECTED', 'CAPACITY_SKIPPED', 'QUARANTINED')"),
        sa.CheckConstraint("paper_authority = false"),
        sa.CheckConstraint("live_authority = false"),
    )
    op.create_index(
        "ix_shadow_challenger_evaluations_session",
        "paper_shadow_challenger_evaluations",
        ["program_id", "signal_session", "cohort", "symbol"],
    )
    op.create_table(
        "paper_shadow_challenger_session_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "program_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_programs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("cohort", sa.String(16), nullable=False),
        sa.Column("signal_session", sa.Date(), nullable=False),
        sa.Column("universe_release_hash", sa.String(64), nullable=False),
        sa.Column("market_calendar_hash", sa.String(64), nullable=False),
        sa.Column("planning_policy_hash", sa.String(64), nullable=False),
        sa.Column("starting_ledger_hash", sa.String(64), nullable=False),
        sa.Column("starting_ledger_snapshot", JSONB, nullable=False),
        sa.Column("sensor_bar_hashes", JSONB, nullable=False),
        sa.Column("expected_symbols", JSONB, nullable=False),
        sa.Column("evaluation_hashes", JSONB, nullable=False),
        sa.Column("selected_plan_hashes", JSONB, nullable=False),
        sa.Column("run_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("paper_authority", sa.Boolean(), nullable=False),
        sa.Column("live_authority", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "program_id",
            "cohort",
            "signal_session",
            name="uq_shadow_session_run_identity",
        ),
        sa.CheckConstraint("cohort IN ('BASE', 'CHALLENGER')"),
        sa.CheckConstraint("universe_release_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("market_calendar_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("planning_policy_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("starting_ledger_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("run_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("complete = true"),
        sa.CheckConstraint("paper_authority = false"),
        sa.CheckConstraint("live_authority = false"),
    )
    op.create_table(
        "paper_shadow_challenger_plans",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "program_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_programs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("cohort", sa.String(16), nullable=False),
        sa.Column("symbol", sa.String(16), nullable=False),
        sa.Column("signal_session", sa.Date(), nullable=False),
        sa.Column("strategy_version", sa.String(32), nullable=False),
        sa.Column("parameter_hash", sa.String(64), nullable=False),
        sa.Column("plan_decision_hash", sa.String(64), nullable=False),
        sa.Column(
            "source_evaluation_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_evaluations.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("source_evaluation_hash", sa.String(64), nullable=False),
        sa.Column("universe_release_hash", sa.String(64), nullable=False),
        sa.Column("market_calendar_hash", sa.String(64), nullable=False),
        sa.Column("planning_policy_hash", sa.String(64), nullable=False),
        sa.Column("portfolio_policy_evidence", JSONB, nullable=False),
        sa.Column("selection_rank", sa.Integer(), nullable=False),
        sa.Column("plan_snapshot", JSONB, nullable=False),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("paper_authority", sa.Boolean(), nullable=False),
        sa.Column("live_authority", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "program_id", "cohort", "plan_decision_hash", name="uq_shadow_plan_identity"
        ),
        sa.CheckConstraint("cohort IN ('BASE', 'CHALLENGER')"),
        sa.CheckConstraint("parameter_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("plan_decision_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("source_evaluation_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("universe_release_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("market_calendar_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("planning_policy_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("valid_from < expires_at"),
        sa.CheckConstraint("selection_rank > 0"),
        sa.UniqueConstraint(
            "program_id",
            "cohort",
            "signal_session",
            "selection_rank",
            name="uq_shadow_plan_selection_rank",
        ),
        sa.CheckConstraint("paper_authority = false"),
        sa.CheckConstraint("live_authority = false"),
    )
    op.create_index(
        "ix_shadow_challenger_plans_session",
        "paper_shadow_challenger_plans",
        ["program_id", "signal_session", "cohort", "symbol"],
    )
    op.create_table(
        "paper_shadow_challenger_raw_cycles",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "shadow_plan_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_plans.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("previous_raw_cycle_hash", sa.String(64)),
        sa.Column("raw_cycle_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("program_hash", sa.String(64), nullable=False),
        sa.Column("cohort", sa.String(16), nullable=False),
        sa.Column("parameter_hash", sa.String(64), nullable=False),
        sa.Column("plan_decision_hash", sa.String(64), nullable=False),
        sa.Column("lifecycle_state_at_capture", sa.String(24), nullable=False),
        sa.Column("lifecycle_event_hash_at_capture", sa.String(64)),
        sa.Column("market_session", sa.Date(), nullable=False),
        sa.Column("regular_window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("regular_window_ended_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence_cutoff_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("activation_snapshot", JSONB, nullable=False),
        sa.Column("gate_snapshot", JSONB, nullable=False),
        sa.Column("health_snapshot", JSONB, nullable=False),
        sa.Column("checkpoint_hash", sa.String(64), nullable=False),
        sa.Column("event_snapshot_current", sa.Boolean(), nullable=False),
        sa.Column("mandatory_event_exit_due", sa.Boolean(), nullable=False),
        sa.Column("event_snapshot_source_at", sa.DateTime(timezone=True)),
        sa.Column("event_snapshot_hash", sa.String(64)),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("shadow_plan_id", "sequence", name="uq_shadow_raw_cycle_sequence"),
        sa.UniqueConstraint(
            "shadow_plan_id",
            "evidence_cutoff_at",
            name="uq_shadow_raw_cycle_cutoff",
        ),
        sa.CheckConstraint("sequence > 0"),
        sa.CheckConstraint(
            "(sequence = 1 AND previous_raw_cycle_hash IS NULL) OR "
            "(sequence > 1 AND previous_raw_cycle_hash ~ '^[0-9a-f]{64}$')"
        ),
        sa.CheckConstraint("raw_cycle_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("program_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("cohort IN ('BASE', 'CHALLENGER')"),
        sa.CheckConstraint("parameter_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("plan_decision_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint(
            "lifecycle_state_at_capture IN ('WAITING','ENTRY_PENDING','OPEN','REDUCED')"
        ),
        sa.CheckConstraint(
            "lifecycle_event_hash_at_capture IS NULL OR "
            "lifecycle_event_hash_at_capture ~ '^[0-9a-f]{64}$'"
        ),
        sa.CheckConstraint("checkpoint_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint(
            "(event_snapshot_source_at IS NULL AND event_snapshot_hash IS NULL) OR "
            "(event_snapshot_source_at IS NOT NULL "
            "AND event_snapshot_source_at <= evidence_cutoff_at "
            "AND event_snapshot_hash ~ '^[0-9a-f]{64}$')"
        ),
        sa.CheckConstraint("regular_window_started_at < regular_window_ended_at"),
        sa.CheckConstraint(
            "evidence_cutoff_at >= regular_window_started_at AND "
            "evidence_cutoff_at <= regular_window_ended_at AND "
            "captured_at >= evidence_cutoff_at"
        ),
        sa.CheckConstraint("complete = true"),
    )
    op.create_index(
        "ix_shadow_raw_cycles_pending",
        "paper_shadow_challenger_raw_cycles",
        ["shadow_plan_id", "evidence_cutoff_at", "sequence"],
    )
    op.create_table(
        "paper_shadow_challenger_observations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "shadow_plan_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_plans.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "raw_cycle_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_raw_cycles.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("raw_cycle_hash", sa.String(64), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("program_hash", sa.String(64), nullable=False),
        sa.Column("cohort", sa.String(16), nullable=False),
        sa.Column("parameter_hash", sa.String(64), nullable=False),
        sa.Column("plan_decision_hash", sa.String(64), nullable=False),
        sa.Column("previous_observation_hash", sa.String(64)),
        sa.Column("cycle_key", sa.String(64), nullable=False),
        sa.Column("observation_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("feed", sa.String(16), nullable=False),
        sa.Column("market_session", sa.Date(), nullable=False),
        sa.Column("regular_window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("regular_window_ended_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("provider_quote_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("provider_trade_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence_cutoff_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("bid", sa.Numeric(20, 8), nullable=False),
        sa.Column("ask", sa.Numeric(20, 8), nullable=False),
        sa.Column("last_trade", sa.Numeric(20, 8), nullable=False),
        sa.Column("interval_started_at", sa.DateTime(timezone=True)),
        sa.Column("interval_ended_at", sa.DateTime(timezone=True)),
        sa.Column("interval_low_trade", sa.Numeric(20, 8)),
        sa.Column("interval_min_ask", sa.Numeric(20, 8)),
        sa.Column("interval_min_ask_at", sa.DateTime(timezone=True)),
        sa.Column("interval_provider", sa.String(32)),
        sa.Column("interval_feed", sa.String(32)),
        sa.Column("interval_market_coverage", sa.String(32)),
        sa.Column("interval_page_hashes", JSONB, nullable=False),
        sa.Column("interval_event_hashes", JSONB, nullable=False),
        sa.Column("interval_event_count", sa.Integer(), nullable=False),
        sa.Column("interval_evidence_hash", sa.String(64)),
        sa.Column("interval_complete", sa.Boolean(), nullable=False),
        sa.Column("quote_conditions", JSONB, nullable=False),
        sa.Column("trade_conditions", JSONB, nullable=False),
        sa.Column("activation_snapshot", JSONB, nullable=False),
        sa.Column("settlement_context", JSONB, nullable=False),
        sa.Column("gate_snapshot", JSONB, nullable=False),
        sa.Column("health_snapshot", JSONB, nullable=False),
        sa.Column("checkpoint_hash", sa.String(64), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("shadow_plan_id", "sequence", name="uq_shadow_observation_sequence"),
        sa.UniqueConstraint("shadow_plan_id", "cycle_key", name="uq_shadow_observation_cycle_key"),
        sa.CheckConstraint("sequence > 0"),
        sa.CheckConstraint(
            "(sequence = 1 AND previous_observation_hash IS NULL) OR "
            "(sequence > 1 AND previous_observation_hash ~ '^[0-9a-f]{64}$')"
        ),
        sa.CheckConstraint("observation_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("raw_cycle_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("cycle_key ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("program_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("cohort IN ('BASE', 'CHALLENGER')"),
        sa.CheckConstraint("parameter_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("plan_decision_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("checkpoint_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("ask > bid AND bid > 0 AND last_trade > 0"),
        sa.CheckConstraint(
            "(interval_complete = false AND interval_started_at IS NULL "
            "AND interval_ended_at IS NULL AND interval_low_trade IS NULL "
            "AND interval_min_ask IS NULL AND interval_min_ask_at IS NULL "
            "AND interval_provider IS NULL AND interval_feed IS NULL "
            "AND interval_market_coverage IS NULL AND interval_page_hashes = '[]'::jsonb "
            "AND interval_event_hashes = '[]'::jsonb AND interval_event_count = 0 "
            "AND interval_evidence_hash IS NULL) OR "
            "(interval_complete = true AND interval_started_at IS NOT NULL "
            "AND interval_ended_at IS NOT NULL AND interval_low_trade > 0 "
            "AND interval_min_ask > 0 AND interval_min_ask_at IS NOT NULL "
            "AND interval_provider IS NOT NULL AND interval_feed IS NOT NULL "
            "AND interval_market_coverage IN "
            "('IEX', 'CONSOLIDATED', 'CONSOLIDATED_MINUTE') "
            "AND jsonb_array_length(interval_page_hashes) > 0 "
            "AND jsonb_array_length(interval_page_hashes) <= 48 "
            "AND jsonb_array_length(interval_event_hashes) BETWEEN 1 AND 48 "
            "AND interval_event_count >= jsonb_array_length(interval_event_hashes) "
            "AND interval_evidence_hash ~ '^[0-9a-f]{64}$' "
            "AND interval_started_at < interval_ended_at "
            "AND interval_min_ask_at >= interval_started_at "
            "AND interval_min_ask_at <= interval_ended_at)"
        ),
        sa.CheckConstraint("regular_window_started_at < regular_window_ended_at"),
        sa.CheckConstraint(
            "evidence_cutoff_at >= regular_window_started_at AND "
            "evidence_cutoff_at <= regular_window_ended_at AND "
            "received_at >= evidence_cutoff_at"
        ),
        sa.CheckConstraint("complete = true"),
    )
    op.create_index(
        "ix_shadow_challenger_observations_time",
        "paper_shadow_challenger_observations",
        ["shadow_plan_id", "received_at", "sequence"],
    )
    op.create_table(
        "paper_shadow_challenger_entry_claims",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "program_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_programs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("cohort", sa.String(16), nullable=False),
        sa.Column("cycle_cutoff_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "chosen_plan_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_plans.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("selection_order_hash", sa.String(64), nullable=False),
        sa.Column("selection_order_snapshot", JSONB, nullable=False),
        sa.Column("starting_ledger_hash", sa.String(64), nullable=False),
        sa.Column("starting_ledger_snapshot", JSONB, nullable=False),
        sa.Column("claim_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("paper_authority", sa.Boolean(), nullable=False),
        sa.Column("live_authority", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "program_id",
            "cohort",
            "cycle_cutoff_at",
            name="uq_shadow_cohort_cycle_entry_claim",
        ),
        sa.CheckConstraint("cohort IN ('BASE', 'CHALLENGER')"),
        sa.CheckConstraint("selection_order_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("starting_ledger_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("claim_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("paper_authority = false"),
        sa.CheckConstraint("live_authority = false"),
    )
    op.create_table(
        "paper_shadow_challenger_lifecycle_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "shadow_plan_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_plans.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("program_hash", sa.String(64), nullable=False),
        sa.Column("cohort", sa.String(16), nullable=False),
        sa.Column("parameter_hash", sa.String(64), nullable=False),
        sa.Column("plan_decision_hash", sa.String(64), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("previous_event_hash", sa.String(64)),
        sa.Column("event_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("reason_codes", JSONB, nullable=False),
        sa.Column("event_data", JSONB, nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("shadow_plan_id", "sequence", name="uq_shadow_lifecycle_sequence"),
        sa.CheckConstraint("sequence > 0"),
        sa.CheckConstraint(
            "(sequence = 1 AND previous_event_hash IS NULL) OR "
            "(sequence > 1 AND previous_event_hash ~ '^[0-9a-f]{64}$')"
        ),
        sa.CheckConstraint("event_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint(
            "state IN ('WAITING', 'ENTRY_PENDING', 'CANCELED', 'OPEN', 'REDUCED', "
            "'CLOSED', 'INCOMPLETE')"
        ),
    )
    op.create_table(
        "paper_shadow_challenger_outcomes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "shadow_plan_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_plans.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("program_hash", sa.String(64), nullable=False),
        sa.Column("cohort", sa.String(16), nullable=False),
        sa.Column("parameter_hash", sa.String(64), nullable=False),
        sa.Column("plan_decision_hash", sa.String(64), nullable=False),
        sa.Column("entry_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("exit_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("entry_price", sa.Numeric(20, 8), nullable=False),
        sa.Column("exit_price", sa.Numeric(20, 8), nullable=False),
        sa.Column("realized_r", sa.Numeric(20, 8), nullable=False),
        sa.Column("gross_return", sa.Numeric(20, 8), nullable=False),
        sa.Column("maximum_drawdown_r", sa.Numeric(20, 8), nullable=False),
        sa.Column("exit_reason", sa.String(48), nullable=False),
        sa.Column("source_event_hashes", JSONB, nullable=False),
        sa.Column("outcome_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("entry_at < exit_at"),
        sa.CheckConstraint("entry_price > 0 AND exit_price > 0"),
        sa.CheckConstraint("outcome_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("program_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("cohort IN ('BASE', 'CHALLENGER')"),
        sa.CheckConstraint("parameter_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("plan_decision_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("maximum_drawdown_r >= 0"),
        sa.CheckConstraint("complete = true"),
    )
    op.create_table(
        "paper_shadow_challenger_assessments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "program_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_programs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("evidence_cutoff", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reason_codes", JSONB, nullable=False),
        sa.Column("metrics", JSONB, nullable=False),
        sa.Column("source_outcome_hashes", JSONB, nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("promotable", sa.Boolean(), nullable=False),
        sa.Column("paper_authority", sa.Boolean(), nullable=False),
        sa.Column("live_authority", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("program_id", "evidence_hash", name="uq_shadow_assessment_evidence"),
        sa.CheckConstraint("evidence_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("status IN ('INCOMPLETE', 'REJECTED', 'QUALIFIED')"),
        sa.CheckConstraint(
            "(status = 'QUALIFIED' AND complete = true AND promotable = true) OR "
            "(status <> 'QUALIFIED' AND promotable = false)"
        ),
        sa.CheckConstraint("paper_authority = false"),
        sa.CheckConstraint("live_authority = false"),
    )
    op.create_table(
        "paper_shadow_challenger_promotions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "program_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_programs.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "assessment_id",
            sa.Uuid(),
            sa.ForeignKey("paper_shadow_challenger_assessments.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "activation_event_id",
            sa.Uuid(),
            sa.ForeignKey("paper_strategy_activation_events.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "activated_strategy_version_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_versions.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("link_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("paper_authority", sa.Boolean(), nullable=False),
        sa.Column("live_authority", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("link_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("paper_authority = true"),
        sa.CheckConstraint("live_authority = false"),
    )

    for table in (
        "paper_shadow_challenger_programs",
        "paper_shadow_challenger_evaluations",
        "paper_shadow_challenger_session_runs",
        "paper_shadow_challenger_plans",
        "paper_shadow_challenger_raw_cycles",
        "paper_shadow_challenger_observations",
        "paper_shadow_challenger_entry_claims",
        "paper_shadow_challenger_lifecycle_events",
        "paper_shadow_challenger_outcomes",
        "paper_shadow_challenger_assessments",
        "paper_shadow_challenger_promotions",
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
    raise RuntimeError("0027 is forward-only because prospective Shadow evidence is immutable.")
