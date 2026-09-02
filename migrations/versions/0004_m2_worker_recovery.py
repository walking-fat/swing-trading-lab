"""Add fail-closed Paper plan claiming and restart-recovery indexes.

This migration is additive and forward-only. It prevents more than one ENTRY
intent from ever being attached to the same immutable Trade Plan.
"""

from alembic import op

revision = "0004_m2_worker_recovery"
down_revision = "0003_m2_paper_execution_journal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1
            FROM order_intents
            WHERE purpose = 'ENTRY'
            GROUP BY trade_plan_id
            HAVING count(*) > 1
          ) THEN
            RAISE EXCEPTION
              'Cannot enforce one ENTRY intent per Trade Plan: duplicate rows exist';
          END IF;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_order_intents_one_entry_per_plan
        ON order_intents (trade_plan_id)
        WHERE purpose = 'ENTRY'
        """
    )
    op.create_index(
        "ix_trade_plans_paper_entry_claim",
        "trade_plans",
        ["portfolio", "state", "valid_from", "expires_at", "published_at"],
    )
    op.create_index(
        "ix_order_intents_entry_recovery",
        "order_intents",
        ["purpose", "created_at", "id"],
    )


def downgrade() -> None:
    raise RuntimeError(
        "0004 is forward-only because removing ENTRY uniqueness could permit duplicate orders."
    )
