"""Add immutable profile/history assessments for universe nominations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0018_universe_enrichment"
down_revision = "0017_universe_discovery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "universe_nomination_assessments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "nomination_id",
            sa.Uuid(),
            sa.ForeignKey("universe_nominations.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("assessment_version", sa.String(64), nullable=False),
        sa.Column(
            "profile_payload_id",
            sa.Uuid(),
            sa.ForeignKey("raw_provider_payloads.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "bars_payload_id",
            sa.Uuid(),
            sa.ForeignKey("raw_provider_payloads.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("ticker_type", sa.String(16)),
        sa.Column("listing_sessions", sa.Integer()),
        sa.Column("latest_close", sa.Numeric(20, 8)),
        sa.Column("median_dollar_volume_20", sa.Numeric(28, 8)),
        sa.Column("eligible", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(64), nullable=False),
        sa.Column("reason_codes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("executable", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("nomination_id", "assessment_version"),
        sa.CheckConstraint("assessment_version = 'profile-history-v1'"),
        sa.CheckConstraint("listing_sessions IS NULL OR listing_sessions >= 0"),
        sa.CheckConstraint("latest_close IS NULL OR latest_close > 0"),
        sa.CheckConstraint(
            "median_dollar_volume_20 IS NULL OR median_dollar_volume_20 >= 0"
        ),
        sa.CheckConstraint(
            "status IN ('ELIGIBLE_FOR_MANIFEST_REVIEW', "
            "'REQUIRES_INSTRUMENT_CLASSIFICATION', 'REJECTED_PROFILE_OR_HISTORY')"
        ),
        sa.CheckConstraint(
            "(eligible = true AND status = 'ELIGIBLE_FOR_MANIFEST_REVIEW' "
            "AND reason_codes = '[]'::jsonb) OR "
            "(eligible = false AND status <> 'ELIGIBLE_FOR_MANIFEST_REVIEW' "
            "AND jsonb_array_length(reason_codes) > 0)"
        ),
        sa.CheckConstraint("complete = true"),
        sa.CheckConstraint("executable = false"),
    )
    op.create_index(
        "ix_universe_nomination_assessments_review",
        "universe_nomination_assessments",
        ["assessment_version", "status", "created_at"],
    )
    op.execute(
        """
        CREATE TRIGGER universe_nomination_assessments_append_only
        BEFORE UPDATE OR DELETE ON universe_nomination_assessments
        FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER universe_nomination_assessments_no_truncate
        BEFORE TRUNCATE ON universe_nomination_assessments
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "0018 is forward-only because downgrade would destroy universe assessment evidence."
    )
