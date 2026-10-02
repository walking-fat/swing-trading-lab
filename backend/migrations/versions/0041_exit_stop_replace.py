"""Allow the atomic runner-stop replace exit action and its not-applied outcome.

Adds ``REPLACE_STOP_SELL`` to ``ck_paper_exit_actions_kind`` and
``EXIT_REPLACE_NOT_APPLIED`` to ``ck_paper_order_attempt_events_type``. Only
CHECK constraints are widened (each validated against existing rows under a
short ACCESS EXCLUSIVE lock); no row is touched. The replace
intent purpose ``EXIT_REPLACE_STOP_SELL`` fits ``order_intents.purpose``
(varchar 32, no CHECK).
"""

from alembic import op

revision = "0041_exit_stop_replace"
down_revision = "0040_checkpoint_latest_idx"
branch_labels = None
depends_on = None

_ACTION_KINDS = "'CANCEL_ORDER', 'SUBMIT_MARKET_SELL', 'SUBMIT_STOP_SELL'"
_ATTEMPT_EVENTS = (
    "'SENT', 'ACKNOWLEDGED', 'REJECTED', 'UNKNOWN', 'ERROR', "
    "'LOOKUP_CONFIRMED_ORDER', 'LOOKUP_CONFIRMED_ABSENT', 'ABANDONED', "
    "'EXIT_TERMINAL_PARTIAL'"
)


def upgrade() -> None:
    op.drop_constraint("ck_paper_exit_actions_kind", "paper_exit_actions")
    op.create_check_constraint(
        "ck_paper_exit_actions_kind",
        "paper_exit_actions",
        f"action_kind IN ({_ACTION_KINDS}, 'REPLACE_STOP_SELL')",
    )
    op.drop_constraint("ck_paper_order_attempt_events_type", "paper_order_attempt_events")
    op.create_check_constraint(
        "ck_paper_order_attempt_events_type",
        "paper_order_attempt_events",
        f"event_type IN ({_ATTEMPT_EVENTS}, 'EXIT_REPLACE_NOT_APPLIED')",
    )


def downgrade() -> None:
    # Narrowing re-validates every row: it fails (and changes nothing) once a
    # replace action or outcome was journaled. Journal rows are never deleted.
    op.drop_constraint("ck_paper_order_attempt_events_type", "paper_order_attempt_events")
    op.create_check_constraint(
        "ck_paper_order_attempt_events_type",
        "paper_order_attempt_events",
        f"event_type IN ({_ATTEMPT_EVENTS})",
    )
    op.drop_constraint("ck_paper_exit_actions_kind", "paper_exit_actions")
    op.create_check_constraint(
        "ck_paper_exit_actions_kind",
        "paper_exit_actions",
        f"action_kind IN ({_ACTION_KINDS})",
    )
