"""W-47 Part B: nonexecuting evidence collection while FROZEN, paused or idle.

docs/reviews/2026-12-14-w47-kill-record-design.md B-5 as amended by section 18.7 and
section 19 (19.9.7 is the object list). Owner lines 2026-12-14 (Part B) and 2026-12-17
(19.7). Every new table is append-only under ``prevent_m2_journal_mutation`` except the
mutable evaluation-only cadence state (B-2 Q11), which mirrors ``planner_runtime_state``.

* ``strategy_evaluations.status`` admits ``ENTRY_AUTHORITY_DISABLED`` (Q9). The separate
  Shadow evaluation constraint of 0027 is not widened (no demonstrated use).
* ``evaluation_cut_markers``: one immutable reservation per full source identity (19.9.1:
  strategy_id, version, parameter_hash, code_hash, source_universe_policy_version) and
  signal session, holding the mode and the deployed revision; no release reference.
* ``universe_release_bindings``: the release reference, unique on the marker and on
  (release_table, release_id), written in the release's own transaction (19.9.2).
* ``paper_research_universe_evidence``: an evidence-only release (Q8 option a) with the five
  identity fields, the actual policy_version, the dated FROZEN activation row and
  ``entry_authority_state = 'DISABLED'``; its snapshot has no ``paper_authority`` key.
* ``evaluation_only_runtime_state``: the evaluation-only cadence, keyed by the five fields.
  ``planner_runtime_state`` keeps its four-field key and rows (19.3, 19.9.7).
* ``split_reference_lookups`` and ``split_reference_events`` (18.3), the dated split evidence.
* ``shadow_candidate_outcome_states`` (B-4, 18.5): one terminal row per evaluation and
  horizon, MATURED (with its outcome) or UNAVAILABLE (with a reason, no outcome).
* ``shadow_maturation_passes`` (18.2): one row per successful post-refresh maturation pass.

The ``shadow_candidate_outcomes`` horizons are not touched (that is CP1-3c). No existing row
is read or changed except by the status CHECK validation. The downgrade drops the Part B
objects and restores the 0002 status check, and refuses while any Part B row exists.
Chain: 0052_checkpoint_kill3_record -> 0053_evaluation_only_evidence.
"""

from alembic import op

revision = "0053_evaluation_only_evidence"
down_revision = "0052_checkpoint_kill3_record"
branch_labels = None
depends_on = None

_HEX64 = "'^[0-9a-f]{64}$'"
_HEX40 = "'^[0-9a-f]{40}$'"
_COMPLETE = "'paper-research-dynamic-100-v1', 'paper-research-dynamic-300-v1'"
_LEGACY = "'paper-research-dynamic-100-v1', 'paper-research-dynamic-100-v2'"
_WIDE = "'paper-research-dynamic-300-v1', 'paper-research-dynamic-300-v2'"
_REASONS = ("'SPLIT_IN_WINDOW', 'ADJUSTMENT_BASIS_UNVERIFIED', 'SPLIT_COVERAGE_FAILED', "
            "'SPLIT_COVERAGE_INCOMPLETE', 'MISSING_HORIZON_BAR'")
_IDENTITY = f"""
          strategy_id text NOT NULL CHECK (strategy_id <> ''),
          strategy_version text NOT NULL CHECK (strategy_version <> ''),
          parameter_hash text NOT NULL CHECK (parameter_hash ~ {_HEX64}),
          code_hash text NOT NULL CHECK (code_hash ~ {_HEX64}),
          source_universe_policy_version text NOT NULL
            CHECK (source_universe_policy_version IN ({_COMPLETE})),"""
_APPEND_ONLY = (
    "evaluation_cut_markers",
    "universe_release_bindings",
    "paper_research_universe_evidence",
    "split_reference_lookups",
    "split_reference_events",
    "shadow_candidate_outcome_states",
    "shadow_maturation_passes",
)


def upgrade() -> None:
    op.drop_constraint(
        "ck_strategy_evaluations_status", "strategy_evaluations", type_="check"
    )
    op.create_check_constraint(
        "ck_strategy_evaluations_status", "strategy_evaluations",
        "status IN ('ACCEPTED', 'REJECTED', 'CAPACITY_SKIPPED', 'QUARANTINED', "
        "'ENTRY_AUTHORITY_DISABLED')",
    )
    op.execute(f"""
        CREATE TABLE evaluation_cut_markers (
          id uuid PRIMARY KEY,{_IDENTITY}
          signal_session date NOT NULL,
          mode text NOT NULL CHECK (mode IN ('PUBLICATION', 'EVALUATION_ONLY')),
          deployed_revision text CHECK (deployed_revision ~ {_HEX40}),
          activation_event_id uuid REFERENCES paper_strategy_activation_events(id),
          reserved_at timestamptz NOT NULL,
          CONSTRAINT uq_evaluation_cut_marker_identity_session UNIQUE
            (strategy_id, strategy_version, parameter_hash, code_hash,
             source_universe_policy_version, signal_session),
          CONSTRAINT ck_evaluation_cut_marker_frozen_identity CHECK
            (mode = 'PUBLICATION' OR activation_event_id IS NOT NULL)
        )
    """)
    op.execute(f"""
        CREATE TABLE universe_release_bindings (
          id uuid PRIMARY KEY,
          marker_id uuid NOT NULL REFERENCES evaluation_cut_markers(id),
          release_table text NOT NULL
            CHECK (release_table IN ('paper_universe_releases',
                                     'paper_research_universe_evidence')),
          release_id uuid NOT NULL,
          signal_session date NOT NULL,
          policy_version text NOT NULL CHECK (policy_version IN ({_LEGACY}, {_WIDE})),
          decision_hash text NOT NULL CHECK (decision_hash ~ {_HEX64}),
          bound_at timestamptz NOT NULL,
          CONSTRAINT uq_universe_release_binding_marker UNIQUE (marker_id),
          CONSTRAINT uq_universe_release_binding_release UNIQUE (release_table, release_id)
        )
    """)
    op.execute(f"""
        CREATE TABLE paper_research_universe_evidence (
          id uuid PRIMARY KEY,
          policy_version text NOT NULL,
          signal_session date NOT NULL,
          base_universe_version text NOT NULL,
          target_size integer NOT NULL,
          core_count integer NOT NULL,
          dynamic_count integer NOT NULL,
          decision_hash text NOT NULL CHECK (decision_hash ~ {_HEX64}),
          selection_snapshot jsonb NOT NULL,
          complete boolean NOT NULL,
          operational_usable boolean NOT NULL,
          entry_authority_state text NOT NULL CHECK (entry_authority_state = 'DISABLED'),
          activation_event_id uuid NOT NULL
            REFERENCES paper_strategy_activation_events(id),{_IDENTITY}
          created_at timestamptz NOT NULL,
          CONSTRAINT ck_evidence_snapshot_disabled CHECK (
            selection_snapshot->>'entry_authority_state' = 'DISABLED'
            AND NOT (selection_snapshot ? 'paper_authority')),
          CONSTRAINT ck_evidence_policy_family CHECK (
            (source_universe_policy_version = 'paper-research-dynamic-100-v1'
             AND policy_version IN ({_LEGACY}))
            OR (source_universe_policy_version = 'paper-research-dynamic-300-v1'
                AND policy_version IN ({_WIDE}))),
          CONSTRAINT ck_evidence_policy_size CHECK ((
            (policy_version IN ({_LEGACY}) AND target_size = 100
             AND core_count BETWEEN 1 AND 100 AND dynamic_count BETWEEN 0 AND 99)
            OR (policy_version IN ({_WIDE}) AND target_size = 300
                AND core_count BETWEEN 1 AND 300 AND dynamic_count BETWEEN 0 AND 299)
          ) IS TRUE),
          CONSTRAINT ck_evidence_member_count CHECK (core_count + dynamic_count <= target_size),
          CONSTRAINT ck_evidence_coverage_policy CHECK ((
            (policy_version = 'paper-research-dynamic-100-v1' AND complete = true) OR
            (policy_version IN ('paper-research-dynamic-100-v2',
                                'paper-research-dynamic-300-v2')
             AND complete = false AND operational_usable = true
             AND selection_snapshot->>'selection_processing_complete' = 'true'
             AND selection_snapshot->>'nomination_coverage_complete' = 'false'
             AND jsonb_array_length(selection_snapshot->'unavailable_nominations') > 0) OR
            (policy_version = 'paper-research-dynamic-300-v1' AND complete = true
             AND operational_usable = true
             AND selection_snapshot->>'selection_processing_complete' = 'true'
             AND selection_snapshot->>'nomination_coverage_complete' = 'true'
             AND jsonb_array_length(selection_snapshot->'unavailable_nominations') = 0)
          ) IS TRUE)
        )
    """)
    op.execute(
        "CREATE INDEX ix_research_universe_evidence_session "
        "ON paper_research_universe_evidence (signal_session, strategy_id, strategy_version)"
    )
    op.execute(f"""
        CREATE TABLE evaluation_only_runtime_state (
          identity_key text PRIMARY KEY CHECK (identity_key ~ {_HEX64}),
          outcome text NOT NULL CHECK (outcome IN ('FAILURE', 'PROGRESS', 'SUCCESS')),
          updated_at timestamptz NOT NULL,
          retry_after timestamptz NOT NULL,
          signal_session date,
          CHECK (outcome <> 'SUCCESS' OR signal_session IS NOT NULL),
          CHECK (retry_after >= updated_at)
        )
    """)
    op.execute(f"""
        CREATE TABLE split_reference_lookups (
          id uuid PRIMARY KEY,
          symbol text NOT NULL,
          instrument_id uuid NOT NULL REFERENCES instruments(id),
          provider text NOT NULL CHECK (provider = 'massive'),
          endpoint text NOT NULL CHECK (endpoint = '/v3/reference/splits'),
          request_params_sha256 text NOT NULL CHECK (request_params_sha256 ~ {_HEX64}),
          retrieved_at timestamptz NOT NULL,
          page_count integer NOT NULL CHECK (page_count >= 0),
          record_count integer NOT NULL CHECK (record_count >= 0),
          all_pages_read boolean NOT NULL,
          empty_contract_established boolean NOT NULL,
          outcome text NOT NULL CHECK (outcome IN ('OK', 'FAILED')),
          coverage_scope text CHECK (coverage_scope = 'FULL_SYMBOL_HISTORY'),
          coverage_through date,
          raw_pages_sha256 text CHECK (raw_pages_sha256 ~ {_HEX64}),
          failure text,
          CONSTRAINT ck_split_lookup_scope CHECK (
            (coverage_scope IS NOT NULL) = (outcome = 'OK' AND all_pages_read
                                            AND empty_contract_established)),
          CONSTRAINT ck_split_lookup_through CHECK (
            (coverage_through IS NOT NULL) = (coverage_scope IS NOT NULL)),
          CONSTRAINT ck_split_lookup_failed CHECK (
            outcome = 'OK' OR (NOT all_pages_read AND coverage_scope IS NULL))
        )
    """)
    op.execute(
        "CREATE INDEX ix_split_reference_lookups_instrument "
        "ON split_reference_lookups (instrument_id, retrieved_at)"
    )
    op.execute(f"""
        CREATE TABLE split_reference_events (
          id uuid PRIMARY KEY,
          lookup_id uuid NOT NULL REFERENCES split_reference_lookups(id),
          execution_date date NOT NULL,
          split_from numeric NOT NULL CHECK (split_from > 0),
          split_to numeric NOT NULL CHECK (split_to > 0),
          raw_record_sha256 text NOT NULL CHECK (raw_record_sha256 ~ {_HEX64}),
          CONSTRAINT uq_split_reference_event UNIQUE (lookup_id, raw_record_sha256)
        )
    """)
    op.execute(f"""
        CREATE TABLE shadow_candidate_outcome_states (
          id uuid PRIMARY KEY,
          evaluation_id uuid NOT NULL REFERENCES strategy_evaluations(id),
          horizon_sessions smallint NOT NULL CHECK (horizon_sessions IN (1, 3, 5, 10)),
          outcome_id uuid REFERENCES shadow_candidate_outcomes(id),
          state text NOT NULL CHECK (state IN ('MATURED', 'UNAVAILABLE')),
          reason text CHECK (reason IN ({_REASONS})),
          adjustment_basis text,
          split_lookup_id uuid REFERENCES split_reference_lookups(id),
          split_lookup_verified boolean,
          split_coverage_scope text CHECK (split_coverage_scope = 'FULL_SYMBOL_HISTORY'),
          split_coverage_from date,
          split_coverage_through date,
          bars_first_stored_from date,
          bars_first_stored_through date,
          required_coverage_through date,
          adjustment_vintage_verified boolean,
          source_bar_hashes jsonb,
          signal_bar_lineage_hashes jsonb,
          close_revision_count integer CHECK (close_revision_count >= 0),
          evidence_cutoff timestamptz,
          deployed_revision_at_materialisation text
            CHECK (deployed_revision_at_materialisation ~ {_HEX40}),
          recorded_at timestamptz NOT NULL,
          CONSTRAINT uq_outcome_state_evaluation_horizon UNIQUE
            (evaluation_id, horizon_sessions),
          CONSTRAINT ck_outcome_state_shape CHECK (
            (state = 'MATURED' AND reason IS NULL AND outcome_id IS NOT NULL
             AND split_lookup_verified IS TRUE AND adjustment_vintage_verified IS TRUE)
            OR (state = 'UNAVAILABLE' AND reason IS NOT NULL AND outcome_id IS NULL)),
          CONSTRAINT ck_outcome_state_lineage CHECK (
            signal_bar_lineage_hashes IS NULL OR source_bar_hashes IS NULL
            OR signal_bar_lineage_hashes->>0 = source_bar_hashes->>0),
          CONSTRAINT ck_outcome_state_hash_arrays CHECK (
            (source_bar_hashes IS NULL OR jsonb_typeof(source_bar_hashes) = 'array')
            AND (signal_bar_lineage_hashes IS NULL
                 OR (jsonb_typeof(signal_bar_lineage_hashes) = 'array'
                     AND jsonb_array_length(signal_bar_lineage_hashes) >= 1)))
        )
    """)
    op.execute(f"""
        CREATE TABLE shadow_maturation_passes (
          id uuid PRIMARY KEY,
          refresh_started_at timestamptz NOT NULL,
          completed_session date NOT NULL,
          pass_kind text NOT NULL CHECK (pass_kind IN ('CUT_SECOND_PASS', 'UPKEEP')),
          criterion_id text NOT NULL
            CHECK (criterion_id = 'w47b-post-refresh-maturation-v1'),
          pass_clock_at timestamptz NOT NULL,
          completed_at timestamptz NOT NULL,
          deployed_revision text CHECK (deployed_revision ~ {_HEX40}),
          refresh_targets integer NOT NULL CHECK (refresh_targets >= 0),
          refresh_failed_targets integer NOT NULL
            CHECK (refresh_failed_targets BETWEEN 0 AND refresh_targets),
          outcomes_written integer NOT NULL CHECK (outcomes_written >= 0),
          states_written integer NOT NULL CHECK (states_written >= 0),
          CHECK (pass_clock_at >= refresh_started_at AND completed_at >= pass_clock_at)
        )
    """)
    op.execute(
        "CREATE INDEX ix_shadow_maturation_passes_session "
        "ON shadow_maturation_passes (completed_session, completed_at)"
    )
    for table in _APPEND_ONLY:
        for suffix, operation, scope in (
            ("append_only", "UPDATE OR DELETE", "ROW"),
            ("no_truncate", "TRUNCATE", "STATEMENT"),
        ):
            op.execute(
                f"CREATE TRIGGER {table}_{suffix} BEFORE {operation} ON {table} "
                f"FOR EACH {scope} EXECUTE FUNCTION prevent_m2_journal_mutation()"
            )


def downgrade() -> None:
    """Drop the Part B objects only while they hold no evidence (as 0051 does)."""
    checks = " OR ".join(
        f"EXISTS (SELECT 1 FROM {table})"
        for table in (*_APPEND_ONLY, "evaluation_only_runtime_state")
    )
    op.execute(f"""
        DO $$
        BEGIN
          IF {checks}
             OR EXISTS (SELECT 1 FROM strategy_evaluations
                        WHERE status = 'ENTRY_AUTHORITY_DISABLED') THEN
            RAISE EXCEPTION '0053 downgrade refused: W-47 Part B evidence exists';
          END IF;
        END $$
    """)
    for table in (
        "shadow_maturation_passes", "shadow_candidate_outcome_states",
        "split_reference_events", "split_reference_lookups",
        "evaluation_only_runtime_state", "universe_release_bindings",
        "paper_research_universe_evidence", "evaluation_cut_markers",
    ):
        op.execute(f"DROP TABLE {table}")
    op.drop_constraint(
        "ck_strategy_evaluations_status", "strategy_evaluations", type_="check"
    )
    op.create_check_constraint(
        "ck_strategy_evaluations_status", "strategy_evaluations",
        "status IN ('ACCEPTED', 'REJECTED', 'CAPACITY_SKIPPED', 'QUARANTINED')",
    )
