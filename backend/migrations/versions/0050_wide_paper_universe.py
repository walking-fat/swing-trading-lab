"""W-34: admit the wide (300-name) Paper universe policy and freeze plan origins.

- ``universe_discovery_runs.nomination_count`` and ``universe_nominations.
  liquidity_rank`` may reach 500 (the wide nomination limit); legacy runs keep
  at most 100 because the planner still passes 100 for legacy sessions.
- ``paper_universe_releases`` accepts ``paper-research-dynamic-300-v1`` (complete
  coverage, snapshot says so) and ``-300-v2`` (recorded PROFILE_UNAVAILABLE
  nominations) with target size 300; the 100 policy keeps exactly its former
  rules (target 100, at most 99 dynamic, its coverage rule).
- ``paper_plan_universe_origins``: each Champion plan's origin tier and universe
  release identity, frozen at publication (append-only, like
  ``paper_plan_sectors``).

No existing row is read, rewritten or deleted. The downgrade restores the
former constraints and drops the new table, and refuses while any wide row
exists (wide evidence is never dropped by a rollback).
Chain: 0049_exit_events_closed_idx -> 0050_wide_paper_universe.
"""

from alembic import op

revision = "0050_wide_paper_universe"
down_revision = "0049_exit_events_closed_idx"
branch_labels = None
depends_on = None

_LEGACY = ("'paper-research-dynamic-100-v1'", "'paper-research-dynamic-100-v2'")
_WIDE = ("'paper-research-dynamic-300-v1'", "'paper-research-dynamic-300-v2'")
_TIERS = "'core', 'dynamic_1_46', 'dynamic_47_246'"

# Unnamed CHECKs from 0017 / 0024 / 0031 that fix the 100-name sizes, found by
# their definition (PostgreSQL generated their names).
_DROP_LEGACY_BOUNDS = """
    DO $$ DECLARE item record; BEGIN
      FOR item IN SELECT conrelid::regclass::text AS tbl, conname FROM pg_constraint
        WHERE contype = 'c' AND (
          (conrelid = 'universe_discovery_runs'::regclass
           AND pg_get_constraintdef(oid) LIKE '%nomination_count <= 100%')
          OR (conrelid = 'universe_nominations'::regclass
              AND pg_get_constraintdef(oid) LIKE '%liquidity_rank <= 100%')
          OR (conrelid = 'paper_universe_releases'::regclass
              AND (pg_get_constraintdef(oid) LIKE '%(target_size = 100)%'
                   OR pg_get_constraintdef(oid) LIKE '%core_count <= 100%'
                   OR pg_get_constraintdef(oid) LIKE '%dynamic_count <= 99%'))
        )
      LOOP EXECUTE format('ALTER TABLE %I DROP CONSTRAINT %I', item.tbl, item.conname);
      END LOOP;
    END $$
"""


def upgrade() -> None:
    op.execute(_DROP_LEGACY_BOUNDS)
    op.drop_constraint(
        "paper_universe_coverage_policy", "paper_universe_releases", type_="check"
    )
    op.create_check_constraint(
        "ck_universe_discovery_nomination_bound", "universe_discovery_runs",
        "nomination_count BETWEEN 0 AND 500",
    )
    op.create_check_constraint(
        "ck_universe_nomination_rank_bound", "universe_nominations",
        "liquidity_rank BETWEEN 1 AND 500",
    )
    op.create_check_constraint(
        "ck_paper_universe_policy_size", "paper_universe_releases",
        f"((policy_version IN ({', '.join(_LEGACY)}) AND target_size = 100 "
        "AND core_count BETWEEN 1 AND 100 AND dynamic_count BETWEEN 0 AND 99) OR "
        f"(policy_version IN ({', '.join(_WIDE)}) AND target_size = 300 "
        "AND core_count BETWEEN 1 AND 300 AND dynamic_count BETWEEN 0 AND 299)) IS TRUE",
    )
    # The 0031 coverage rule, unchanged for the 100 policy, extended to the wide one.
    op.create_check_constraint(
        "paper_universe_coverage_policy", "paper_universe_releases",
        "((policy_version = 'paper-research-dynamic-100-v1' AND complete = true) OR "
        "(policy_version = 'paper-research-dynamic-100-v2' AND complete = false "
        "AND operational_usable = true "
        "AND selection_snapshot->>'selection_processing_complete' = 'true' "
        "AND selection_snapshot->>'nomination_coverage_complete' = 'false' "
        "AND jsonb_array_length(selection_snapshot->'unavailable_nominations') > 0) OR "
        "(policy_version = 'paper-research-dynamic-300-v1' AND complete = true "
        "AND operational_usable = true "
        "AND selection_snapshot->>'selection_processing_complete' = 'true' "
        "AND selection_snapshot->>'nomination_coverage_complete' = 'true' "
        "AND jsonb_array_length(selection_snapshot->'unavailable_nominations') = 0) OR "
        "(policy_version = 'paper-research-dynamic-300-v2' AND complete = false "
        "AND operational_usable = true "
        "AND selection_snapshot->>'selection_processing_complete' = 'true' "
        "AND selection_snapshot->>'nomination_coverage_complete' = 'false' "
        "AND jsonb_array_length(selection_snapshot->'unavailable_nominations') > 0)) IS TRUE",
    )
    op.execute(f"""
        CREATE TABLE paper_plan_universe_origins (
          trade_plan_id uuid PRIMARY KEY REFERENCES trade_plans(id),
          symbol text NOT NULL,
          signal_session date NOT NULL,
          origin_tier text NOT NULL CHECK (origin_tier IN ({_TIERS})),
          tier_policy_version text NOT NULL
            CHECK (tier_policy_version = 'paper-origin-tier-v1'),
          universe_policy_version text NOT NULL
            CHECK (universe_policy_version IN ({', '.join(_WIDE)})),
          universe_decision_hash text NOT NULL
            CHECK (universe_decision_hash ~ '^[0-9a-f]{{64}}$'),
          recorded_at timestamptz NOT NULL
        )
    """)
    op.execute(
        "CREATE INDEX ix_paper_plan_universe_origins_session "
        "ON paper_plan_universe_origins (signal_session, origin_tier)"
    )
    for suffix, operation, scope in (
        ("append_only", "UPDATE OR DELETE", "ROW"),
        ("no_truncate", "TRUNCATE", "STATEMENT"),
    ):
        op.execute(
            f"CREATE TRIGGER paper_plan_universe_origins_{suffix} "
            f"BEFORE {operation} ON paper_plan_universe_origins FOR EACH {scope} "
            "EXECUTE FUNCTION prevent_m2_journal_mutation()"
        )


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM paper_plan_universe_origins)
             OR EXISTS (SELECT 1 FROM paper_universe_releases
                        WHERE policy_version IN ({', '.join(_WIDE)}))
             OR EXISTS (SELECT 1 FROM universe_nominations WHERE liquidity_rank > 100)
             OR EXISTS (SELECT 1 FROM universe_discovery_runs WHERE nomination_count > 100)
          THEN
            RAISE EXCEPTION '0050 downgrade refused: wide Paper universe evidence exists';
          END IF;
        END
        $$
    """)
    op.execute("DROP TABLE paper_plan_universe_origins")
    op.drop_constraint(
        "paper_universe_coverage_policy", "paper_universe_releases", type_="check"
    )
    op.drop_constraint("ck_paper_universe_policy_size", "paper_universe_releases", type_="check")
    op.drop_constraint("ck_universe_nomination_rank_bound", "universe_nominations", type_="check")
    op.drop_constraint(
        "ck_universe_discovery_nomination_bound", "universe_discovery_runs", type_="check"
    )
    # The former constraints, under PostgreSQL's generated names.
    op.create_check_constraint(
        "universe_discovery_runs_nomination_count_check", "universe_discovery_runs",
        "nomination_count BETWEEN 0 AND 100",
    )
    op.create_check_constraint(
        "universe_nominations_liquidity_rank_check", "universe_nominations",
        "liquidity_rank BETWEEN 1 AND 100",
    )
    op.create_check_constraint(
        "paper_universe_releases_target_size_check", "paper_universe_releases",
        "target_size = 100",
    )
    op.create_check_constraint(
        "paper_universe_releases_core_count_check", "paper_universe_releases",
        "core_count BETWEEN 1 AND 100",
    )
    op.create_check_constraint(
        "paper_universe_releases_dynamic_count_check", "paper_universe_releases",
        "dynamic_count BETWEEN 0 AND 99",
    )
    op.create_check_constraint(
        "paper_universe_coverage_policy", "paper_universe_releases",
        "((policy_version = 'paper-research-dynamic-100-v1' AND complete = true) OR "
        "(policy_version = 'paper-research-dynamic-100-v2' AND complete = false "
        "AND operational_usable = true "
        "AND selection_snapshot->>'selection_processing_complete' = 'true' "
        "AND selection_snapshot->>'nomination_coverage_complete' = 'false' "
        "AND jsonb_array_length(selection_snapshot->'unavailable_nominations') > 0)) IS TRUE",
    )
