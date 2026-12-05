"""W-36 amendment B on PostgreSQL: pause, automatic resume, trip count and windows.

Each test pins RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION itself and rolls back (or drops
its disposable schema), so nothing stays in the append-only journals.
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
from sqlalchemy.orm import Session, sessionmaker
from test_paper_research_activation import REQUEST, _seed_baseline

from swing_trading_assistant.notifier import PostgresNotificationRepository
from swing_trading_assistant.strategy import paper_autopilot, promotion
from swing_trading_assistant.strategy.activation import PostgresPaperStrategyAuthority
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
)
T0 = datetime(2055, 2, 1, 16, tzinfo=UTC)
# A synthetic market holiday inside the first pause (a weekday).
HOLIDAY = date(2055, 2, 9)
EVENTS = "SELECT count(*) FROM paper_strategy_activation_events"


def _sessions(start: date, end: date) -> list[date]:
    days, day = [], start
    while day <= end:
        if day.weekday() < 5 and day != HOLIDAY:
            days.append(day)
        day += timedelta(days=1)
    return days


def _store_calendar(connection: Connection, start: date, end: date) -> None:
    for day in _sessions(start, end):
        connection.execute(text(
            "INSERT INTO market_sessions (session_date,open_at,close_at,source,"
            "calendar_version,ingested_at) VALUES (:day,:open,:close,'alpaca','alpaca-v2',:at)"
        ), {
            "day": day, "at": T0,
            "open": datetime(day.year, day.month, day.day, 14, 30, tzinfo=UTC),
            "close": datetime(day.year, day.month, day.day, 21, tzinfo=UTC),
        })


def _seed_plans(
    connection: Connection, version_id: object, *, signal_session: date,
    first_close: datetime, values: list[Decimal],
) -> None:
    """Closed Champion Paper plans entered at 100, stop 95: R = (exit - 100) / 5."""
    for number, r_value in enumerate(values):
        closed = first_close + timedelta(minutes=10 * number)
        instrument, signal, plan = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        connection.execute(text("INSERT INTO instruments (id,symbol) VALUES (:id,:symbol)"),
                           {"id": instrument, "symbol": f"B{plan.hex[:6].upper()}"})
        connection.execute(text(
            "INSERT INTO signals (id,instrument_id,strategy_version_id,signal_session) "
            "VALUES (:id,:instrument,:version,:session)"
        ), {"id": signal, "instrument": instrument, "version": version_id,
            "session": signal_session})
        connection.execute(text(
            "INSERT INTO trade_plans (id,signal_id,initial_stop,portfolio,state) "
            "VALUES (:id,:signal,95,'CHAMPION_PAPER','CLOSED')"
        ), {"id": plan, "signal": signal})
        connection.execute(text(
            "INSERT INTO paper_exit_events (id,trade_plan_id,phase,occurred_at) "
            "VALUES (:id,:plan,'CLOSED',:closed)"
        ), {"id": uuid.uuid4(), "plan": plan, "closed": closed})
        for purpose, price, executed in (
            ("ENTRY", Decimal("100"), closed - timedelta(days=1)),
            ("EXIT_SUBMIT_MARKET_SELL", Decimal("100") + 5 * r_value, closed),
        ):
            intent = uuid.uuid4()
            connection.execute(text(
                "INSERT INTO order_intents (id,trade_plan_id,purpose) VALUES (:id,:plan,:p)"
            ), {"id": intent, "plan": plan, "p": purpose})
            connection.execute(text(
                "INSERT INTO paper_fill_observations "
                "(id,order_intent_id,broker,quantity,price,executed_at) "
                "VALUES (:id,:intent,'ALPACA_PAPER',10,:price,:executed)"
            ), {"id": uuid.uuid4(), "intent": intent, "price": price, "executed": executed})


def _observe_equity(connection: Connection, at: datetime, equity: int = 100000) -> None:
    connection.execute(text(
        "INSERT INTO paper_account_observations (id,portfolio_id,broker,is_complete,cash,"
        "equity,non_marginable_buying_power,trading_blocked,account_blocked,"
        "trade_suspended_by_user,broker_observed_at,ingested_at,content_hash) "
        "SELECT :id, portfolio.id, 'ALPACA_PAPER', true, :equity, :equity, :equity, false, "
        "false, false, :at, :at, :hash FROM portfolios portfolio "
        "WHERE portfolio.portfolio_key = 'CHAMPION_PAPER'"
    ), {"id": uuid.uuid4(), "at": at, "equity": equity, "hash": uuid.uuid4().hex * 2})


def _count(connection: Connection, sql: str) -> int:
    return int(connection.execute(text(sql)).scalar_one())


def _guard_event(connection: Connection, action: str) -> dict[str, Any]:
    value = connection.execute(text(
        "SELECT event_data FROM audit_events WHERE action = :action "
        "ORDER BY occurred_at DESC, id DESC LIMIT 1"
    ), {"action": action}).scalar_one()
    assert isinstance(value, dict)
    return value


@contextmanager
def _research_release(
    monkeypatch: pytest.MonkeyPatch, *, equity: bool = True,
) -> Iterator[tuple[Connection, sessionmaker[Session], PostgresPaperStrategyGovernor, Any]]:
    """An owner-research release activated at T0, its trades in temporary tables."""
    monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date(2000, 1, 3))
    # The switch gate has its own tests; here it is satisfied unless a test says not.
    monkeypatch.setattr(promotion, "_switch_safety_reasons", lambda session, now: ())
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as outer:
            for table in _SHADOWED:
                connection.execute(text(f"CREATE TEMP TABLE {table} ON COMMIT DROP AS "
                                        f"SELECT * FROM public.{table} WITH NO DATA"))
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
            yield connection, factory, governor, experiment["strategy_version_id"]
            outer.rollback()
    finally:
        engine.dispose()


def _trip(
    connection: Connection, governor: PostgresPaperStrategyGovernor, version_id: object, *,
    signal_session: date, first_close: datetime, at: datetime,
    values: list[Decimal] | None = None,
) -> StrategyActivationCycleResult:
    _seed_plans(connection, version_id, signal_session=signal_session,
                first_close=first_close, values=values or [Decimal("-0.25")] * 30)
    return governor.reconcile(now=at)


def _resume_not_before(connection: Connection) -> datetime:
    return datetime.fromisoformat(
        _guard_event(connection, promotion.GUARD_PAUSED_AUDIT_ACTION)["resume_not_before"])


def test_pg_two_pauses_resume_and_the_third_trip_waits_for_the_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _research_release(monkeypatch) as (connection, factory, governor, version_id):
        # 29 closed plans at -1 R: not enough to judge.
        _seed_plans(connection, version_id, signal_session=date(2055, 1, 27),
                    first_close=T0 + timedelta(hours=1), values=[Decimal("-1")] * 29)
        early = governor.reconcile(now=T0 + timedelta(hours=8))
        assert early.assessment_status == "INSUFFICIENT"
        # One more closed plan at +1.75 R makes 30 with a mean of about -0.91 R: trip 1.
        tripped_at = datetime(2055, 2, 2, 19, tzinfo=UTC)  # before that session's cut
        first = _trip(connection, governor, version_id, signal_session=date(2055, 1, 28),
                      first_close=T0 + timedelta(hours=9), at=tripped_at,
                      values=[Decimal("1.75")])
        assert (first.status, first.action, first.reason_codes) == (
            "COMPLETE", "FROZEN",
            (promotion.RUNTIME_GUARD_TIMED_PAUSE, promotion.PAUSE_TRIGGER_REASON))
        paused = _guard_event(connection, promotion.GUARD_PAUSED_AUDIT_ACTION)
        assert paused["trip_number"] == 1
        # Five scheduled sessions from the trip's own session, across the holiday.
        assert paused["paused_signal_sessions"] == [
            "2055-02-02", "2055-02-03", "2055-02-04", "2055-02-05", "2055-02-08"]
        assert paused["first_resume_signal_session"] == "2055-02-10"
        resume_at = _resume_not_before(connection)
        assert resume_at == datetime(2055, 2, 10, 21, 20, tzinfo=UTC)

        events = _count(connection, EVENTS)
        for now in (tripped_at + timedelta(minutes=15), resume_at - timedelta(seconds=1)):
            held = governor.reconcile(now=now)
            assert (held.status, held.reason_codes) == (
                "DEFERRED", (promotion.RUNTIME_GUARD_PAUSED_AWAITING_RESUME,))
        assert _count(connection, EVENTS) == events

        resumed = governor.reconcile(now=resume_at)
        assert (resumed.status, resumed.action, resumed.reason_codes) == (
            "COMPLETE", "EXPERIMENTAL",
            (promotion.OWNER_RESEARCH_REASON, promotion.RUNTIME_GUARD_AUTOMATIC_RESUME))
        assert _count(connection, EVENTS) == events + 1
        assert PostgresPaperStrategyAuthority(factory).active_release().parameters == (
            RESEARCH_PARAMETERS)
        assert _guard_event(connection, promotion.GUARD_RESUMED_AUDIT_ACTION)[
            "resume_signal_session"] == "2055-02-10"

        # A plan signalled before the pause and closed after the resume counts in the
        # cumulative record only; the new window counts by signal session.
        _seed_plans(connection, version_id, signal_session=date(2055, 2, 1),
                    first_close=resume_at + timedelta(hours=1), values=[Decimal("-1")])
        window = governor.reconcile(now=resume_at + timedelta(hours=2))
        assert window.assessment_status == "INSUFFICIENT"
        metrics = connection.execute(text(
            "SELECT metrics FROM paper_strategy_runtime_assessments "
            "ORDER BY created_at DESC LIMIT 1")).scalar_one()
        assert metrics["guard_window_signal_session"] == "2055-02-10"
        assert metrics["closed_trades"] == 0
        assert metrics["policy_version"] == "paper-runtime-pause-v2"
        with factory() as session:
            active = promotion._latest_activation(session)
            assert active is not None
            cumulative = promotion._assess_promoted_release(
                session, active=active, now=resume_at, guard_window=False)
        assert cumulative.metrics["closed_trades"] == 31

        # Trip 2 inside the new window, then its own resume.
        second = _trip(connection, governor, version_id, signal_session=date(2055, 2, 10),
                       first_close=resume_at + timedelta(days=1), at=resume_at + timedelta(days=2),
                       values=[Decimal("-0.5")] * 30)
        assert second.reason_codes[0] == promotion.RUNTIME_GUARD_TIMED_PAUSE
        assert _guard_event(connection, promotion.GUARD_PAUSED_AUDIT_ACTION)["trip_number"] == 2
        second_resume = _resume_not_before(connection)
        assert governor.reconcile(now=second_resume).status == "COMPLETE"
        resume_session = date.fromisoformat(_guard_event(
            connection, promotion.GUARD_RESUMED_AUDIT_ACTION)["resume_signal_session"])

        # Trip 3 freezes and the automatic resume refuses it.
        third = _trip(connection, governor, version_id, signal_session=resume_session,
                      first_close=second_resume + timedelta(days=1),
                      at=second_resume + timedelta(days=2), values=[Decimal("-0.5")] * 30)
        assert third.reason_codes == (
            promotion.RUNTIME_GUARD_THIRD_TRIP_FREEZE, promotion.PAUSE_TRIGGER_REASON)
        frozen = _guard_event(connection, promotion.GUARD_TRIP_FROZEN_AUDIT_ACTION)
        assert (frozen["trip_number"], frozen["automatic_resume_possible"]) == (3, False)
        events = _count(connection, EVENTS)
        later = governor.reconcile(now=second_resume + timedelta(days=30))
        assert later.reason_codes == (promotion.FROZEN_AWAITING_OWNER_REACTIVATION,)
        assert _count(connection, EVENTS) == events

        # The trip count survives a restart: a fresh factory and governor, same database.
        restarted = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        with restarted() as session:
            assert promotion._performance_trips_since_authorization(
                session, strategy_version_id=version_id) == 3
        assert PostgresPaperStrategyGovernor(restarted).reconcile(
            now=second_resume + timedelta(days=31)
        ).reason_codes == (promotion.FROZEN_AWAITING_OWNER_REACTIVATION,)

        # The owner re-activation tool works on the third-trip freeze and resets the count.
        request = {"approval_reference": "owner-w36b-third-trip",
                   "expected_version": RESEARCH_VERSION,
                   "expected_parameter_hash": RESEARCH_PARAMETERS.parameter_hash}
        owner_at = second_resume + timedelta(days=32)
        assert governor.reactivate_frozen_release(now=owner_at, **request).status == "READY"
        done = governor.reactivate_frozen_release(now=owner_at, execute=True, **request)
        assert (done.status, done.action) == ("COMPLETE", "EXPERIMENTAL")
        with factory() as session:
            assert promotion._performance_trips_since_authorization(
                session, strategy_version_id=version_id) == 0
        # The owner window counts by close time again.
        governor.reconcile(now=owner_at + timedelta(minutes=5))
        metrics = connection.execute(text(
            "SELECT metrics FROM paper_strategy_runtime_assessments "
            "ORDER BY created_at DESC LIMIT 1")).scalar_one()
        assert metrics["guard_window_start"] == owner_at.isoformat()
        assert "guard_window_signal_session" not in metrics

        # Each pause, resume and the third trip is mailed immediately.
        assert PostgresNotificationRepository(factory).enqueue_strategy_activation_events(
            recipient_hash="0" * 64, not_before=tripped_at - timedelta(seconds=1),
            now=owner_at + timedelta(minutes=10),
        ) == 6
        subjects = [row[0] for row in connection.execute(text(
            "SELECT subject FROM notification_outbox "
            "WHERE source_type='PAPER_STRATEGY_ACTIVATION' ORDER BY created_at, id"))]
        assert sum("paused (timed, trip 1)" in s for s in subjects) == 1
        assert sum("paused (timed, trip 2)" in s for s in subjects) == 1
        assert sum("resumed after timed pause" in s for s in subjects) == 2
        assert sum("third guard trip" in s for s in subjects) == 1
        assert sum("switched back on" in s for s in subjects) == 1


def test_pg_failed_resume_checks_hold_the_pause_until_they_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _research_release(monkeypatch, equity=False) as (
        connection, _factory, governor, version_id,
    ):
        tripped_at = datetime(2055, 2, 2, 19, tzinfo=UTC)
        first = _trip(connection, governor, version_id, signal_session=date(2055, 1, 28),
                      first_close=T0 + timedelta(hours=1), at=tripped_at)
        assert first.reason_codes[0] == promotion.RUNTIME_GUARD_TIMED_PAUSE
        resume_at = _resume_not_before(connection)
        events = _count(connection, EVENTS)

        # No account observation: the drawdown is unknown, so it stays paused.
        unknown = governor.reconcile(now=resume_at)
        assert unknown.status == "DEFERRED"
        assert paper_autopilot.ACCOUNT_DRAWDOWN_UNKNOWN_REASON in unknown.reason_codes
        deferred = _guard_event(connection, promotion.GUARD_RESUME_DEFERRED_AUDIT_ACTION)
        assert paper_autopilot.ACCOUNT_DRAWDOWN_UNKNOWN_REASON in deferred["reason_codes"]
        # The same failure later in the same session adds no second record.
        governor.reconcile(now=resume_at + timedelta(minutes=15))
        assert _count(connection, "SELECT count(*) FROM audit_events WHERE action = "
                                  f"'{promotion.GUARD_RESUME_DEFERRED_AUDIT_ACTION}'") == 1

        # Switch safety fails: still paused, a new reason recorded.
        _observe_equity(connection, resume_at)
        monkeypatch.setattr(
            promotion, "_switch_safety_reasons",
            lambda session, now: ("PAPER_STRATEGY_SWITCH_DEFERRED_CIRCUIT_BREAKER",))
        breaker = governor.reconcile(now=resume_at + timedelta(minutes=30))
        assert "PAPER_STRATEGY_SWITCH_DEFERRED_CIRCUIT_BREAKER" in breaker.reason_codes
        assert _count(connection, EVENTS) == events

        # Every check passes before a later cut: it resumes.
        monkeypatch.setattr(promotion, "_switch_safety_reasons", lambda session, now: ())
        resumed = governor.reconcile(now=resume_at + timedelta(hours=1))
        assert (resumed.status, resumed.action) == ("COMPLETE", "EXPERIMENTAL")
        assert _count(connection, EVENTS) == events + 1


def test_pg_hard_freeze_during_a_pause_is_never_resumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _research_release(monkeypatch) as (connection, _factory, governor, version_id):
        tripped_at = datetime(2055, 2, 2, 19, tzinfo=UTC)
        _trip(connection, governor, version_id, signal_session=date(2055, 1, 28),
              first_close=T0 + timedelta(hours=1), at=tripped_at)
        resume_at = _resume_not_before(connection)
        _observe_equity(connection, tripped_at + timedelta(days=1), equity=84000)
        hard = governor.reconcile(now=tripped_at + timedelta(days=1, hours=1))
        assert hard.reason_codes == (paper_autopilot.HARD_FREEZE_REASON,)
        later = governor.reconcile(now=resume_at + timedelta(days=1))
        assert later.reason_codes == (paper_autopilot.HARD_FREEZE_REASON,)
        refused = governor.reactivate_frozen_release(
            now=resume_at + timedelta(days=1), approval_reference="owner-w36b-hard",
            expected_version=RESEARCH_VERSION,
            expected_parameter_hash=RESEARCH_PARAMETERS.parameter_hash)
        assert refused.reason_codes == (promotion.REACTIVATION_HARD_FREEZE,)


def test_pg_owner_reactivation_during_a_pause_starts_a_new_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _research_release(monkeypatch) as (connection, factory, governor, version_id):
        tripped_at = datetime(2055, 2, 2, 19, tzinfo=UTC)
        _trip(connection, governor, version_id, signal_session=date(2055, 1, 28),
              first_close=T0 + timedelta(hours=1), at=tripped_at)
        request = {"approval_reference": "owner-w36b-during-pause",
                   "expected_version": RESEARCH_VERSION,
                   "expected_parameter_hash": RESEARCH_PARAMETERS.parameter_hash}
        owner_at = tripped_at + timedelta(days=1)
        assert governor.reactivate_frozen_release(now=owner_at, **request).status == "READY"
        done = governor.reactivate_frozen_release(now=owner_at, execute=True, **request)
        assert (done.status, done.action) == ("COMPLETE", "EXPERIMENTAL")
        # Plans of the old window closed before the re-activation no longer count; a
        # new trip under the owner's window is trip 1 again.
        assert governor.reconcile(now=owner_at + timedelta(minutes=5)).assessment_status == (
            "INSUFFICIENT")
        again = _trip(connection, governor, version_id, signal_session=date(2055, 2, 1),
                      first_close=owner_at + timedelta(hours=1),
                      at=owner_at + timedelta(days=1))
        assert again.reason_codes[0] == promotion.RUNTIME_GUARD_TIMED_PAUSE
        assert _guard_event(connection, promotion.GUARD_PAUSED_AUDIT_ACTION)["trip_number"] == 1
        with factory() as session:
            assert promotion._performance_trips_since_authorization(
                session, strategy_version_id=version_id) == 1


def test_pg_switch_off_five_losses_still_freeze_for_the_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _research_release(monkeypatch) as (connection, _factory, governor, version_id):
        monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date.max)
        frozen = _trip(connection, governor, version_id, signal_session=date(2055, 1, 28),
                       first_close=T0 + timedelta(hours=1), at=T0 + timedelta(days=1),
                       values=[Decimal("-0.6")] * 5)
        assert (frozen.action, frozen.reason_codes) == (
            "FROZEN", ("PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED",))
        metrics = connection.execute(text(
            "SELECT metrics FROM paper_strategy_runtime_assessments "
            "ORDER BY created_at DESC LIMIT 1")).scalar_one()
        assert metrics["policy_version"] == "paper-runtime-rollback-v1"
        assert _count(connection, "SELECT count(*) FROM audit_events "
                                  "WHERE action LIKE 'PAPER_RUNTIME_GUARD_%'") == 0
        held = governor.reconcile(now=T0 + timedelta(days=30))
        assert held.reason_codes == (promotion.FROZEN_AWAITING_OWNER_REACTIVATION,)


# --- race: two governor cycles at the resume point -----------------------------------

VERSION_ID = uuid.UUID(int=0x77)
PRIOR_ID = uuid.UUID(int=0x33)
PARAMETER_HASH = "c" * 64
RACE_PAUSED_AT = datetime(2055, 2, 2, 19, tzinfo=UTC)


def test_pg_two_racing_cycles_append_exactly_one_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = f"guard_resume_race_{uuid.uuid4().hex}"
    admin = create_engine(os.environ["DATABASE_URL"])
    engine = create_engine(
        os.environ["DATABASE_URL"],
        connect_args={"options": f"-c search_path={schema},public -c lock_timeout=10000ms"},
    )
    monkeypatch.setattr(promotion, "RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION", date(2000, 1, 3))

    def latest(session: Session) -> dict[str, Any] | None:
        row = session.execute(text(
            "SELECT id AS activation_event_id, action, strategy_version_id, "
            "prior_strategy_version_id, trial_id, paper_authority, live_authority, "
            "occurred_at, reason_codes FROM paper_strategy_activation_events "
            "ORDER BY occurred_at DESC, id DESC LIMIT 1")).mappings().one_or_none()
        return None if row is None else {
            **dict(row), "version": RESEARCH_VERSION, "parameter_hash": PARAMETER_HASH,
            "trial_hash": None,
        }

    insufficient = RuntimeAssessment(
        status="INSUFFICIENT", reason_codes=("PROMOTED_RUNTIME_SAMPLE_INSUFFICIENT",),
        evidence_cutoff=RACE_PAUSED_AT, evidence_hash="e" * 64,
        metrics={"policy_version": promotion.RUNTIME_GUARD_PAUSE_POLICY_VERSION})
    monkeypatch.setattr(promotion, "_latest_activation", latest)
    monkeypatch.setattr(promotion, "_validate_active_identity", lambda _: None)
    monkeypatch.setattr(promotion, "_account_drawdown", lambda *_a, **_k: Decimal("0.01"))
    monkeypatch.setattr(promotion, "_switch_safety_reasons", lambda session, now: ())
    monkeypatch.setattr(promotion, "_assess_promoted_release", lambda *_a, **_k: insufficient)
    monkeypatch.setattr(promotion, "_apply_autopilot_rollback",
                        lambda _s, *, active, assessment, now: assessment)
    monkeypatch.setattr(promotion, "_persist_assessment", lambda *_a, **_k: None)
    monkeypatch.setattr(promotion, "_next_qualified_challenger", lambda *_a, **_k: None)
    try:
        with admin.begin() as setup:
            setup.execute(text(f'CREATE SCHEMA "{schema}"'))
            for table in ("paper_strategy_activation_events", "audit_events",
                          "market_sessions"):
                setup.execute(text(
                    f'CREATE TABLE "{schema}".{table} (LIKE public.{table} INCLUDING ALL)'))
        factory = sessionmaker(bind=engine)
        with factory.begin() as session:
            connection = session.connection()
            _store_calendar(connection, date(2055, 1, 3), date(2055, 3, 31))
            promotion._append_activation(
                session, strategy_version_id=VERSION_ID, prior_strategy_version_id=PRIOR_ID,
                trial_id=None, action="EXPERIMENTAL",
                reason_codes=(promotion.OWNER_RESEARCH_REASON,), paper_authority=True,
                now=RACE_PAUSED_AT - timedelta(days=8), identity_suffix="race-activation")
            pause_id = promotion._append_activation(
                session, strategy_version_id=VERSION_ID, prior_strategy_version_id=PRIOR_ID,
                trial_id=None, action="FROZEN",
                reason_codes=(promotion.RUNTIME_GUARD_TIMED_PAUSE,
                              promotion.PAUSE_TRIGGER_REASON),
                paper_authority=False, now=RACE_PAUSED_AT, identity_suffix="race-pause")
            promotion._record_performance_trip(
                session, active={"version": RESEARCH_VERSION, "parameter_hash": PARAMETER_HASH},
                assessment=insufficient, frozen_event_id=pause_id, trip_number=1,
                now=RACE_PAUSED_AT)
        with factory() as session:
            schedule = promotion._pause_schedule(session, paused_at=RACE_PAUSED_AT)
        assert schedule is not None
        at = schedule.resume_not_before + timedelta(minutes=1)
        barrier = Barrier(2)

        def cycle() -> StrategyActivationCycleResult:
            governor = PostgresPaperStrategyGovernor(sessionmaker(bind=engine))
            barrier.wait(timeout=10)
            return governor.reconcile(now=at)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result(timeout=30)
                       for future in [pool.submit(cycle), pool.submit(cycle)]]
        assert sorted(result.status for result in results) == ["COMPLETE", "IDLE"]
        with admin.connect() as check:
            resumes = check.execute(text(
                f'SELECT count(*) FROM "{schema}".paper_strategy_activation_events '
                "WHERE reason_codes @> CAST(:code AS jsonb)"
            ), {"code": f'["{promotion.RUNTIME_GUARD_AUTOMATIC_RESUME}"]'}).scalar_one()
            newest = check.execute(text(
                f'SELECT reason_codes FROM "{schema}".paper_strategy_activation_events '
                "ORDER BY occurred_at DESC, id DESC LIMIT 1")).scalar_one()
        assert resumes == 1
        assert promotion.RUNTIME_GUARD_AUTOMATIC_RESUME in newest
    finally:
        engine.dispose()
        with admin.begin() as cleanup:
            cleanup.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()
