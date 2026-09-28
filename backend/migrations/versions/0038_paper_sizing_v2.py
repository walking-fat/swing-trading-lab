"""Move the Paper portfolio to the versioned 15-slot data-volume sizing policy.

Paper only (docs/18 T5 envelope): 0.5% per-trade risk, 15% notional cap, 6%
total planned risk, 15 slots, YELLOW halving kept. Existing plans keep the
`champion-paper-research-12-v1` contract recorded in their immutable snapshot;
only plans planned after this migration use `champion-paper-research-15-v2`.
No plan is rewritten or retired; no Live authority is granted.
"""

from alembic import op

revision = "0038_paper_sizing_v2"
down_revision = "0037_entry_intent_closed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE portfolios
        SET policy_version = 'champion-paper-research-15-v2'
        WHERE portfolio_key = 'CHAMPION_PAPER'
          AND environment = 'PAPER'
          AND broker = 'ALPACA_PAPER'
          AND execution_mode = 'JOURNAL_FIRST'
          AND policy_version = 'champion-paper-research-12-v1'
        """
    )
    op.execute(
        """
        INSERT INTO audit_events
          (id, actor, action, entity_type, entity_id, event_data, occurred_at,
           idempotency_key)
        SELECT md5('0038-paper-sizing-v2:' || portfolio.id::text)::uuid,
               'system:migration-0038', 'PAPER_PORTFOLIO_SIZING_POLICY_CHANGED',
               'portfolio', portfolio.id,
               jsonb_build_object(
                 'previous_policy_version', 'champion-paper-research-12-v1',
                 'new_policy_version', 'champion-paper-research-15-v2',
                 'per_trade_risk_fraction', '0.005',
                 'single_plan_notional_fraction', '0.15',
                 'portfolio_planned_risk_fraction', '0.06',
                 'active_or_pending_positions', 15,
                 'existing_plans', 'KEEP_RECORDED_POLICY',
                 'live_authority', false),
               CURRENT_TIMESTAMP, 'migration-0038-paper-sizing-v2:' || portfolio.id::text
        FROM portfolios portfolio
        WHERE portfolio.portfolio_key = 'CHAMPION_PAPER'
          AND portfolio.policy_version = 'champion-paper-research-15-v2'
        ON CONFLICT (idempotency_key) DO NOTHING
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE portfolios SET policy_version = 'champion-paper-research-12-v1'
        WHERE portfolio_key = 'CHAMPION_PAPER'
          AND policy_version = 'champion-paper-research-15-v2'
        """
    )
