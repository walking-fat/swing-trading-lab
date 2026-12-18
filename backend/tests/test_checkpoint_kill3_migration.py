"""0052 (Kill 3, K3-10): the kill record widened for DOCS19_KILL_3, rule-scoped checks.

The PostgreSQL tests run the 0051 and 0052 migration functions inside one rolled-back
transaction, in a disposable schema that shadows ``public``: Kill 2 rows are written
under 0051, the table is upgraded to 0052 and the rows still validate; Kill 3 rows
are accepted and rejected by the new checks; the downgrade refuses while a Kill 3
row exists and otherwise restores the 0051 checks exactly. Nothing is committed.
"""

from __future__ import annotations

import io
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import DBAPIError

from swing_trading_assistant.readiness import ALEMBIC_HEAD

REVISION = "0052_checkpoint_kill3_record"
PREVIOUS = "0051_checkpoint_kill_record"
TABLE = "paper_checkpoint_kill_assessments"
NOW = datetime(2055, 3, 1, 15, tzinfo=UTC)
PLAN, VERSION, ACTIVATION = uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=3)


def _offline(args: str, *, downgrade: bool = False) -> str:
    output = io.StringIO()
    config = Config("alembic.ini", output_buffer=output)
    if downgrade:
        command.downgrade(config, args, sql=True)
    else:
        command.upgrade(config, args, sql=True)
    return output.getvalue()


def _module(revision: str) -> Any:
    return ScriptDirectory.from_config(Config("alembic.ini")).get_revision(revision).module


def test_0052_follows_0051_and_precedes_the_readiness_head() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    # W-47 Part B's 0053_evaluation_only_evidence follows 0052 and is now the head.
    chain = [revision.revision for revision in script.iterate_revisions(ALEMBIC_HEAD, PREVIOUS)]
    assert REVISION in chain
    assert script.get_current_head() == ALEMBIC_HEAD
    assert len(REVISION) <= 32


def test_0052_changes_only_the_kill_record_checks_and_touches_no_row() -> None:
    sql = _offline(f"{PREVIOUS}:{REVISION}")
    for fragment in (
        f"ALTER TABLE {TABLE} DROP CONSTRAINT {TABLE}_rule_check",
        f"ALTER TABLE {TABLE} DROP CONSTRAINT {TABLE}_policy_version_check",
        f"ALTER TABLE {TABLE} DROP CONSTRAINT {TABLE}_kind_check",
        "rule IN ('DOCS19_KILL_2', 'DOCS19_KILL_3')",
        "(rule = 'DOCS19_KILL_2' AND (policy_version = 'cp1-4-kill2-v1')) "
        "OR (rule = 'DOCS19_KILL_3' AND (policy_version = 'k3-kill3-v1'))",
        "(rule = 'DOCS19_KILL_2' AND (kind <> 'BREACH' OR average_r < -0.10)) "
        "OR (rule = 'DOCS19_KILL_3' AND (kind <> 'BREACH' OR average_r <= 0))",
        "(rule = 'DOCS19_KILL_2' AND (kind <> 'BREACH' OR triggering_trade_count >= 100)) "
        "OR (rule = 'DOCS19_KILL_3' AND (kind <> 'BREACH' OR triggering_trade_count >= 150))",
        "kind NOT IN ('READING_150', 'READING_150_UNKNOWN') OR triggering_trade_count = 150",
        "'READING_150', 'READING_150_UNKNOWN'",
    ):
        assert fragment in sql, fragment
    for forbidden in ("UPDATE paper", "DELETE FROM", "INSERT INTO", "DROP TABLE",
                      "ux_paper_checkpoint_kill_assessments_one_breach",
                      "ck_kill_resolves", "ck_kill_finding", "TRIGGER"):
        assert forbidden not in sql, forbidden
    downgrade = _offline(f"{REVISION}:{PREVIOUS}", downgrade=True)
    assert "0052 downgrade refused: Kill 3 record evidence exists" in downgrade
    assert "ADD CONSTRAINT paper_checkpoint_kill_assessments_rule_check CHECK " \
           "(rule = 'DOCS19_KILL_2')" in downgrade


def test_0052_keeps_every_kill2_check_inside_its_kill2_branch() -> None:
    migration = _module(REVISION)
    for name, kill2 in migration.CHECKS_0051.items():
        if name.endswith("_rule_check"):
            continue
        new_name = {f"{TABLE}_policy_version_check": "ck_kill_policy_version",
                    f"{TABLE}_kind_check": "ck_kill_kind"}.get(name, name)
        assert f"(rule = 'DOCS19_KILL_2' AND ({kill2}))" in migration.CHECKS_0052[new_name]


# --- PostgreSQL ------------------------------------------------------------------------

postgres = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)


@postgres
def test_0052_downgrade_upgrade_round_trip_while_empty() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    config = Config("alembic.ini")

    def state() -> tuple[str, set[str]]:
        with engine.connect() as connection:
            version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
            names = set(connection.execute(text(
                "SELECT conname FROM pg_constraint WHERE conrelid = "
                f"'public.{TABLE}'::regclass AND contype = 'c'")).scalars())
        return str(version), names

    try:
        version, names = state()
        assert version == ALEMBIC_HEAD and "ck_kill_rule" in names
        command.downgrade(config, PREVIOUS)
        version, names = state()
        assert version == PREVIOUS and f"{TABLE}_rule_check" in names
        assert "ck_kill_rule" not in names
        command.upgrade(config, "head")
        assert state()[0] == ALEMBIC_HEAD
    finally:
        command.upgrade(config, "head")
        engine.dispose()


@contextmanager
def _disposable_0051() -> Iterator[tuple[Connection, Operations]]:
    """A 0051 kill table in a disposable schema, inside one transaction rolled back."""
    schema = f"k3_migration_{uuid.uuid4().hex}"
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as outer:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}", public'))
            for table, row_id in (("trade_plans", PLAN), ("strategy_versions", VERSION),
                                  ("paper_strategy_activation_events", ACTIVATION)):
                connection.execute(text(f"CREATE TABLE {table} (id uuid PRIMARY KEY)"))
                connection.execute(text(f"INSERT INTO {table} VALUES (:id)"), {"id": row_id})
            operations = Operations(MigrationContext.configure(connection))
            with Operations.context(operations.migration_context):
                _module(PREVIOUS).upgrade()
            assert connection.execute(text(
                f"SELECT to_regclass('\"{schema}\".{TABLE}') IS NOT NULL")).scalar()
            yield connection, operations
            outer.rollback()
    finally:
        engine.dispose()


def _insert(connection: Connection, *, rule: str, kind: str, count: int, status: str,
            average: Decimal | None = None, policy: str | None = None,
            resolves: uuid.UUID | None = None, finding: str | None = None) -> uuid.UUID:
    record_id = uuid.uuid4()
    connection.execute(text(
        f"""
        INSERT INTO {TABLE}
          (id, rule, policy_version, kind, triggering_trade_count, triggering_plan_id,
           triggering_closed_at, triggering_strategy_version_id, detected_at, evidence_hash,
           cumulative_r, average_r, status, unknown_reasons, resolves_id, finding,
           strategy_version_id, strategy_version, parameter_hash, activation_event_id,
           idempotency_key)
        VALUES
          (:id, :rule, :policy, :kind, :count, :plan, :now, :version, :now, :hash,
           :cumulative, :average, :status, CAST('[]' AS jsonb), :resolves,
           CAST(:finding AS jsonb), :version, 'v', :hash, :activation, :key)
        """),
        {"id": record_id, "rule": rule, "kind": kind, "count": count, "status": status,
         "policy": policy or {"DOCS19_KILL_2": "cp1-4-kill2-v1",
                              "DOCS19_KILL_3": "k3-kill3-v1"}.get(rule, "x"),
         "plan": PLAN, "version": VERSION, "activation": ACTIVATION, "now": NOW,
         "hash": "a" * 64, "average": average,
         "cumulative": None if average is None else average * count,
         "resolves": resolves, "finding": finding, "key": str(record_id)})
    return record_id


def _rejected(connection: Connection, **values: Any) -> None:
    with pytest.raises(DBAPIError), connection.begin_nested():
        _insert(connection, **values)


def _kill2_rows(connection: Connection) -> list[dict[str, Any]]:
    """One Kill 2 row of every kind, written under 0051."""
    K2 = "DOCS19_KILL_2"
    _insert(connection, rule=K2, kind="READING_100", count=100, status="PASS",
            average=Decimal("-0.1"))
    _insert(connection, rule=K2, kind="READING_100_UNKNOWN", count=100, status="UNKNOWN")
    incident = _insert(connection, rule=K2, kind="GAP_OPENED", count=50, status="UNKNOWN")
    _insert(connection, rule=K2, kind="GAP_RESOLVED", count=101, status="PASS",
            average=Decimal("0.1"), resolves=incident)
    breach = _insert(connection, rule=K2, kind="BREACH", count=103, status="BREACH",
                     average=Decimal("-0.100000000001"))
    _insert(connection, rule=K2, kind="RECONCILIATION_FINDING", count=103, status="BREACH",
            resolves=breach, finding='{"stored_rows_unchanged": true}')
    return _rows(connection)


def _rows(connection: Connection) -> list[dict[str, Any]]:
    return [dict(row) for row in connection.execute(text(
        f"SELECT * FROM {TABLE} ORDER BY kind, id")).mappings()]


def _checks(connection: Connection) -> dict[str, str]:
    return {str(row["conname"]): str(row["definition"]) for row in connection.execute(text(
        "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
        f"WHERE conrelid = '{TABLE}'::regclass AND contype = 'c'")).mappings()}


@postgres
def test_0052_kill2_rows_written_under_0051_still_validate_after_the_upgrade() -> None:
    with _disposable_0051() as (connection, operations):
        before_checks = _checks(connection)
        kill2 = _kill2_rows(connection)
        assert len(kill2) == 6
        with Operations.context(operations.migration_context):
            _module(REVISION).upgrade()
        assert _rows(connection) == kill2  # no row read into or changed
        checks = _checks(connection)
        migration = _module(REVISION)
        assert set(checks) == (set(before_checks) - set(migration.CHECKS_0051)) | set(
            migration.CHECKS_0052)
        # The rule-neutral checks (ck_kill_resolves, ck_kill_finding and the column
        # checks on status, count, hash and unknown_reasons) are untouched.
        untouched = set(before_checks) - set(migration.CHECKS_0051)
        assert {"ck_kill_resolves", "ck_kill_finding",
                f"{TABLE}_status_check"} <= untouched
        for name in untouched:
            assert checks[name] == before_checks[name]
        # Every check is validated against the existing Kill 2 rows (none NOT VALID).
        assert connection.execute(text(
            "SELECT bool_and(convalidated) FROM pg_constraint "
            f"WHERE conrelid = '{TABLE}'::regclass AND contype = 'c'")).scalar() is True
        # Kill 2's own checks are unchanged in force.
        K2 = "DOCS19_KILL_2"
        _rejected(connection, rule=K2, kind="BREACH", count=103, status="BREACH",
                  average=Decimal("-0.1"))  # equality never triggers Kill 2
        _rejected(connection, rule=K2, kind="READING_100", count=101, status="PASS",
                  average=Decimal("0.1"))
        _rejected(connection, rule=K2, kind="READING_150", count=150, status="PASS",
                  average=Decimal("0.1"))  # Kill 3's kinds are not Kill 2's
        _rejected(connection, rule=K2, kind="READING_100", count=100, status="PASS",
                  average=Decimal("0.1"), policy="k3-kill3-v1")
        _rejected(connection, rule="DOCS19_KILL_4", kind="BREACH", count=200,
                  status="BREACH", average=Decimal("-1"))


@postgres
def test_0052_admits_kill3_rows_by_its_own_checks_and_one_breach_per_rule() -> None:
    with _disposable_0051() as (connection, operations):
        _kill2_rows(connection)
        with Operations.context(operations.migration_context):
            _module(REVISION).upgrade()
        K3 = "DOCS19_KILL_3"
        _insert(connection, rule=K3, kind="READING_150", count=150, status="BREACH",
                average=Decimal("0"))
        _insert(connection, rule=K3, kind="READING_150_UNKNOWN", count=150, status="UNKNOWN")
        incident = _insert(connection, rule=K3, kind="GAP_OPENED", count=50, status="UNKNOWN")
        _insert(connection, rule=K3, kind="GAP_RESOLVED", count=151, status="PASS",
                average=Decimal("0.1"), resolves=incident)
        # K3-3: a breach at exactly zero is admitted (equality triggers).
        breach = _insert(connection, rule=K3, kind="BREACH", count=150, status="BREACH",
                         average=Decimal("0"))
        _insert(connection, rule=K3, kind="RECONCILIATION_FINDING", count=150,
                status="BREACH", resolves=breach, finding='{"stored_rows_unchanged": true}')
        for values in (
            {"kind": "BREACH", "count": 160, "status": "BREACH",
             "average": Decimal("0.000000000001")},  # above zero
            {"kind": "BREACH", "count": 149, "status": "BREACH", "average": Decimal("-1")},
            {"kind": "BREACH", "count": 160, "status": "PASS", "average": Decimal("-1")},
            {"kind": "BREACH", "count": 160, "status": "BREACH", "average": None},
            {"kind": "READING_150", "count": 151, "status": "PASS", "average": Decimal("1")},
            {"kind": "READING_150", "count": 150, "status": "UNKNOWN", "average": None},
            {"kind": "READING_150", "count": 150, "status": "PASS", "average": None},
            {"kind": "READING_100", "count": 100, "status": "PASS", "average": Decimal("1")},
            {"kind": "READING_100_UNKNOWN", "count": 100, "status": "UNKNOWN"},
            {"kind": "READING_150", "count": 150, "status": "PASS", "average": Decimal("1"),
             "policy": "cp1-4-kill2-v1"},
        ):
            _rejected(connection, rule=K3, **values)
        # The per-rule unique index: a second Kill 3 breach is refused, while the Kill 2
        # breach and the Kill 3 breach stand side by side.
        _rejected(connection, rule=K3, kind="BREACH", count=170, status="BREACH",
                  average=Decimal("-1"))
        assert connection.execute(text(
            f"SELECT array_agg(rule ORDER BY rule) FROM {TABLE} WHERE kind = 'BREACH'"
        )).scalar() == ["DOCS19_KILL_2", "DOCS19_KILL_3"]


@postgres
def test_0052_downgrade_refuses_kill3_evidence_and_otherwise_restores_0051() -> None:
    with _disposable_0051() as (connection, operations):
        checks_0051 = _checks(connection)
        kill2 = _kill2_rows(connection)
        with Operations.context(operations.migration_context):
            _module(REVISION).upgrade()
        with connection.begin_nested() as kill3:
            _insert(connection, rule="DOCS19_KILL_3", kind="READING_150", count=150,
                    status="PASS", average=Decimal("0.1"))
            with pytest.raises(DBAPIError, match="0052 downgrade refused"), \
                    connection.begin_nested(), \
                    Operations.context(operations.migration_context):
                _module(REVISION).downgrade()
            kill3.rollback()
        with Operations.context(operations.migration_context):
            _module(REVISION).downgrade()
        assert _checks(connection) == checks_0051  # the 0051 checks, exactly
        assert _rows(connection) == kill2
