"""Add immutable autonomous Paper strategy governance evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0019_strategy_governance"
down_revision = "0018_universe_enrichment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "strategy_hypotheses",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "source_report_id",
            sa.Uuid(),
            sa.ForeignKey("advisor_reports.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("schema_version", sa.String(32), nullable=False),
        sa.Column("family", sa.String(64), nullable=False),
        sa.Column("base_strategy_id", sa.String(64), nullable=False),
        sa.Column("base_strategy_version", sa.String(32), nullable=False),
        sa.Column("base_parameter_hash", sa.String(64), nullable=False),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column("reasoning_effort", sa.String(16), nullable=False),
        sa.Column("prompt_version", sa.String(48), nullable=False),
        sa.Column("source_set_hash", sa.String(64), nullable=False),
        sa.Column("hypothesis_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("response_id", sa.String(128), nullable=False, unique=True),
        sa.Column(
            "hypothesis",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("executable", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "source_report_id",
            "prompt_version",
            name="uq_strategy_hypotheses_source_prompt",
        ),
        sa.CheckConstraint("schema_version = '1.0'"),
        sa.CheckConstraint("family = 'trend_pullback_v1'"),
        sa.CheckConstraint("base_parameter_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("source_set_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("hypothesis_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("input_tokens >= 0"),
        sa.CheckConstraint("output_tokens >= 0"),
        sa.CheckConstraint("complete = true"),
        sa.CheckConstraint("executable = false"),
    )
    op.create_table(
        "strategy_trials",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "hypothesis_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_hypotheses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("evaluator_version", sa.String(64), nullable=False),
        sa.Column("data_cutoff", sa.Date(), nullable=False),
        sa.Column("source_set_hash", sa.String(64), nullable=False),
        sa.Column("trial_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column(
            "reason_codes",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("metrics", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("promotable", sa.Boolean(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "hypothesis_id",
            "evaluator_version",
            "data_cutoff",
            name="uq_strategy_trials_hypothesis_evaluator_cutoff",
        ),
        sa.CheckConstraint("source_set_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("trial_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("status IN ('QUALIFIED', 'REJECTED', 'INCOMPLETE')"),
        sa.CheckConstraint("complete = true"),
        sa.CheckConstraint(
            "(status = 'QUALIFIED' AND promotable = true) OR "
            "(status <> 'QUALIFIED' AND promotable = false)"
        ),
    )
    op.create_table(
        "strategy_parameter_sets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "strategy_version_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_versions.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "source_hypothesis_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_hypotheses.id", ondelete="RESTRICT"),
        ),
        sa.Column("schema_version", sa.String(48), nullable=False),
        sa.Column("family", sa.String(64), nullable=False),
        sa.Column("parameter_hash", sa.String(64), nullable=False),
        sa.Column("parameters", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("schema_version = 'trend-pullback-parameters-v1'"),
        sa.CheckConstraint("family = 'trend_pullback_v1'"),
        sa.CheckConstraint("parameter_hash ~ '^[0-9a-f]{64}$'"),
    )
    op.create_table(
        "paper_strategy_activation_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "strategy_version_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_versions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "prior_strategy_version_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_versions.id", ondelete="RESTRICT"),
        ),
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("strategy_trials.id", ondelete="RESTRICT"),
        ),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("reason_codes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("paper_authority", sa.Boolean(), nullable=False),
        sa.Column("live_authority", sa.Boolean(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("action IN ('BASELINE', 'PROMOTED', 'ROLLED_BACK', 'FROZEN')"),
        sa.CheckConstraint("live_authority = false"),
        sa.CheckConstraint(
            "(action = 'FROZEN' AND paper_authority = false) OR "
            "(action <> 'FROZEN' AND paper_authority = true)"
        ),
    )

    for table in (
        "strategy_hypotheses",
        "strategy_trials",
        "strategy_parameter_sets",
        "paper_strategy_activation_events",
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
    raise RuntimeError(
        "0019 is forward-only because downgrade would destroy strategy governance evidence."
    )
