"""Bind verified known recent Paper orders to pre-entry checkpoints.

Historical checkpoints remain explicitly incomplete and cannot authorize a new
claim. New checkpoints bind the exact evidence window, verified client-order
set, and snapshot hash used during their atomic evaluation.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0008_ps020_known_recent_orders"
down_revision = "0007_m2_paper_exit_journal"
branch_labels = None
depends_on = None

JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION paper_client_order_id_array_is_valid(candidate JSONB)
        RETURNS BOOLEAN
        LANGUAGE SQL
        IMMUTABLE
        PARALLEL SAFE
        AS $$
          SELECT CASE
            WHEN jsonb_typeof(candidate) IS DISTINCT FROM 'array' THEN FALSE
            ELSE NOT EXISTS (
              SELECT 1
              FROM jsonb_array_elements(candidate) AS item
              WHERE jsonb_typeof(item) <> 'string'
                 OR length(item #>> '{}') NOT BETWEEN 1 AND 48
            ) AND jsonb_array_length(candidate) = (
              SELECT count(DISTINCT item)
              FROM jsonb_array_elements_text(candidate) AS item
            )
          END
        $$
        """
    )
    op.add_column(
        "paper_broker_checkpoints",
        sa.Column(
            "known_terminal_recent_order_client_ids",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column(
        "paper_broker_checkpoints",
        sa.Column(
            "known_terminal_recent_orders_complete",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "paper_broker_checkpoints",
        sa.Column("known_terminal_recent_orders_snapshot_hash", sa.String(64)),
    )
    op.add_column(
        "paper_broker_checkpoints",
        sa.Column("known_terminal_recent_orders_observed_after", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "paper_broker_checkpoints",
        sa.Column("known_terminal_recent_orders_observed_through", sa.DateTime(timezone=True)),
    )
    op.create_check_constraint(
        "ck_paper_checkpoint_known_recent_window",
        "paper_broker_checkpoints",
        "paper_client_order_id_array_is_valid("
        "known_terminal_recent_order_client_ids) AND "
        "jsonb_array_length(known_terminal_recent_order_client_ids) <= 500 AND "
        "((known_terminal_recent_orders_complete = false) OR ("
        "known_terminal_recent_orders_snapshot_hash IS NOT NULL AND "
        "known_terminal_recent_orders_snapshot_hash ~ '^[0-9a-f]{64}$' AND "
        "known_terminal_recent_orders_observed_after IS NOT NULL AND "
        "known_terminal_recent_orders_observed_through IS NOT NULL AND "
        "known_terminal_recent_orders_observed_after < "
        "known_terminal_recent_orders_observed_through))",
    )
    op.create_check_constraint(
        "ck_paper_checkpoint_clear_known_recent",
        "paper_broker_checkpoints",
        "status <> 'CLEAR' OR ("
        "recent_orders_complete = true AND "
        "known_terminal_recent_orders_complete = true AND "
        "recent_order_client_ids <@ known_terminal_recent_order_client_ids AND "
        "known_terminal_recent_orders_observed_through = broker_observed_at)",
        postgresql_not_valid=True,
    )


def downgrade() -> None:
    raise RuntimeError(
        "0008 is forward-only because downgrade would destroy checkpoint evidence."
    )
