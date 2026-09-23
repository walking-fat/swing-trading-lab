"""Allow durable abandonment of exit attempts that never crossed SENT."""

from alembic import op

revision = "0035_exit_unsent_abandonment"
down_revision = "0034_event_context"
branch_labels = None
depends_on = None

_LEGACY = (
    "'SENT', 'ACKNOWLEDGED', 'REJECTED', 'UNKNOWN', 'ERROR', "
    "'LOOKUP_CONFIRMED_ORDER', 'LOOKUP_CONFIRMED_ABSENT'"
)
_PHASES = (
    "'AWAITING_ENTRY_TERMINAL', 'ENTRY_CANCEL_PENDING', 'INITIAL_PROTECTION', "
    "'FIRST_REDUCTION_PENDING', 'RUNNER', 'RUNNER_STOP_PENDING', 'FULL_EXIT_PENDING', "
    "'PROTECTIVE_EXIT_PENDING', 'CLOSED', 'QUARANTINED'"
)
_KINDS = (
    "'CANCEL_ENTRY_REMAINDER', 'FIRST_REDUCTION', 'RAISE_RUNNER_STOP', "
    "'EMERGENCY_EXIT', 'EVENT_EXIT', 'TIME_EXIT'"
)


def upgrade() -> None:
    op.execute("""
        CREATE TABLE paper_exit_action_evidence (
            id uuid PRIMARY KEY,
            dispatch_id uuid NOT NULL REFERENCES paper_exit_dispatches(id),
            evidence_hash varchar(64) NOT NULL,
            evidence_snapshot jsonb NOT NULL,
            recorded_at timestamptz NOT NULL,
            UNIQUE(dispatch_id, evidence_hash)
        )
    """)
    op.execute("""
        CREATE TRIGGER paper_exit_action_evidence_append_only
        BEFORE UPDATE OR DELETE ON paper_exit_action_evidence
        FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()
    """)
    op.execute("""
        CREATE TRIGGER paper_exit_action_evidence_no_truncate
        BEFORE TRUNCATE ON paper_exit_action_evidence
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()
    """)
    op.drop_constraint("ck_paper_order_attempt_events_type", "paper_order_attempt_events")
    op.create_check_constraint(
        "ck_paper_order_attempt_events_type",
        "paper_order_attempt_events",
        f"event_type IN ({_LEGACY}, 'ABANDONED', 'EXIT_TERMINAL_PARTIAL')",
    )
    op.drop_constraint("ck_paper_exit_events_phase", "paper_exit_events")
    op.create_check_constraint(
        "ck_paper_exit_events_phase",
        "paper_exit_events",
        f"phase IN ({_PHASES}, 'PROTECTION_RESTORE_PENDING')",
    )
    op.drop_constraint("ck_paper_exit_commands_kind", "paper_exit_commands")
    op.create_check_constraint(
        "ck_paper_exit_commands_kind",
        "paper_exit_commands",
        f"kind IN ({_KINDS}, 'RESTORE_PRIOR_PROTECTION')",
    )


def downgrade() -> None:
    raise RuntimeError("0035 is forward-only; retain the compatible reader for rollback.")
