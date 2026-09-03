"""Seed the metadata-only Champion Alpaca Paper portfolio.

The worker joins published plans to this row before it can build a broker
checkpoint.  Seeding only static policy metadata does not invent account,
cash, position, order, or reconciliation truth.
"""

from alembic import op

revision = "0011_seed_champion_portfolio"
down_revision = "0010_ps038_daily_bar_revisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO portfolios
          (id, portfolio_key, environment, broker, execution_mode,
           policy_version, created_at)
        VALUES
          ('b0ccd734-f782-5d79-9a8e-3240561b75c8'::uuid,
           'CHAMPION_PAPER', 'PAPER', 'ALPACA_PAPER', 'JOURNAL_FIRST',
           'champion-v1', CURRENT_TIMESTAMP)
        ON CONFLICT (portfolio_key) DO NOTHING
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
          IF NOT EXISTS (
            SELECT 1
            FROM portfolios
            WHERE id = 'b0ccd734-f782-5d79-9a8e-3240561b75c8'::uuid
              AND portfolio_key = 'CHAMPION_PAPER'
              AND environment = 'PAPER'
              AND broker = 'ALPACA_PAPER'
              AND execution_mode = 'JOURNAL_FIRST'
              AND policy_version = 'champion-v1'
          ) THEN
            RAISE EXCEPTION
              'CHAMPION_PAPER portfolio metadata conflicts with Paper policy';
          END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "0011 is forward-only because removing the portfolio could orphan Paper evidence."
    )
