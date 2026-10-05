"""Long frozen Shadow generation lifecycle and manifest (W-05; ledger N-01, N-02, A-03).

- ``paper_shadow_generation_manifests``: one frozen B0 + V1/V2/V3 generation
  (manifest hash, registration document, documented B0 hash, actual
  active-authority hash, research-reference flag, the whole 1,070-session
  calendar frozen at registration).
- ``paper_shadow_generation_reads``: the descriptive reads (sessions 126, 252,
  504, 756), the sole terminal read (session 1,070) or an early safety/spending
  stop (terminal INCOMPLETE). One closing read per generation: no second look.
- ``paper_shadow_challenger_programs`` gains the lifecycle columns. Existing
  rows are ``prospective-shadow-v1`` (15-session semantics); their values,
  hashes and evidence are untouched and nothing is backfilled. New generation
  programs are ``shadow-generation-v2`` and carry no hypothesis/trial source.

Chain: 0043_sector_classification -> 0044_shadow_generation.
"""

from alembic import op

revision = "0044_shadow_generation"
down_revision = "0043_sector_classification"
branch_labels = None
depends_on = None

_DIGEST = "~ '^[0-9a-f]{64}$'"
_NEW_TABLES = ("paper_shadow_generation_manifests", "paper_shadow_generation_reads")


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE paper_shadow_generation_manifests (
          generation_id uuid PRIMARY KEY,
          strategy_id varchar(64) NOT NULL,
          lifecycle_version varchar(32) NOT NULL
            CHECK (lifecycle_version = 'shadow-generation-v2'),
          manifest_hash varchar(64) NOT NULL UNIQUE CHECK (manifest_hash {_DIGEST}),
          manifest jsonb NOT NULL,
          registration_doc_path text NOT NULL CHECK (length(registration_doc_path) > 0),
          registration_doc_hash varchar(64) NOT NULL CHECK (registration_doc_hash {_DIGEST}),
          b0_documented_hash varchar(64) NOT NULL CHECK (b0_documented_hash {_DIGEST}),
          b0_active_authority_hash varchar(64) NOT NULL
            CHECK (b0_active_authority_hash {_DIGEST}),
          b0_active_strategy_version varchar(32) NOT NULL,
          b0_is_research_reference boolean NOT NULL,
          frozen_calendar_hash varchar(64) NOT NULL CHECK (frozen_calendar_hash {_DIGEST}),
          frozen_calendar jsonb NOT NULL,
          start_session date NOT NULL,
          admission_end_session date NOT NULL,
          terminal_session date NOT NULL,
          state varchar(24) NOT NULL
            CHECK (state IN ('FROZEN', 'COMPLETE', 'REJECTED', 'INCOMPLETE')),
          frozen_at timestamptz NOT NULL,
          created_at timestamptz NOT NULL,
          CHECK (b0_is_research_reference = (b0_documented_hash <> b0_active_authority_hash)),
          CHECK (jsonb_typeof(frozen_calendar) = 'array'
                 AND jsonb_array_length(frozen_calendar) = 1070),
          CHECK (start_session < admission_end_session
                 AND admission_end_session < terminal_session),
          CHECK (frozen_at::date <= start_session AND created_at >= frozen_at)
        )
    """)
    op.execute(f"""
        CREATE TABLE paper_shadow_generation_reads (
          id uuid PRIMARY KEY,
          generation_id uuid NOT NULL
            REFERENCES paper_shadow_generation_manifests(generation_id) ON DELETE RESTRICT,
          manifest_hash varchar(64) NOT NULL CHECK (manifest_hash {_DIGEST}),
          read_kind varchar(16) NOT NULL
            CHECK (read_kind IN ('DESCRIPTIVE', 'TERMINAL', 'EARLY_STOP')),
          session_index integer NOT NULL CHECK (session_index BETWEEN 1 AND 1070),
          read_session date NOT NULL,
          evidence_cutoff timestamptz NOT NULL,
          status varchar(16) NOT NULL
            CHECK (status IN ('DESCRIPTIVE', 'ELIGIBLE', 'INCOMPLETE', 'REJECTED')),
          winner varchar(8),
          reason_codes jsonb NOT NULL,
          report jsonb NOT NULL,
          report_hash varchar(64) NOT NULL UNIQUE CHECK (report_hash {_DIGEST}),
          created_at timestamptz NOT NULL,
          UNIQUE (generation_id, read_kind, session_index),
          CHECK (created_at >= evidence_cutoff),
          CHECK (
            (read_kind = 'DESCRIPTIVE' AND status = 'DESCRIPTIVE' AND winner IS NULL
             AND session_index IN (126, 252, 504, 756))
            OR (read_kind = 'TERMINAL' AND session_index = 1070
                AND status IN ('ELIGIBLE', 'INCOMPLETE', 'REJECTED')
                AND ((status = 'ELIGIBLE' AND winner IN ('V1', 'V2', 'V3'))
                     OR (status <> 'ELIGIBLE' AND winner IS NULL)))
            OR (read_kind = 'EARLY_STOP' AND status = 'INCOMPLETE' AND winner IS NULL
                AND jsonb_array_length(reason_codes) > 0)
          )
        )
    """)
    # N-01: exactly one closing read (the terminal read or an early stop).
    op.execute(
        "CREATE UNIQUE INDEX uq_shadow_generation_closing_read "
        "ON paper_shadow_generation_reads (generation_id) "
        "WHERE read_kind IN ('TERMINAL', 'EARLY_STOP')"
    )
    for table in _NEW_TABLES:
        op.execute(
            f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE "
            f"ON {table} FOR EACH ROW EXECUTE FUNCTION prevent_m2_journal_mutation()"
        )
        op.execute(
            f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE "
            f"ON {table} FOR EACH STATEMENT EXECUTE FUNCTION prevent_m2_journal_mutation()"
        )

    # Program lifecycle columns. The server default labels every existing row as
    # the legacy 15-session lifecycle without rewriting any stored value.
    op.execute("""
        ALTER TABLE paper_shadow_challenger_programs
          ADD COLUMN lifecycle_version varchar(32) NOT NULL
            DEFAULT 'prospective-shadow-v1',
          ADD COLUMN admission_sessions integer,
          ADD COLUMN maturation_sessions integer,
          ADD COLUMN terminal_session_index integer,
          ADD COLUMN descriptive_read_indexes jsonb,
          ADD COLUMN frozen_calendar_hash varchar(64),
          ADD COLUMN generation_id uuid
            REFERENCES paper_shadow_generation_manifests(generation_id) ON DELETE RESTRICT,
          ADD COLUMN cohort_label varchar(8),
          ALTER COLUMN hypothesis_id DROP NOT NULL,
          ALTER COLUMN source_trial_id DROP NOT NULL
    """)
    op.execute(f"""
        ALTER TABLE paper_shadow_challenger_programs
          ADD CONSTRAINT ck_shadow_program_lifecycle CHECK (
            (lifecycle_version = 'prospective-shadow-v1'
             AND hypothesis_id IS NOT NULL AND source_trial_id IS NOT NULL
             AND admission_sessions IS NULL AND maturation_sessions IS NULL
             AND terminal_session_index IS NULL
             AND (descriptive_read_indexes IS NULL
                  OR jsonb_typeof(descriptive_read_indexes) = 'null')
             AND frozen_calendar_hash IS NULL AND generation_id IS NULL
             AND cohort_label IS NULL)
            OR
            (lifecycle_version = 'shadow-generation-v2'
             AND hypothesis_id IS NULL AND source_trial_id IS NULL
             AND admission_sessions = 1008 AND maturation_sessions = 62
             AND terminal_session_index = 1070
             AND descriptive_read_indexes = '[126, 252, 504, 756]'::jsonb
             AND frozen_calendar_hash {_DIGEST}
             AND frozen_calendar_hash = market_calendar_hash
             AND generation_id IS NOT NULL
             AND cohort_label IN ('B0', 'V1', 'V2', 'V3')
             AND initial_equity = 100000 AND initial_cash = 100000
             AND initial_buying_power = 100000)
          ),
          ADD CONSTRAINT uq_shadow_program_generation_cohort
            UNIQUE (generation_id, cohort_label)
    """)


def downgrade() -> None:
    # Reversible only while no generation exists: registered generations and
    # their reads are evidence and are never dropped by a rollback.
    op.execute("""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM paper_shadow_generation_manifests)
             OR EXISTS (SELECT 1 FROM paper_shadow_generation_reads)
             OR EXISTS (SELECT 1 FROM paper_shadow_challenger_programs
                        WHERE lifecycle_version <> 'prospective-shadow-v1') THEN
            RAISE EXCEPTION '0044 downgrade refused: Shadow generation evidence exists';
          END IF;
        END
        $$
    """)
    op.execute("""
        ALTER TABLE paper_shadow_challenger_programs
          DROP CONSTRAINT uq_shadow_program_generation_cohort,
          DROP CONSTRAINT ck_shadow_program_lifecycle,
          DROP COLUMN cohort_label,
          DROP COLUMN generation_id,
          DROP COLUMN frozen_calendar_hash,
          DROP COLUMN descriptive_read_indexes,
          DROP COLUMN terminal_session_index,
          DROP COLUMN maturation_sessions,
          DROP COLUMN admission_sessions,
          DROP COLUMN lifecycle_version,
          ALTER COLUMN hypothesis_id SET NOT NULL,
          ALTER COLUMN source_trial_id SET NOT NULL
    """)
    for table in reversed(_NEW_TABLES):
        op.execute(f"DROP TABLE {table}")
