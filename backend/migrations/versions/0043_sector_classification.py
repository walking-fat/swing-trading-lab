"""Canonical sector classification (W-03; ledger N-05 / R-05).

Four append-only tables:

- ``sector_holdings_files``: registry of every archived SPDR sector-ETF issuer
  holdings file (raw bytes in ``raw_provider_payloads``, sha256, fetch date,
  parsed members).
- ``sector_classification_runs``: one frozen classification per signal
  session (which files verified, which failed).
- ``sector_classifications``: the frozen canonical sector of every universe
  member for that session.
- ``paper_plan_sectors``: the canonical sector, source file hash and fetch date
  frozen for each Champion plan at publication (the claim reads the same value
  from the plan's hash-bound signal snapshot).

No existing row is touched. Chain: 0042_research_dispositions -> 0043_sector_classification.
"""

from alembic import op

revision = "0043_sector_classification"
down_revision = "0042_research_dispositions"
branch_labels = None
depends_on = None

_ETFS = "'XLK', 'XLF', 'XLV', 'XLE', 'XLY', 'XLP', 'XLI', 'XLB', 'XLU', 'XLRE', 'XLC'"
_SECTORS = (
    "'xlk', 'xlf', 'xlv', 'xle', 'xly', 'xlp', 'xli', 'xlb', 'xlu', 'xlre', 'xlc', "
    "'unknown'"
)
_STATUSES = "'CLASSIFIED', 'UNKNOWN', 'CONFLICT', 'NOT_CLASSIFIED_ETF'"
_TABLES = (
    "sector_holdings_files",
    "sector_classification_runs",
    "sector_classifications",
    "paper_plan_sectors",
)


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE sector_holdings_files (
          id uuid PRIMARY KEY,
          etf text NOT NULL CHECK (etf IN ({_ETFS})),
          source_url text NOT NULL,
          fetched_at timestamptz NOT NULL,
          fetch_date date NOT NULL,
          as_of_date date,
          content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{{64}}$'),
          byte_size integer NOT NULL CHECK (byte_size > 0),
          member_count integer NOT NULL CHECK (member_count > 0),
          members jsonb NOT NULL,
          raw_payload_id uuid NOT NULL REFERENCES raw_provider_payloads(id),
          policy_version text NOT NULL,
          UNIQUE (etf, content_sha256, fetch_date)
        )
    """)
    op.execute("""
        CREATE TABLE sector_classification_runs (
          id uuid PRIMARY KEY,
          signal_session date NOT NULL UNIQUE,
          policy_version text NOT NULL,
          complete boolean NOT NULL,
          files jsonb NOT NULL,
          failures jsonb NOT NULL,
          member_count integer NOT NULL CHECK (member_count >= 0),
          snapshot_hash text NOT NULL CHECK (snapshot_hash ~ '^[0-9a-f]{64}$'),
          created_at timestamptz NOT NULL
        )
    """)
    op.execute(f"""
        CREATE TABLE sector_classifications (
          id uuid PRIMARY KEY,
          run_id uuid NOT NULL REFERENCES sector_classification_runs(id),
          signal_session date NOT NULL,
          symbol text NOT NULL,
          legacy_bucket text NOT NULL,
          canonical_sector text CHECK (canonical_sector IN ({_SECTORS})),
          status text NOT NULL CHECK (status IN ({_STATUSES})),
          source_sha256 text CHECK (source_sha256 ~ '^[0-9a-f]{{64}}$'),
          fetch_date date,
          classified_session date,
          conflict_sectors jsonb NOT NULL DEFAULT '[]'::jsonb,
          UNIQUE (signal_session, symbol),
          CHECK ((status = 'NOT_CLASSIFIED_ETF') = (canonical_sector IS NULL)),
          CHECK ((status = 'CLASSIFIED') = (source_sha256 IS NOT NULL))
        )
    """)
    op.execute(
        "CREATE INDEX ix_sector_classifications_symbol_session "
        "ON sector_classifications (symbol, signal_session DESC)"
    )
    op.execute(f"""
        CREATE TABLE paper_plan_sectors (
          trade_plan_id uuid PRIMARY KEY REFERENCES trade_plans(id),
          symbol text NOT NULL,
          signal_session date NOT NULL,
          canonical_sector text CHECK (canonical_sector IN ({_SECTORS})),
          classification_status text NOT NULL CHECK (classification_status IN ({_STATUSES})),
          source_sha256 text CHECK (source_sha256 ~ '^[0-9a-f]{{64}}$'),
          fetch_date date,
          policy_version text NOT NULL,
          recorded_at timestamptz NOT NULL
        )
    """)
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
    # Reversible only while nothing was archived: archived classifications are
    # evidence and are never dropped by a rollback.
    checks = " OR ".join(f"EXISTS (SELECT 1 FROM {table})" for table in _TABLES)
    op.execute(f"""
        DO $$
        BEGIN
          IF {checks} THEN
            RAISE EXCEPTION '0043 downgrade refused: sector classification evidence exists';
          END IF;
        END
        $$
    """)
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE {table}")
