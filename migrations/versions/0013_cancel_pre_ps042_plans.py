"""Cancel unsubmitted plans created before durable permanent cancellation.

PS-042 closes a recovery hole where a permanently invalid activation could be
reconsidered after restart because the plan remained published. Existing
unsubmitted plans lack the durable evidence needed to prove they never crossed
a permanent boundary, so they are conservatively retired.
"""

from alembic import op

revision = "0013_cancel_pre_ps042_plans"
down_revision = "0012_advisor_reports"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO audit_events
          (id, actor, action, entity_type, entity_id, event_data, occurred_at,
           idempotency_key)
        SELECT
          md5('0013-cancel-pre-ps042:' || plan.id::text)::uuid,
          'system:migration-0013',
          'PAPER_TRADE_PLAN_CANCELED_PRE_PS042',
          'trade_plan',
          plan.id,
          jsonb_build_object(
            'decision_hash', plan.decision_hash,
            'reason_codes', jsonb_build_array('PRE_PS042_EVIDENCE_NOT_DURABLE'),
            'previous_state', plan.state
          ),
          CURRENT_TIMESTAMP,
          'migration-0013-cancel-pre-ps042:' || plan.id::text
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
        "0013 is forward-only because retired plans must never regain execution authority."
    )
