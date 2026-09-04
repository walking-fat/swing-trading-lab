"""Align the Champion Paper mandate with the Alpaca 100,000 USD account.

Existing unsubmitted plans were sized from the prior 20,000 USD planning
mandate. They are retired with durable audit evidence before the 1.2.1 planner
creates replacement plans. Any plan with an entry intent fails the migration
closed and must be reconciled by the worker instead.
"""

from alembic import op

revision = "0021_paper_capital_100k"
down_revision = "0020_three_slot_index"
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
              'Cannot retire an unsubmitted plan that already has an entry intent';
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
          md5('0021-capital-100k:' || plan.id::text)::uuid,
          'system:migration-0021',
          'PAPER_TRADE_PLAN_CANCELED_FOR_CAPITAL_REALIGNMENT',
          'trade_plan',
          plan.id,
          jsonb_build_object(
            'decision_hash', plan.decision_hash,
            'reason_codes', jsonb_build_array(
              'PAPER_CAPITAL_MANDATE_CHANGED_20000_TO_100000'
            ),
            'previous_state', plan.state,
            'replacement_strategy_version', '1.2.1',
            'paper_equity', '100000',
            'live_authority', false
          ),
          CURRENT_TIMESTAMP,
          'migration-0021-capital-100k:' || plan.id::text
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


def downgrade() -> None:
    raise RuntimeError(
        "0021 is forward-only because retired Paper plans cannot regain authority."
    )
