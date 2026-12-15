"""W-47 Part A: the CP1-4 Kill 2 record (append-only).

``paper_checkpoint_kill_assessments`` holds the Kill 2 evidence the governor writes
(docs/reviews/2026-12-14-w47-kill-record-design.md, A3): the resolved 100-trade
reading, any UNKNOWN 100-trade reading (one per distinct evidence), gap incidents
and their resolution, reconciliation findings, and at most one first-breach record
(partial unique index). UPDATE, DELETE and TRUNCATE are refused by the
``prevent_m2_journal_mutation`` triggers, so a later profitable trade can never
erase a breach.

Only a table, its indexes and triggers are added; no existing row is read or
changed. The downgrade drops the empty table and refuses while any row exists
(Kill 2 evidence is never dropped by a rollback).
Chain: 0050_wide_paper_universe -> 0051_checkpoint_kill_record.
"""

from alembic import op

revision = "0051_checkpoint_kill_record"
down_revision = "0050_wide_paper_universe"
branch_labels = None
depends_on = None

_TABLE = "paper_checkpoint_kill_assessments"
_KINDS = ("'READING_100', 'READING_100_UNKNOWN', 'BREACH', 'GAP_OPENED', "
          "'GAP_RESOLVED', 'RECONCILIATION_FINDING'")


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE {_TABLE} (
          id uuid PRIMARY KEY,
          rule text NOT NULL CHECK (rule = 'DOCS19_KILL_2'),
          policy_version text NOT NULL CHECK (policy_version = 'cp1-4-kill2-v1'),
          kind text NOT NULL CHECK (kind IN ({_KINDS})),
          triggering_trade_count integer NOT NULL CHECK (triggering_trade_count >= 1),
          triggering_plan_id uuid NOT NULL REFERENCES trade_plans(id),
          triggering_closed_at timestamptz NOT NULL,
          triggering_strategy_version_id uuid NOT NULL REFERENCES strategy_versions(id),
          detected_at timestamptz NOT NULL,
          evidence_hash text NOT NULL CHECK (evidence_hash ~ '^[0-9a-f]{{64}}$'),
          cumulative_r numeric,
          average_r numeric,
          status text NOT NULL CHECK (status IN ('PASS', 'BREACH', 'UNKNOWN')),
          unknown_reasons jsonb NOT NULL CHECK (jsonb_typeof(unknown_reasons) = 'array'),
          resolves_id uuid REFERENCES {_TABLE}(id),
          finding jsonb,
          strategy_version_id uuid NOT NULL REFERENCES strategy_versions(id),
          strategy_version text NOT NULL,
          parameter_hash text NOT NULL,
          activation_event_id uuid NOT NULL REFERENCES paper_strategy_activation_events(id),
          idempotency_key text NOT NULL UNIQUE,
          CONSTRAINT ck_kill_reading_count CHECK (
            kind NOT IN ('READING_100', 'READING_100_UNKNOWN') OR triggering_trade_count = 100),
          CONSTRAINT ck_kill_breach_count CHECK (
            kind <> 'BREACH' OR triggering_trade_count >= 100),
          CONSTRAINT ck_kill_resolved_values CHECK (
            kind NOT IN ('READING_100', 'BREACH')
            OR (cumulative_r IS NOT NULL AND average_r IS NOT NULL)),
          CONSTRAINT ck_kill_breach_average CHECK (kind <> 'BREACH' OR average_r < -0.10),
          CONSTRAINT ck_kill_status_by_kind CHECK (
            (kind = 'READING_100' AND status IN ('PASS', 'BREACH'))
            OR (kind IN ('READING_100_UNKNOWN', 'GAP_OPENED') AND status = 'UNKNOWN')
            OR (kind = 'BREACH' AND status = 'BREACH')
            OR kind IN ('GAP_RESOLVED', 'RECONCILIATION_FINDING')),
          CONSTRAINT ck_kill_resolves CHECK (
            (kind IN ('GAP_RESOLVED', 'RECONCILIATION_FINDING')) = (resolves_id IS NOT NULL)),
          CONSTRAINT ck_kill_finding CHECK (
            (kind = 'RECONCILIATION_FINDING') = (finding IS NOT NULL))
        )
    """)
    op.execute(
        f"CREATE UNIQUE INDEX ux_{_TABLE}_one_breach ON {_TABLE} (rule) WHERE kind = 'BREACH'"
    )
    op.execute(f"CREATE INDEX ix_{_TABLE}_rule_detected ON {_TABLE} (rule, detected_at)")
    for suffix, operation, scope in (
        ("append_only", "UPDATE OR DELETE", "ROW"),
        ("no_truncate", "TRUNCATE", "STATEMENT"),
    ):
        op.execute(
            f"CREATE TRIGGER {_TABLE}_{suffix} BEFORE {operation} ON {_TABLE} "
            f"FOR EACH {scope} EXECUTE FUNCTION prevent_m2_journal_mutation()"
        )


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM {_TABLE}) THEN
            RAISE EXCEPTION '0051 downgrade refused: Kill 2 record evidence exists';
          END IF;
        END
        $$
    """)
    op.execute(f"DROP TABLE {_TABLE}")
