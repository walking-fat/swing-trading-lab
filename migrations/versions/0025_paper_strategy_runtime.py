"""Add immutable runtime assessments for autonomous Paper strategy releases."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0025_paper_strategy_runtime"
down_revision = "0024_dynamic_paper_universe"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "paper_strategy_runtime_assessments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "strategy_version_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_versions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "activation_event_id",
            sa.Uuid(),
            sa.ForeignKey("paper_strategy_activation_events.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("evidence_cutoff", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column(
            "reason_codes",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("metrics", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("paper_authority", sa.Boolean(), nullable=False),
        sa.Column("live_authority", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("evidence_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint(
            "status IN ('INSUFFICIENT', 'HEALTHY', 'DEGRADED', 'INVARIANT_FAILED')"
        ),
        sa.CheckConstraint("complete = true"),
        sa.CheckConstraint("live_authority = false"),
    )
    op.create_index(
        "ix_paper_strategy_runtime_assessments_release",
        "paper_strategy_runtime_assessments",
        ["strategy_version_id", "created_at"],
    )
    op.execute(
        """
        CREATE TRIGGER paper_strategy_runtime_assessments_append_only
        BEFORE UPDATE OR DELETE ON paper_strategy_runtime_assessments
        FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER paper_strategy_runtime_assessments_no_truncate
        BEFORE TRUNCATE ON paper_strategy_runtime_assessments
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "0025 is forward-only because downgrade would destroy Paper strategy runtime evidence."
    )
