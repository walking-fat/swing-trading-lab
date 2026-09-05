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

    op.create_table(
        "paper_shadow_challenger_valuation_marks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("program_id", sa.Uuid(), sa.ForeignKey(
            "paper_shadow_challenger_programs.id", ondelete="RESTRICT"
        ), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), sa.ForeignKey(
            "instruments.id", ondelete="RESTRICT"
        ), nullable=False),
        sa.Column("point_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("queried_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("mark_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("mark_snapshot", postgresql.JSONB(), nullable=False),
        sa.UniqueConstraint("program_id", "instrument_id", "point_at"),
        sa.CheckConstraint("point_at <= queried_at"),
        sa.CheckConstraint("mark_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("jsonb_typeof(mark_snapshot) = 'object'"),
    )
    for operation, level, suffix in (
        ("UPDATE OR DELETE", "ROW", "append_only"),
        ("TRUNCATE", "STATEMENT", "no_truncate"),
    ):
        op.execute(
            f"CREATE TRIGGER shadow_valuation_marks_{suffix} BEFORE {operation} "
            "ON paper_shadow_challenger_valuation_marks "
            f"FOR EACH {level} EXECUTE FUNCTION prevent_m2_journal_mutation()"
        )


def downgrade() -> None:
    raise RuntimeError(
        "Immutable Shadow entry evidence cannot be discarded; roll back application only."
    )
