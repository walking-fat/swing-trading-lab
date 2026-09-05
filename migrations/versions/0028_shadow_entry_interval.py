"""Persist entry evidence and preserve exact arithmetic in immutable outcomes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0028_shadow_entry_interval"
down_revision = "0027_shadow_challengers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing raw facts had empty intervals. The default preserves their hashes
    # without rewriting append-only evidence or the deployed 0027 migration.
    op.add_column(
        "paper_shadow_challenger_raw_cycles",
        sa.Column(
            "entry_interval_snapshot",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.create_check_constraint(
        "ck_shadow_raw_entry_interval",
        "paper_shadow_challenger_raw_cycles",
        "entry_interval_snapshot = '{}'::jsonb OR "
        "(lifecycle_state_at_capture = 'ENTRY_PENDING' AND "
        "jsonb_typeof(entry_interval_snapshot) = 'object' AND "
        "(entry_interval_snapshot->'interval_complete' = 'true'::jsonb) IS TRUE)",
    )
    # The outcome hash commits to the lifecycle's exact Decimal results. A fixed
    # eight-decimal column silently rounded ratios such as 7/5.5 after hashing.
    # Widening is lossless for existing evidence and exact for new outcomes.
    for column in ("entry_price", "exit_price", "realized_r", "gross_return", "maximum_drawdown_r"):
        op.alter_column(
            "paper_shadow_challenger_outcomes",
            column,
            existing_type=sa.Numeric(20, 8),
            type_=sa.Numeric(),
            existing_nullable=False,
        )


def downgrade() -> None:
    raise RuntimeError(
        "Immutable Shadow entry evidence cannot be discarded; roll back application only."
    )
