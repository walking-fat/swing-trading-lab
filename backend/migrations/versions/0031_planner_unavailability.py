"""Separate unavailable nomination evidence from processing and planner liveness."""

import sqlalchemy as sa
from alembic import op

revision = "0031_planner_unavailability"
down_revision = "0030_position_marks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "universe_nomination_unavailability",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("nomination_id", sa.Uuid(),
                  sa.ForeignKey("universe_nominations.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("assessment_version", sa.String(64), nullable=False),
        sa.Column("disposition_policy_version", sa.String(64), nullable=False),
        sa.Column("symbol", sa.String(15), nullable=False),
        sa.Column("signal_session", sa.Date(), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("endpoint", sa.String(128), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(64), nullable=False),
        sa.Column("processing_complete", sa.Boolean(), nullable=False),
        sa.Column("evidence_complete", sa.Boolean(), nullable=False),
        sa.Column("eligible", sa.Boolean(), nullable=False),
        sa.Column("executable", sa.Boolean(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("nomination_id", "assessment_version"),
        sa.CheckConstraint("assessment_version = 'profile-history-v1'"),
        sa.CheckConstraint("disposition_policy_version = 'profile-unavailable-v1'"),
        sa.CheckConstraint("provider = 'massive' AND http_status = 404"),
        sa.CheckConstraint("status = 'PROFILE_UNAVAILABLE'"),
        sa.CheckConstraint("processing_complete AND NOT evidence_complete"),
        sa.CheckConstraint("NOT eligible AND NOT executable"),
    )
    for suffix, operation, scope in (
        ("append_only", "UPDATE OR DELETE", "ROW"),
        ("no_truncate", "TRUNCATE", "STATEMENT"),
    ):
        op.execute(
            f"CREATE TRIGGER universe_nomination_unavailability_{suffix} "
            f"BEFORE {operation} ON universe_nomination_unavailability FOR EACH {scope} "
            "EXECUTE FUNCTION prevent_m2_journal_mutation()"
        )
    op.create_table(
        "planner_runtime_state",
        sa.Column("release_key", sa.String(64), primary_key=True),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retry_after", sa.DateTime(timezone=True), nullable=False),
        sa.Column("signal_session", sa.Date()),
        sa.Column("nomination_coverage_complete", sa.Boolean(), nullable=False),
        sa.CheckConstraint("release_key ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("outcome IN ('FAILURE', 'PROGRESS', 'SUCCESS')"),
        sa.CheckConstraint("outcome <> 'SUCCESS' OR signal_session IS NOT NULL"),
        sa.CheckConstraint("outcome = 'SUCCESS' OR nomination_coverage_complete"),
        sa.CheckConstraint("retry_after >= updated_at"),
    )
    # These two original unnamed checks prohibited any explicit incomplete
    # coverage. Retain all other constraints and every append-only trigger.
    op.execute("""
        DO $$ DECLARE item record; BEGIN
          FOR item IN SELECT conname FROM pg_constraint
            WHERE conrelid = 'paper_universe_releases'::regclass AND contype = 'c'
              AND (pg_get_constraintdef(oid) LIKE '%policy_version%'
                   OR pg_get_constraintdef(oid) LIKE '%complete = true%')
          LOOP EXECUTE format('ALTER TABLE paper_universe_releases DROP CONSTRAINT %I',
                              item.conname); END LOOP;
        END $$
    """)
    op.add_column("paper_universe_releases", sa.Column(
        "operational_usable", sa.Boolean(), nullable=False, server_default=sa.true(),
    ))
    op.create_check_constraint(
        "paper_universe_coverage_policy", "paper_universe_releases",
        "((policy_version = 'paper-research-dynamic-100-v1' AND complete = true) OR "
        "(policy_version = 'paper-research-dynamic-100-v2' AND complete = false "
        "AND operational_usable = true "
        "AND selection_snapshot->>'selection_processing_complete' = 'true' "
        "AND selection_snapshot->>'nomination_coverage_complete' = 'false' "
        "AND jsonb_array_length(selection_snapshot->'unavailable_nominations') > 0)) IS TRUE",
    )


def downgrade() -> None:
    raise RuntimeError("Forward-only: planner and unavailable evidence must be retained.")
