"""Add correlated broker checkpoints for fail-closed unattended claiming.

The checkpoint binds one sanitized account observation and one complete position
snapshot from the same broker read. It is immutable and forward-only.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006_m2_unattended_checkpoint"
down_revision = "0005_m2_paper_workflow_journal"
branch_labels = None
depends_on = None

JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.create_table(
        "paper_broker_checkpoints",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "portfolio_id",
            sa.Uuid(),
            sa.ForeignKey("portfolios.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "account_observation_id",
            sa.Uuid(),
            sa.ForeignKey("paper_account_observations.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("position_snapshot_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("broker", sa.String(32), nullable=False),
        sa.Column("account_status", sa.String(24), nullable=False),
        sa.Column("currency", sa.String(8), nullable=False),
        sa.Column("required_notional", sa.Numeric(20, 8), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("expected_positions", JSONB, nullable=False),
        sa.Column("actual_positions", JSONB, nullable=False),
        sa.Column("open_order_client_ids", JSONB, nullable=False),
        sa.Column("open_orders_complete", sa.Boolean(), nullable=False),
        sa.Column("recent_order_client_ids", JSONB, nullable=False),
        sa.Column("recent_orders_complete", sa.Boolean(), nullable=False),
        sa.Column("discrepancy_codes", JSONB, nullable=False),
        sa.Column("checkpoint_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("idempotency_key", sa.String(192), nullable=False, unique=True),
        sa.Column("broker_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["position_snapshot_id", "portfolio_id"],
            ["paper_position_snapshots.id", "paper_position_snapshots.portfolio_id"],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("broker = 'ALPACA_PAPER'", name="ck_paper_checkpoint_broker"),
        sa.CheckConstraint("required_notional >= 0", name="ck_paper_checkpoint_required_notional"),
        sa.CheckConstraint("status IN ('CLEAR', 'MISMATCH')", name="ck_paper_checkpoint_status"),
        sa.CheckConstraint(
            "recorded_at >= broker_observed_at", name="ck_paper_checkpoint_time_order"
        ),
    )
    op.create_index(
        "ix_paper_broker_checkpoints_claim",
        "paper_broker_checkpoints",
        ["portfolio_id", "status", "broker_observed_at"],
    )
    op.execute(
        """
        CREATE TRIGGER paper_broker_checkpoints_append_only
        BEFORE UPDATE OR DELETE ON paper_broker_checkpoints
        FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER paper_broker_checkpoints_no_truncate
        BEFORE TRUNCATE ON paper_broker_checkpoints
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "0006 is forward-only because downgrade would destroy broker checkpoint evidence."
    )
