"""Isolated, append-only nonexecuting cancellation-floor research evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0033_cancellation_study"
down_revision = "0032_input_token_budget"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cancellation_study_manifests",
        sa.Column("id", pg.UUID(), primary_key=True),
        sa.Column("manifest_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("manifest", pg.JSONB(), nullable=False),
        sa.Column("enabled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("paper_authority", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("live_authority", sa.Boolean(), nullable=False, server_default="false"),
        sa.CheckConstraint("NOT paper_authority AND NOT live_authority"),
    )
    op.create_table(
        "cancellation_study_plans",
        sa.Column("id", pg.UUID(), primary_key=True),
        sa.Column(
            "study_id", pg.UUID(), sa.ForeignKey("cancellation_study_manifests.id"), nullable=False
        ),
        sa.Column("production_plan_id", pg.UUID(), nullable=False),
        sa.Column("instrument_id", pg.UUID(), nullable=False),
        sa.Column("cohort", sa.String(16), nullable=False),
        sa.Column("signal_session", sa.Date(), nullable=False),
        sa.Column("selection_rank", sa.Integer(), nullable=False),
        sa.Column("plan_hash", sa.String(64), nullable=False),
        sa.Column("plan", pg.JSONB(), nullable=False),
        sa.Column("enrolled_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("study_id", "production_plan_id", "cohort"),
        sa.CheckConstraint("cohort IN ('BASE', 'CHALLENGER')"),
        sa.CheckConstraint("selection_rank > 0"),
    )
    op.create_table(
        "cancellation_study_raw_cycles",
        sa.Column("id", pg.UUID(), primary_key=True),
        sa.Column(
            "plan_id", pg.UUID(), sa.ForeignKey("cancellation_study_plans.id"), nullable=False
        ),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("cutoff_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("previous_hash", sa.String(64)),
        sa.Column("raw_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("facts", pg.JSONB(), nullable=False),
        sa.UniqueConstraint("plan_id", "sequence"),
        sa.UniqueConstraint("plan_id", "cutoff_at"),
        sa.CheckConstraint("sequence > 0"),
    )
    op.create_table(
        "cancellation_study_events",
        sa.Column("id", pg.UUID(), primary_key=True),
        sa.Column(
            "plan_id", pg.UUID(), sa.ForeignKey("cancellation_study_plans.id"), nullable=False
        ),
        sa.Column(
            "raw_id", pg.UUID(), sa.ForeignKey("cancellation_study_raw_cycles.id"), unique=True
        ),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("event_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("previous_hash", sa.String(64)),
        sa.Column("observation", pg.JSONB()),
        sa.Column("settlement_context", pg.JSONB(), nullable=False),
        sa.Column("lifecycle", pg.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("plan_id", "sequence"),
    )
    op.create_table(
        "cancellation_study_entry_claims",
        sa.Column(
            "study_id",
            pg.UUID(),
            sa.ForeignKey("cancellation_study_manifests.id"),
            primary_key=True,
        ),
        sa.Column("cohort", sa.String(16), primary_key=True),
        sa.Column("cutoff_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column(
            "plan_id", pg.UUID(), sa.ForeignKey("cancellation_study_plans.id"), nullable=False
        ),
        sa.Column("ledger", pg.JSONB(), nullable=False),
    )
    op.create_table(
        "cancellation_study_marks",
        sa.Column(
            "study_id",
            pg.UUID(),
            sa.ForeignKey("cancellation_study_manifests.id"),
            primary_key=True,
        ),
        sa.Column("instrument_id", pg.UUID(), primary_key=True),
        sa.Column("point_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("mark_hash", sa.String(64), nullable=False),
        sa.Column("mark", pg.JSONB(), nullable=False),
    )
    op.create_table(
        "cancellation_study_schedule",
        sa.Column("id", pg.UUID(), primary_key=True),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=False, unique=True),
        sa.Column("selected", pg.JSONB(), nullable=False),
        sa.Column("budget_hash", sa.String(64), nullable=False),
        sa.Column("last_plan_id", pg.UUID()),
    )
    op.create_table(
        "cancellation_study_gaps",
        sa.Column(
            "plan_id", pg.UUID(), sa.ForeignKey("cancellation_study_plans.id"), primary_key=True
        ),
        sa.Column("observed_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("reason", sa.String(100), primary_key=True),
    )
    op.create_table(
        "cancellation_study_runtime_failures",
        sa.Column("id", pg.UUID(), primary_key=True),
        sa.Column("stage", sa.String(64), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("signal_session", sa.Date()),
        sa.Column("reason", sa.String(100), nullable=False),
    )
    for suffix in (
        "manifests",
        "plans",
        "raw_cycles",
        "events",
        "entry_claims",
        "marks",
        "schedule",
        "gaps",
        "runtime_failures",
    ):
        table = f"cancellation_study_{suffix}"
        op.add_column(
            table,
            sa.Column(
                "recorded_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("clock_timestamp()"),
            ),
        )
        for label, operation, scope in (
            ("append_only", "UPDATE OR DELETE", "ROW"),
            ("no_truncate", "TRUNCATE", "STATEMENT"),
        ):
            op.execute(
                f"CREATE TRIGGER {table}_{label} BEFORE {operation} ON {table} "
                f"FOR EACH {scope} EXECUTE FUNCTION prevent_m2_journal_mutation()"
            )


def downgrade() -> None:
    raise RuntimeError("Cancellation study evidence is forward-only.")
