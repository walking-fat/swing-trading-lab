"""W-31: partial index on the CLOSED rows of ``paper_exit_events``.

``execution_evidence.PLANS_SQL`` finds each plan's ``closed_at`` with a correlated
``min(occurred_at) ... WHERE trade_plan_id = p.id AND phase = 'CLOSED'`` subquery.
The only plan-keyed index was ``ix_paper_exit_events_recovery (trade_plan_id,
event_version)``, so every plan read all of its exit events (about 1,000 rows per
plan, almost all INITIAL_PROTECTION or RUNNER): about 276 ms per plan on the Paper
host on 2026-11-23, 40 s over a 145-plan ``closed_trades`` window, past the explain
tool's 15 s statement timeout. The partial index holds only the CLOSED rows (37 on
that date), so the subquery becomes one short index probe per plan.

A plain CREATE INDEX inside the migration transaction: at the current size
(about 148k rows, 260 MB heap, 37 matching rows) it takes well under a second. It
holds a SHARE lock on ``paper_exit_events`` for that time, which blocks the
worker's exit-event inserts only for the duration of the build (releases run outside
market hours). Only an index is added or removed; no row is touched.
Chain: 0048_planner_cut_times -> 0049_exit_events_closed_idx.
"""

from alembic import op

revision = "0049_exit_events_closed_idx"
down_revision = "0048_planner_cut_times"
branch_labels = None
depends_on = None

_INDEX = "ix_paper_exit_events_closed"


def upgrade() -> None:
    op.execute(
        f"CREATE INDEX {_INDEX} ON paper_exit_events (trade_plan_id, occurred_at) "
        "WHERE phase = 'CLOSED'"
    )


def downgrade() -> None:
    op.execute(f"DROP INDEX {_INDEX}")
