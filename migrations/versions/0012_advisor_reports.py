"""Add immutable, portfolio-level OpenAI advisor reports.

The report is an explanatory artifact over deterministic and broker-observed
facts. It is not an execution instruction and has no foreign key into the order
submission journals.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012_advisor_reports"
down_revision = "0011_seed_champion_portfolio"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "advisor_reports",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("signal_session", sa.Date(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("strategy_id", sa.String(64), nullable=False),
        sa.Column("strategy_version", sa.String(32), nullable=False),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column("reasoning_effort", sa.String(16), nullable=False),
        sa.Column("prompt_version", sa.String(32), nullable=False),
        sa.Column("source_set_hash", sa.String(64), nullable=False),
        sa.Column("report_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("response_id", sa.String(128), nullable=False, unique=True),
        sa.Column(
            "report",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "signal_session",
            "strategy_id",
            "strategy_version",
            "model",
            "prompt_version",
            name="uq_advisor_reports_session_model_prompt",
        ),
        sa.CheckConstraint("input_tokens >= 0", name="ck_advisor_reports_input_tokens"),
        sa.CheckConstraint("output_tokens >= 0", name="ck_advisor_reports_output_tokens"),
        sa.CheckConstraint(
            "source_set_hash ~ '^[0-9a-f]{64}$'",
            name="ck_advisor_reports_source_hash",
        ),
        sa.CheckConstraint(
            "report_hash ~ '^[0-9a-f]{64}$'",
            name="ck_advisor_reports_report_hash",
        ),
    )
    op.create_index(
        "ix_advisor_reports_latest",
        "advisor_reports",
        ["signal_session", "created_at"],
    )
    op.execute(
        """
        CREATE TRIGGER advisor_reports_append_only
        BEFORE UPDATE OR DELETE ON advisor_reports
        FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER advisor_reports_no_truncate
        BEFORE TRUNCATE ON advisor_reports
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "0012 is forward-only because downgrade would destroy advisor evidence."
    )
