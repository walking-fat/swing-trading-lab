"""Benchmark cash distributions for total-return levels (W-01a; ledger M-01, P-01).

Two append-only tables:

- ``benchmark_dividends``: one row per (symbol, ex_date, source) for the five
  scorecard benchmarks. ``cash_amount`` is what the source reported (summed per
  ex-date); ``split_adjusted_cash_amount`` is on the split-adjusted basis of
  ``daily_bars`` (which are split-adjusted, dividend-unadjusted) and is what the
  total-return level reinvests at the ex-date close.
- ``benchmark_dividend_fetches``: every stored fetch with its requested ex-date
  window, so "no distribution on this date" is distinguishable from "not
  fetched". The BACKFILL cap (ex-dates <= 2026-09-25, the T9 holdout boundary)
  and the SCORECARD_FORWARD floor (>= 2026-08-31) are schema constraints too.

No existing row is touched. Chain: 0043_sector_classification ->
0044_shadow_generation -> 0045_benchmark_dividends.
"""

from alembic import op

revision = "0045_benchmark_dividends"
down_revision = "0044_shadow_generation"
branch_labels = None
depends_on = None

_SYMBOLS = "'SPY', 'QQQ', 'IEF', 'AGG', 'BIL'"
_SOURCES = "'massive', 'yahoo'"
_TABLES = ("benchmark_dividends", "benchmark_dividend_fetches")


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE benchmark_dividends (
          id uuid PRIMARY KEY,
          symbol text NOT NULL CHECK (symbol IN ({_SYMBOLS})),
          ex_date date NOT NULL,
          pay_date date,
          cash_amount numeric(18, 8) NOT NULL CHECK (cash_amount > 0),
          split_adjusted_cash_amount numeric(24, 12) NOT NULL
            CHECK (split_adjusted_cash_amount > 0),
          amount_basis text NOT NULL
            CHECK (amount_basis IN ('declared-per-share', 'split-adjusted')),
          components integer NOT NULL DEFAULT 1 CHECK (components >= 1),
          source text NOT NULL CHECK (source IN ({_SOURCES})),
          fetched_at timestamptz NOT NULL,
          raw_payload_sha256 text NOT NULL CHECK (raw_payload_sha256 ~ '^[0-9a-f]{{64}}$'),
          CONSTRAINT uq_benchmark_dividends_symbol_ex_date_source
            UNIQUE (symbol, ex_date, source)
        )
    """)
    op.execute(f"""
        CREATE TABLE benchmark_dividend_fetches (
          id uuid PRIMARY KEY,
          symbol text NOT NULL CHECK (symbol IN ({_SYMBOLS})),
          source text NOT NULL CHECK (source IN ({_SOURCES})),
          purpose text NOT NULL CHECK (purpose IN ('BACKFILL', 'SCORECARD_FORWARD')),
          requested_start date NOT NULL,
          requested_end date NOT NULL,
          record_count integer NOT NULL CHECK (record_count >= 0),
          split_count integer NOT NULL CHECK (split_count >= 0),
          fetched_at timestamptz NOT NULL,
          raw_payload_sha256 text NOT NULL CHECK (raw_payload_sha256 ~ '^[0-9a-f]{{64}}$'),
          CHECK (requested_start <= requested_end),
          CONSTRAINT ck_benchmark_dividend_fetches_backfill_cap
            CHECK (purpose <> 'BACKFILL' OR requested_end <= DATE '2026-09-25'),
          CONSTRAINT ck_benchmark_dividend_fetches_forward_floor
            CHECK (purpose <> 'SCORECARD_FORWARD' OR requested_start >= DATE '2026-08-31')
        )
    """)
    op.execute(
        "CREATE INDEX ix_benchmark_dividend_fetches_symbol_source "
        "ON benchmark_dividend_fetches (source, symbol, requested_start)"
    )
    for table in _TABLES:
        op.execute(
            f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE "
            f"ON {table} FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()"
        )
        op.execute(
            f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE "
            f"ON {table} FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()"
        )


def downgrade() -> None:
    # Reversible only while nothing was stored: fetched distributions are evidence
    # behind reported total returns and are never dropped by a rollback.
    checks = " OR ".join(f"EXISTS (SELECT 1 FROM {table})" for table in _TABLES)
    op.execute(f"""
        DO $$
        BEGIN
          IF {checks} THEN
            RAISE EXCEPTION '0045 downgrade refused: benchmark dividend evidence exists';
          END IF;
        END
        $$
    """)
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE {table}")
