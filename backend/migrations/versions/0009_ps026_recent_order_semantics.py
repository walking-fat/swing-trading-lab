"""Bind typed current Paper recent-order semantics to entry checkpoints."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0009_ps026_order_semantics"
down_revision = "0008_ps020_known_recent_orders"
branch_labels = None
depends_on = None

JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION paper_recent_order_semantics_are_valid(
          candidate JSONB, client_ids JSONB
        )
        RETURNS BOOLEAN
        LANGUAGE SQL
        IMMUTABLE
        PARALLEL SAFE
        AS $$
          SELECT CASE
            WHEN jsonb_typeof(candidate) IS DISTINCT FROM 'array' THEN FALSE
            WHEN jsonb_typeof(client_ids) IS DISTINCT FROM 'array' THEN FALSE
            ELSE jsonb_array_length(candidate) = jsonb_array_length(client_ids)
              AND jsonb_array_length(candidate) <= 500
              AND NOT EXISTS (
                SELECT 1
                FROM jsonb_array_elements(candidate) AS item
                WHERE jsonb_typeof(item) <> 'object'
                   OR NOT item ?& ARRAY[
                     'broker_order_id', 'client_order_id', 'symbol', 'quantity',
                     'filled_quantity', 'side', 'order_type', 'time_in_force',
                     'status', 'limit_price', 'stop_price'
                   ]
                   OR item - ARRAY[
                     'broker_order_id', 'client_order_id', 'symbol', 'quantity',
                     'filled_quantity', 'side', 'order_type', 'time_in_force',
                     'status', 'limit_price', 'stop_price'
                   ]::text[] <> '{}'::jsonb
                   OR jsonb_typeof(item -> 'broker_order_id') <> 'string'
                   OR jsonb_typeof(item -> 'client_order_id') <> 'string'
                   OR jsonb_typeof(item -> 'symbol') <> 'string'
                   OR jsonb_typeof(item -> 'quantity') <> 'string'
                   OR jsonb_typeof(item -> 'filled_quantity') <> 'string'
                   OR jsonb_typeof(item -> 'side') <> 'string'
                   OR jsonb_typeof(item -> 'order_type') <> 'string'
                   OR jsonb_typeof(item -> 'time_in_force') <> 'string'
                   OR jsonb_typeof(item -> 'status') <> 'string'
                   OR jsonb_typeof(item -> 'limit_price') NOT IN ('string', 'null')
                   OR jsonb_typeof(item -> 'stop_price') NOT IN ('string', 'null')
                   OR length(item ->> 'broker_order_id') NOT BETWEEN 1 AND 256
                   OR (item ->> 'client_order_id')
                      !~ '^sta-v1-[0-9a-f]{40}$'
                   OR (item ->> 'symbol') !~ '^[A-Z][A-Z0-9.-]{0,14}$'
                   OR (item ->> 'quantity')
                      !~ '^[0-9]+([.][0-9]+)?$'
                   OR (item ->> 'filled_quantity')
                      !~ '^[0-9]+([.][0-9]+)?$'
                   OR (item ->> 'side') NOT IN ('buy', 'sell')
                   OR (item ->> 'order_type')
                      NOT IN ('limit', 'market', 'stop', 'stop_limit', 'trailing_stop')
                   OR (item ->> 'time_in_force')
                      NOT IN ('cls', 'day', 'fok', 'gtc', 'ioc', 'opg')
                   OR (item ->> 'status')
                      NOT IN ('canceled', 'expired', 'filled', 'rejected', 'replaced')
                   OR NOT client_ids ? (item ->> 'client_order_id')
              )
              AND jsonb_array_length(candidate) = (
                SELECT count(DISTINCT item ->> 'client_order_id')
                FROM jsonb_array_elements(candidate) AS item
              )
              AND jsonb_array_length(candidate) = (
                SELECT count(DISTINCT item ->> 'broker_order_id')
                FROM jsonb_array_elements(candidate) AS item
              )
          END
        $$
        """
    )
    op.add_column(
        "paper_broker_checkpoints",
        sa.Column(
            "recent_order_semantic_snapshot",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column(
        "paper_broker_checkpoints",
        sa.Column("recent_order_semantic_snapshot_hash", sa.String(64)),
    )
    op.create_check_constraint(
        "ck_paper_checkpoint_recent_order_semantics",
        "paper_broker_checkpoints",
        "paper_recent_order_semantics_are_valid("
        "recent_order_semantic_snapshot, recent_order_client_ids) AND "
        "(status <> 'CLEAR' OR (recent_orders_complete = true AND "
        "recent_order_semantic_snapshot_hash IS NOT NULL AND "
        "recent_order_semantic_snapshot_hash ~ '^[0-9a-f]{64}$'))",
        postgresql_not_valid=True,
    )


def downgrade() -> None:
    raise RuntimeError(
        "0009 is forward-only because downgrade would destroy typed checkpoint evidence."
    )
