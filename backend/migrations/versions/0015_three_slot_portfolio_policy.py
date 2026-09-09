"""Activate the versioned three-slot Champion Paper portfolio policy.

Unsubmitted plans created under the previous single-position policy do not
contain the immutable policy version required by the new executor. They are
therefore retired rather than silently inheriting broader execution authority.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0015_three_slot_policy"
down_revision = "0014_shadow_candidate_outcomes"
branch_labels = None
depends_on = None

JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.add_column(
        "paper_broker_checkpoints",
        sa.Column(
            "known_open_order_semantic_snapshot",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column(
        "paper_broker_checkpoints",
        sa.Column(
            "known_open_orders_complete",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "paper_broker_checkpoints",
        sa.Column("known_open_orders_snapshot_hash", sa.String(64)),
    )
    op.add_column(
        "paper_broker_checkpoints",
        sa.Column("portfolio_commitment_snapshot_hash", sa.String(64)),
    )
    op.create_check_constraint(
        "ck_paper_checkpoint_three_slot_commitments",
        "paper_broker_checkpoints",
        "jsonb_typeof(known_open_order_semantic_snapshot) = 'array' AND "
        "jsonb_array_length(known_open_order_semantic_snapshot) <= 500 AND "
        "(status <> 'CLEAR' OR (known_open_orders_complete = true AND "
        "known_open_orders_snapshot_hash ~ '^[0-9a-f]{64}$' AND "
        "portfolio_commitment_snapshot_hash ~ '^[0-9a-f]{64}$'))",
        postgresql_not_valid=True,
    )
    op.execute(
        """
        INSERT INTO audit_events
          (id, actor, action, entity_type, entity_id, event_data, occurred_at,
           idempotency_key)
        SELECT
          md5('0015-cancel-pre-three-slot:' || plan.id::text)::uuid,
          'system:migration-0015',
          'PAPER_TRADE_PLAN_CANCELED_PRE_THREE_SLOT_POLICY',
          'trade_plan',
          plan.id,
          jsonb_build_object(
            'decision_hash', plan.decision_hash,
            'reason_codes', jsonb_build_array(
              'PRE_THREE_SLOT_POLICY_VERSION_NOT_BOUND'
            ),
            'previous_state', plan.state,
            'new_policy_version', 'champion-paper-3slot-v1'
          ),
          CURRENT_TIMESTAMP,
          'migration-0015-cancel-pre-three-slot:' || plan.id::text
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
        SET policy_version = 'champion-paper-3slot-v1'
        WHERE portfolio_key = 'CHAMPION_PAPER'
          AND environment = 'PAPER'
          AND broker = 'ALPACA_PAPER'
          AND execution_mode = 'JOURNAL_FIRST'
          AND policy_version = 'champion-v1'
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
              AND policy_version = 'champion-paper-3slot-v1'
          ) THEN
            RAISE EXCEPTION 'Champion Paper portfolio policy migration failed closed';
          END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "0015 is forward-only because broader execution authority cannot be rolled back "
        "without a new audited policy transition."
    )
