"""Immutable bounded reporting-only macro/news collection receipts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0034_event_context"
down_revision = "0033_cancellation_study"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "event_context_attempts",
        sa.Column("id", pg.UUID(), primary_key=True),
        sa.Column("signal_session", sa.Date(), nullable=False),
        sa.Column("strategy_id", sa.String(128), nullable=False),
        sa.Column("strategy_version", sa.String(128), nullable=False),
        sa.Column("symbols", pg.JSONB(), nullable=False),
        sa.Column("omitted_symbols", pg.JSONB(), nullable=False),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("signal_session", "strategy_id", "strategy_version"),
    )
    op.create_table(
        "event_context_receipts",
        sa.Column(
            "attempt_id", pg.UUID(), sa.ForeignKey("event_context_attempts.id"), primary_key=True
        ),
        sa.Column("collected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("payload", pg.JSONB(), nullable=False),
    )
    op.create_table(
        "event_context_sources",
        sa.Column("source_id", sa.String(64), primary_key=True),
        sa.Column("event", pg.JSONB(), nullable=False),
        sa.Column("first_observed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "event_context_receipt_sources",
        sa.Column(
            "attempt_id", pg.UUID(), sa.ForeignKey("event_context_attempts.id"), primary_key=True
        ),
        sa.Column(
            "source_id",
            sa.String(64),
            sa.ForeignKey("event_context_sources.source_id"),
            primary_key=True,
        ),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "event_context_provider_blocks",
        sa.Column("provider", sa.String(32), primary_key=True),
        sa.Column("reason", sa.String(100), nullable=False),
        sa.Column(
            "attempt_id", pg.UUID(), sa.ForeignKey("event_context_attempts.id"), nullable=False
        ),
    )
    for suffix in ("attempts", "receipts", "sources", "receipt_sources", "provider_blocks"):
        table = f"event_context_{suffix}"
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
    raise RuntimeError("Event context receipts are forward-only.")
