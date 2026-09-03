"""Add immutable forward-return evidence for every Champion candidate."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0014_shadow_candidate_outcomes"
down_revision = "0013_cancel_pre_ps042_plans"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "shadow_candidate_outcomes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "evaluation_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_evaluations.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("horizon_sessions", sa.SmallInteger(), nullable=False),
        sa.Column("basis", sa.String(40), nullable=False),
        sa.Column("signal_session", sa.Date(), nullable=False),
        sa.Column("observed_through_session", sa.Date(), nullable=False),
        sa.Column("signal_close", sa.Numeric(20, 8), nullable=False),
        sa.Column("horizon_close", sa.Numeric(20, 8), nullable=False),
        sa.Column("maximum_high", sa.Numeric(20, 8), nullable=False),
        sa.Column("minimum_low", sa.Numeric(20, 8), nullable=False),
        sa.Column("close_return", sa.Numeric(20, 12), nullable=False),
        sa.Column("max_favorable_excursion", sa.Numeric(20, 12), nullable=False),
        sa.Column("max_adverse_excursion", sa.Numeric(20, 12), nullable=False),
        sa.Column(
            "source_bar_hashes",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("outcome_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "evaluation_id",
            "horizon_sessions",
            name="uq_shadow_candidate_outcomes_evaluation_horizon",
        ),
        sa.CheckConstraint(
            "horizon_sessions IN (1, 3, 5, 10)",
            name="ck_shadow_candidate_outcomes_horizon",
        ),
        sa.CheckConstraint(
            "basis = 'SIGNAL_CLOSE_MARK_TO_MARKET'",
            name="ck_shadow_candidate_outcomes_basis",
        ),
        sa.CheckConstraint(
            "observed_through_session > signal_session",
            name="ck_shadow_candidate_outcomes_session_order",
        ),
        sa.CheckConstraint(
            "signal_close > 0 AND horizon_close > 0 "
            "AND maximum_high > 0 AND minimum_low > 0 "
            "AND maximum_high >= minimum_low",
            name="ck_shadow_candidate_outcomes_prices",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(source_bar_hashes) = 'array' "
            "AND jsonb_array_length(source_bar_hashes) = horizon_sessions + 1",
            name="ck_shadow_candidate_outcomes_evidence_count",
        ),
        sa.CheckConstraint(
            "outcome_hash ~ '^[0-9a-f]{64}$'",
            name="ck_shadow_candidate_outcomes_hash",
        ),
    )
    op.create_index(
        "ix_shadow_candidate_outcomes_horizon_session",
        "shadow_candidate_outcomes",
        ["horizon_sessions", "observed_through_session"],
    )
    op.execute(
        """
        CREATE TRIGGER shadow_candidate_outcomes_append_only
        BEFORE UPDATE OR DELETE ON shadow_candidate_outcomes
        FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER shadow_candidate_outcomes_no_truncate
        BEFORE TRUNCATE ON shadow_candidate_outcomes
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "0014 is forward-only because downgrade would destroy shadow outcome evidence."
    )
