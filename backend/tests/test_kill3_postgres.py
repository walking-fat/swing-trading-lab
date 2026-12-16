"""Kill 3 on PostgreSQL: the record, the one kill per version, and idle after the kill.

docs/reviews/2026-12-15-kill3-procedure.md section 4 item 3: fixtures mirroring k06
and k20-k31 of the W-47 design note A7 (k40 and k41 under a Kill 3 kill row are in
test_w47_kill_entries_postgres.py), plus Kill 2 first then Kill 3, Kill 3 first then
Kill 2, both in one assessment, a Kill 3 breach at exactly zero, and GPT's example
(Kill 3 breaches, Kill 2 never does, the average later recovers). Both scorecard
flags are asserted in each sequential fixture. Every test runs in the rolled-back
harness of test_w47_kill2_postgres.py (or a disposable schema), synthetic plans only.
"""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any

import pytest
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from test_w47_kill2_postgres import (
    HARD,
    RECIPIENT,
    T0,
    _count,
    _drop_equity,
    _kill_release,
    _latest,
    _no_guard_trip,
    _outbox,
    _pause,
    _Plans,
    _refusal,
    _render,
    _resume_not_before,
    _rows_with,
)

from swing_trading_assistant import scorecard
from swing_trading_assistant.notifier import PostgresNotificationRepository
from swing_trading_assistant.paper_worker_runtime import plan_contract_authority_is_valid
from swing_trading_assistant.persistence.paper_workflow import PostgresPaperExecutionJournal
from swing_trading_assistant.strategy import checkpoint_kill as ck
from swing_trading_assistant.strategy import promotion
from swing_trading_assistant.strategy.activation import (
    PaperStrategyAuthorityFrozen,
    PostgresPaperStrategyAuthority,
)
from swing_trading_assistant.strategy.promotion import (
    RESEARCH_VERSION,
    PostgresPaperStrategyGovernor,
    RuntimeAssessment,
    StrategyActivationCycleResult,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL",
)

D = Decimal
K2_RULE, K3_RULE = ck.KILL_RULE_2, ck.KILL_RULE_3
K2, K3 = ck.CHECKPOINT_KILL_2_REASON, ck.CHECKPOINT_KILL_3_REASON
IDLE = ck.CHAMPION_PAPER_IDLE_AFTER_KILL
BOTH = (K2, K3, IDLE)


def _records(connection: Connection, rule: str, kind: str | None = None) -> list[dict[str, Any]]:
    rows = connection.execute(text(
        "SELECT * FROM paper_checkpoint_kill_assessments WHERE rule = :rule "
        "AND (CAST(:kind AS text) IS NULL OR kind = :kind) ORDER BY detected_at, kind"),
        {"rule": rule, "kind": kind}).mappings().all()
    return [dict(row) for row in rows]


def _flags(connection: Connection, at: datetime) -> tuple[bool | None, bool | None]:
    """(Kill 2 flag, Kill 3 flag) of the scorecard at ``at``."""
    summary = scorecard.kill2_trade_summary(ck.session_runner(connection), at)
    flags = scorecard.safety_flags(None, (), summary)
    return flags.average_r_below_floor.triggered, flags.no_edge_after_many_trades.triggered


def _audits(connection: Connection, action: str) -> list[dict[str, Any]]:
    return [dict(row) for row in connection.execute(text(
        "SELECT entity_id, event_data FROM audit_events WHERE action = :action "
        "ORDER BY occurred_at, id"), {"action": action}).mappings()]


def _activations(connection: Connection) -> int:
    return _count(connection, "SELECT count(*) FROM paper_strategy_activation_events")


def _kill_rows(connection: Connection) -> int:
    return _count(connection, "SELECT count(*) FROM paper_strategy_activation_events "
                              "WHERE reason_codes @> CAST(:k2 AS jsonb) "
                              "OR reason_codes @> CAST(:k3 AS jsonb)",
                  k2=f'["{K2}"]', k3=f'["{K3}"]')


# --- k20, k25, k27: a Kill 3 breach while active ---------------------------------------


def test_k3_20_25_27_kill3_breach_while_active_kills_and_a_restart_stays_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        published = plans.plan(state="PUBLISHED_NO_SUBMISSION")
        plans.add([D("-0.05")] * 150)  # Kill 2 never breaches (-0.05 >= -0.10)
        exit_events = _count(connection, "SELECT count(*) FROM paper_exit_events")
        at = T0 + timedelta(days=2)
        result = governor.reconcile(now=at)
        assert (result.status, result.action, result.reason_codes) == (
            "COMPLETE", "FROZEN", ck.KILL3_CODES)
        latest = _latest(connection)
        assert latest["reason_codes"] == list(ck.KILL3_CODES)
        assert latest["paper_authority"] is False
        assert connection.execute(text("SELECT state FROM trade_plans WHERE id=:id"),
                                  {"id": published}).scalar_one() == "CANCELED"
        [breach] = _records(connection, K3_RULE, ck.KIND_BREACH)
        assert breach["policy_version"] == "k3-kill3-v1"
        assert breach["triggering_trade_count"] == 150
        assert breach["triggering_plan_id"] == plans.ids[149]
        assert breach["cumulative_r"] == D("-7.5") and breach["average_r"] == D("-0.05")
        assert breach["activation_event_id"] == active["activation_event_id"]
        assert breach["detected_at"] == at
        [reading] = _records(connection, K3_RULE, ck.KIND_READING_150)
        assert reading["status"] == "BREACH" and reading["triggering_trade_count"] == 150
        # Kill 2 keeps its own record: a PASS at 100 and no breach.
        assert [row["status"] for row in _records(connection, K2_RULE, ck.KIND_READING_100)] == [
            "PASS"]
        assert not _records(connection, K2_RULE, ck.KIND_BREACH)
        [audit] = _audits(connection, ck.KILL_RECORDED_AUDIT_ACTION)
        data = audit["event_data"]
        assert (data["rule"], data["breach_record_id"]) == (K3_RULE, str(breach["id"]))
        assert data["rules"] == [K3_RULE] and data["outstanding_entries_at_detection"][
            "count"] == 0
        # Every authority reader treats the Kill 3 code as the killed state (K3-8).
        assert not plan_contract_authority_is_valid({
            "authority_action": "EXPERIMENTAL",
            "authority_strategy_version_id": active["strategy_version_id"],
            "strategy_version_id": active["strategy_version_id"],
            "paper_authority": True, "live_authority": False,
            "published_at": T0 + timedelta(hours=1), "authority_occurred_at": T0,
            "current_authority_action": latest["action"],
            "current_paper_authority": latest["paper_authority"],
            "current_live_authority": False,
        })
        with pytest.raises(PaperStrategyAuthorityFrozen):
            PostgresPaperStrategyAuthority(factory).active_release()
        assert PostgresPaperExecutionJournal(factory).entry_authority_killed()
        assert _refusal(governor, at + timedelta(hours=1)) == (
            promotion.REACTIVATION_CHECKPOINT_KILL,)  # k27
        assert _count(connection, "SELECT count(*) FROM paper_exit_events") == exit_events
        # k25: a new process answers idle; nothing appended.
        events = _activations(connection)
        restarted = PostgresPaperStrategyGovernor(factory).reconcile(now=at + timedelta(days=30))
        assert (restarted.status, restarted.reason_codes) == ("DEFERRED", (IDLE,))
        assert _activations(connection) == events
        assert _flags(connection, at + timedelta(days=30)) == (False, True)


# --- k06: append-only, one breach per rule ---------------------------------------------


def test_k3_06_later_profits_do_not_erase_and_one_breach_per_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, _factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([D("-0.05")] * 150)
        governor.reconcile(now=T0 + timedelta(days=2))
        [before] = _records(connection, K3_RULE, ck.KIND_BREACH)
        plans.add([D("5")] * 10)
        governor.reconcile(now=T0 + timedelta(days=3))
        assert _records(connection, K3_RULE, ck.KIND_BREACH) == [before]
        assert _flags(connection, T0 + timedelta(days=3)) == (False, True)
        for statement in ("UPDATE paper_checkpoint_kill_assessments SET status='PASS'",
                          "DELETE FROM paper_checkpoint_kill_assessments"):
            with pytest.raises(DBAPIError), connection.begin_nested():
                connection.execute(text(statement))
        with pytest.raises(DBAPIError), connection.begin_nested():
            connection.execute(text(
                "INSERT INTO paper_checkpoint_kill_assessments SELECT (copied).* FROM ("
                "SELECT jsonb_populate_record(NULL::paper_checkpoint_kill_assessments, "
                "to_jsonb(k) || jsonb_build_object('id', gen_random_uuid(), "
                "'idempotency_key', 'second-kill3-breach')) AS copied "
                "FROM paper_checkpoint_kill_assessments k "
                "WHERE kind='BREACH' AND rule='DOCS19_KILL_3') s"))
        assert len(_records(connection, K3_RULE, ck.KIND_BREACH)) == 1


# --- k21, k22, k23: precedence over a W-36 B pause -------------------------------------


def test_k3_21_23_kill3_breach_during_a_pause_blocks_the_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        _pause(connection, governor, plans)  # 30 closes at -0.3: cumulative -9
        resume_at = _resume_not_before(connection) + timedelta(minutes=1)
        plans.next_close = datetime(2055, 2, 3, 15, tzinfo=UTC)
        # -9 + 0.05 * 120 = -3 at 150; Kill 2's mean stays above -0.10 from 100 on.
        plans.add([D("0.05")] * 120)
        killed = governor.reconcile(now=datetime(2055, 2, 4, 19, tzinfo=UTC))
        assert (killed.status, killed.reason_codes) == ("COMPLETE", ck.KILL3_CODES)
        latest = _latest(connection)
        assert promotion.RUNTIME_GUARD_TIMED_PAUSE not in latest["reason_codes"]
        assert promotion.PAUSE_TRIGGER_REASON not in latest["reason_codes"]
        held = governor.reconcile(now=resume_at)
        assert (held.status, held.reason_codes) == ("DEFERRED", (IDLE,))
        assert _rows_with(connection, promotion.RUNTIME_GUARD_AUTOMATIC_RESUME) == 0
        assert not _records(connection, K2_RULE, ck.KIND_BREACH)
        with factory() as session:  # k23: the kill row is not a trip
            assert promotion._performance_trips_since_authorization(
                session, strategy_version_id=active["strategy_version_id"]) == 1


def test_k3_22_resume_due_in_the_kill3_breach_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    with _kill_release(monkeypatch) as (connection, _factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        _pause(connection, governor, plans)
        resume_at = _resume_not_before(connection) + timedelta(minutes=1)
        plans.next_close = datetime(2055, 2, 3, 15, tzinfo=UTC)
        plans.add([D("0.05")] * 120)
        result = governor.reconcile(now=resume_at)
        assert (result.status, result.reason_codes) == ("COMPLETE", ck.KILL3_CODES)
        assert _rows_with(connection, promotion.RUNTIME_GUARD_AUTOMATIC_RESUME) == 0
        assert _latest(connection)["reason_codes"] == list(ck.KILL3_CODES)


# --- k24: two governor threads -----------------------------------------------------------

VERSION_ID = uuid.UUID(int=0x48)
PRIOR_ID = uuid.UUID(int=0x46)
RACE_AT = datetime(2055, 3, 2, 19, tzinfo=UTC)


def test_k3_24_two_governor_threads_record_one_breach_and_one_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = f"k3_kill_race_{uuid.uuid4().hex}"
    admin = create_engine(os.environ["DATABASE_URL"])
    engine = create_engine(
        os.environ["DATABASE_URL"],
        connect_args={"options": f"-c search_path={schema},public -c lock_timeout=10000ms"},
    )
    monkeypatch.setattr(promotion, "CHECKPOINT_KILL_EFFECTIVE_SESSION", date(2000, 1, 3))
    rows = [ck.Kill2Row(str(uuid.UUID(int=index + 1)), RACE_AT - timedelta(hours=200 - index),
                        str(VERSION_ID), D("-0.05")) for index in range(150)]

    def latest(session: Session) -> dict[str, Any] | None:
        row = session.execute(text(
            "SELECT id AS activation_event_id, action, strategy_version_id, "
            "prior_strategy_version_id, trial_id, paper_authority, live_authority, "
            "occurred_at, reason_codes FROM paper_strategy_activation_events "
            "ORDER BY occurred_at DESC, id DESC LIMIT 1")).mappings().one_or_none()
        return None if row is None else {
            **dict(row), "version": RESEARCH_VERSION, "parameter_hash": "c" * 64,
            "trial_hash": None,
        }

    insufficient = RuntimeAssessment(
        status="INSUFFICIENT", reason_codes=("PROMOTED_RUNTIME_SAMPLE_INSUFFICIENT",),
        evidence_cutoff=RACE_AT, evidence_hash="e" * 64, metrics={})
    monkeypatch.setattr(promotion, "_latest_activation", latest)
    monkeypatch.setattr(promotion, "_validate_active_identity", lambda _: None)
    monkeypatch.setattr(promotion, "_account_drawdown", lambda *_a, **_k: D("0.01"))
    monkeypatch.setattr(promotion, "_retire_unsubmitted_plans", lambda *_a, **_k: None)
    monkeypatch.setattr(promotion, "_assess_promoted_release", lambda *_a, **_k: insufficient)
    monkeypatch.setattr(promotion, "_next_qualified_challenger", lambda *_a, **_k: None)
    monkeypatch.setattr(ck, "load_kill2_population",
                        lambda run, *, as_of: ck.Kill2Population(tuple(rows)))
    monkeypatch.setattr(ck, "outstanding_entries",
                        lambda run, *, strategy_version_id: {"count": 0, "by_class": {},
                                                              "entries": []})
    try:
        with admin.begin() as setup:
            setup.execute(text(f'CREATE SCHEMA "{schema}"'))
            for table in ("paper_strategy_activation_events", "audit_events",
                          "paper_checkpoint_kill_assessments"):
                setup.execute(text(
                    f'CREATE TABLE "{schema}".{table} (LIKE public.{table} INCLUDING ALL)'))
        factory = sessionmaker(bind=engine)
        with factory.begin() as session:
            promotion._append_activation(
                session, strategy_version_id=VERSION_ID, prior_strategy_version_id=PRIOR_ID,
                trial_id=None, action="EXPERIMENTAL",
                reason_codes=(promotion.OWNER_RESEARCH_REASON,), paper_authority=True,
                now=RACE_AT - timedelta(days=30), identity_suffix="k3-race-activation")
        barrier = Barrier(2)

        def cycle() -> StrategyActivationCycleResult:
            governor = PostgresPaperStrategyGovernor(sessionmaker(bind=engine))
            barrier.wait(timeout=10)
            return governor.reconcile(now=RACE_AT)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result(timeout=30)
                       for future in [pool.submit(cycle), pool.submit(cycle)]]
        assert sorted((result.status, result.reason_codes) for result in results) == [
            ("COMPLETE", ck.KILL3_CODES), ("DEFERRED", (IDLE,))]
        with admin.connect() as check:
            def count(sql: str) -> int:
                return int(check.execute(text(sql.format(schema=schema))).scalar_one())

            assert count('SELECT count(*) FROM "{schema}".paper_checkpoint_kill_assessments '
                         "WHERE kind='BREACH' AND rule='DOCS19_KILL_3'") == 1
            assert count('SELECT count(*) FROM "{schema}".paper_checkpoint_kill_assessments '
                         "WHERE kind='BREACH' AND rule='DOCS19_KILL_2'") == 0
            assert count('SELECT count(*) FROM "{schema}".paper_strategy_activation_events '
                         f"WHERE reason_codes @> '[\"{K3}\"]'") == 1
    finally:
        engine.dispose()
        with admin.begin() as cleanup:
            cleanup.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


# --- k26, k27: the account hard freeze and the owner tool --------------------------------


def test_k3_26i_27_hard_freeze_first_then_a_kill3_breach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        _drop_equity(connection, T0 + timedelta(hours=2))
        assert governor.reconcile(now=T0 + timedelta(hours=3)).reason_codes == (HARD,)
        plans.add([D("-0.05")] * 150)
        killed = governor.reconcile(now=T0 + timedelta(days=2))
        assert (killed.status, killed.reason_codes) == ("COMPLETE", (K3, IDLE, HARD))
        assert _latest(connection)["reason_codes"] == [K3, IDLE, HARD]
        assert _refusal(governor, T0 + timedelta(days=2, hours=1)) == (
            promotion.REACTIVATION_CHECKPOINT_KILL, promotion.REACTIVATION_HARD_FREEZE)
        restarted = PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=9))
        assert restarted.reason_codes == (IDLE, HARD)
        _no_guard_trip(connection)


def test_k3_26ii_simultaneous_kill3_and_hard_freeze_write_one_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([D("-0.05")] * 150)
        _drop_equity(connection, T0 + timedelta(days=1))
        before = _activations(connection)
        result = governor.reconcile(now=T0 + timedelta(days=2))
        assert result.reason_codes == (K3, IDLE, HARD)
        assert _activations(connection) == before + 1
        restarted = PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=3))
        assert restarted.reason_codes == (IDLE, HARD)
        _no_guard_trip(connection)


def test_k3_26iii_27_kill3_first_then_the_hard_freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([D("-0.05")] * 150)
        assert governor.reconcile(now=T0 + timedelta(days=2)).reason_codes == ck.KILL3_CODES
        kill_row = _latest(connection)
        assert _refusal(governor, T0 + timedelta(days=2, hours=1)) == (
            promotion.REACTIVATION_CHECKPOINT_KILL,)
        _drop_equity(connection, T0 + timedelta(days=3))
        combined = governor.reconcile(now=T0 + timedelta(days=4))
        assert (combined.status, combined.reason_codes) == ("COMPLETE", (K3, IDLE, HARD))
        for day in (5, 6):
            again = PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=day))
            assert (again.status, again.reason_codes) == ("DEFERRED", (IDLE, HARD))
        assert _rows_with(connection, HARD) == 1
        assert _latest(connection)["reason_codes"] == [K3, IDLE, HARD]
        [audit] = _audits(connection, ck.KILL_HARD_FREEZE_AUDIT_ACTION)
        assert audit["event_data"]["kill_activation_event_id"] == str(kill_row["id"])
        assert audit["event_data"]["breach_record_id"] == str(
            _records(connection, K3_RULE, ck.KIND_BREACH)[0]["id"])
        assert audit["event_data"]["rule"] == K3_RULE
        assert _refusal(governor, T0 + timedelta(days=7)) == (
            promotion.REACTIVATION_CHECKPOINT_KILL, promotion.REACTIVATION_HARD_FREEZE)
        with factory() as session:
            assert promotion._performance_trips_since_authorization(
                session, strategy_version_id=active["strategy_version_id"]) == 0
        _no_guard_trip(connection)


# --- k28: mail ------------------------------------------------------------------------


def test_k3_28_kill3_mails_as_a_freeze_and_a_pass_reading_mails_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["prior_strategy_version_id"])
        repository = PostgresNotificationRepository(factory)
        not_before = T0 + timedelta(minutes=1)
        plans.add([D("0.1")] * 150)
        governor.reconcile(now=T0 + timedelta(days=2))
        assert [row["status"] for row in _records(connection, K3_RULE, ck.KIND_READING_150)] == [
            "PASS"]
        assert repository.enqueue_strategy_activation_events(
            recipient_hash=RECIPIENT, not_before=not_before, now=T0 + timedelta(days=2)) == 0
        plans.add([D("-15.5")])  # cumulative 15 - 15.5 = -0.5 at 151: Kill 3 only
        governor.reconcile(now=T0 + timedelta(days=3))
        assert not _records(connection, K2_RULE, ck.KIND_BREACH)
        assert repository.enqueue_strategy_activation_events(
            recipient_hash=RECIPIENT, not_before=not_before, now=T0 + timedelta(days=3)) == 1
        [mail] = _outbox(connection)
        assert mail["priority"] == "P1" and "KILLED (Kill 3)" in mail["subject"]
        assert "the Kill 3 rule" in mail["body"] and "closed trade 151" in mail["body"]
        assert "Paper stays idle until a separately registered and approved replacement" in (
            mail["body"])


def test_k3_28_kill3_incident_is_recorded_and_reported_but_not_mailed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The P1 incident mail is the owner's line for a Kill 2 incident; K3-7 leaves the
    # notification authority unchanged. A gap at or above 150 is also a Kill 2 gap,
    # so it is mailed once, through the Kill 2 incident.
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["prior_strategy_version_id"])
        not_before = T0 + timedelta(minutes=1)
        plans.add([D("0.1")] * 154 + [None])
        repository = PostgresNotificationRepository(factory)
        for day in (2, 3):
            result = governor.reconcile(now=T0 + timedelta(days=day))
            assert ck.KILL2_UNKNOWN_INCIDENT_OPEN in result.reason_codes
            assert ck.KILL3_UNKNOWN_INCIDENT_OPEN in result.reason_codes
            repository.enqueue_strategy_activation_events(
                recipient_hash=RECIPIENT, not_before=not_before, now=T0 + timedelta(days=day))
        [kill2_incident] = _records(connection, K2_RULE, ck.KIND_GAP_OPENED)
        [kill3_incident] = _records(connection, K3_RULE, ck.KIND_GAP_OPENED)
        assert kill3_incident["triggering_trade_count"] == 155
        assert kill3_incident["id"] != kill2_incident["id"]
        [mail] = _outbox(connection)
        assert mail["dedupe_key"].startswith(f"checkpoint-kill-incident:{kill2_incident['id']}:")
        output, _ = _render(connection, T0 + timedelta(days=3, hours=1))
        assert f"Open UNKNOWN incident {kill3_incident['id']}" in output


# --- k29: the read-only render script ---------------------------------------------------


def test_k3_29_render_is_read_only_and_shows_each_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    with _kill_release(monkeypatch) as (connection, _factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([D("-0.05")] * 150)
        kill_at = T0 + timedelta(days=2)
        governor.reconcile(now=kill_at)
        counts = {table: _count(connection, f"SELECT count(*) FROM {table}") for table in (
            "paper_checkpoint_kill_assessments", "paper_strategy_activation_events",
            "audit_events", "notification_outbox")}
        output, statements = _render(connection, kill_at + timedelta(hours=1))
        assert statements and all(
            sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql in statements)
        assert counts == {table: _count(connection, f"SELECT count(*) FROM {table}")
                          for table in counts}
        assert "== Kill 2 (DOCS19_KILL_2, cp1-4-kill2-v1) ==" in output
        assert "== Kill 3 (DOCS19_KILL_3, k3-kill3-v1) ==" in output
        assert "READING_150" in output and "report the 150-trade reading by" in output
        assert "150-trade reading BREACH" in output and "NOT STORED" in output
        [breach] = _records(connection, K3_RULE, ck.KIND_BREACH)
        assert f"DOCS19_KILL_3 breach {breach['id']} n=150" in output


# --- k30: UNKNOWN, gaps and their resolution ----------------------------------------------


def test_k3_30i_unknown_at_150_then_resolved_to_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["prior_strategy_version_id"])
        plans.add([D("0.1")] * 49)
        [missing] = plans.add([None])
        plans.add([D("0.1")] * 100)
        governor.reconcile(now=T0 + timedelta(days=2))
        [unknown] = _records(connection, K3_RULE, ck.KIND_READING_150_UNKNOWN)
        assert unknown["status"] == "UNKNOWN" and unknown["triggering_trade_count"] == 150
        assert unknown["idempotency_key"] == (
            f"kill3:{ck.KIND_READING_150_UNKNOWN}:{unknown['evidence_hash']}")
        assert not _records(connection, K3_RULE, ck.KIND_READING_150)
        [incident] = _records(connection, K3_RULE, ck.KIND_GAP_OPENED)
        assert incident["triggering_trade_count"] == 50
        assert incident["triggering_plan_id"] == missing
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=3))
        assert len(_records(connection, K3_RULE)) == 2
        plans.exit_fill(missing, D("0.1"))
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=4))
        [reading] = _records(connection, K3_RULE, ck.KIND_READING_150)
        assert reading["status"] == "PASS" and reading["average_r"] == D("0.1")
        [resolved] = _records(connection, K3_RULE, ck.KIND_GAP_RESOLVED)
        assert resolved["resolves_id"] == incident["id"]
        assert not _records(connection, K3_RULE, ck.KIND_BREACH)


def test_k3_30ii_unknown_at_150_then_resolved_to_a_breach_at_its_true_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["prior_strategy_version_id"])
        plans.add([D("-0.05")] * 49)
        [missing] = plans.add([None])
        plans.add([D("-0.05")] * 100 + [D("1")] * 10)  # the average recovers by 160
        held = governor.reconcile(now=T0 + timedelta(days=2))
        assert K3 not in held.reason_codes
        assert not _records(connection, K3_RULE, ck.KIND_BREACH)
        plans.exit_fill(missing, D("-0.05"))
        killed = PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=3))
        assert killed.reason_codes == ck.KILL3_CODES
        [reading] = _records(connection, K3_RULE, ck.KIND_READING_150)
        [breach] = _records(connection, K3_RULE, ck.KIND_BREACH)
        assert reading["status"] == "BREACH" and breach["triggering_trade_count"] == 150
        assert breach["cumulative_r"] == D("-7.5")
        assert len(_records(connection, K3_RULE, ck.KIND_GAP_RESOLVED)) == 1
        assert _flags(connection, T0 + timedelta(days=3)) == (False, True)


def test_k3_30iii_pass_at_150_then_a_gap_at_154(monkeypatch: pytest.MonkeyPatch) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["prior_strategy_version_id"])
        plans.add([D("0.1")] * 150)
        governor.reconcile(now=T0 + timedelta(days=2))
        [reading] = _records(connection, K3_RULE, ck.KIND_READING_150)
        plans.add([D("0.1")] * 3 + [None])
        for day in (3, 4, 5):
            PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=day))
        assert _records(connection, K3_RULE, ck.KIND_READING_150) == [reading]
        [incident] = _records(connection, K3_RULE, ck.KIND_GAP_OPENED)
        assert incident["triggering_trade_count"] == 154
        assert not _records(connection, K3_RULE, ck.KIND_READING_150_UNKNOWN)


def test_k3_30iv_breach_at_152_then_a_gap_at_155(monkeypatch: pytest.MonkeyPatch) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["prior_strategy_version_id"])
        # 1.5 at 150, 1.0 at 151, -0.5 at 152 (Kill 2's mean never below -0.10).
        plans.add([D("0.01")] * 150 + [D("-0.5"), D("-1.5"), D("1"), D("1"), None])
        result = governor.reconcile(now=T0 + timedelta(days=2))
        assert result.reason_codes == ck.KILL3_CODES
        [breach] = _records(connection, K3_RULE, ck.KIND_BREACH)
        assert breach["triggering_trade_count"] == 152
        [incident] = _records(connection, K3_RULE, ck.KIND_GAP_OPENED)
        assert incident["triggering_trade_count"] == 155
        restarted = PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=3))
        assert restarted.reason_codes[0] == IDLE


# --- k31: a late close with an earlier time ---------------------------------------------


def test_k3_31_late_close_with_an_earlier_time_is_a_finding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([D("-0.05")] * 150)
        governor.reconcile(now=T0 + timedelta(days=2))
        stored = {row["kind"]: row for row in _records(connection, K3_RULE)}
        [late] = plans.add([D("-1")], closed_at=T0 + timedelta(minutes=30))
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=3))
        findings = _records(connection, K3_RULE, ck.KIND_FINDING)
        assert {row["resolves_id"] for row in findings} == {
            stored[ck.KIND_READING_150]["id"], stored[ck.KIND_BREACH]["id"]}
        for finding in findings:
            reconstructed = finding["finding"]["reconstructed_plan_ids"]
            assert reconstructed[0] == str(late) and len(reconstructed) == 150
            assert finding["finding"]["stored_rows_unchanged"] is True
        breach_finding = next(row for row in findings
                              if row["resolves_id"] == stored[ck.KIND_BREACH]["id"])
        assert breach_finding["finding"]["fresh_earliest_breach"]["n"] == 150
        for kind in (ck.KIND_READING_150, ck.KIND_BREACH):
            assert _records(connection, K3_RULE, kind) == [stored[kind]]
        assert _latest(connection)["reason_codes"] == list(ck.KILL3_CODES)
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=4))
        assert len(_records(connection, K3_RULE, ck.KIND_FINDING)) == 2


def test_k3_30_31_pass_at_150_then_a_late_earlier_close_without_r_is_recorded_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The W-47 B2 fix shape, for READING_150_UNKNOWN after a resolved READING_150.
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["prior_strategy_version_id"])
        plans.add([D("0.1")] * 150)
        governor.reconcile(now=T0 + timedelta(days=2))
        [reading] = _records(connection, K3_RULE, ck.KIND_READING_150)
        assert reading["status"] == "PASS"
        [late] = plans.add([None], closed_at=T0 + timedelta(minutes=30))
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=3))
        [unknown] = _records(connection, K3_RULE, ck.KIND_READING_150_UNKNOWN)
        assert unknown["triggering_trade_count"] == 150 and unknown["average_r"] is None
        assert [item["plan_id"] for item in unknown["unknown_reasons"]] == [str(late)]
        [incident] = _records(connection, K3_RULE, ck.KIND_GAP_OPENED)
        assert incident["triggering_plan_id"] == late and incident["triggering_trade_count"] == 1
        [finding] = _records(connection, K3_RULE, ck.KIND_FINDING)
        assert finding["resolves_id"] == reading["id"]
        assert finding["evidence_hash"] == unknown["evidence_hash"]
        before = _records(connection, K3_RULE)
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=4))
        assert _records(connection, K3_RULE) == before
        plans.exit_fill(late, D("0.1"))
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=5))
        assert _records(connection, K3_RULE, ck.KIND_READING_150) == [reading]
        assert _records(connection, K3_RULE, ck.KIND_READING_150_UNKNOWN) == [unknown]
        [resolved] = _records(connection, K3_RULE, ck.KIND_GAP_RESOLVED)
        assert resolved["resolves_id"] == incident["id"]
        assert resolved["status"] == "PASS" and resolved["triggering_trade_count"] == 151
        assert len(_records(connection, K3_RULE, ck.KIND_FINDING)) == 2
        assert not _records(connection, K3_RULE, ck.KIND_BREACH)


# --- K3-8: both rules, sequential and simultaneous ------------------------------------------


def test_k3_kill2_first_then_kill3_is_linked_to_the_kill2_activation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["prior_strategy_version_id"])
        plans.add([D("-0.2")] * 100)
        at = T0 + timedelta(days=2)
        assert governor.reconcile(now=at).reason_codes == ck.KILL_CODES
        kill_row = _latest(connection)
        assert _flags(connection, at) == (True, False)
        # 150 closes: -20 + 25 = +5, Kill 3 reads PASS at 150. The kill activation
        # does not make Kill 3 breach: neither rule is inferred from the other's.
        plans.add([D("0.5")] * 50)
        governor.reconcile(now=at + timedelta(days=1))
        assert [row["status"] for row in _records(connection, K3_RULE, ck.KIND_READING_150)] == [
            "PASS"]
        assert not _records(connection, K3_RULE, ck.KIND_BREACH)
        assert _flags(connection, at + timedelta(days=1)) == (True, False)
        # Read after every later close: +5 - 5 = 0 at 155, equality triggers.
        events = _activations(connection)
        plans.add([D("-1")] * 6)
        detected = at + timedelta(days=2)
        later = governor.reconcile(now=detected)
        assert (later.status, later.reason_codes) == ("DEFERRED", (IDLE,))
        assert _activations(connection) == events  # no second activation
        assert _latest(connection) == kill_row  # no second state change
        [breach] = _records(connection, K3_RULE, ck.KIND_BREACH)
        assert breach["triggering_trade_count"] == 155 and breach["average_r"] == 0
        # The active identity at detection (the kill row) is stored as it was.
        assert breach["activation_event_id"] == kill_row["id"]
        [link] = _audits(connection, ck.KILL_BREACH_LINKED_AUDIT_ACTION)
        assert link["entity_id"] == kill_row["id"]
        assert link["event_data"]["kill_activation_event_id"] == str(kill_row["id"])
        assert link["event_data"]["breach_record_id"] == str(breach["id"])
        assert link["event_data"]["rule"] == K3_RULE
        assert link["event_data"]["kill_reason_codes"] == list(ck.KILL_CODES)
        PostgresPaperStrategyGovernor(factory).reconcile(now=detected + timedelta(days=1))
        assert len(_audits(connection, ck.KILL_BREACH_LINKED_AUDIT_ACTION)) == 1
        assert len(_audits(connection, ck.KILL_RECORDED_AUDIT_ACTION)) == 1
        assert _flags(connection, detected) == (True, True)
        plans.add([D("3")] * 20)  # both averages recover; both first breaches stand
        assert _flags(connection, detected + timedelta(days=5)) == (True, True)
        assert _refusal(governor, detected + timedelta(days=5)) == (
            promotion.REACTIVATION_CHECKPOINT_KILL,)
        output, _ = _render(connection, detected + timedelta(days=5))
        assert f"LINKED to kill {kill_row['id']}" in output


def test_k3_kill3_first_then_kill2_is_linked_to_the_kill3_activation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["prior_strategy_version_id"])
        plans.add([D("-0.05")] * 150)
        at = T0 + timedelta(days=2)
        assert governor.reconcile(now=at).reason_codes == ck.KILL3_CODES
        kill_row = _latest(connection)
        assert _flags(connection, at) == (False, True)
        # -7.5 - k < -0.10 * (150 + k) first at k = 9: Kill 2 breaches at 159.
        events = _activations(connection)
        plans.add([D("-1")] * 9)
        detected = at + timedelta(days=1)
        later = governor.reconcile(now=detected)
        assert (later.status, later.reason_codes) == ("DEFERRED", (IDLE,))
        assert _activations(connection) == events
        assert _latest(connection) == kill_row
        [breach] = _records(connection, K2_RULE, ck.KIND_BREACH)
        assert breach["triggering_trade_count"] == 159
        assert breach["activation_event_id"] == kill_row["id"]
        [link] = _audits(connection, ck.KILL_BREACH_LINKED_AUDIT_ACTION)
        assert link["event_data"]["kill_activation_event_id"] == str(kill_row["id"])
        assert link["event_data"]["rule"] == K2_RULE
        assert link["event_data"]["breach_record_id"] == str(breach["id"])
        assert _flags(connection, detected) == (True, True)
        plans.add([D("3")] * 20)
        assert _flags(connection, detected + timedelta(days=5)) == (True, True)


def test_k3_both_rules_in_one_assessment_write_one_activation_with_both_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["prior_strategy_version_id"])
        repository = PostgresNotificationRepository(factory)
        plans.add([D("-0.2")] * 150)  # all closes before the first cycle
        before = _activations(connection)
        at = T0 + timedelta(days=2)
        result = governor.reconcile(now=at)
        assert (result.status, result.reason_codes) == ("COMPLETE", BOTH)
        assert _activations(connection) == before + 1 and _kill_rows(connection) == 1
        latest = _latest(connection)
        assert latest["reason_codes"] == list(BOTH)
        [breach2] = _records(connection, K2_RULE, ck.KIND_BREACH)
        [breach3] = _records(connection, K3_RULE, ck.KIND_BREACH)
        assert (breach2["triggering_trade_count"], breach3["triggering_trade_count"]) == (100, 150)
        assert breach2["activation_event_id"] == breach3["activation_event_id"] == (
            active["activation_event_id"])
        [audit] = _audits(connection, ck.KILL_RECORDED_AUDIT_ACTION)
        assert audit["entity_id"] == latest["id"]
        data = audit["event_data"]
        assert data["rules"] == [K2_RULE, K3_RULE]
        assert [item["breach_record_id"] for item in data["breach_records"]] == [
            str(breach2["id"]), str(breach3["id"])]
        assert not _audits(connection, ck.KILL_BREACH_LINKED_AUDIT_ACTION)
        restarted = PostgresPaperStrategyGovernor(factory).reconcile(now=at + timedelta(days=1))
        assert (restarted.status, restarted.reason_codes) == ("DEFERRED", (IDLE,))
        assert _flags(connection, at) == (True, True)
        assert repository.enqueue_strategy_activation_events(
            recipient_hash=RECIPIENT, not_before=T0 + timedelta(minutes=1), now=at) == 1
        [mail] = _outbox(connection)
        assert "KILLED (Kill 2 + Kill 3)" in mail["subject"]
        assert "Kill 2 at closed trade 100; Kill 3 at closed trade 150" in mail["body"]
        assert _refusal(governor, at + timedelta(days=2)) == (
            promotion.REACTIVATION_CHECKPOINT_KILL,)


def test_k3_breach_at_exactly_zero_kills_and_kill2_never_breaches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, _factory, governor, active):
        plans = _Plans(connection, active["prior_strategy_version_id"])
        plans.add([D("0.1"), D("-0.1")] * 75)
        at = T0 + timedelta(days=2)
        assert governor.reconcile(now=at).reason_codes == ck.KILL3_CODES
        [breach] = _records(connection, K3_RULE, ck.KIND_BREACH)
        assert breach["triggering_trade_count"] == 150
        assert breach["cumulative_r"] == 0 and breach["average_r"] == 0
        assert not _records(connection, K2_RULE, ck.KIND_BREACH)
        assert _flags(connection, at) == (False, True)


def test_k3_gpts_example_kill3_breaches_kill2_never_does_and_the_average_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["prior_strategy_version_id"])
        plans.add([D("-0.05")] * 150)
        at = T0 + timedelta(days=2)
        assert governor.reconcile(now=at).reason_codes == ck.KILL3_CODES
        assert _flags(connection, at) == (False, True)
        plans.add([D("1")] * 20)  # the average is now above zero
        later = at + timedelta(days=3)
        PostgresPaperStrategyGovernor(factory).reconcile(now=later)
        summary = scorecard.kill2_trade_summary(ck.session_runner(connection), later)
        assert summary is not None and D(summary["average_r"]) > 0
        assert summary["kill3_breach"]["recorded"] is True
        assert summary["kill3_breach"]["n"] == 150
        # The permanent flags: Kill 2 FALSE, Kill 3 TRUE.
        assert _flags(connection, later) == (False, True)
        assert not _records(connection, K2_RULE, ck.KIND_BREACH)
        assert _kill_rows(connection) == 1
