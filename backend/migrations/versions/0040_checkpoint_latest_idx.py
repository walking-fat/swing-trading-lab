"""Index the latest broker checkpoint per portfolio.

Shadow assessment and the worker read the newest checkpoint of a portfolio
(ORDER BY broker_observed_at DESC, id DESC). Without this index each read sorts
all ~35k append-only checkpoints.

The index is built with CREATE INDEX CONCURRENTLY so the worker can keep
appending checkpoints during the release. CONCURRENTLY cannot run inside a
transaction: env.py runs one transaction per migration, and Alembic's
autocommit block commits it, runs the statements in autocommit mode, and opens
the next transaction for the version update. A failed concurrent build leaves an
INVALID index behind and the version unchanged; a rerun drops that index first.
Only an index is added or removed; no row is touched.
"""

from alembic import op

revision = "0040_checkpoint_latest_idx"
down_revision = "0039_owner_position_advice"
branch_labels = None
depends_on = None

_INDEX = "ix_paper_broker_checkpoints_portfolio_latest"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        if _invalid_index_exists():
            op.execute(f"DROP INDEX CONCURRENTLY {_INDEX}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} "
            "ON paper_broker_checkpoints (portfolio_id, broker_observed_at DESC, id DESC)"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")


def _invalid_index_exists() -> bool:
    if op.get_context().as_sql:
        return False
    return bool(op.get_bind().exec_driver_sql(
        "SELECT EXISTS (SELECT 1 FROM pg_index JOIN pg_class "
        "ON pg_class.oid = pg_index.indexrelid "
        f"WHERE pg_class.relname = '{_INDEX}' AND NOT pg_index.indisvalid)"
    ).scalar())
