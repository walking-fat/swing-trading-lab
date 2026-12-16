"""Kill 3 (docs/reviews/2026-12-15-kill3-procedure.md, K3-10): widen the kill record.

``paper_checkpoint_kill_assessments`` (0051) holds the Kill 2 record only: its rule,
policy and kind checks and its count, average and status checks are Kill-2-shaped.
Kill 3 records go in the same append-only table, so there is one kill audit trail:

* ``rule`` admits ``DOCS19_KILL_3`` and ``policy_version`` is checked per rule
  (``cp1-4-kill2-v1`` for Kill 2, ``k3-kill3-v1`` for Kill 3);
* the kinds gain ``READING_150`` and ``READING_150_UNKNOWN``, Kill 3's own reading
  kinds; each rule may use only its own reading kinds;
* every count, value and status check becomes rule-scoped as
  ``(rule = 'DOCS19_KILL_2' AND <the 0051 check, unchanged>) OR (rule = 'DOCS19_KILL_3'
  AND <the Kill 3 check>)``: a Kill 3 reading has count 150, a Kill 3 breach count at
  least 150 and average R less than or equal to zero (equality triggers, K3-3).

No Kill 2 check is loosened, and ``ck_kill_resolves``, ``ck_kill_finding``, the
per-rule one-breach index (it already allows one breach for each rule), the indexes
and the append-only triggers are unchanged. No row is read or written: adding the
constraints validates every existing Kill 2 row. The downgrade restores the 0051
checks exactly and refuses while any Kill 3 row exists (Kill 3 evidence is never
dropped by a rollback). Chain: 0051_checkpoint_kill_record -> 0052_checkpoint_kill3_record.
"""

from alembic import op

revision = "0052_checkpoint_kill3_record"
down_revision = "0051_checkpoint_kill_record"
branch_labels = None
depends_on = None

_TABLE = "paper_checkpoint_kill_assessments"
_K2 = "rule = 'DOCS19_KILL_2'"
_K3 = "rule = 'DOCS19_KILL_3'"
_SHARED_KINDS = "'BREACH', 'GAP_OPENED', 'GAP_RESOLVED', 'RECONCILIATION_FINDING'"
_KINDS_0051 = ("'READING_100', 'READING_100_UNKNOWN', 'BREACH', 'GAP_OPENED', "
               "'GAP_RESOLVED', 'RECONCILIATION_FINDING'")

# The 0051 checks, verbatim: dropped by the upgrade, restored by the downgrade.
# The three column checks were declared inline, so PostgreSQL named them.
CHECKS_0051 = {
    f"{_TABLE}_rule_check": "rule = 'DOCS19_KILL_2'",
    f"{_TABLE}_policy_version_check": "policy_version = 'cp1-4-kill2-v1'",
    f"{_TABLE}_kind_check": f"kind IN ({_KINDS_0051})",
    "ck_kill_reading_count": (
        "kind NOT IN ('READING_100', 'READING_100_UNKNOWN') OR triggering_trade_count = 100"),
    "ck_kill_breach_count": "kind <> 'BREACH' OR triggering_trade_count >= 100",
    "ck_kill_resolved_values": (
        "kind NOT IN ('READING_100', 'BREACH') "
        "OR (cumulative_r IS NOT NULL AND average_r IS NOT NULL)"),
    "ck_kill_breach_average": "kind <> 'BREACH' OR average_r < -0.10",
    "ck_kill_status_by_kind": (
        "(kind = 'READING_100' AND status IN ('PASS', 'BREACH')) "
        "OR (kind IN ('READING_100_UNKNOWN', 'GAP_OPENED') AND status = 'UNKNOWN') "
        "OR (kind = 'BREACH' AND status = 'BREACH') "
        "OR kind IN ('GAP_RESOLVED', 'RECONCILIATION_FINDING')"),
}

# Kill 3's own versions of the Kill-2-shaped checks (K3-10).
_KILL3 = {
    "kind": f"kind IN ('READING_150', 'READING_150_UNKNOWN', {_SHARED_KINDS})",
    "policy_version": "policy_version = 'k3-kill3-v1'",
    "ck_kill_reading_count": (
        "kind NOT IN ('READING_150', 'READING_150_UNKNOWN') OR triggering_trade_count = 150"),
    "ck_kill_breach_count": "kind <> 'BREACH' OR triggering_trade_count >= 150",
    "ck_kill_resolved_values": (
        "kind NOT IN ('READING_150', 'BREACH') "
        "OR (cumulative_r IS NOT NULL AND average_r IS NOT NULL)"),
    "ck_kill_breach_average": "kind <> 'BREACH' OR average_r <= 0",
    "ck_kill_status_by_kind": (
        "(kind = 'READING_150' AND status IN ('PASS', 'BREACH')) "
        "OR (kind IN ('READING_150_UNKNOWN', 'GAP_OPENED') AND status = 'UNKNOWN') "
        "OR (kind = 'BREACH' AND status = 'BREACH') "
        "OR kind IN ('GAP_RESOLVED', 'RECONCILIATION_FINDING')"),
}


def _scoped(kill2: str, kill3: str) -> str:
    return f"({_K2} AND ({kill2})) OR ({_K3} AND ({kill3}))"


# The 0052 checks. The column checks get explicit names; the 0051 kind check is kept
# inside the Kill 2 branch, so a Kill 2 row can never use a Kill 3 reading kind.
CHECKS_0052 = {
    "ck_kill_rule": "rule IN ('DOCS19_KILL_2', 'DOCS19_KILL_3')",
    "ck_kill_policy_version": _scoped(
        CHECKS_0051[f"{_TABLE}_policy_version_check"], _KILL3["policy_version"]),
    "ck_kill_kind": _scoped(CHECKS_0051[f"{_TABLE}_kind_check"], _KILL3["kind"]),
    **{
        name: _scoped(CHECKS_0051[name], _KILL3[name])
        for name in ("ck_kill_reading_count", "ck_kill_breach_count",
                     "ck_kill_resolved_values", "ck_kill_breach_average",
                     "ck_kill_status_by_kind")
    },
}


def upgrade() -> None:
    for name in CHECKS_0051:
        op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {name}")
    for name, check in CHECKS_0052.items():
        op.execute(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {name} CHECK ({check})")


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM {_TABLE} WHERE rule <> 'DOCS19_KILL_2') THEN
            RAISE EXCEPTION '0052 downgrade refused: Kill 3 record evidence exists';
          END IF;
        END
        $$
    """)
    for name in CHECKS_0052:
        op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {name}")
    for name, check in CHECKS_0051.items():
        op.execute(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {name} CHECK ({check})")
