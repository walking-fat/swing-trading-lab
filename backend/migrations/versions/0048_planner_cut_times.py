"""W-19: when the planner cut for a signal session started and finished.

``planner_runtime_state.updated_at`` is task liveness: every 4-hourly idle probe
writes it (a FAILURE reservation, then SUCCESS), so it does not say when the cut
ran. Three nullable columns record the cut itself, written only by cycles that do
cut work (universe discovery or the Champion run) for a new signal session:

- ``last_cut_signal_session`` / ``last_cut_started_at``: the first such cycle;
- ``last_cut_finished_at``: the cycle that recorded the Champion output, at the
  end of that cycle (NULL while the cut is still in progress or failed).

The existing upsert of the task state lists its own columns only, so probes never
touch these. Existing rows keep NULLs until the next cut. Measures only: nothing
reads them to schedule or gate anything.
Chain: 0047_signal_loss_sessions -> 0048_planner_cut_times.
"""

from alembic import op

revision = "0048_planner_cut_times"
down_revision = "0047_signal_loss_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE planner_runtime_state
          ADD COLUMN last_cut_signal_session date,
          ADD COLUMN last_cut_started_at timestamptz,
          ADD COLUMN last_cut_finished_at timestamptz,
          ADD CONSTRAINT ck_planner_cut_times CHECK (
            (last_cut_signal_session IS NULL) = (last_cut_started_at IS NULL)
            AND (last_cut_finished_at IS NULL OR (
              last_cut_started_at IS NOT NULL
              AND last_cut_finished_at >= last_cut_started_at))
          )
    """)


def downgrade() -> None:
    # Planner task state is mutable operational state, not evidence: the cut times
    # are also visible in the published plans and the signal-loss rollup.
    op.execute("""
        ALTER TABLE planner_runtime_state
          DROP CONSTRAINT ck_planner_cut_times,
          DROP COLUMN last_cut_finished_at,
          DROP COLUMN last_cut_started_at,
          DROP COLUMN last_cut_signal_session
    """)
