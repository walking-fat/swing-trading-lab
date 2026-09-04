"""Remove the superseded single-plan index for the three-slot Paper policy."""

import sqlalchemy as sa
from alembic import op

revision = "0020_three_slot_index"
down_revision = "0019_strategy_governance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
          IF NOT EXISTS (
            SELECT 1 FROM portfolios
            WHERE portfolio_key = 'CHAMPION_PAPER'
              AND environment = 'PAPER'
              AND broker = 'ALPACA_PAPER'
              AND execution_mode = 'JOURNAL_FIRST'
              AND policy_version = 'champion-paper-3slot-v1'
          ) THEN
            RAISE EXCEPTION 'Three-slot portfolio policy is not active';
          END IF;
          IF (
            SELECT count(*) FROM trade_plans
            WHERE portfolio = 'CHAMPION_PAPER'
              AND state IN (
                'PUBLISHED_NO_SUBMISSION', 'ACTIVE', 'SUBMITTING',
                'ACKNOWLEDGED', 'PARTIALLY_FILLED', 'FILLED', 'PROTECTED'
              )
          ) > 3 THEN
            RAISE EXCEPTION 'Existing Champion commitments exceed three slots';
          END IF;
        END
        $$
        """
    )
    op.drop_index(
        "uq_trade_plans_one_champion_active",
        table_name="trade_plans",
    )
    op.create_index(
        "ix_trade_plans_champion_commitments",
        "trade_plans",
        ["portfolio", "state"],
        unique=False,
        postgresql_where=sa.text("portfolio = 'CHAMPION_PAPER'"),
    )


def downgrade() -> None:
    raise RuntimeError(
        "0020 is forward-only because restoring the single-plan index would conflict "
        "with valid three-slot Paper evidence."
    )
