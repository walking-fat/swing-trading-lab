"""W-47 Part A on PostgreSQL: the Kill 2 record, the kill row and idle after the kill.

Fixtures k06, k20-k31 and k45 of docs/reviews/2026-12-14-w47-kill-record-design.md
A7. Each test pins CHECKPOINT_KILL_EFFECTIVE_SESSION (and the W-36 B switch) itself
and rolls back (or drops its disposable schema), so nothing stays in the append-only
journals. Synthetic plans only, in temporary tables shadowing the real ones.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any

import pytest
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from test_paper_research_activation import REQUEST, _seed_baseline
from test_w36b_guard_pause_postgres import _observe_equity, _store_calendar

from swing_trading_assistant.notification_policy import NotificationPolicy
from swing_trading_assistant.notifier import PostgresNotificationRepository
from swing_trading_assistant.paper_worker_runtime import plan_contract_authority_is_valid
from swing_trading_assistant.strategy import checkpoint_kill as ck
from swing_trading_assistant.strategy import paper_autopilot, promotion
from swing_trading_assistant.strategy.activation import (
    PaperStrategyAuthorityFrozen,
    PostgresPaperStrategyAuthority,
)
from swing_trading_assistant.strategy.promotion import (
    RESEARCH_PARAMETERS,
    RESEARCH_VERSION,
    PostgresPaperStrategyGovernor,
    RuntimeAssessment,
    StrategyActivationCycleResult,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL",
)

_SHADOWED = (
    "instruments", "signals", "trade_plans", "order_intents",
    "paper_fill_observations", "paper_exit_events", "market_sessions",
    "paper_order_observations",
)
T0 = datetime(2055, 2, 1, 16, tzinfo=UTC)
HARD = paper_autopilot.HARD_FREEZE_REASON
KILL = ck.CHECKPOINT_KILL_2_REASON
RECIPIENT = "c" * 64


def _shadow_kill_table(connection: Connection) -> None:
    """The kill journal without FKs (the plans live in temp tables), same checks,
    the same partial unique index and the same append-only triggers."""
    connection.execute(text(
        "CREATE TEMP TABLE paper_checkpoint_kill_assessments "
        "(LIKE public.paper_checkpoint_kill_assessments INCLUDING ALL) ON COMMIT DROP"))
    for suffix, operation, scope in (("append_only", "UPDATE OR DELETE", "ROW"),
                                     ("no_truncate", "TRUNCATE", "STATEMENT")):
        connection.execute(text(
            f"CREATE TRIGGER kill_{suffix} BEFORE {operation} ON "
            f"pg_temp.paper_checkpoint_kill_assessments FOR EACH {scope} "
            "EXECUTE FUNCTION prevent_m2_journal_mutation()"))


@contextmanager
def _kill_release(
    monkeypatch: pytest.MonkeyPatch, *, equity: bool = True,
) -> Iterator[tuple[Connection, sessionmaker[Session], PostgresPaperStrategyGovernor,
                    dict[str, Any]]]:
    """An owner-research release activated at T0 with the W-47 and W-36 B switches on."""
    monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date(2000, 1, 3))
    monkeypatch.setattr(promotion, "CHECKPOINT_KILL_EFFECTIVE_SESSION", date(2000, 1, 3))
    monkeypatch.setattr(promotion, "_switch_safety_reasons", lambda session, now: ())
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as outer:
            for table in _SHADOWED:
                connection.execute(text(f"CREATE TEMP TABLE {table} ON COMMIT DROP AS "
                                        f"SELECT * FROM public.{table} WITH NO DATA"))
            _shadow_kill_table(connection)
            _store_calendar(connection, date(2055, 1, 3), date(2055, 8, 31))
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            with factory.begin() as session:
                _seed_baseline(session)
            governor = PostgresPaperStrategyGovernor(factory)
            started = governor.activate_owner_research(now=T0, execute=True, **REQUEST)
            assert started.status == "COMPLETE"
            if equity:
                _observe_equity(connection, T0)
            with factory() as session:
                experiment = promotion._latest_activation(session)
            assert experiment is not None
            yield connection, factory, governor, experiment
            outer.rollback()
    finally:
        engine.dispose()


class _Plans:
    """Closed Champion Paper plans, entered at 100 with stop 95: R = (exit - 100) / 5."""

    def __init__(self, connection: Connection, version_id: object) -> None:
        self.connection = connection
        self.version_id = version_id
        self.next_close = T0 + timedelta(hours=1)
        self.ids: list[uuid.UUID] = []

    def add(self, values: list[Decimal | None], *, version_id: object | None = None,
            closed_at: datetime | None = None) -> list[uuid.UUID]:
        """None = an entry fill and a CLOSED event, but no exit fill (R unknown)."""
        added = []
        for value in values:
            closed = closed_at or self.next_close
            if closed_at is None:
                self.next_close += timedelta(minutes=10)
            plan = self.plan(version_id=version_id, state="CLOSED")
            self.connection.execute(text(
                "INSERT INTO paper_exit_events (id,trade_plan_id,phase,occurred_at) "
                "VALUES (:id,:plan,'CLOSED',:closed)"),
                {"id": uuid.uuid4(), "plan": plan, "closed": closed})
            self.fill(plan, "ENTRY", Decimal("100"), closed - timedelta(days=1))
            if value is not None:
                self.fill(plan, "EXIT_SUBMIT_MARKET_SELL", Decimal("100") + 5 * value, closed)
            added.append(plan)
            self.ids.append(plan)
        return added

    def plan(self, *, version_id: object | None = None, state: str) -> uuid.UUID:
        instrument, signal, plan = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        run = self.connection.execute
        run(text("INSERT INTO instruments (id,symbol) VALUES (:id,:symbol)"),
            {"id": instrument, "symbol": f"K{plan.hex[:6].upper()}"})
        run(text("INSERT INTO signals (id,instrument_id,strategy_version_id,signal_session) "
                 "VALUES (:id,:instrument,:version,:session)"),
            {"id": signal, "instrument": instrument,
             "version": version_id or self.version_id, "session": date(2055, 1, 28)})
        run(text("INSERT INTO trade_plans (id,signal_id,initial_stop,portfolio,state) "
                 "VALUES (:id,:signal,95,'CHAMPION_PAPER',:state)"),
            {"id": plan, "signal": signal, "state": state})
        return plan

    def fill(self, plan: uuid.UUID, purpose: str, price: Decimal, executed: datetime,
             *, observed: datetime | None = None, quantity: int = 10) -> uuid.UUID:
        intent = uuid.uuid4()
        self.connection.execute(text(
            "INSERT INTO order_intents (id,trade_plan_id,purpose) VALUES (:id,:plan,:p)"),
            {"id": intent, "plan": plan, "p": purpose})
        self.connection.execute(text(
            "INSERT INTO paper_fill_observations "
            "(id,order_intent_id,broker,quantity,price,executed_at,observed_at) "
            "VALUES (:id,:intent,'ALPACA_PAPER',:quantity,:price,:executed,:observed)"),
            {"id": uuid.uuid4(), "intent": intent, "price": price, "executed": executed,
             "observed": observed or executed, "quantity": quantity})
        return intent

    def exit_fill(self, plan: uuid.UUID, value: Decimal) -> None:
        closed = self.connection.execute(text(
            "SELECT min(occurred_at) FROM paper_exit_events WHERE trade_plan_id=:plan"),
            {"plan": plan}).scalar_one()
        self.fill(plan, "EXIT_SUBMIT_MARKET_SELL", Decimal("100") + 5 * value, closed)


def _records(connection: Connection, kind: str | None = None) -> list[dict[str, Any]]:
    rows = connection.execute(text(
        "SELECT * FROM paper_checkpoint_kill_assessments "
        "WHERE CAST(:kind AS text) IS NULL OR kind = :kind ORDER BY detected_at, kind"),
        {"kind": kind}).mappings().all()
    return [dict(row) for row in rows]


def _latest(connection: Connection) -> dict[str, Any]:
    return dict(connection.execute(text(
        "SELECT id, action, reason_codes, paper_authority, occurred_at "
        "FROM paper_strategy_activation_events ORDER BY occurred_at DESC, id DESC LIMIT 1"
    )).mappings().one())


def _count(connection: Connection, sql: str, **params: Any) -> int:
    return int(connection.execute(text(sql), params).scalar_one())


def _rows_with(connection: Connection, code: str) -> int:
    return _count(connection, "SELECT count(*) FROM paper_strategy_activation_events "
                              "WHERE reason_codes @> CAST(:code AS jsonb)", code=f'["{code}"]')


# --- k20, k25: a breach while active ------------------------------------------------


def test_k20_k25_breach_while_active_kills_and_a_restart_stays_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        # One published plan with no entry intent: retired by the kill.
        published = plans.plan(state="PUBLISHED_NO_SUBMISSION")
        plans.add([Decimal("-0.2")] * 100)
        # One open position: filled, protected by its GTC stop intent, not yet exited.
        open_plan = plans.plan(state="ACTIVE")
        plans.fill(open_plan, "ENTRY", Decimal("100"), T0 + timedelta(days=1))
        stop_intent = uuid.uuid4()
        connection.execute(text(
            "INSERT INTO order_intents (id,trade_plan_id,purpose) "
            "VALUES (:id,:plan,'ENSURE_PROTECTIVE_STOP')"), {"id": stop_intent, "plan": open_plan})
        exit_events = _count(connection, "SELECT count(*) FROM paper_exit_events")
        at = T0 + timedelta(days=2)
        result = governor.reconcile(now=at)
        assert (result.status, result.action, result.reason_codes) == (
            "COMPLETE", "FROZEN", ck.KILL_CODES)
        latest = _latest(connection)
        assert latest["action"] == "FROZEN" and latest["reason_codes"] == list(ck.KILL_CODES)
        assert latest["paper_authority"] is False
        assert connection.execute(text("SELECT state FROM trade_plans WHERE id=:id"),
                                  {"id": published}).scalar_one() == "CANCELED"
        [breach] = _records(connection, ck.KIND_BREACH)
        assert breach["triggering_trade_count"] == 100
        assert breach["triggering_plan_id"] == plans.ids[99]
        assert breach["cumulative_r"] == Decimal("-20") and breach["average_r"] < Decimal("-0.1")
        assert breach["strategy_version_id"] == active["strategy_version_id"]
        assert breach["activation_event_id"] == active["activation_event_id"]
        assert breach["triggering_strategy_version_id"] == active["strategy_version_id"]
        assert breach["detected_at"] == at
        [reading] = _records(connection, ck.KIND_READING_100)
        assert reading["status"] == "BREACH"
        audit = connection.execute(text(
            "SELECT event_data FROM audit_events WHERE action=:action"),
            {"action": ck.KILL_RECORDED_AUDIT_ACTION}).scalar_one()
        assert audit["breach_record_id"] == str(breach["id"])
        # Only the open position's entry intent is listed (this temp-table harness has no
        # dispatch journal, so its class reads UNSENT_RESERVATION; the real classes are
        # pinned by k40-k45 in test_w47_kill_entries_postgres).
        snapshot = audit["outstanding_entries_at_detection"]
        assert snapshot["count"] == 1
        assert [entry["trade_plan_id"] for entry in snapshot["entries"]] == [str(open_plan)]
        # The worker's claim gate is false under the kill row.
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
        # The planner gets a frozen cycle.
        with pytest.raises(PaperStrategyAuthorityFrozen):
            PostgresPaperStrategyAuthority(factory).active_release()
        # Exits are not touched by the kill: the open position keeps its plan, its GTC
        # stop intent and its exit lifecycle (A7 k20, tightened after GPT section 16).
        assert _count(connection, "SELECT count(*) FROM paper_exit_events") == exit_events
        assert connection.execute(text("SELECT state FROM trade_plans WHERE id=:id"),
                                  {"id": open_plan}).scalar_one() == "ACTIVE"
        assert _count(connection, "SELECT count(*) FROM order_intents WHERE id=:id "
                                  "AND purpose='ENSURE_PROTECTIVE_STOP'", id=stop_intent) == 1
        # The position's exit lifecycle continues after the kill: its stop fills and it
        # closes, and the next cycle's record counts it at its true position.
        exited_at = at + timedelta(hours=3)
        plans.fill(open_plan, "EXIT_SUBMIT_STOP_SELL", Decimal("95"), exited_at)
        connection.execute(text(
            "INSERT INTO paper_exit_events (id,trade_plan_id,phase,occurred_at) "
            "VALUES (:id,:plan,'CLOSED',:at)"), {"id": uuid.uuid4(), "plan": open_plan,
                                                  "at": exited_at})
        with factory() as session:
            population = ck.load_kill2_population(ck.session_runner(session),
                                                  as_of=exited_at + timedelta(minutes=1))
        assert population.rows[-1].plan_id == str(open_plan)
        assert population.rows[-1].r == Decimal("-1")
        # k25: a new process reads the record and answers idle; nothing is appended.
        events = _count(connection, "SELECT count(*) FROM paper_strategy_activation_events")
        restarted = PostgresPaperStrategyGovernor(factory).reconcile(now=at + timedelta(days=30))
        assert (restarted.status, restarted.reason_codes) == (
            "DEFERRED", (ck.CHAMPION_PAPER_IDLE_AFTER_KILL,))
        assert _count(connection, "SELECT count(*) FROM paper_strategy_activation_events") == (
            events)
        assert len(_records(connection, ck.KIND_BREACH)) == 1


# --- k06: the record is append-only and holds one breach ----------------------------


def test_k06_later_profits_do_not_erase_and_the_journal_refuses_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, _factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([Decimal("-0.1")] * 99 + [Decimal("-0.2")])
        governor.reconcile(now=T0 + timedelta(days=2))
        [before] = _records(connection, ck.KIND_BREACH)
        plans.add([Decimal("5")] * 10)
        governor.reconcile(now=T0 + timedelta(days=3))
        assert _records(connection, ck.KIND_BREACH) == [before]
        for statement in ("UPDATE paper_checkpoint_kill_assessments SET status='PASS'",
                          "DELETE FROM paper_checkpoint_kill_assessments",
                          "TRUNCATE paper_checkpoint_kill_assessments"):
            with pytest.raises(DBAPIError), connection.begin_nested():
                connection.execute(text(statement))
        with pytest.raises(DBAPIError), connection.begin_nested():
            connection.execute(text(
                "INSERT INTO paper_checkpoint_kill_assessments SELECT (copied).* FROM ("
                "SELECT jsonb_populate_record(NULL::paper_checkpoint_kill_assessments, "
                "to_jsonb(k) || jsonb_build_object('id', gen_random_uuid(), "
                "'idempotency_key', 'second-breach')) AS copied "
                "FROM paper_checkpoint_kill_assessments k WHERE kind='BREACH') s"))
        assert len(_records(connection, ck.KIND_BREACH)) == 1
    # The migration's own table carries the same triggers and the one-breach index.
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as check:
            triggers = set(check.execute(text(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = "
                "'public.paper_checkpoint_kill_assessments'::regclass AND NOT tgisinternal"
            )).scalars())
            index = check.execute(text(
                "SELECT indexdef FROM pg_indexes WHERE schemaname='public' "
                "AND indexname='ux_paper_checkpoint_kill_assessments_one_breach'")).scalar_one()
    finally:
        engine.dispose()
    assert triggers == {"paper_checkpoint_kill_assessments_append_only",
                        "paper_checkpoint_kill_assessments_no_truncate"}
    assert "UNIQUE" in index and "WHERE (kind = 'BREACH'::text)" in index


# --- k21, k22, k23: precedence over a W-36 B pause ------------------------------------


def _pause(connection: Connection, governor: PostgresPaperStrategyGovernor,
           plans: _Plans) -> StrategyActivationCycleResult:
    plans.add([Decimal("-0.3")] * 30)
    tripped = governor.reconcile(now=datetime(2055, 2, 2, 19, tzinfo=UTC))
    assert tripped.reason_codes[0] == promotion.RUNTIME_GUARD_TIMED_PAUSE
    return tripped


def _resume_not_before(connection: Connection) -> datetime:
    value = connection.execute(text(
        "SELECT event_data->>'resume_not_before' FROM audit_events WHERE action=:action"),
        {"action": promotion.GUARD_PAUSED_AUDIT_ACTION}).scalar_one()
    return datetime.fromisoformat(value)


def test_k21_k23_breach_during_a_pause_blocks_the_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        _pause(connection, governor, plans)
        with factory() as session:
            trips = promotion._performance_trips_since_authorization(
                session, strategy_version_id=active["strategy_version_id"])
        assert trips == 1
        resume_at = _resume_not_before(connection) + timedelta(minutes=1)
        plans.next_close = datetime(2055, 2, 3, 15, tzinfo=UTC)
        plans.add([Decimal("-0.3")] * 70)  # closes during the pause cross below at 100
        killed = governor.reconcile(now=datetime(2055, 2, 4, 19, tzinfo=UTC))
        assert (killed.status, killed.reason_codes) == ("COMPLETE", ck.KILL_CODES)
        latest = _latest(connection)
        assert promotion.RUNTIME_GUARD_TIMED_PAUSE not in latest["reason_codes"]
        assert promotion.PAUSE_TRIGGER_REASON not in latest["reason_codes"]
        held = governor.reconcile(now=resume_at)
        assert (held.status, held.reason_codes) == (
            "DEFERRED", (ck.CHAMPION_PAPER_IDLE_AFTER_KILL,))
        assert _rows_with(connection, promotion.RUNTIME_GUARD_AUTOMATIC_RESUME) == 0
        # k23: the kill row is not a trip.
        with factory() as session:
            assert promotion._performance_trips_since_authorization(
                session, strategy_version_id=active["strategy_version_id"]) == 1


def test_k22_resume_due_in_the_breach_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    with _kill_release(monkeypatch) as (connection, _factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        _pause(connection, governor, plans)
        resume_at = _resume_not_before(connection) + timedelta(minutes=1)
        plans.next_close = datetime(2055, 2, 3, 15, tzinfo=UTC)
        plans.add([Decimal("-0.3")] * 70)
        result = governor.reconcile(now=resume_at)
        assert (result.status, result.reason_codes) == ("COMPLETE", ck.KILL_CODES)
        assert _rows_with(connection, promotion.RUNTIME_GUARD_AUTOMATIC_RESUME) == 0
        assert _latest(connection)["reason_codes"] == list(ck.KILL_CODES)


# --- k24: two governor threads -------------------------------------------------------

VERSION_ID = uuid.UUID(int=0x47)
PRIOR_ID = uuid.UUID(int=0x46)
RACE_AT = datetime(2055, 3, 2, 19, tzinfo=UTC)


def test_k24_two_governor_threads_record_one_breach_and_one_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = f"w47_kill_race_{uuid.uuid4().hex}"
    admin = create_engine(os.environ["DATABASE_URL"])
    engine = create_engine(
        os.environ["DATABASE_URL"],
        connect_args={"options": f"-c search_path={schema},public -c lock_timeout=10000ms"},
    )
    monkeypatch.setattr(promotion, "CHECKPOINT_KILL_EFFECTIVE_SESSION", date(2000, 1, 3))
    rows = [ck.Kill2Row(str(uuid.UUID(int=index + 1)), RACE_AT - timedelta(hours=200 - index),
                        str(VERSION_ID), Decimal("-0.2")) for index in range(100)]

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
    monkeypatch.setattr(promotion, "_account_drawdown", lambda *_a, **_k: Decimal("0.01"))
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
                now=RACE_AT - timedelta(days=30), identity_suffix="w47-race-activation")
        barrier = Barrier(2)

        def cycle() -> StrategyActivationCycleResult:
            governor = PostgresPaperStrategyGovernor(sessionmaker(bind=engine))
            barrier.wait(timeout=10)
            return governor.reconcile(now=RACE_AT)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result(timeout=30)
                       for future in [pool.submit(cycle), pool.submit(cycle)]]
        assert sorted((result.status, result.reason_codes) for result in results) == [
            ("COMPLETE", ck.KILL_CODES), ("DEFERRED", (ck.CHAMPION_PAPER_IDLE_AFTER_KILL,))]
        with admin.connect() as check:
            def count(sql: str) -> int:
                return int(check.execute(text(sql.format(schema=schema))).scalar_one())

            assert count('SELECT count(*) FROM "{schema}".paper_checkpoint_kill_assessments '
                         "WHERE kind='BREACH'") == 1
            assert count('SELECT count(*) FROM "{schema}".paper_strategy_activation_events '
                         f"WHERE reason_codes @> '[\"{KILL}\"]'") == 1
    finally:
        engine.dispose()
        with admin.begin() as cleanup:
            cleanup.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


# --- k26, k27: the account hard freeze and the owner tool -----------------------------


def _drop_equity(connection: Connection, at: datetime) -> None:
    _observe_equity(connection, at, equity=80000)  # 20 % from the peak: hard freeze


def _no_guard_trip(connection: Connection) -> None:
    assert _count(connection, "SELECT count(*) FROM audit_events "
                              "WHERE action LIKE 'PAPER_RUNTIME_GUARD_%'") == 0


def _refusal(governor: PostgresPaperStrategyGovernor, at: datetime) -> tuple[str, ...]:
    refused = governor.reactivate_frozen_release(
        now=at, approval_reference=f"owner-w47-{uuid.uuid4().hex[:8]}",
        expected_version=RESEARCH_VERSION,
        expected_parameter_hash=RESEARCH_PARAMETERS.parameter_hash, execute=True)
    assert refused.status == "REFUSED"
    return refused.reason_codes


def test_k26i_k27_hard_freeze_first_then_a_breach(monkeypatch: pytest.MonkeyPatch) -> None:
    with _kill_release(monkeypatch) as (connection, _factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        _drop_equity(connection, T0 + timedelta(hours=2))
        frozen = governor.reconcile(now=T0 + timedelta(hours=3))
        assert frozen.reason_codes == (HARD,)
        # k27: a plain hard freeze keeps its own refusal.
        assert _refusal(governor, T0 + timedelta(hours=4)) == (promotion.REACTIVATION_HARD_FREEZE,)
        plans.add([Decimal("-0.2")] * 100)
        killed = governor.reconcile(now=T0 + timedelta(days=2))
        assert (killed.status, killed.reason_codes) == ("COMPLETE", (*ck.KILL_CODES, HARD))
        assert _latest(connection)["reason_codes"] == [*ck.KILL_CODES, HARD]
        assert _refusal(governor, T0 + timedelta(days=2, hours=1)) == (
            promotion.REACTIVATION_CHECKPOINT_KILL, promotion.REACTIVATION_HARD_FREEZE)
        restarted = PostgresPaperStrategyGovernor(_factory).reconcile(now=T0 + timedelta(days=9))
        assert restarted.reason_codes == (ck.CHAMPION_PAPER_IDLE_AFTER_KILL, HARD)
        _no_guard_trip(connection)


def test_k26ii_simultaneous_detection_writes_one_row_with_both_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([Decimal("-0.2")] * 100)
        _drop_equity(connection, T0 + timedelta(days=1))
        before = _count(connection, "SELECT count(*) FROM paper_strategy_activation_events")
        result = governor.reconcile(now=T0 + timedelta(days=2))
        assert result.reason_codes == (*ck.KILL_CODES, HARD)
        assert _count(connection, "SELECT count(*) FROM paper_strategy_activation_events") == (
            before + 1)
        restarted = PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=3))
        assert restarted.reason_codes == (ck.CHAMPION_PAPER_IDLE_AFTER_KILL, HARD)
        _no_guard_trip(connection)


def test_k26iii_k27_kill_first_then_the_hard_freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([Decimal("-0.2")] * 100)
        assert governor.reconcile(now=T0 + timedelta(days=2)).reason_codes == ck.KILL_CODES
        kill_row = _latest(connection)
        # k27: the owner tool refuses a kill row.
        assert _refusal(governor, T0 + timedelta(days=2, hours=1)) == (
            promotion.REACTIVATION_CHECKPOINT_KILL,)
        _drop_equity(connection, T0 + timedelta(days=3))
        combined = governor.reconcile(now=T0 + timedelta(days=4))
        assert (combined.status, combined.reason_codes) == ("COMPLETE", (*ck.KILL_CODES, HARD))
        for day in (5, 6):
            again = PostgresPaperStrategyGovernor(factory).reconcile(
                now=T0 + timedelta(days=day))
            assert (again.status, again.reason_codes) == (
                "DEFERRED", (ck.CHAMPION_PAPER_IDLE_AFTER_KILL, HARD))
        assert _rows_with(connection, HARD) == 1  # one combined row, never a plain one
        assert _count(connection, "SELECT count(*) FROM paper_strategy_activation_events "
                                  "WHERE reason_codes = CAST(:codes AS jsonb)",
                      codes=f'["{HARD}"]') == 0
        assert _latest(connection)["reason_codes"] == [*ck.KILL_CODES, HARD]
        audit = connection.execute(text(
            "SELECT event_data FROM audit_events WHERE action=:action"),
            {"action": ck.KILL_HARD_FREEZE_AUDIT_ACTION}).scalar_one()
        assert audit["kill_activation_event_id"] == str(kill_row["id"])
        assert audit["breach_record_id"] == str(_records(connection, ck.KIND_BREACH)[0]["id"])
        assert _refusal(governor, T0 + timedelta(days=7)) == (
            promotion.REACTIVATION_CHECKPOINT_KILL, promotion.REACTIVATION_HARD_FREEZE)
        with factory() as session:
            assert promotion._performance_trips_since_authorization(
                session, strategy_version_id=active["strategy_version_id"]) == 0  # k23
        _no_guard_trip(connection)
        # The combined row's mail shows the original kill's figures and its outstanding
        # snapshot, fetched through the original kill activation id (GPT section 16).
        assert PostgresNotificationRepository(factory).enqueue_strategy_activation_events(
            recipient_hash=RECIPIENT, not_before=T0 + timedelta(days=1),
            now=T0 + timedelta(days=8)) == 2
        kill_mail, combined_mail = _outbox(connection)
        assert "hard freeze" not in kill_mail["subject"]
        assert "hard freeze" in combined_mail["subject"]
        assert "n/a" not in combined_mail["body"]
        assert "closed trade 100" in combined_mail["body"]
        assert "-0.2000 R" in combined_mail["body"]
        assert "Outstanding entries at detection: 0" in combined_mail["body"]


# --- k28: mail ------------------------------------------------------------------------


def _outbox(connection: Connection) -> list[dict[str, Any]]:
    return [dict(row) for row in connection.execute(text(
        "SELECT source_type, priority, subject, body, dedupe_key FROM notification_outbox "
        "WHERE recipient_hash = :recipient ORDER BY created_at, dedupe_key"),
        {"recipient": RECIPIENT}).mappings()]


def test_k28_kill_mails_as_a_freeze_and_a_pass_reading_mails_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        repository = PostgresNotificationRepository(factory)
        not_before = T0 + timedelta(minutes=1)  # after the research activation mail
        plans.add([Decimal("0.1")] * 100)
        governor.reconcile(now=T0 + timedelta(days=2))
        assert [row["status"] for row in _records(connection, ck.KIND_READING_100)] == ["PASS"]
        assert repository.enqueue_strategy_activation_events(
            recipient_hash=RECIPIENT, not_before=not_before, now=T0 + timedelta(days=2)) == 0
        assert _outbox(connection) == []
        plans.add([Decimal("-5")] * 10)  # cumulative 10 - 50 = -40 over 110: breach
        governor.reconcile(now=T0 + timedelta(days=3))
        assert repository.enqueue_strategy_activation_events(
            recipient_hash=RECIPIENT, not_before=not_before, now=T0 + timedelta(days=3)) == 1
        [mail] = _outbox(connection)
        assert mail["priority"] == "P1" and "KILLED" in mail["subject"]
        assert "Paper stays idle until a separately registered and approved replacement" in (
            mail["body"])
        assert "Outstanding entries at detection: 0" in mail["body"]
        assert repository.enqueue_strategy_activation_events(
            recipient_hash=RECIPIENT, not_before=not_before, now=T0 + timedelta(days=4)) == 0


def test_k28_one_incident_one_p1_mail_and_off_sends_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        not_before = T0 + timedelta(minutes=1)
        # The gap plan is of the baseline version: the runtime guard of the active
        # version does not see it, Kill 2 pools every version.
        plans.add([Decimal("0.1")] * 104)
        plans.add([None], version_id=active["prior_strategy_version_id"])
        off = PostgresNotificationRepository(factory, policy=NotificationPolicy.from_overrides(
            [("CHECKPOINT_KILL_INCIDENT", "OFF")]))
        first = governor.reconcile(now=T0 + timedelta(days=2))
        assert ck.KILL2_UNKNOWN_INCIDENT_OPEN in first.reason_codes
        assert off.enqueue_strategy_activation_events(
            recipient_hash=RECIPIENT, not_before=not_before, now=T0 + timedelta(days=2)) == 0
        repository = PostgresNotificationRepository(factory)  # default: ON (owner line 3)
        for day in (2, 3):
            governor.reconcile(now=T0 + timedelta(days=day))
            repository.enqueue_strategy_activation_events(
                recipient_hash=RECIPIENT, not_before=not_before, now=T0 + timedelta(days=day))
        [mail] = _outbox(connection)
        [incident] = _records(connection, ck.KIND_GAP_OPENED)
        assert mail["source_type"] == "PAPER_CHECKPOINT_KILL_INCIDENT"
        assert mail["priority"] == "P1" and "UNKNOWN" in mail["subject"]
        assert mail["dedupe_key"].startswith(f"checkpoint-kill-incident:{incident['id']}:")
        # The escalation deadline runs from detection (14.1 item 5).
        deadline = ck.escalation_deadline(
            ck.session_runner(connection), detected_at=incident["detected_at"])
        assert deadline is not None and deadline.isoformat() in mail["body"]


# --- k29, k45: the read-only render script --------------------------------------------


def _render(connection: Connection, at: datetime) -> tuple[str, list[str]]:
    from scripts.render_kill_assessment import render

    statements: list[str] = []

    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        statements.append(sql)
        return [dict(row) for row in connection.execute(text(sql), dict(params)).mappings()]

    return render(run, now=at), statements


def test_k29_k45_render_is_read_only_and_separates_execution_from_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, _factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([Decimal("-0.2")] * 100)
        kill_at = T0 + timedelta(days=2)
        governor.reconcile(now=kill_at)
        audit_before = connection.execute(text(
            "SELECT event_data FROM audit_events WHERE action=:action"),
            {"action": ck.KILL_RECORDED_AUDIT_ACTION}).scalar_one()
        # k45: an entry executed before the kill and confirmed after it.
        late_plan = plans.plan(state="ACTIVE")
        plans.fill(late_plan, "ENTRY", Decimal("100"), kill_at - timedelta(minutes=5),
                   observed=kill_at + timedelta(minutes=7), quantity=5)
        counts = {table: _count(connection, f"SELECT count(*) FROM {table}") for table in (
            "paper_checkpoint_kill_assessments", "paper_strategy_activation_events",
            "audit_events", "notification_outbox")}
        output, statements = _render(connection, kill_at + timedelta(hours=1))
        # k29: every statement is a read and nothing changed.
        assert statements and all(
            sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql in statements)
        assert counts == {table: _count(connection, f"SELECT count(*) FROM {table}")
                          for table in counts}
        assert "BREACH" in output and "NOT STORED" in output
        assert "entry fills observed after detection: 1" in output
        executed = (kill_at - timedelta(minutes=5)).isoformat()
        observed = (kill_at + timedelta(minutes=7)).isoformat()
        assert f"executed_at {executed} observed_at {observed}" in output
        assert "does not establish the eventual late-fill count" in output
        # The detection snapshot is not revised by the later confirmation.
        assert connection.execute(text(
            "SELECT event_data FROM audit_events WHERE action=:action"),
            {"action": ck.KILL_RECORDED_AUDIT_ACTION}).scalar_one() == audit_before


# --- k30: UNKNOWN, gaps and their resolution -------------------------------------------


def test_k30i_unknown_at_100_then_resolved_to_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([Decimal("0.1")] * 49)
        [missing] = plans.add([None], version_id=active["prior_strategy_version_id"])
        plans.add([Decimal("0.1")] * 50)
        governor.reconcile(now=T0 + timedelta(days=2))
        assert [row["status"] for row in _records(connection, ck.KIND_READING_100_UNKNOWN)] == [
            "UNKNOWN"]
        assert not _records(connection, ck.KIND_READING_100)
        [incident] = _records(connection, ck.KIND_GAP_OPENED)
        assert incident["triggering_trade_count"] == 50
        assert incident["triggering_plan_id"] == missing
        assert incident["unknown_reasons"][0]["reasons"] == ["PAPER_PERFORMANCE_NO_EXIT_FILLS"]
        # Restart; the same evidence writes nothing new.
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=3))
        assert len(_records(connection)) == 2
        plans.exit_fill(missing, Decimal("0.1"))
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=4))
        [reading] = _records(connection, ck.KIND_READING_100)
        assert reading["status"] == "PASS" and reading["average_r"] == Decimal("0.1")
        [resolved] = _records(connection, ck.KIND_GAP_RESOLVED)
        assert resolved["resolves_id"] == incident["id"]
        assert len(_records(connection, ck.KIND_READING_100_UNKNOWN)) == 1
        assert not _records(connection, ck.KIND_BREACH)


def test_k30ii_unknown_at_100_then_resolved_to_a_breach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([Decimal("-0.1")] * 49)
        [missing] = plans.add([None], version_id=active["prior_strategy_version_id"])
        plans.add([Decimal("-0.1")] * 50)
        held = governor.reconcile(now=T0 + timedelta(days=2))
        assert held.action != "FROZEN" or KILL not in held.reason_codes
        assert not _records(connection, ck.KIND_BREACH)
        plans.exit_fill(missing, Decimal("-0.5"))
        killed = PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=3))
        assert killed.reason_codes == ck.KILL_CODES
        [reading] = _records(connection, ck.KIND_READING_100)
        [breach] = _records(connection, ck.KIND_BREACH)
        assert reading["status"] == "BREACH" and breach["triggering_trade_count"] == 100
        assert breach["cumulative_r"] == Decimal("-10.4")
        assert len(_records(connection, ck.KIND_GAP_RESOLVED)) == 1


def test_k30iii_pass_at_100_then_a_gap_at_104(monkeypatch: pytest.MonkeyPatch) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([Decimal("0.1")] * 100)
        governor.reconcile(now=T0 + timedelta(days=2))
        [reading] = _records(connection, ck.KIND_READING_100)
        plans.add([Decimal("0.1")] * 3)
        plans.add([None], version_id=active["prior_strategy_version_id"])
        for day in (3, 4, 5):
            PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=day))
        assert _records(connection, ck.KIND_READING_100) == [reading]
        [incident] = _records(connection, ck.KIND_GAP_OPENED)
        assert incident["triggering_trade_count"] == 104
        assert not _records(connection, ck.KIND_READING_100_UNKNOWN)


def test_k30iv_breach_at_102_then_a_gap_at_105(monkeypatch: pytest.MonkeyPatch) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([Decimal("-0.1")] * 101 + [Decimal("-0.5"), Decimal("1"), Decimal("1")])
        plans.add([None], version_id=active["prior_strategy_version_id"])
        result = governor.reconcile(now=T0 + timedelta(days=2))
        assert result.reason_codes == ck.KILL_CODES
        [breach] = _records(connection, ck.KIND_BREACH)
        assert breach["triggering_trade_count"] == 102
        [incident] = _records(connection, ck.KIND_GAP_OPENED)
        assert incident["triggering_trade_count"] == 105
        restarted = PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=3))
        assert restarted.reason_codes[0] == ck.CHAMPION_PAPER_IDLE_AFTER_KILL


# --- k31: a late close with an earlier time ---------------------------------------------


def test_k31_late_close_with_an_earlier_time_is_a_finding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([Decimal("-0.2")] * 100)
        governor.reconcile(now=T0 + timedelta(days=2))
        stored = {row["kind"]: row for row in _records(connection)}
        # Journaled after the later closes, with an earlier lifecycle close time.
        [late] = plans.add([Decimal("-1")], closed_at=T0 + timedelta(minutes=30))
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=3))
        findings = _records(connection, ck.KIND_FINDING)
        assert {row["resolves_id"] for row in findings} == {
            stored[ck.KIND_READING_100]["id"], stored[ck.KIND_BREACH]["id"]}
        for finding in findings:
            reconstructed = finding["finding"]["reconstructed_plan_ids"]
            assert reconstructed[0] == str(late) and len(reconstructed) == 100
            assert finding["finding"]["stored_rows_unchanged"] is True
            assert finding["evidence_hash"] != stored[finding["finding"]["checked_kind"]][
                "evidence_hash"]
        breach_finding = next(row for row in findings
                              if row["resolves_id"] == stored[ck.KIND_BREACH]["id"])
        assert breach_finding["finding"]["fresh_earliest_breach"]["n"] == 100
        # The stored rows are unchanged and the kill stays.
        for kind in (ck.KIND_READING_100, ck.KIND_BREACH):
            assert _records(connection, kind) == [stored[kind]]
        assert _latest(connection)["reason_codes"] == list(ck.KILL_CODES)
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=4))
        assert len(_records(connection, ck.KIND_FINDING)) == 2  # idempotent


# --- k30/k31 combined (W-47 B2): a PASS at 100, then a late earlier close with no R -----


def test_k30_k31_pass_at_100_then_a_late_earlier_close_without_r_is_recorded_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _kill_release(monkeypatch) as (connection, factory, governor, active):
        plans = _Plans(connection, active["strategy_version_id"])
        plans.add([Decimal("0.1")] * 100)
        governor.reconcile(now=T0 + timedelta(days=2))
        [reading] = _records(connection, ck.KIND_READING_100)
        assert reading["status"] == "PASS"
        assert not _records(connection, ck.KIND_READING_100_UNKNOWN)
        # Journaled after the later closes, with an earlier close time and no exit fill:
        # the missing R now sits at position 1 of the first 100.
        [late] = plans.add([None], version_id=active["prior_strategy_version_id"],
                           closed_at=T0 + timedelta(minutes=30))
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=3))
        [unknown] = _records(connection, ck.KIND_READING_100_UNKNOWN)
        assert unknown["status"] == "UNKNOWN" and unknown["triggering_trade_count"] == 100
        assert unknown["average_r"] is None and unknown["cumulative_r"] is None
        assert unknown["idempotency_key"] == (
            f"kill2:{ck.KIND_READING_100_UNKNOWN}:{unknown['evidence_hash']}")
        assert [item["plan_id"] for item in unknown["unknown_reasons"]] == [str(late)]
        [incident] = _records(connection, ck.KIND_GAP_OPENED)
        assert incident["triggering_plan_id"] == late
        assert incident["triggering_trade_count"] == 1
        [finding] = _records(connection, ck.KIND_FINDING)
        assert finding["resolves_id"] == reading["id"]
        assert finding["evidence_hash"] == unknown["evidence_hash"]
        assert finding["finding"]["reconstructed_plan_ids"][0] == str(late)
        assert _records(connection, ck.KIND_READING_100) == [reading]
        # Restart with the same evidence: nothing new, no duplicate UNKNOWN.
        before = _records(connection)
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=4))
        assert _records(connection) == before
        # Resolution: the re-walk resolves the incident and checks the fresh prefix again.
        plans.exit_fill(late, Decimal("0.1"))
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=5))
        assert _records(connection, ck.KIND_READING_100) == [reading]
        assert _records(connection, ck.KIND_READING_100_UNKNOWN) == [unknown]
        assert _records(connection, ck.KIND_GAP_OPENED) == [incident]
        [resolved] = _records(connection, ck.KIND_GAP_RESOLVED)
        assert resolved["resolves_id"] == incident["id"]
        assert resolved["status"] == "PASS" and resolved["triggering_trade_count"] == 101
        findings = _records(connection, ck.KIND_FINDING)
        assert findings[0] == finding and len(findings) == 2
        fresh = findings[1]
        assert fresh["resolves_id"] == reading["id"]
        assert fresh["evidence_hash"] not in {reading["evidence_hash"],
                                              unknown["evidence_hash"]}
        assert fresh["finding"]["reconstructed_plan_ids"][0] == str(late)
        assert not _records(connection, ck.KIND_BREACH)
        # A further restart after resolution writes nothing.
        settled = _records(connection)
        PostgresPaperStrategyGovernor(factory).reconcile(now=T0 + timedelta(days=6))
        assert _records(connection) == settled
