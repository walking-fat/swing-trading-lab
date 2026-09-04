"""Expand the Paper-only research portfolio from three to twelve slots.

The change increases evidence collection capacity while retaining the existing
0.25% per-trade risk cap. It grants no Live execution authority. Unsubmitted
plans created under the older aggregate policy are retired instead of silently
inheriting broader authority.
"""

from alembic import op

revision = "0023_paper_research_12slot"
down_revision = "0022_evaluation_envelope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1
            FROM trade_plans plan
            JOIN order_intents intent ON intent.trade_plan_id = plan.id
            WHERE plan.portfolio = 'CHAMPION_PAPER'
              AND plan.state = 'PUBLISHED_NO_SUBMISSION'
              AND intent.purpose = 'ENTRY'
          ) THEN
            RAISE EXCEPTION
              'Cannot retire a published plan that already has an entry intent';
          END IF;
        END
        $$
        """
    )
    op.execute(
        """
        INSERT INTO audit_events
          (id, actor, action, entity_type, entity_id, event_data, occurred_at,
           idempotency_key)
        SELECT
          md5('0023-paper-research-12slot:' || plan.id::text)::uuid,
          'system:migration-0023',
          'PAPER_TRADE_PLAN_CANCELED_FOR_RESEARCH_CAPACITY_POLICY',
          'trade_plan',
          plan.id,
          jsonb_build_object(
            'decision_hash', plan.decision_hash,
            'reason_codes', jsonb_build_array(
              'PAPER_PORTFOLIO_POLICY_CHANGED_3_TO_12_SLOTS'
            ),
            'previous_state', plan.state,
            'new_policy_version', 'champion-paper-research-12-v1',
            'replacement_strategy_version', '1.3.0',
            'live_authority', false
          ),
          CURRENT_TIMESTAMP,
          'migration-0023-paper-research-12slot:' || plan.id::text
        FROM trade_plans plan
        WHERE plan.portfolio = 'CHAMPION_PAPER'
          AND plan.state = 'PUBLISHED_NO_SUBMISSION'
          AND NOT EXISTS (
            SELECT 1 FROM order_intents intent
            WHERE intent.trade_plan_id = plan.id
              AND intent.purpose = 'ENTRY'
          )
        ON CONFLICT (idempotency_key) DO NOTHING
        """
    )
    op.execute(
        """
        UPDATE trade_plans plan
        SET state = 'CANCELED'
        WHERE plan.portfolio = 'CHAMPION_PAPER'
          AND plan.state = 'PUBLISHED_NO_SUBMISSION'
          AND NOT EXISTS (
            SELECT 1 FROM order_intents intent
            WHERE intent.trade_plan_id = plan.id
              AND intent.purpose = 'ENTRY'
          )
        """
    )
    op.execute(
        """
        UPDATE portfolios
        SET policy_version = 'champion-paper-research-12-v1'
        WHERE portfolio_key = 'CHAMPION_PAPER'
          AND environment = 'PAPER'
          AND broker = 'ALPACA_PAPER'
          AND execution_mode = 'JOURNAL_FIRST'
          AND policy_version = 'champion-paper-3slot-v1'
        """
    )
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
              AND policy_version = 'champion-paper-research-12-v1'
          ) THEN
            RAISE EXCEPTION 'Paper research portfolio policy migration failed closed';
          END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "0023 is forward-only because retired Paper plans cannot regain authority."
    )
