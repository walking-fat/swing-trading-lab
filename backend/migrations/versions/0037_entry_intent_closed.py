"""Append CLOSED to ENTRY intents whose Paper plan already closed flat.

History rows are never rewritten: one new append-only event per intent, with
the same idempotency key the runtime uses, so re-running is a no-op.
"""

import sqlalchemy as sa
from alembic import op

revision = "0037_entry_intent_closed"
down_revision = "0036_owner_opportunities"
branch_labels = None
depends_on = None

_BACKFILL = """
INSERT INTO order_intent_events (id, order_intent_id, event_version, state, reason_code,
                                 event_hash, event_data, idempotency_key, occurred_at)
SELECT gen_random_uuid(), candidate.intent_id, candidate.event_version + 1, 'CLOSED',
       'PLAN_EXIT_CLOSED_FLAT',
       encode(sha256(convert_to(
         '{"data":' || candidate.data_json || ',"intent_id":"' || candidate.intent_id::text
         || '","state":"CLOSED"}', 'UTF8')), 'hex'),
       CAST(candidate.data_json AS jsonb),
       'paper-entry-closed:' || candidate.intent_id::text,
       candidate.occurred_at
FROM (
  SELECT intent.id AS intent_id, latest.event_version, exit_event.occurred_at,
         '{"exit_hash":"' || exit_event.exit_hash || '","trade_plan_id":"'
         || plan.id::text || '"}' AS data_json
  FROM order_intents intent
  JOIN trade_plans plan ON plan.id = intent.trade_plan_id
  JOIN LATERAL (
    SELECT event.state, event.event_version FROM order_intent_events event
    WHERE event.order_intent_id = intent.id
    ORDER BY event.event_version DESC LIMIT 1
  ) latest ON true
  JOIN LATERAL (
    SELECT event.phase, event.exit_hash, event.exit_snapshot, event.occurred_at
    FROM paper_exit_events event
    WHERE event.trade_plan_id = plan.id
    ORDER BY event.event_version DESC LIMIT 1
  ) exit_event ON true
  WHERE intent.purpose = 'ENTRY'
    AND plan.state = 'CLOSED'
    AND latest.state IN ('FILLED', 'PROTECTED')
    AND exit_event.phase = 'CLOSED'
    AND (exit_event.exit_snapshot ->> 'last_broker_position_quantity') = '0'
    AND intent.client_order_id = exit_event.exit_snapshot ->> 'entry_client_order_id'
) candidate
ON CONFLICT (idempotency_key) DO NOTHING
"""


def upgrade() -> None:
    op.execute(_BACKFILL)


def backfill(bind: sa.engine.Connection) -> int:
    """Same statement for tests/operators; returns the number of appended events."""
    return int(bind.execute(sa.text(_BACKFILL)).rowcount)


def downgrade() -> None:
    # Append-only journal: backfilled facts are not removed.
    pass
