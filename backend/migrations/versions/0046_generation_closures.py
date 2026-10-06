"""Confirmed full-exchange closures inside a frozen Shadow generation (W-05b; ledger N-09).

One append-only table, ``paper_shadow_generation_closures``: per generation at
most five confirmed closures of frozen sessions, each with its archived
evidence (the raw provider calendar response and the exchange closure notice,
both stored byte for byte with their sha256 and fetch time). The schema keeps
the N-09 bounds as constraints: a successful (200) calendar read whose request
window strictly contains the date, evidence fetched no later than the record,
ordinal 1..5 unique per generation (a sixth cannot be stored), one row per date.

The frozen calendar, its hash and every existing row are untouched.
Chain: 0045_benchmark_dividends -> 0046_generation_closures.
"""

from alembic import op

revision = "0046_generation_closures"
down_revision = "0045_benchmark_dividends"
branch_labels = None
depends_on = None

_DIGEST = "~ '^[0-9a-f]{64}$'"
_TABLE = "paper_shadow_generation_closures"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE {_TABLE} (
          id uuid PRIMARY KEY,
          generation_id uuid NOT NULL
            REFERENCES paper_shadow_generation_manifests(generation_id) ON DELETE RESTRICT,
          closure_ordinal smallint NOT NULL CHECK (closure_ordinal BETWEEN 1 AND 5),
          session_date date NOT NULL,
          original_index integer NOT NULL CHECK (original_index BETWEEN 1 AND 1070),
          calendar_source text NOT NULL CHECK (length(calendar_source) > 0),
          calendar_request_start date NOT NULL,
          calendar_request_end date NOT NULL,
          calendar_http_status integer NOT NULL CHECK (calendar_http_status = 200),
          calendar_response bytea NOT NULL CHECK (octet_length(calendar_response) > 2),
          calendar_response_sha256 varchar(64) NOT NULL
            CHECK (calendar_response_sha256 {_DIGEST}),
          calendar_fetched_at timestamptz NOT NULL,
          notice_source text NOT NULL CHECK (length(notice_source) > 0),
          notice_content bytea NOT NULL CHECK (octet_length(notice_content) > 0),
          notice_sha256 varchar(64) NOT NULL CHECK (notice_sha256 {_DIGEST}),
          notice_fetched_at timestamptz NOT NULL,
          recorded_at timestamptz NOT NULL,
          record_hash varchar(64) NOT NULL UNIQUE CHECK (record_hash {_DIGEST}),
          CONSTRAINT uq_shadow_generation_closure_date UNIQUE (generation_id, session_date),
          CONSTRAINT uq_shadow_generation_closure_ordinal
            UNIQUE (generation_id, closure_ordinal),
          CONSTRAINT ck_shadow_generation_closure_window
            CHECK (calendar_request_start < session_date
                   AND session_date < calendar_request_end),
          CONSTRAINT ck_shadow_generation_closure_fetched_before_record
            CHECK (calendar_fetched_at <= recorded_at AND notice_fetched_at <= recorded_at)
        )
    """)
    op.execute(
        f"CREATE TRIGGER {_TABLE}_append_only BEFORE UPDATE OR DELETE "
        f"ON {_TABLE} FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()"
    )
    op.execute(
        f"CREATE TRIGGER {_TABLE}_no_truncate BEFORE TRUNCATE "
        f"ON {_TABLE} FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()"
    )


def downgrade() -> None:
    # Reversible only while nothing was recorded: a confirmed closure is evidence
    # behind a generation's reads and is never dropped by a rollback.
    op.execute(f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM {_TABLE}) THEN
            RAISE EXCEPTION '0046 downgrade refused: generation closure evidence exists';
          END IF;
        END
        $$
    """)
    op.execute(f"DROP TABLE {_TABLE}")
