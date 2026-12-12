"""W-42 / PS-108: what the worker's closed branch does and reports.

C: an exit sell that ended (canceled, expired, rejected) with shares no stop
covers gets the released stop back in the first closed cycle, at 16:05 ET, over
a weekend and after a half-day close. Only that predicate shape restores.
D: a working restore stop over the whole position is a warning overnight.
Owner decisions: Q2 (done_for_day is not terminal; unprotected meanwhile),
Q3 (protected partial mandatory exit is a warning), Q4 (restore despite the
emergency flag), Q6 (a failed restore pages, no retry).
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from test_paper_exit import _frozen_exit, _observation
from test_paper_exit import _plan as _state_plan
from test_ps104_planned_exit_window import (
    _full_exit_pending,
    _settings,
    _snow_plan,
)

from scripts import cloud_healthcheck
from swing_trading_assistant.brokers import AlpacaPaperOrder, PaperOrderSide, client_order_id_for
from swing_trading_assistant.execution import (
    PaperExit,
    PaperExitPhase,
    PaperExitTransition,
    apply_exit_observation,
)
from swing_trading_assistant.execution.paper_exit import PriorProtection
from swing_trading_assistant.worker import (
    CLOSED_SESSION_RESTORED_STOP_WORKING,
    ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS,
    MANDATORY_PARTIAL_REVIEW_REQUIRED,
    PaperExitClosedSessionFacts,
    PaperExitRecoveryBatch,
    PaperExitRecoveryWork,
    _run_exit_supervision,
    closed_exit_sell_protection_restore_required,
)
from swing_trading_assistant.workflows.paper_exit_application import (
    CLOSED_SESSION_PROTECTION_RESTORED,
    ExitApplicationStatus,
    JournaledExitDispatch,
    PaperExitApplicationResult,
    PaperExitBrokerSnapshot,
)

ET = ZoneInfo("America/New_York")
# Wednesday 2026-12-09 16:05 ET; the next regular open is Thursday 09:30 ET.
WEEKDAY = (datetime(2026, 12, 9, 16, 5, tzinfo=ET), datetime(2026, 12, 10, 9, 30, tzinfo=ET))
# Friday 2026-12-11 16:05 ET; the next regular open is Monday 2026-12-14 09:30 ET.
WEEKEND = (datetime(2026, 12, 11, 16, 5, tzinfo=ET), datetime(2026, 12, 14, 9, 30, tzinfo=ET))
# Half-day Friday 2026-11-27 (close 13:00 ET, time exits from 12:45 ET) at 13:05 ET.
HALF_DAY = (datetime(2026, 11, 27, 13, 5, tzinfo=ET), datetime(2026, 11, 30, 9, 30, tzinfo=ET))
STOP = Decimal("90")


def _order(
    client_id: str, *, quantity: int, filled: int = 0, status: str, kind: str = "market",
    broker_id: str | None = None,
) -> AlpacaPaperOrder:
    return AlpacaPaperOrder(
        broker_order_id=broker_id or f"broker-{client_id[-12:]}",
        client_order_id=client_id,
        symbol="AAPL",
        quantity=Decimal(quantity),
        filled_quantity=Decimal(filled),
        side=PaperOrderSide.SELL,
        order_type=kind,
        time_in_force="day" if kind == "market" else "gtc",
        status=status,
        limit_price=None,
        stop_price=STOP if kind == "stop" else None,
        submitted_at="2026-12-09T20:59:00+00:00",
        filled_at=None,
        canceled_at=None,
    )


def _work(exit: PaperExit, plan, dispatches=()) -> PaperExitRecoveryWork:
    return PaperExitRecoveryWork(plan, exit, PaperExitTransition(exit), dispatches)


def _full(position_sold: int = 0, status: str = "expired"):
    """FULL_EXIT_PENDING TIME_EXIT 20 @ stop 90; the market sell ended."""
    plan = _snow_plan()
    exit = _full_exit_pending(plan)
    position = 20 - position_sold
    sell = _order(exit.pending_command_id, quantity=20, filled=position_sold, status=status)
    canceled = _order("old-stop", quantity=20, status="canceled", kind="stop")
    working = status in {"new", "accepted", "done_for_day", "partially_filled"}
    return plan, exit, {
        "orders": (canceled, sell), "protective": (), "position": position,
        "available": 0 if working else position, "open_sells": position if working else 0,
        "protected": 0, "stop": None,
    }


def _reduction(filled: int = 0, status: str = "expired"):
    """FIRST_REDUCTION_PENDING q=2 of 5 @ 90, residual stop 3; the half-sell ended."""
    plan = _state_plan()
    frozen = _frozen_exit(plan)
    transition = apply_exit_observation(
        frozen, plan, _observation(plan=plan, observed_at=frozen.last_observed_at
                                   + timedelta(seconds=1), last_trade=Decimal("114")),
    )
    exit = transition.exit
    assert exit.phase is PaperExitPhase.FIRST_REDUCTION_PENDING
    sell = _order(exit.pending_command_id, quantity=2, filled=filled, status=status)
    residual = _order("residual-stop", quantity=3, status="new", kind="stop")
    canceled = _order("old-stop", quantity=5, status="canceled", kind="stop")
    working = status in {"new", "accepted", "done_for_day", "partially_filled"}
    position = 5 - filled
    return plan, exit, {
        "orders": (canceled, residual, sell), "protective": (residual,), "position": position,
        "available": 0 if working else 2 - filled,
        "open_sells": 3 + ((2 - filled) if working else 0), "protected": 3, "stop": STOP,
    }


def _facts(work, at, next_open, shape, *, emergency=False, **changes):
    values = {**shape, **changes}
    snapshot = PaperExitBrokerSnapshot(
        observed_at=at, complete=True, regular_session_open=False, symbol=work.plan.symbol,
        position_quantity=values["position"], available_long_quantity=values["available"],
        aggregate_open_sell_quantity=values["open_sells"], entry_order=None,
        protective_orders=values["protective"], recent_orders=values["orders"],
    )
    mono = time.monotonic()
    return PaperExitClosedSessionFacts(
        setup_key=work.plan.setup_key, plan_decision_hash=work.plan.decision_hash,
        entry_client_order_id=work.exit.entry_client_order_id, broker_snapshot=snapshot,
        clock_observed_at=at, next_open=next_open,
        entry_fills=values.get("entry_fills", work.exit.frozen_entry_fills),
        confirmed_protective_quantity=values["protected"], confirmed_stop=values["stop"],
        emergency_exit_required=emergency, collection_started_at=at,
        collection_started_monotonic=mono, collection_completed_monotonic=mono,
    )


class _Recovery:
    def __init__(self, work):
        self.work = work

    def recoverable_exit_work(self, *, now):
        return PaperExitRecoveryBatch((self.work,))


class _Observations:
    def __init__(self, facts, *, emergency_clear=True):
        self.facts = facts
        self.emergency_clear = emergency_clear

    def facts_for_exit(self, *, plan, exit, now):
        return self.facts

    def closed_emergency_clear(self, *, plan, now):
        return self.emergency_clear


class _Application:
    """Records the closed restore; anything else derived from closed facts fails."""

    def __init__(self, *, restored=True, codes=None, journal_codes=()):
        self.restored = restored
        self.codes = codes
        self.journal_codes = journal_codes
        self.calls: list[tuple[PaperExit, bool]] = []
        self.journaled = 0

    def record_broker_observations(self, **values):
        self.journaled += 1
        return self.journal_codes

    def restore_after_terminal_exit_sell(self, *, plan, exit, gates, closed=False):
        self.calls.append((exit, closed))
        if self.restored:
            return PaperExitApplicationResult(
                replace(exit, phase=PaperExitPhase.PROTECTION_RESTORE_PENDING),
                ExitApplicationStatus.APPLIED, self.codes or (CLOSED_SESSION_PROTECTION_RESTORED,),
                1,
            )
        return PaperExitApplicationResult(
            exit, ExitApplicationStatus.BLOCKED,
            self.codes or ("EXIT_PROTECTION_RECOVERY_CRITICAL",), 1,
        )

    def _never(self, **values):  # pragma: no cover - must not be reached
        raise AssertionError("closed facts never derive any other exit action")

    apply = recover = recover_action_evidence = restore_after_terminal_full_exit = _never


def _cycle(work, facts, application, *, at, emergency_clear=True):
    return _run_exit_supervision(
        recovery=_Recovery(work),
        observations=_Observations(facts, emergency_clear=emergency_clear),
        application=application,
        settings=_settings(),
        now=at,
        clock=lambda: at,
    )


def _signals(result):
    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": list(result.reason_codes),
             "exit_application_statuses": list(result.application_statuses)}
    return cloud_healthcheck._worker_signals([cycle], [])


# --- C: the closed restore ----------------------------------------------------------------


@pytest.mark.parametrize("when", [WEEKDAY, WEEKEND, HALF_DAY], ids=["16:05", "fri-mon", "half"])
@pytest.mark.parametrize(
    "build,filled,status",
    [
        (_full, 0, "expired"), (_full, 7, "expired"), (_full, 0, "canceled"),
        (_full, 0, "rejected"), (_reduction, 0, "expired"), (_reduction, 1, "expired"),
        (_reduction, 1, "canceled"),
    ],
)
def test_first_closed_cycle_restores_the_stop_for_an_ended_exit_sell(when, build, filled, status):
    at, next_open = when
    plan, exit, shape = build(filled, status)
    work = _work(exit, plan)
    facts = _facts(work, at, next_open, shape)
    assert closed_exit_sell_protection_restore_required(work, facts)
    application = _Application()

    result = _cycle(work, facts, application, at=at)

    assert application.calls == [(exit, True)]
    assert application.journaled == 1  # The broker facts are journaled first.
    assert result.reason_codes == (CLOSED_SESSION_PROTECTION_RESTORED,)
    assert result.exit_states == ("PROTECTION_RESTORE_PENDING",)
    assert result.application_statuses == ("APPLIED",)
    assert result.broker_calls == 1 and not result.stable
    signals = _signals(result)
    assert signals["unprotected"] == [] and signals["quarantine"] == []
    assert signals["other_failure"] is True  # A degraded warning, not a page.


@pytest.mark.parametrize("build", [_full, _reduction])
@pytest.mark.parametrize("status", ["done_for_day", "new", "accepted"])
def test_a_sell_not_yet_terminal_after_the_close_is_unprotected_and_never_restored(build, status):
    """Owner Q2: wait for canceled, expired or rejected; page unprotected meanwhile."""
    at, next_open = WEEKDAY
    plan, exit, shape = build(0, status)
    work = _work(exit, plan)
    facts = _facts(work, at, next_open, shape)
    assert not closed_exit_sell_protection_restore_required(work, facts)
    application = _Application()
    result = _cycle(work, facts, application, at=at)
    assert application.calls == []
    assert "CLOSED_SESSION_EXIT_REQUIRES_ATTENTION" in result.reason_codes
    assert "UNPROTECTED_POSITION" in result.reason_codes
    assert _signals(result)["unprotected"] == ["UNPROTECTED_POSITION"]


@pytest.mark.parametrize("build", [_full, _reduction])
def test_a_failed_closed_restore_pages_unprotected_and_is_not_retried(build):
    """Owner Q6 and the design: failure names the real cause."""
    at, next_open = WEEKDAY
    plan, exit, shape = build(0, "expired")
    work = _work(exit, plan)
    application = _Application(restored=False)
    result = _cycle(work, _facts(work, at, next_open, shape), application, at=at)
    assert len(application.calls) == 1
    assert result.reason_codes == ("EXIT_PROTECTION_RECOVERY_CRITICAL", "UNPROTECTED_POSITION")
    assert result.application_statuses == ("BLOCKED",)
    assert "UNPROTECTED_POSITION" in _signals(result)["unprotected"]


def test_a_broker_journal_failure_never_restores_and_pages():
    at, next_open = WEEKDAY
    plan, exit, shape = _full(0, "expired")
    work = _work(exit, plan)
    application = _Application(journal_codes=("EXIT_BROKER_OBSERVATION_JOURNAL_FAILED",))
    result = _cycle(work, _facts(work, at, next_open, shape), application, at=at)
    assert application.calls == []
    assert "UNPROTECTED_POSITION" in result.reason_codes


def test_closed_restore_runs_even_with_the_emergency_flag_set():
    """Owner Q4: a protective stop never adds risk."""
    at, next_open = WEEKDAY
    plan, exit, shape = _full(0, "expired")
    work = _work(exit, plan)
    facts = _facts(work, at, next_open, shape, emergency=True)
    application = _Application()
    result = _cycle(work, facts, application, at=at, emergency_clear=False)
    assert application.calls == [(exit, True)]
    assert result.reason_codes == (CLOSED_SESSION_PROTECTION_RESTORED,)


def _dispatch(**flags) -> JournaledExitDispatch:
    from test_ps104_planned_exit_window import _snow_plan as plan
    from test_ps108_closed_restore_application import _restore_action, _restore_command

    action = _restore_action(_restore_command(plan()))
    return JournaledExitDispatch(
        "00000000-0000-4000-8000-000000000001", action, intent_persisted=True,
        outbox_persisted=True, attempt_persisted=True, **flags,
    )


@pytest.mark.parametrize(
    "change",
    [
        "pending_lookup", "another_market_sell", "stop_moved", "entry_fills_changed",
        "two_own_orders", "wrong_quantity", "discrepancy", "not_pending", "free_mismatch",
        "session_open",
    ],
)
def test_only_the_exact_predicate_shape_restores(change):
    at, next_open = WEEKDAY
    plan, exit, shape = _full(0, "expired")
    if change == "pending_lookup":
        dispatches = (_dispatch(should_dispatch=False, requires_lookup=True),)
        work = PaperExitRecoveryWork(
            plan, exit, PaperExitTransition(exit, (_restore_command_for(exit),)), dispatches,
        )
    else:
        work = _work(exit, plan)
    changes: dict[str, object] = {}
    if change == "another_market_sell":
        other = _order("other-sell", quantity=1, status="new")
        changes = {"orders": (*shape["orders"], other), "available": 19, "open_sells": 1}
    elif change == "stop_moved":
        moved = replace(_order("moved", quantity=20, status="new", kind="stop"),
                        stop_price=Decimal("91"))
        changes = {"protective": (moved,), "orders": (*shape["orders"], moved)}
    elif change == "entry_fills_changed":
        changes = {"entry_fills": ()}
    elif change == "two_own_orders":
        twin = replace(shape["orders"][-1], broker_order_id="twin")
        changes = {"orders": (*shape["orders"], twin)}
    elif change == "wrong_quantity":
        changes = {"orders": (shape["orders"][0], replace(shape["orders"][1],
                                                           quantity=Decimal(19)))}
    elif change == "discrepancy":
        work = _work(replace(exit, discrepancy_codes=("X",)), plan)
    elif change == "not_pending":
        work = _work(replace(exit, phase=PaperExitPhase.QUARANTINED), plan)
    elif change == "free_mismatch":
        changes = {"available": 19}
    facts = _facts(work, at, next_open, shape, **changes)
    if change == "session_open":
        facts = replace(facts, broker_snapshot=replace(facts.broker_snapshot,
                                                       regular_session_open=True))
    assert not closed_exit_sell_protection_restore_required(work, facts)


def _restore_command_for(exit):
    from test_ps108_closed_restore_application import _restore_command

    return _restore_command(_snow_plan())


def test_stale_closed_facts_never_restore():
    at, next_open = WEEKDAY
    plan, exit, shape = _full(0, "expired")
    work = _work(exit, plan)
    facts = _facts(work, at, next_open, shape)
    facts = replace(facts, collection_started_monotonic=facts.collection_started_monotonic - 6,
                    collection_completed_monotonic=facts.collection_completed_monotonic - 6)
    application = _Application()
    result = _cycle(work, facts, application, at=at)
    assert application.calls == []
    assert "CLOSED_SESSION_FACTS_INVALID" in result.reason_codes


def test_changed_local_state_never_restores():
    at, next_open = WEEKDAY
    plan, exit, shape = _full(0, "expired")
    work = _work(exit, plan)
    facts = _facts(work, at, next_open, shape)

    class Moved(_Recovery):
        """The journaled exit advances while the closed facts are collected."""

        calls = 0

        def recoverable_exit_work(self, *, now):
            self.calls += 1
            if self.calls == 1:
                return PaperExitRecoveryBatch((self.work,))
            moved = replace(exit, last_observed_at=exit.last_observed_at + timedelta(seconds=1))
            return PaperExitRecoveryBatch((_work(moved, plan),))

    application = _Application()
    result = _run_exit_supervision(
        recovery=Moved(work), observations=_Observations(facts), application=application,
        settings=_settings(), now=at, clock=lambda: at,
    )
    assert application.calls == []
    assert "CLOSED_SESSION_LOCAL_STATE_CHANGED" in result.reason_codes


# --- D: closed acceptance of a working restore stop ----------------------------------------


def _restore_pending(position: int, *, stop_working: bool = True):
    plan = _snow_plan()
    pending = _full_exit_pending(plan)
    restore_id = client_order_id_for("restore")
    exit = replace(
        pending,
        phase=PaperExitPhase.PROTECTION_RESTORE_PENDING,
        pending_command_id=restore_id,
        pending_runner_stop=STOP,
        pending_full_exit_kind=None,
        pending_full_exit_quantity=None,
        last_broker_position_quantity=position,
        restore_context=PriorProtection(
            pending.pending_command_id, STOP, 20, "old-stop", "broker-old-stop", "TIME_EXIT",
            pending.pending_command_id,
        ),
    )
    sell = _order(pending.pending_command_id, quantity=20, filled=20 - position, status="expired")
    restore = _order(restore_id, quantity=position, status="accepted", kind="stop")
    protective = (restore,) if stop_working else ()
    shape = {
        "orders": (_order("old-stop", quantity=20, status="canceled", kind="stop"), sell,
                   *protective),
        "protective": protective, "position": position,
        "available": 0 if stop_working else position,
        "open_sells": position if stop_working else 0,
        "protected": position if stop_working else 0, "stop": STOP if stop_working else None,
    }
    return plan, exit, shape


@pytest.mark.parametrize("when", [WEEKDAY, WEEKEND, HALF_DAY], ids=["16:05", "fri-mon", "half"])
def test_a_working_restore_stop_over_the_position_is_a_warning_overnight(when):
    at, next_open = when
    plan, exit, shape = _restore_pending(20)
    work = _work(exit, plan)
    application = _Application()
    result = _cycle(work, _facts(work, at, next_open, shape), application, at=at)
    assert application.calls == []
    assert application.journaled == 1
    assert result.reason_codes == (CLOSED_SESSION_RESTORED_STOP_WORKING,)
    assert result.application_statuses == ("BLOCKED",)
    signals = _signals(result)
    assert signals["quarantine"] == [] and signals["unprotected"] == []
    assert signals["other_failure"] is True


def test_a_protected_partial_mandatory_exit_is_a_warning_not_a_quarantine_page():
    """Owner Q3: MANDATORY_PARTIAL_REVIEW_REQUIRED stays visible as a warning."""
    at, next_open = WEEKDAY
    plan, exit, shape = _restore_pending(13)
    work = _work(exit, plan)
    result = _cycle(work, _facts(work, at, next_open, shape), _Application(), at=at)
    assert result.reason_codes == (
        CLOSED_SESSION_RESTORED_STOP_WORKING, MANDATORY_PARTIAL_REVIEW_REQUIRED,
    )
    signals = _signals(result)
    assert signals["quarantine"] == [] and signals["unprotected"] == []
    assert MANDATORY_PARTIAL_REVIEW_REQUIRED in cloud_healthcheck.FAILURE_SUMMARY_REASONS


def test_a_restore_pending_without_its_working_stop_pages_unprotected():
    """A rejected (Q6) or missing restore stop: no warning, the position is unprotected."""
    at, next_open = WEEKDAY
    plan, exit, shape = _restore_pending(20, stop_working=False)
    work = _work(exit, plan)
    result = _cycle(work, _facts(work, at, next_open, shape), _Application(), at=at)
    assert "CLOSED_SESSION_EXIT_REQUIRES_ATTENTION" in result.reason_codes
    assert "UNPROTECTED_POSITION" in result.reason_codes
    assert CLOSED_SESSION_RESTORED_STOP_WORKING not in result.reason_codes
    assert _signals(result)["unprotected"] == ["UNPROTECTED_POSITION"]


@pytest.mark.parametrize("change", ["emergency", "position_changed", "stop_price", "free_shares"])
def test_restore_acceptance_needs_the_exact_protected_shape(change):
    at, next_open = WEEKDAY
    plan, exit, shape = _restore_pending(20)
    work = _work(exit, plan)
    kwargs: dict[str, object] = {}
    if change == "emergency":
        kwargs = {"emergency": True}
    elif change == "position_changed":
        work = _work(replace(exit, last_broker_position_quantity=19), plan)
    elif change == "stop_price":
        kwargs = {"stop": Decimal("91")}
    elif change == "free_shares":
        kwargs = {"available": 1}
    result = _cycle(work, _facts(work, at, next_open, shape, **kwargs), _Application(), at=at)
    assert CLOSED_SESSION_RESTORED_STOP_WORKING not in result.reason_codes


# --- PS-079: the entry preflight in the same closed cycle ----------------------------------


def test_entry_preflight_after_a_closed_restore_is_the_ps_079_deferral():
    from test_worker import FakeFactory, _runtime
    from test_worker import _settings as worker_settings

    from swing_trading_assistant.worker import run_worker_cycle

    at, next_open = WEEKEND
    plan, exit, shape = _full(0, "expired")
    work = _work(exit, plan)
    facts = _facts(work, at, next_open, shape)
    events: list[str] = []
    runtime, _ = _runtime(events, exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=facts)

    class RaisingPreflight:
        def run_preflight(self, *, now):
            # The broker read lists the restore stop the bounded journal read
            # taken at the cycle start cannot verify yet.
            raise RuntimeError("checkpoint mismatch: unknown open order")

    application = _Application()
    runtime = replace(
        runtime, preflight=RaisingPreflight(), exit_application_workflow=application,
        exit_recovery=_Recovery(work), exit_observations=_Observations(facts),
    )
    report = run_worker_cycle(
        settings=worker_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime), now=at, clock=lambda: at,
    )
    assert application.calls == [(exit, True)]
    assert report.status == "BLOCKED"
    assert report.reason_codes[:2] == (
        ENTRY_PREFLIGHT_DEFERRED_EXIT_ACTIONS, CLOSED_SESSION_PROTECTION_RESTORED,
    )
    assert "ENTRY_PREFLIGHT_FAILED" not in report.reason_codes
    assert report.exit_broker_calls == 1
    signals = _signals(_result_like(report))
    assert signals["reconciliation"] == [] and signals["unprotected"] == []


def _result_like(report):
    class Result:
        reason_codes = report.reason_codes
        application_statuses = report.exit_application_statuses

    return Result()


def test_reporting_codes_are_known_health_vocabulary():
    for code in (CLOSED_SESSION_PROTECTION_RESTORED, CLOSED_SESSION_RESTORED_STOP_WORKING,
                 MANDATORY_PARTIAL_REVIEW_REQUIRED, "EXIT_CLOSED_SESSION_ACTION_REFUSED"):
        assert code in cloud_healthcheck.FAILURE_SUMMARY_REASONS
    for code in (CLOSED_SESSION_PROTECTION_RESTORED, CLOSED_SESSION_RESTORED_STOP_WORKING,
                 MANDATORY_PARTIAL_REVIEW_REQUIRED):
        assert code not in cloud_healthcheck.QUARANTINE_REASONS
        assert code not in cloud_healthcheck.UNPROTECTED_REASONS


def test_times_are_the_intended_eastern_closes():
    assert WEEKDAY[0].astimezone(UTC) == datetime(2026, 12, 9, 21, 5, tzinfo=UTC)
    assert WEEKEND[0].weekday() == 4 and WEEKEND[1].weekday() == 0
    assert HALF_DAY[0].astimezone(UTC) == datetime(2026, 11, 27, 18, 5, tzinfo=UTC)


# --- health: what the host pages --------------------------------------------------------


@pytest.mark.parametrize(
    "codes",
    [
        [CLOSED_SESSION_PROTECTION_RESTORED],
        [CLOSED_SESSION_RESTORED_STOP_WORKING],
        [CLOSED_SESSION_RESTORED_STOP_WORKING, MANDATORY_PARTIAL_REVIEW_REQUIRED],
    ],
)
def test_health_closed_restore_outcomes_are_warnings(monkeypatch, codes):
    from test_ps104_planned_exit_window import _collect, _critical

    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": codes}
    report = _collect(monkeypatch, cycle)
    assert not {"unprotected_position", "quarantine"} & _critical(report)
    assert report["status"] != "unhealthy"
    assert "worker_execution" in report["warnings"]


@pytest.mark.parametrize(
    "codes",
    [
        ["EXIT_PROTECTION_RECOVERY_CRITICAL", "UNPROTECTED_POSITION"],  # Closed restore failed.
        ["CLOSED_SESSION_EXIT_REQUIRES_ATTENTION", "UNPROTECTED_POSITION"],  # Q2: waiting.
    ],
)
def test_health_pages_unprotected_when_the_closed_restore_fails_or_waits(monkeypatch, codes):
    from test_ps104_planned_exit_window import _collect, _critical

    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": codes}
    report = _collect(monkeypatch, cycle)
    assert report["status"] == "unhealthy"
    assert "unprotected_position" in _critical(report)


# --- in session: A (reduction window) and B (reduction restore) ----------------------------


def test_worker_reports_a_working_reduction_sell_as_exit_in_progress():
    """NVDA 2026-10-02 shape: EXIT_IN_PROGRESS, never unprotected, journalable."""
    from test_paper_exit_application_workflow import FakeJournal
    from test_ps104_planned_exit_window import _cycle as _open_cycle
    from test_ps108_reduction_window import _reducing, _reduction_facts

    from swing_trading_assistant.workflows.paper_exit_application import (
        EXIT_IN_PROGRESS,
        PaperExitApplicationWorkflow,
    )

    plan, exit, command_id = _reducing()
    journal = FakeJournal([])
    journal.latest = exit
    application = PaperExitApplicationWorkflow(journal=journal, broker=object())
    for seconds, filled in ((40, 0), (100, 1)):
        result = _open_cycle(plan, exit, _reduction_facts(plan, command_id, seconds=seconds,
                                                           filled=filled), application)
        assert result.reason_codes == (EXIT_IN_PROGRESS,)
        assert result.exit_states == ("FIRST_REDUCTION_PENDING",)
        assert result.application_statuses == ("APPLIED",)
        exit = journal.latest
        assert exit.first_reduction_filled_quantity == filled
        assert _signals(result)["unprotected"] == []
    assert journal.unrecorded_audits == []


@pytest.mark.parametrize("restored", [True, False])
@pytest.mark.parametrize("filled", [0, 1])
def test_worker_restores_an_ended_reduction_sell_in_session_or_pages(restored, filled):
    from test_ps104_planned_exit_window import _cycle as _open_cycle
    from test_ps108_reduction_window import _reducing, _reduction_facts

    from swing_trading_assistant.workflows.paper_exit_application import (
        FULL_EXIT_TERMINAL_PROTECTION_RESTORED,
    )

    plan, exit, command_id = _reducing()
    ended = _reduction_facts(plan, command_id, filled=filled, working=False)
    application = _Application(
        restored=restored,
        codes=(FULL_EXIT_TERMINAL_PROTECTION_RESTORED,) if restored else None,
    )
    result = _open_cycle(plan, exit, ended, application)
    assert application.calls == [(exit, False)]
    if restored:
        assert result.reason_codes == (FULL_EXIT_TERMINAL_PROTECTION_RESTORED,)
        assert _signals(result)["unprotected"] == []
    else:
        assert "UNPROTECTED_POSITION" in result.reason_codes
        assert "UNPROTECTED_POSITION" in _signals(result)["unprotected"]
