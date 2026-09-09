"""Distinguish explicit owner Paper research authority from qualified promotion."""

from alembic import op

revision = "0029_owner_paper_research"
down_revision = "0028_shadow_entry_interval"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # PostgreSQL assigned the original unnamed action constraint this name.
    # Replace only that enumeration; append-only and no-Live constraints remain.
    op.drop_constraint(
        "paper_strategy_activation_events_action_check",
        "paper_strategy_activation_events",
        type_="check",
    )
    op.create_check_constraint(
        "paper_strategy_activation_events_action_check",
        "paper_strategy_activation_events",
        "action IN ('BASELINE', 'PROMOTED', 'EXPERIMENTAL', 'ROLLED_BACK', 'FROZEN')",
    )
    op.create_check_constraint(
        "paper_strategy_activation_events_research_check",
        "paper_strategy_activation_events",
        "action <> 'EXPERIMENTAL' OR (trial_id IS NULL "
        "AND prior_strategy_version_id IS NOT NULL "
        "AND reason_codes @> '[\"OWNER_AUTHORIZED_UNPROVEN_PAPER_RESEARCH\"]'::jsonb)",
    )


def downgrade() -> None:
    raise RuntimeError("0029 is forward-only because research authority is immutable.")
