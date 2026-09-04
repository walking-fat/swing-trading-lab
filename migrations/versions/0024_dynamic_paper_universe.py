"""Add immutable daily authority for the 100-symbol Paper research universe."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0024_dynamic_paper_universe"
down_revision = "0023_paper_research_12slot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "paper_universe_releases",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("policy_version", sa.String(64), nullable=False),
        sa.Column("signal_session", sa.Date(), nullable=False),
        sa.Column("base_universe_version", sa.String(64), nullable=False),
        sa.Column("target_size", sa.Integer(), nullable=False),
        sa.Column("core_count", sa.Integer(), nullable=False),
        sa.Column("dynamic_count", sa.Integer(), nullable=False),
        sa.Column("decision_hash", sa.String(64), nullable=False),
        sa.Column("selection_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("paper_authority", sa.Boolean(), nullable=False),
        sa.Column("live_authority", sa.Boolean(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("policy_version", "signal_session"),
        sa.CheckConstraint("policy_version = 'paper-research-dynamic-100-v1'"),
        sa.CheckConstraint("target_size = 100"),
        sa.CheckConstraint("core_count BETWEEN 1 AND 100"),
        sa.CheckConstraint("dynamic_count BETWEEN 0 AND 99"),
        sa.CheckConstraint("core_count + dynamic_count <= target_size"),
        sa.CheckConstraint("decision_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("paper_authority = true"),
        sa.CheckConstraint("live_authority = false"),
        sa.CheckConstraint("complete = true"),
    )
    for table in ("paper_universe_releases",):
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
        "0024 is forward-only because Paper universe authority evidence is immutable."
    )
