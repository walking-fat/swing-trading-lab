"""Retire malformed 1.2.1 plans before the verified 1.2.2 replay.

The 1.2.1 planner stored portfolio-selection evidence inside the feature
payload instead of the signed evaluation envelope.  No affected plan may be
executed.  Preserve every immutable evaluation and signal, cancel only plans
that never acquired an entry intent, and let 1.2.2 publish new evidence.
"""

from alembic import op

revision = "0022_evaluation_envelope"
down_revision = "0021_paper_capital_100k"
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
            JOIN signals signal ON signal.id = plan.signal_id
            JOIN strategy_versions strategy ON strategy.id = signal.strategy_version_id
            JOIN order_intents intent ON intent.trade_plan_id = plan.id
            WHERE plan.portfolio = 'CHAMPION_PAPER'
              AND plan.state = 'PUBLISHED_NO_SUBMISSION'
              AND strategy.strategy_id = 'champion_trend_pullback'
              AND strategy.version = '1.2.1'
              AND intent.purpose = 'ENTRY'
          ) THEN
            RAISE EXCEPTION
              'Cannot retire a malformed 1.2.1 plan that has an entry intent';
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
          md5('0022-evaluation-envelope:' || plan.id::text)::uuid,
          'system:migration-0022',
          'PAPER_TRADE_PLAN_CANCELED_FOR_EVALUATION_ENVELOPE_REPAIR',
          'trade_plan',
          plan.id,
          jsonb_build_object(
            'decision_hash', plan.decision_hash,
            'reason_codes', jsonb_build_array(
              'PORTFOLIO_SELECTION_MISSING_FROM_SIGNED_EVALUATION_ENVELOPE'
            ),
            'previous_state', plan.state,
            'replacement_strategy_version', '1.2.2',
            'paper_authority', false,
            'live_authority', false
          ),
          CURRENT_TIMESTAMP,
          'migration-0022-evaluation-envelope:' || plan.id::text
        FROM trade_plans plan
        JOIN signals signal ON signal.id = plan.signal_id
        JOIN strategy_versions strategy ON strategy.id = signal.strategy_version_id
        WHERE plan.portfolio = 'CHAMPION_PAPER'
          AND plan.state = 'PUBLISHED_NO_SUBMISSION'
          AND strategy.strategy_id = 'champion_trend_pullback'
          AND strategy.version = '1.2.1'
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
        FROM signals signal, strategy_versions strategy
        WHERE signal.id = plan.signal_id
          AND strategy.id = signal.strategy_version_id
          AND plan.portfolio = 'CHAMPION_PAPER'
          AND plan.state = 'PUBLISHED_NO_SUBMISSION'
          AND strategy.strategy_id = 'champion_trend_pullback'
          AND strategy.version = '1.2.1'
          AND NOT EXISTS (
            SELECT 1 FROM order_intents intent
            WHERE intent.trade_plan_id = plan.id
              AND intent.purpose = 'ENTRY'
          )
        """
    )


def downgrade() -> None:
    raise RuntimeError("0022 is forward-only because retired Paper plans cannot regain authority.")
