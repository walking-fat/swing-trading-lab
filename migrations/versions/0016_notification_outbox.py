"""Add a durable owner-notification outbox and append-only delivery evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0016_notification_outbox"
down_revision = "0015_three_slot_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "notification_outbox",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dedupe_key", sa.String(192), nullable=False, unique=True),
        sa.Column("source_type", sa.String(64), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("priority", sa.String(2), nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("recipient_hash", sa.String(64), nullable=False),
        sa.Column("subject", sa.String(200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True)),
        sa.Column("last_error_class", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("priority IN ('P0', 'P1', 'P2', 'P3')"),
        sa.CheckConstraint("channel = 'EMAIL'"),
        sa.CheckConstraint("state IN ('PENDING', 'SENDING', 'RETRY', 'SENT')"),
        sa.CheckConstraint("attempt_count BETWEEN 0 AND 50"),
        sa.CheckConstraint("recipient_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint(
            "(state = 'SENT' AND delivered_at IS NOT NULL AND claim_expires_at IS NULL) OR "
            "(state <> 'SENT' AND delivered_at IS NULL)"
        ),
        sa.CheckConstraint(
            "(state = 'SENDING' AND claim_expires_at IS NOT NULL) OR "
            "(state <> 'SENDING' AND claim_expires_at IS NULL)"
        ),
    )
    op.create_index(
        "ix_notification_outbox_dispatch",
        "notification_outbox",
        ["state", "next_attempt_at", "created_at"],
    )
    op.create_table(
        "notification_delivery_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "notification_id",
            sa.Uuid(),
            sa.ForeignKey("notification_outbox.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("phase", sa.String(16), nullable=False),
        sa.Column("outcome_code", sa.String(64), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("notification_id", "attempt", "phase"),
        sa.CheckConstraint("attempt BETWEEN 1 AND 50"),
        sa.CheckConstraint("phase IN ('STARTED', 'SUCCEEDED', 'FAILED')"),
    )
    op.create_index(
        "ix_notification_delivery_events_notification",
        "notification_delivery_events",
        ["notification_id", "attempt"],
    )
    op.execute(
        """
        CREATE TRIGGER notification_delivery_events_append_only
        BEFORE UPDATE OR DELETE ON notification_delivery_events
        FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER notification_delivery_events_no_truncate
        BEFORE TRUNCATE ON notification_delivery_events
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "0016 is forward-only because downgrade would destroy notification evidence."
    )
