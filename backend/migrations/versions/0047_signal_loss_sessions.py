"""Signal-loss telemetry (W-17; Phase 2 plan section 3 B3): two append-only tables.

``signal_loss_sessions``: one row per signal session per computation of the rollup
(``scripts/signal_loss_rollup.py`` and the planner's post-cut step). The counts are
the W-15 terminal categories of that session's Champion Paper plans plus the plans
still inside their window; a constraint keeps ``plans_published`` equal to their sum.
A recomputation whose content equals the latest stored row of that session (same
``content_hash``) adds no row; "latest" orders by ``as_of`` then ``computed_at``, so a
backfill with an earlier ``as_of`` never displaces a current row.

``paper_quote_skip_cycles``: one row per Paper worker cycle that skipped on stale
order-time data (owner decision 2, 2026-09-27), plus one coverage-marker row per
worker process and New York date so that "no skip" is distinguishable from "not
recorded". Before this table the cycle-level count lived only in the process-local
``stale_data`` ledger and was lost on every restart.

Both tables measure; nothing reads them to decide an order, a gate or a window.
Chain: 0046_generation_closures -> 0047_signal_loss_sessions.
"""

from alembic import op

revision = "0047_signal_loss_sessions"
down_revision = "0046_generation_closures"
branch_labels = None
depends_on = None

_DIGEST = "~ '^[0-9a-f]{64}$'"
_SESSIONS = "signal_loss_sessions"
_SKIPS = "paper_quote_skip_cycles"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE {_SESSIONS} (
          id uuid PRIMARY KEY,
          signal_session date NOT NULL,
          computed_at timestamptz NOT NULL,
          as_of timestamptz NOT NULL,
          schema_version varchar(32) NOT NULL CHECK (length(schema_version) > 0),
          plans_published integer NOT NULL CHECK (plans_published >= 0),
          open_window integer NOT NULL CHECK (open_window >= 0),
          never_triggered integer NOT NULL CHECK (never_triggered >= 0),
          cancelled_setup_floor integer NOT NULL CHECK (cancelled_setup_floor >= 0),
          cancelled_other integer NOT NULL CHECK (cancelled_other >= 0),
          claim_blocked integer NOT NULL CHECK (claim_blocked >= 0),
          expired integer NOT NULL CHECK (expired >= 0),
          filled_open integer NOT NULL CHECK (filled_open >= 0),
          filled_closed integer NOT NULL CHECK (filled_closed >= 0),
          unreconciled integer NOT NULL CHECK (unreconciled >= 0),
          claim_block_reasons jsonb NOT NULL CHECK (jsonb_typeof(claim_block_reasons) = 'object'),
          cancel_other_reasons jsonb NOT NULL
            CHECK (jsonb_typeof(cancel_other_reasons) = 'object'),
          plan_check_observations integer CHECK (plan_check_observations >= 0),
          plan_check_stale_skips integer CHECK (plan_check_stale_skips >= 0),
          plan_check_stale_while_eligible integer
            CHECK (plan_check_stale_while_eligible >= 0),
          cycle_skips jsonb CHECK (cycle_skips IS NULL OR jsonb_typeof(cycle_skips) = 'object'),
          slowest_claim_seconds numeric(12, 3) CHECK (slowest_claim_seconds >= 0),
          longest_unclaimed_eligible_seconds numeric(12, 3)
            CHECK (longest_unclaimed_eligible_seconds >= 0),
          plans jsonb NOT NULL CHECK (jsonb_typeof(plans) = 'array'),
          content_hash varchar(64) NOT NULL CHECK (content_hash {_DIGEST}),
          CONSTRAINT ck_signal_loss_session_reconciles CHECK (
            plans_published = open_window + never_triggered + cancelled_setup_floor
              + cancelled_other + claim_blocked + expired + filled_open + filled_closed
              + unreconciled
            AND jsonb_array_length(plans) = plans_published
          ),
          CONSTRAINT ck_signal_loss_session_as_of CHECK (as_of <= computed_at)
        )
    """)
    op.execute(
        f"CREATE INDEX ix_{_SESSIONS}_latest "
        f"ON {_SESSIONS} (signal_session, as_of DESC, computed_at DESC)"
    )
    op.execute(f"""
        CREATE TABLE {_SKIPS} (
          id uuid PRIMARY KEY,
          cycle_id varchar(64) NOT NULL UNIQUE CHECK (length(cycle_id) > 0),
          market_date date NOT NULL,
          cycle_started_at timestamptz NOT NULL,
          recorded_at timestamptz NOT NULL,
          report_status varchar(32) NOT NULL,
          skip_count integer NOT NULL CHECK (skip_count BETWEEN 0 AND 64),
          entry_skip_count integer NOT NULL CHECK (entry_skip_count >= 0),
          exit_skip_count integer NOT NULL CHECK (exit_skip_count >= 0),
          skips jsonb NOT NULL CHECK (jsonb_typeof(skips) = 'array'),
          required_exit_symbols jsonb NOT NULL
            CHECK (jsonb_typeof(required_exit_symbols) = 'array'),
          coverage_marker boolean NOT NULL,
          CONSTRAINT ck_quote_skip_cycle_counts CHECK (
            skip_count = entry_skip_count + exit_skip_count
            AND jsonb_array_length(skips) = skip_count
          ),
          CONSTRAINT ck_quote_skip_cycle_has_purpose CHECK (skip_count > 0 OR coverage_marker),
          CONSTRAINT ck_quote_skip_cycle_recorded_after_start
            CHECK (cycle_started_at <= recorded_at)
        )
    """)
    op.execute(
        f"CREATE INDEX ix_{_SKIPS}_market_date ON {_SKIPS} (market_date, cycle_started_at)"
    )
    for table in (_SESSIONS, _SKIPS):
        op.execute(
            f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE "
            f"ON {table} FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()"
        )
        op.execute(
            f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE "
            f"ON {table} FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()"
        )


def downgrade() -> None:
    # Reversible only while nothing was recorded: stored telemetry is evidence for
    # W-19 and is never dropped by a rollback.
    op.execute(f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM {_SESSIONS}) OR EXISTS (SELECT 1 FROM {_SKIPS}) THEN
            RAISE EXCEPTION '0047 downgrade refused: signal-loss telemetry exists';
          END IF;
        END
        $$
    """)
    op.execute(f"DROP TABLE {_SKIPS}")
    op.execute(f"DROP TABLE {_SESSIONS}")
