"""PS-104: the planned cancel-then-sell window of a full exit is not unprotected.

SNOW 2026-10-15 (time exit): stop 98c61cb0 canceled 13:31:04Z, market sell 20
fb06c29f submitted 13:31:06Z, fills 9 / 6 / 5 at 13:33:53, 13:35:04 and
13:36:01Z, exit CLOSED 13:36:38Z. Every cycle in between flagged
UNPROTECTED_POSITION, tried a quarantine the journal refused and paged P1.
"""

from __future__ import annotations

import os
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_exit_action_workflow import Journal, setup
from test_paper_exit import _fills, _observation
from test_paper_exit import _plan as _state_plan
from test_paper_exit_application_workflow import (
    NOW,
    STOP_ONE_ID,
    FakeJournal,
    _previous,
    _protective,
    _snapshot,
    _submitted,
    _transition,
)

from scripts import cloud_healthcheck
from swing_trading_assistant.brokers import client_order_id_for
from swing_trading_assistant.config import Settings
from swing_trading_assistant.execution import (
    ExitObservation,
    PaperExit,
    PaperExitCommandKind,
    PaperExitPhase,
    PaperExitTransition,
    apply_exit_observation,
    new_paper_exit,
)
from swing_trading_assistant.execution.exit_evidence import ExitActionEvidence, ExitEvidenceAction
from swing_trading_assistant.execution.paper_exit import (
    PLANNED_EXIT_SELL_WINDOW,
    _observation_codes,
    full_exit_protection_restore_required,
    full_exit_sell_covers_position,
)
from swing_trading_assistant.planning import PaperTradePlan
from swing_trading_assistant.providers.alpaca_market_data import AlpacaExitSnapshot
from swing_trading_assistant.worker import (
    PaperExitCycleFacts,
    PaperExitRecoveryBatch,
    PaperExitRecoveryWork,
    _run_exit_supervision,
)
from swing_trading_assistant.workflows.paper_exit_application import (
    EXIT_IN_PROGRESS,
    FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE,
    FULL_EXIT_TERMINAL_PROTECTION_RESTORED,
    ExitApplicationStatus,
    PaperExitApplicationGates,
    PaperExitApplicationResult,
    PaperExitApplicationWorkflow,
    PaperExitBrokerSnapshot,
)

GATES = PaperExitApplicationGates(True, True)
SUBMITTED = datetime(2026, 9, 2, 18, 2, 6, tzinfo=UTC)  # The market sell, like 13:31:06Z.


# --- pure state machine: SNOW replay ------------------------------------------------


def _snow_plan() -> PaperTradePlan:
    return _state_plan(quantity=20)


def _snow_fills():
    return _fills((20, "99"))


def _full_exit_pending(plan: PaperTradePlan) -> PaperExit:
    """The journaled v5198 shape: TIME_EXIT for the whole position, stop released."""
    frozen = apply_exit_observation(
        new_paper_exit(plan),
        plan,
        _observation(plan=plan, entry_fills=_snow_fills(), observed_at=SUBMITTED - timedelta(
            seconds=40)),
    ).exit
    assert frozen.phase is PaperExitPhase.INITIAL_PROTECTION
    command_id = client_order_id_for(
        f"paper-exit:{plan.decision_hash}:TIME_EXIT:20:20:none"
    )
    return replace(
        frozen,
        phase=PaperExitPhase.FULL_EXIT_PENDING,
        pending_command_id=command_id,
        pending_full_exit_kind=PaperExitCommandKind.TIME_EXIT,
        pending_full_exit_quantity=20,
        last_observed_at=SUBMITTED - timedelta(seconds=36),
    )


def _selling(
    plan: PaperTradePlan,
    exit: PaperExit,
    *,
    at: datetime,
    position: int,
    working: int | None = None,
    terminal: bool = False,
    submitted_at: datetime | None = SUBMITTED,
    sell_id: str | None = "own",
    stop: Decimal | None = None,
    protected: int = 0,
    available: int = 0,
) -> ExitObservation:
    """Broker facts while the full-exit sell works (stop already canceled)."""
    open_quantity = (0 if terminal else position) if working is None else working
    return replace(
        _observation(
            plan=plan,
            observed_at=at,
            entry_fills=_snow_fills(),
            position=position,
            available=available,
            open_sells=open_quantity + protected,
            protected=protected,
            stop=stop,
            full_exit_id=exit.pending_command_id if sell_id == "own" else sell_id,
            full_exit_terminal=terminal,
        ),
        full_exit_open_quantity=0 if terminal else open_quantity,
        full_exit_submitted_at=submitted_at,
    )


def test_snow_replay_is_exit_in_progress_never_unprotected_or_quarantined() -> None:
    plan = _snow_plan()
    exit = _full_exit_pending(plan)
    timeline = (
        (SUBMITTED + timedelta(seconds=33), 20),  # 13:31:39Z, sell pending_new / new
        (SUBMITTED + timedelta(seconds=168), 11),  # after 9 @ 321.17
        (SUBMITTED + timedelta(seconds=239), 5),  # after 6 @ 321.82
    )
    for at, position in timeline:
        observation = _selling(plan, exit, at=at, position=position)
        assert full_exit_sell_covers_position(exit, observation)
        assert "UNPROTECTED_POSITION" not in _observation_codes(exit, plan, observation)
        transition = apply_exit_observation(exit, plan, observation)
        assert transition.discrepancy_codes == ()
        assert transition.commands == ()
        assert transition.exit.phase is PaperExitPhase.FULL_EXIT_PENDING
        assert transition.exit.last_observed_at == at  # Advances: journalable, no refusal.
        exit = transition.exit
    closed = apply_exit_observation(
        exit,
        plan,
        _selling(plan, exit, at=SUBMITTED + timedelta(seconds=332), position=0, terminal=True),
    )
    assert closed.discrepancy_codes == ()
    assert closed.exit.phase is PaperExitPhase.CLOSED


def test_window_is_bounded_then_the_position_is_unprotected_again() -> None:
    plan = _snow_plan()
    exit = _full_exit_pending(plan)
    inside = _selling(plan, exit, at=SUBMITTED + PLANNED_EXIT_SELL_WINDOW, position=20)
    assert full_exit_sell_covers_position(exit, inside)
    late = _selling(
        plan, exit, at=SUBMITTED + PLANNED_EXIT_SELL_WINDOW + timedelta(seconds=1), position=20
    )
    assert not full_exit_sell_covers_position(exit, late)
    assert "UNPROTECTED_POSITION" in _observation_codes(exit, plan, late)
    assert "UNPROTECTED_POSITION" in apply_exit_observation(exit, plan, late).discrepancy_codes
    assert timedelta(minutes=10) == PLANNED_EXIT_SELL_WINDOW


@pytest.mark.parametrize(
    "changes",
    [
        {"working": 19},  # The sell does not cover exactly the held quantity.
        {"sell_id": "someone-elses-sell"},  # Not this exit's journaled command.
        {"sell_id": None, "working": 0, "available": 20},  # No sell at all.
        {"submitted_at": None},  # Unknown submission time.
        {"submitted_at": SUBMITTED + timedelta(minutes=5)},  # From the future.
    ],
)
def test_anything_but_the_own_full_quantity_working_sell_stays_unprotected(changes) -> None:
    plan = _snow_plan()
    exit = _full_exit_pending(plan)
    observation = _selling(plan, exit, at=SUBMITTED + timedelta(seconds=33), position=20,
                           **changes)
    assert not full_exit_sell_covers_position(exit, observation)
    assert "UNPROTECTED_POSITION" in _observation_codes(exit, plan, observation)


def test_no_stop_outside_a_full_exit_is_still_unprotected() -> None:
    plan = _snow_plan()
    exit = _full_exit_pending(plan)
    held = replace(exit, phase=PaperExitPhase.INITIAL_PROTECTION, pending_command_id=None,
                   pending_full_exit_kind=None, pending_full_exit_quantity=None)
    observation = _selling(plan, exit, at=SUBMITTED + timedelta(seconds=33), position=20)
    assert not full_exit_sell_covers_position(held, observation)
    assert "UNPROTECTED_POSITION" in _observation_codes(held, plan, observation)


@pytest.mark.parametrize("position", [20, 11])
def test_terminal_sell_with_shares_and_no_stop_requires_restore(position) -> None:
    plan = _snow_plan()
    exit = _full_exit_pending(plan)
    ended = _selling(plan, exit, at=SUBMITTED + timedelta(seconds=90), position=position,
                     terminal=True, available=position)
    assert full_exit_protection_restore_required(exit, plan, ended)
    # Without the restore the state machine still fails closed: unprotected.
    assert "UNPROTECTED_POSITION" in apply_exit_observation(exit, plan, ended).discrepancy_codes


@pytest.mark.parametrize(
    "changes",
    [
        {"terminal": False, "available": 0},  # Still working: nothing to restore.
        {"stop": Decimal("90"), "protected": 20, "available": 0},  # A stop already protects.
        {"sell_id": "someone-elses-sell"},
    ],
)
def test_restore_is_not_required_otherwise(changes) -> None:
    plan = _snow_plan()
    exit = _full_exit_pending(plan)
    values = {"terminal": True, "available": 20, **changes}
    ended = _selling(plan, exit, at=SUBMITTED + timedelta(seconds=90), position=20, **values)
    assert not full_exit_protection_restore_required(exit, plan, ended)


def test_restore_is_not_required_while_another_sell_works() -> None:
    plan = _snow_plan()
    exit = _full_exit_pending(plan)
    ended = replace(
        _selling(plan, exit, at=SUBMITTED + timedelta(seconds=90), position=20, terminal=True,
                 available=18),
        aggregate_open_sell_quantity=2,
    )
    assert not full_exit_protection_restore_required(exit, plan, ended)


# --- observation: broker facts carry the working sell's open quantity and time ---------


@pytest.mark.parametrize("status,open_quantity", [("partially_filled", 3), ("canceled", 0)])
def test_broker_facts_report_the_full_exit_sell_open_quantity(status, open_quantity):
    from test_paper_exit_observation import NOW as OBSERVED
    from test_paper_exit_observation import _fill, _order
    from test_paper_exit_observation import _plan as _observed_plan

    from swing_trading_assistant.brokers import (
        AlpacaPaperPosition,
        AlpacaPositionSide,
        PaperOrderSide,
    )
    from swing_trading_assistant.paper_exit_observation import _broker_facts

    plan = _observed_plan()
    command_id = client_order_id_for(f"paper-exit:{plan.decision_hash}:TIME_EXIT:4:4:none")
    exit = replace(
        new_paper_exit(plan),
        phase=PaperExitPhase.FULL_EXIT_PENDING,
        pending_command_id=command_id,
        pending_full_exit_kind=PaperExitCommandKind.TIME_EXIT,
        pending_full_exit_quantity=4,
    )
    entry = _order(
        broker_id="entry", client_id=exit.entry_client_order_id, side=PaperOrderSide.BUY,
        quantity="4", filled="4", order_type="limit", time_in_force="day", status="filled",
        limit="100",
    )
    stop = _order(
        broker_id="stop", client_id=client_order_id_for(
            f"protect:{exit.entry_client_order_id}:4"),
        side=PaperOrderSide.SELL, quantity="4", filled="0", order_type="stop",
        time_in_force="gtc", status="canceled", stop="94",
    )
    sell = _order(
        broker_id="sell", client_id=command_id, side=PaperOrderSide.SELL, quantity="4",
        filled="1", order_type="market", time_in_force="day", status=status,
    )
    fills = (
        _fill(broker_id="entry", activity_id="buy-1", side=PaperOrderSide.BUY, quantity="4"),
        _fill(broker_id="sell", activity_id="sell-1", side=PaperOrderSide.SELL, quantity="1",
              leaves="3", order_status="partially_filled"),
    )
    position = AlpacaPaperPosition(
        asset_id="asset-aapl", symbol="AAPL", quantity=Decimal("3"),
        available_quantity=Decimal(3 - open_quantity), side=AlpacaPositionSide.LONG,
        average_entry_price=Decimal("100"), current_price=Decimal("105"),
        market_value=Decimal("315"),
    )
    facts = _broker_facts(plan, exit, (entry, stop, sell), fills, (position,), OBSERVED)
    assert facts is not None
    assert facts.full_exit_client_id == command_id
    assert facts.full_exit_terminal is (status == "canceled")
    assert facts.full_exit_open_quantity == open_quantity
    assert facts.open_sell_quantity == open_quantity
    assert facts.full_exit_submitted_at == OBSERVED
    assert facts.confirmed_stop is None and facts.protective_quantity == 0


# --- application: restore after an acknowledged sell ended with shares -----------------


class ChainJournal(Journal):
    def __init__(self, events, chain):
        super().__init__(events)
        self.chain = chain
        self.chain_reads = 0

    def full_exit_command_chain(self, *, plan, command_id):
        self.chain_reads += 1
        command, dispatches = self.chain
        return (command, dispatches) if command.command_id == command_id else None


class TerminalRefresher:
    """Fresh broker reads after the sell ended: stop canceled, sell terminal."""

    def __init__(self, at, market, *, status, filled, other_open_sell=0):
        self.at = at
        self.market = replace(market, status=status, filled_quantity=Decimal(filled))
        self.filled = filled
        self.other_open_sell = other_open_sell
        self.stops = ()

    def refresh_action_facts(self, **kwargs):
        position = 5 - self.filled
        open_sells = sum(int(o.quantity) for o in self.stops) + self.other_open_sell
        snapshot = _snapshot(
            protective_orders=self.stops,
            recent_orders=(_protective(status="canceled"), self.market, *self.stops),
            open_sells=open_sells,
            available=position - open_sells,
            position=position,
            observed_at=self.at,
        )
        return snapshot, None


def _executed_time_exit():
    """Run the real TIME_EXIT chain: cancel the stop, then one market sell of 5."""
    plan, _, journal, broker, _, workflow = setup()
    transition = _transition(
        plan, kind=PaperExitCommandKind.TIME_EXIT, quantity=5, release=5, maximum_aggregate=5
    )
    evidence = ExitActionEvidence(
        ExitEvidenceAction.MANDATORY_EXIT, plan.decision_hash, plan.symbol, NOW, NOW, NOW,
        Decimal("110"), Decimal("110.01"), None, None,
        NOW + timedelta(minutes=5), NOW + timedelta(hours=2),
    )
    transition = replace(
        transition,
        exit=replace(transition.exit, last_observed_at=NOW),
        commands=(replace(transition.commands[0], action_evidence=evidence),),
    )
    result = workflow.apply(
        plan=plan, previous_exit=_previous(plan), transition=transition,
        broker_snapshot=_snapshot(recent_orders=(_protective(),)), gates=GATES, now=NOW,
    )
    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert broker.cancel_calls == [STOP_ONE_ID]
    assert [(r.order_type.value, r.quantity) for r in broker.submissions] == [("market", 5)]
    journaled, dispatches = journal.chains[0]
    command = journaled.commands[0]
    assert command.compensation is not None and command.compensation.stop_price == Decimal("90")
    settled = tuple(replace(d, should_dispatch=False, requires_lookup=False) for d in dispatches)
    market = _submitted(dispatches[-1].action.request)
    # Later cycles journal plain FULL_EXIT_PENDING updates without the command.
    latest = replace(result.exit, last_observed_at=NOW + timedelta(seconds=60))
    return plan, broker, command, settled, market, latest


def _restoring(*, status, filled, other_open_sell=0, chain=True):
    plan, broker, command, settled, market, latest = _executed_time_exit()
    at = NOW + timedelta(seconds=90)
    journal = ChainJournal([], (command, settled)) if chain else FakeJournal([])
    refresher = TerminalRefresher(
        at, market, status=status, filled=filled, other_open_sell=other_open_sell
    )
    workflow = PaperExitApplicationWorkflow(
        journal=journal, broker=broker, clock=lambda: at, action_refresher=refresher
    )
    return plan, broker, command, latest, journal, workflow


@pytest.mark.parametrize(
    "status,filled", [("rejected", 0), ("canceled", 0), ("expired", 0), ("canceled", 2)]
)
def test_terminal_sell_restores_the_prior_stop_once_for_the_remaining_shares(status, filled):
    plan, broker, command, latest, journal, workflow = _restoring(status=status, filled=filled)
    sent = len(broker.submissions)

    result = workflow.restore_after_terminal_full_exit(plan=plan, exit=latest, gates=GATES)

    assert result.status is ExitApplicationStatus.APPLIED, result.discrepancy_codes
    assert FULL_EXIT_TERMINAL_PROTECTION_RESTORED in result.discrepancy_codes
    assert result.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
    restore = broker.submissions[sent:]
    assert [(r.order_type.value, r.time_in_force.value, r.quantity, r.stop_price)
            for r in restore] == [("stop", "gtc", 5 - filled, Decimal("90"))]
    key = (
        f"paper-exit:{plan.decision_hash}:RESTORE_PRIOR_PROTECTION:"
        + sha256(command.command_id.encode()).hexdigest()[:24]
    )
    assert restore[0].idempotency_key == key  # Deterministic: one identity per exit command.
    assert result.exit.pending_command_id == client_order_id_for(key)
    assert result.exit.restore_context.original_command_id == command.command_id
    assert result.exit.restore_context.original_kind == "TIME_EXIT"
    journaled, _ = journal.chains[-1]
    assert journaled.commands[0].kind is PaperExitCommandKind.RESTORE_PRIOR_PROTECTION
    assert broker.cancel_calls == [STOP_ONE_ID]  # No new cancel, no new sell.

    # Restored once: the next cycle sees PROTECTION_RESTORE_PENDING, never a second restore.
    again = workflow.restore_after_terminal_full_exit(plan=plan, exit=result.exit, gates=GATES)
    assert again.status is ExitApplicationStatus.BLOCKED
    assert again.discrepancy_codes == (FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE,)
    assert len(broker.submissions) == sent + 1


def test_restore_is_never_sent_while_another_sell_works():
    plan, broker, _, latest, _, workflow = _restoring(
        status="canceled", filled=0, other_open_sell=2
    )
    sent = len(broker.submissions)
    result = workflow.restore_after_terminal_full_exit(plan=plan, exit=latest, gates=GATES)
    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == ("EXIT_PROTECTION_RECOVERY_CRITICAL",)
    assert len(broker.submissions) == sent


def test_restore_fails_closed_without_the_journaled_chain():
    plan, broker, _, latest, _, workflow = _restoring(status="rejected", filled=0, chain=False)
    sent = len(broker.submissions)
    result = workflow.restore_after_terminal_full_exit(plan=plan, exit=latest, gates=GATES)
    assert result.status is ExitApplicationStatus.BLOCKED
    assert result.discrepancy_codes == (FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE,)
    assert len(broker.submissions) == sent


def test_restore_requires_open_gates():
    plan, broker, _, latest, journal, workflow = _restoring(status="rejected", filled=0)
    result = workflow.restore_after_terminal_full_exit(
        plan=plan, exit=latest, gates=PaperExitApplicationGates(True, False)
    )
    assert result.discrepancy_codes == ("PAPER_EXIT_APPLICATION_DISABLED",)
    assert journal.chain_reads == 0


def test_confirmed_restore_returns_to_protection_or_review():
    """The existing confirmation: a whole position resumes, a partial one is reviewed."""
    plan = _snow_plan()
    exit = _full_exit_pending(plan)
    for position, expected in ((20, PaperExitPhase.INITIAL_PROTECTION), (11, None)):
        from swing_trading_assistant.execution.paper_exit import PriorProtection

        restore_id = client_order_id_for("restore")
        pending = replace(
            exit,
            phase=PaperExitPhase.PROTECTION_RESTORE_PENDING,
            pending_command_id=restore_id,
            pending_runner_stop=Decimal("90"),
            pending_full_exit_kind=None,
            pending_full_exit_quantity=None,
            restore_context=PriorProtection(
                exit.pending_command_id, Decimal("90"), 20, "stop-client", "stop-broker",
                "TIME_EXIT", exit.pending_command_id,
            ),
        )
        observation = replace(
            _observation(
                plan=plan, observed_at=SUBMITTED + timedelta(seconds=120),
                entry_fills=_snow_fills(), position=position, runner_stop_id=restore_id,
            ),
        )
        confirmed = apply_exit_observation(pending, plan, observation)
        if expected is None:
            assert confirmed.discrepancy_codes == ("MANDATORY_PARTIAL_REVIEW_REQUIRED",)
        else:
            assert confirmed.discrepancy_codes == ()
            assert confirmed.exit.phase is expected
            assert confirmed.exit.restored_actions[-1][0] == "TIME_EXIT"


# --- worker: what each cycle reports -----------------------------------------------------


def _settings() -> Settings:
    return Settings(
        app_env="paper",
        massive_api_key="test-massive",
        alpha_vantage_api_key="test-alpha",
        alpaca_paper_api_key="test-alpaca",
        alpaca_paper_api_secret="test-secret",
        provider_connectivity_enabled=True,
        paper_order_submission_enabled=True,
    )


class _Recovery:
    def __init__(self, work):
        self.work = work

    def recoverable_exit_work(self, *, now):
        return PaperExitRecoveryBatch((self.work,))


class _Observations:
    def __init__(self, facts):
        self.facts = facts

    def facts_for_exit(self, *, plan, exit, now):
        return self.facts


def _facts(observation: ExitObservation) -> PaperExitCycleFacts:
    return PaperExitCycleFacts(
        observation,
        PaperExitBrokerSnapshot(
            observed_at=observation.broker_observed_at,
            complete=True,
            regular_session_open=True,
            symbol=observation.symbol,
            position_quantity=observation.broker_position_quantity,
            available_long_quantity=observation.broker_available_long_quantity,
            aggregate_open_sell_quantity=observation.aggregate_open_sell_quantity,
            entry_order=None,
            protective_orders=(),
        ),
    )


def _cycle(plan, exit, observation, application):
    work = PaperExitRecoveryWork(plan, exit, PaperExitTransition(exit))
    return _run_exit_supervision(
        recovery=_Recovery(work),
        observations=_Observations(_facts(observation)),
        application=application,
        settings=_settings(),
        now=observation.observed_at,
        clock=lambda: observation.observed_at,
    )


def test_worker_snow_cycles_report_exit_in_progress_and_never_page():
    plan = _snow_plan()
    exit = _full_exit_pending(plan)
    journal = FakeJournal([])
    journal.latest = exit
    application = PaperExitApplicationWorkflow(journal=journal, broker=object())
    reports = []
    for seconds, position in ((33, 20), (168, 11), (239, 5), (332, 0)):
        at = SUBMITTED + timedelta(seconds=seconds)
        observation = _selling(plan, exit, at=at, position=position, terminal=position == 0)
        result = _cycle(plan, exit, observation, application)
        reports.append(result)
        exit = journal.latest
    for result in reports[:3]:
        assert result.reason_codes == (EXIT_IN_PROGRESS,)
        assert result.application_statuses == ("APPLIED",)
        assert result.exit_states == ("FULL_EXIT_PENDING",)
    assert reports[3].exit_states == ("CLOSED",) and reports[3].reason_codes == ()
    assert journal.unrecorded_audits == []  # No quarantine attempt at all.
    for result in reports:
        cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
                 "reason_codes": list(result.reason_codes)}
        signals = cloud_healthcheck._worker_signals([cycle], [])
        assert signals["unprotected"] == [] and signals["exit_discrepancy"] == []


def test_worker_reports_unprotected_after_the_window_and_without_a_sell():
    plan = _snow_plan()
    exit = _full_exit_pending(plan)
    late = _selling(plan, exit, at=SUBMITTED + PLANNED_EXIT_SELL_WINDOW + timedelta(seconds=30),
                    position=20)
    nothing = _selling(plan, exit, at=SUBMITTED + timedelta(seconds=33), position=20,
                       sell_id=None, working=0, available=20)
    for observation in (late, nothing):
        journal = FakeJournal([])
        journal.latest = exit
        application = PaperExitApplicationWorkflow(journal=journal, broker=object())
        result = _cycle(plan, exit, observation, application)
        assert "UNPROTECTED_POSITION" in result.reason_codes
        cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
                 "reason_codes": list(result.reason_codes)}
        assert cloud_healthcheck._worker_signals([cycle], [])["unprotected"] == [
            "UNPROTECTED_POSITION"
        ]


class _RestoringApplication:
    def __init__(self, status, phase, codes):
        self.result = (status, phase, codes)
        self.calls = []

    def record_broker_observations(self, **values):
        return ()

    def restore_after_terminal_full_exit(self, *, plan, exit, gates):
        self.calls.append(exit)
        status, phase, codes = self.result
        return PaperExitApplicationResult(replace(exit, phase=phase), status, codes, 1)

    def apply(self, **values):  # pragma: no cover - must not be reached
        raise AssertionError("a terminal full exit with shares must not reach apply")


@pytest.mark.parametrize("restored", [True, False])
def test_worker_restores_protection_or_pages_when_the_sell_ends_with_shares(restored):
    plan = _snow_plan()
    exit = _full_exit_pending(plan)
    ended = _selling(plan, exit, at=SUBMITTED + timedelta(seconds=90), position=11,
                     terminal=True, available=11)
    application = _RestoringApplication(
        ExitApplicationStatus.APPLIED if restored else ExitApplicationStatus.BLOCKED,
        PaperExitPhase.PROTECTION_RESTORE_PENDING if restored else PaperExitPhase.FULL_EXIT_PENDING,
        (FULL_EXIT_TERMINAL_PROTECTION_RESTORED,) if restored
        else ("EXIT_PROTECTION_RECOVERY_CRITICAL",),
    )
    result = _cycle(plan, exit, ended, application)
    assert application.calls == [exit]
    assert result.broker_calls == 1 and not result.stable
    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": list(result.reason_codes)}
    signals = cloud_healthcheck._worker_signals([cycle], [])
    if restored:
        assert result.reason_codes == (FULL_EXIT_TERMINAL_PROTECTION_RESTORED,)
        assert signals["unprotected"] == [] and signals["other_failure"] is True
    else:
        assert "UNPROTECTED_POSITION" in result.reason_codes
        assert signals["unprotected"] == ["EXIT_PROTECTION_RECOVERY_CRITICAL",
                                          "UNPROTECTED_POSITION"]


# --- health: the condition itself ----------------------------------------------------------


def _collect(monkeypatch, cycle):
    monkeypatch.setattr(cloud_healthcheck, "_container_running", lambda name: True)
    monkeypatch.setattr(cloud_healthcheck, "_run", lambda *args: "healthy")
    monkeypatch.setattr(cloud_healthcheck, "_api_ready", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_recent_backup", lambda: True)
    monkeypatch.setattr(cloud_healthcheck, "_container_environment", lambda name: {})
    monkeypatch.setattr(cloud_healthcheck, "_gates_match", lambda role, env: True)
    worker = cloud_healthcheck.CONTAINERS["worker"]
    monkeypatch.setattr(
        cloud_healthcheck, "_recent_reports",
        lambda name, **kwargs: (cycle,) if name == worker else ({"mode": "PLAN_ONLY",
                                                                 "status": "IDLE"},),
    )
    original = cloud_healthcheck._runtime_report_healthy
    monkeypatch.setattr(cloud_healthcheck, "_runtime_report_healthy", lambda role, value: (
        original(role, value) if role == "worker" else True
    ))
    return cloud_healthcheck.collect_health(now=datetime(2042, 1, 2, 3, tzinfo=UTC))


def _critical(report):
    return {c["key"] for c in report["conditions"] if c["severity"] == "critical"}


def test_health_exit_in_progress_is_never_unprotected(monkeypatch):
    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": [EXIT_IN_PROGRESS], "recovered_exits": 1,
             "exit_states": ["FULL_EXIT_PENDING"], "exit_application_statuses": ["APPLIED"]}
    report = _collect(monkeypatch, cycle)
    assert "unprotected_position" not in _critical(report)
    assert report["status"] != "unhealthy"
    assert EXIT_IN_PROGRESS in cloud_healthcheck.FAILURE_SUMMARY_REASONS
    assert EXIT_IN_PROGRESS in cloud_healthcheck.EXIT_PROGRESS_REASONS


@pytest.mark.parametrize("codes", [
    ["UNPROTECTED_POSITION", "EXIT_DISCREPANCY_NOT_RECORDED"],  # Window spent / no sell.
    [FULL_EXIT_PROTECTION_RESTORE_UNAVAILABLE, "UNPROTECTED_POSITION"],  # Restore impossible.
])
def test_health_still_pages_a_position_without_stop_or_working_sell(monkeypatch, codes):
    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": codes}
    report = _collect(monkeypatch, cycle)
    assert report["status"] == "unhealthy"
    assert "unprotected_position" in _critical(report)


def test_health_names_the_restore_outcome_as_a_warning(monkeypatch):
    cycle = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": [FULL_EXIT_TERMINAL_PROTECTION_RESTORED]}
    report = _collect(monkeypatch, cycle)
    assert "unprotected_position" not in _critical(report)
    assert "worker_execution" in report["warnings"]
    assert FULL_EXIT_TERMINAL_PROTECTION_RESTORED in cloud_healthcheck.FAILURE_SUMMARY_REASONS


# --- Postgres: the real journal reads the command chain and journals the restore ----------


def _real_journal_full_exit_sold(factory):
    """Seed an ACTIVE AAPL plan with its stop, then run the real TIME_EXIT chain:
    the stop is canceled and one market sell of 5 is journaled and submitted."""
    from sqlalchemy import text
    from test_paper_exit import _frozen_exit
    from test_paper_research_activation import _seed_baseline, _seed_unsubmitted_plan

    from swing_trading_assistant.persistence.paper_execution import (
        PostgresPaperExecutionRepository,
        canonical_hash,
        canonical_json,
    )
    from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal

    PostgresPaperExecutionRepository(factory).ensure_champion_portfolio(created_at=NOW)
    _, _, _, broker, _, _ = setup()
    from test_paper_exit_application_workflow import _plan as _app_plan

    plan = _app_plan()
    inputs = {k: v for k, v in asdict(plan).items() if k not in {
        "decision_hash", "state", "pullback_low", "planned_risk", "maximum_notional",
    }}
    plan = replace(plan, decision_hash=canonical_hash(inputs))
    with factory.begin() as session:
        plan_id = _seed_unsubmitted_plan(session, _seed_baseline(session))
        session.execute(
            text("UPDATE instruments SET symbol='AAPL' WHERE symbol='RESEARCHTEST'")
        )
        session.execute(
            text(
                "UPDATE trade_plans SET state='ACTIVE',"
                "decision_snapshot=CAST(:snapshot AS jsonb),"
                "decision_hash=:hash,entry_trigger=:entry,maximum_entry=:maximum,"
                "initial_stop=:stop,quantity=:quantity,valid_from=:start,"
                "expires_at=:end,published_at=:start WHERE id=:id"
            ),
            {
                "id": plan_id, "snapshot": canonical_json(asdict(plan)),
                "hash": plan.decision_hash, "entry": plan.entry_trigger,
                "maximum": plan.maximum_entry, "stop": plan.initial_stop,
                "quantity": plan.quantity, "start": plan.valid_from,
                "end": plan.expires_at,
            },
        )
        owner = uuid4()
        session.execute(
            text(
                "INSERT INTO order_intents (id,trade_plan_id,purpose,state,"
                "idempotency_key,request_snapshot,created_at,updated_at,request_hash,"
                "client_order_id) VALUES (:id,:plan,'ENSURE_PROTECTIVE_STOP',"
                "'ACKNOWLEDGED',:key,'{}',:now,:now,:hash,:client)"
            ),
            {"id": owner, "plan": plan_id, "key": str(owner), "now": NOW,
             "hash": canonical_hash({}), "client": _protective().client_order_id},
        )
        session.execute(
            text(
                "INSERT INTO order_intent_events (id,order_intent_id,event_version,"
                "state,reason_code,event_hash,event_data,idempotency_key,occurred_at) "
                "VALUES (:id,:owner,1,'ACKNOWLEDGED','TEST',:hash,'{}',:key,:now)"
            ),
            {"id": uuid4(), "owner": owner, "key": str(owner), "now": NOW,
             "hash": canonical_hash({"intent_id": owner, "state": "ACKNOWLEDGED",
                                     "data": {}})},
        )
    journal = PostgresPaperExitJournal(factory)
    initial = replace(_frozen_exit(plan), last_observed_at=NOW - timedelta(seconds=1))
    journal.journal_transition(
        plan=plan, transition=PaperExitTransition(initial), actions=(),
        recorded_at=NOW - timedelta(seconds=1),
    )
    template = _transition(
        plan, kind=PaperExitCommandKind.TIME_EXIT, quantity=5, release=5,
        maximum_aggregate=5,
    )
    evidence = ExitActionEvidence(
        ExitEvidenceAction.MANDATORY_EXIT, plan.decision_hash, plan.symbol, NOW, NOW,
        NOW, Decimal("110"), Decimal("110.01"), None, None,
        NOW + timedelta(minutes=5), NOW + timedelta(hours=2),
    )
    transition = PaperExitTransition(
        replace(
            initial,
            phase=PaperExitPhase.FULL_EXIT_PENDING,
            pending_command_id=template.exit.pending_command_id,
            pending_full_exit_kind=PaperExitCommandKind.TIME_EXIT,
            pending_full_exit_quantity=5,
            last_observed_at=NOW,
        ),
        (replace(template.commands[0], action_evidence=evidence),),
    )

    class Live:
        """Stop new until canceled; after the market sell, `then`."""

        then = None

        def refresh_action_facts(self, **kwargs):
            if self.then is not None:
                return self.then.refresh_action_facts(**kwargs)
            canceled = bool(broker.cancel_calls)
            stop = _protective(status="canceled" if canceled else "new")
            snapshot = _snapshot(
                protective_orders=() if canceled else (stop,), recent_orders=(stop,),
                open_sells=0 if canceled else 5, available=5 if canceled else 0,
            )
            quote = AlpacaExitSnapshot(
                "AAPL", "sip", Decimal("110"), Decimal("110.01"), None, NOW, None,
                (), (),
            )
            return snapshot, quote

    live = Live()
    clock = [NOW]
    workflow = PaperExitApplicationWorkflow(
        journal=journal, broker=broker, clock=lambda: clock[0], action_refresher=live
    )
    sold = workflow.apply(
        plan=plan, previous_exit=initial, transition=transition,
        broker_snapshot=_snapshot(recent_orders=(_protective(),)), gates=GATES, now=NOW,
    )
    assert sold.status is ExitApplicationStatus.APPLIED, sold.discrepancy_codes
    return SimpleNamespace(
        plan=plan, plan_id=plan_id, broker=broker, journal=journal, workflow=workflow,
        live=live, clock=clock, transition=transition, sold=sold,
    )


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
@pytest.mark.parametrize("filled", [0, 2])
def test_real_journal_restores_after_an_acknowledged_full_exit_ended(filled):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from swing_trading_assistant.persistence.paper_exit import (
        _latest_exit_event,
        _verify_exit_event_chain,
    )

    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            s = _real_journal_full_exit_sold(factory)
            plan, plan_id, broker, journal, workflow, live, clock, transition, sold = (
                s.plan, s.plan_id, s.broker, s.journal, s.workflow, s.live, s.clock,
                s.transition, s.sold,
            )
            assert sold.status is ExitApplicationStatus.APPLIED
            command = transition.commands[0]
            market_request = broker.submissions[-1]
            assert market_request.idempotency_key == command.idempotency_key
            # A later cycle journals a plain update: the latest event has no command.
            update = replace(sold.exit, last_observed_at=NOW + timedelta(seconds=40))
            journal.journal_transition(
                plan=plan, transition=PaperExitTransition(update), actions=(),
                recorded_at=NOW + timedelta(seconds=40),
            )
            chain = journal.full_exit_command_chain(plan=plan, command_id=command.command_id)
            assert chain is not None
            stored, dispatches = chain
            assert stored.compensation is not None and stored.action_evidence is not None
            assert [d.action.kind.value for d in dispatches] == [
                "CANCEL_ORDER", "SUBMIT_MARKET_SELL",
            ]
            assert all(not d.should_dispatch and not d.requires_lookup for d in dispatches)
            assert journal.full_exit_command_chain(plan=plan, command_id="sta-v1-other") is None

            clock[0] = NOW + timedelta(seconds=90)
            live.then = TerminalRefresher(
                clock[0], _submitted(market_request), status="canceled", filled=filled
            )
            restored = workflow.restore_after_terminal_full_exit(
                plan=plan, exit=update, gates=GATES
            )
            assert restored.status is ExitApplicationStatus.APPLIED, restored.discrepancy_codes
            assert restored.exit.phase is PaperExitPhase.PROTECTION_RESTORE_PENDING
            assert broker.submissions[-1].quantity == 5 - filled
            assert broker.submissions[-1].stop_price == Decimal("90")
            with factory.begin() as session:
                _verify_exit_event_chain(session, plan_id, plan)
                latest = _latest_exit_event(session, plan_id)
                assert latest["phase"] == "PROTECTION_RESTORE_PENDING"
            outer.rollback()
    finally:
        engine.dispose()


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL")
def test_real_journal_exit_in_progress_checkpoint_is_clear_so_ps_100_adds_nothing(monkeypatch):
    """PS-100 x PS-104: while the full exit's own market sell works (stop canceled,
    sell journaled and acknowledged), the real journal knows both orders, so a broker
    checkpoint that sees exactly that is CLEAR and PS-100 appends no NOT_CLEAR code.

    Two fixture stand-ins are substituted, nothing PS-104 journals: the protective
    stop is a bare intent (``'{}'`` request, no attempt history), so it can never be
    a verified known-terminal order and is dropped from the terminal read and the
    broker's recent orders; the re-hashed fixture plan does not join its signal and
    evaluation, so the portfolio commitment carries the exit's broker position (5).
    The orders the full exit itself journaled are read and verified by production
    SQL, and the checkpoint is evaluated by ``record_pre_entry_checkpoint``."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session, sessionmaker

    from swing_trading_assistant.brokers import PaperOrderSemanticIdentity
    from swing_trading_assistant.persistence import paper_execution as persistence
    from swing_trading_assistant.persistence.paper_execution import (
        PositionLine,
        PostgresPaperExecutionRepository,
        PreEntryBrokerCheckpointDraft,
        canonical_hash,
    )
    from swing_trading_assistant.worker import PaperCyclePreflight, _preflight_reason_codes

    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection, connection.begin() as outer:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            s = _real_journal_full_exit_sold(factory)
            assert s.sold.status is ExitApplicationStatus.APPLIED, s.sold.discrepancy_codes
            assert s.sold.exit.phase is PaperExitPhase.FULL_EXIT_PENDING
            # All production SQL runs inside the caller's rollback snapshot; nested
            # sessions must not reset its isolation level (test_unsent_entry_reservation).
            class RollbackSession(Session):
                def execute(self, statement, *args, **kwargs):
                    if str(statement).startswith("SET TRANSACTION ISOLATION LEVEL"):
                        return None
                    return super().execute(statement, *args, **kwargs)

            repository = PostgresPaperExecutionRepository(sessionmaker(
                bind=connection, class_=RollbackSession, expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            ))
            portfolio_id = repository.ensure_champion_portfolio(created_at=NOW)
            at = NOW + timedelta(seconds=5)
            # The broker during the window: the canceled stop and the own working sell.
            stop = _protective(status="canceled")
            sell = _submitted(s.broker.submissions[-1])
            assert sell.status not in {"filled", "canceled", "expired", "rejected"}
            assert sell.quantity == 5 and sell.filled_quantity == 0

            real_rows = persistence._known_terminal_recent_orders_from_rows

            def without_stand_in(**kwargs):
                rows = [row for row in kwargs.pop("rows")
                        if row["client_order_id"] != stop.client_order_id]
                return real_rows(rows=rows, **kwargs)

            monkeypatch.setattr(
                persistence, "_known_terminal_recent_orders_from_rows", without_stand_in,
            )
            instrument_id = connection.execute(
                text("SELECT id FROM instruments WHERE symbol='AAPL'")
            ).scalar_one()
            assert s.sold.exit.last_broker_position_quantity == 5
            real_commitment = persistence._portfolio_commitment_from_session

            def with_exit_position(*args, **kwargs):
                return replace(
                    real_commitment(*args, **kwargs), positions={instrument_id: Decimal(5)},
                )

            monkeypatch.setattr(
                persistence, "_portfolio_commitment_from_session", with_exit_position,
            )
            known_open = repository.list_known_open_orders(
                portfolio_id=portfolio_id, observed_through=at,
            )
            known_terminal = repository.list_known_terminal_recent_orders(
                portfolio_id=portfolio_id, observed_after=at - timedelta(days=7),
                observed_through=at,
            )
            commitment = repository.portfolio_commitment(portfolio_id=portfolio_id)
            assert known_open.complete, known_open.discrepancy_codes
            assert known_terminal.complete, known_terminal.discrepancy_codes
            assert commitment.complete
            # The own working sell is journal-known open, never an unknown order.
            assert known_open.client_order_ids == (sell.client_order_id,)
            assert sell.client_order_id not in known_terminal.client_order_ids
            # The journal's identity equals what the broker reports for the sell.
            assert known_open.identities == (PaperOrderSemanticIdentity.from_order(sell),)
            recent = tuple(sorted(known_terminal.identities, key=lambda i: i.client_order_id))
            semantic_hash = canonical_hash({
                "broker": "ALPACA_PAPER", "broker_observed_at": at,
                "orders": tuple(identity.as_snapshot() for identity in recent),
            })
            checkpoint = repository.record_pre_entry_checkpoint(PreEntryBrokerCheckpointDraft(
                portfolio_id=portfolio_id, broker="ALPACA_PAPER", account_status="ACTIVE",
                currency="USD", cash=Decimal(10000), equity=Decimal(10550),
                non_marginable_buying_power=Decimal(10000), trading_blocked=False,
                account_blocked=False, trade_suspended_by_user=False,
                account_is_complete=True, positions_are_complete=True,
                open_orders_are_complete=True, recent_orders_are_complete=True,
                positions=(PositionLine(instrument_id, Decimal(5), Decimal(100), Decimal(0)),),
                expected_positions=commitment.positions,
                open_order_client_ids=(sell.client_order_id,),
                recent_order_client_ids=tuple(i.client_order_id for i in recent),
                required_notional=Decimal(0), broker_observed_at=at, recorded_at=at,
                idempotency_key=uuid4().hex,
                known_terminal_recent_order_client_ids=known_terminal.client_order_ids,
                known_terminal_recent_orders_are_complete=True,
                known_terminal_recent_orders_snapshot_hash=known_terminal.snapshot_hash,
                known_terminal_recent_orders_observed_after=at - timedelta(days=7),
                known_terminal_recent_orders_observed_through=at,
                recent_order_semantic_identities=recent,
                recent_order_semantic_snapshot_hash=semantic_hash,
                known_open_order_semantic_identities=known_open.identities,
                known_open_orders_are_complete=True,
                known_open_orders_snapshot_hash=known_open.snapshot_hash,
                portfolio_commitment_snapshot_hash=commitment.snapshot_hash,
            ))
            assert checkpoint.discrepancy_codes == (), checkpoint.discrepancy_codes
            assert checkpoint.status == "CLEAR"
            # A CLEAR checkpoint never sets PS-100's flag; the explicit reason stands alone.
            preflight = PaperCyclePreflight(
                reason_codes=("NO_PENDING_PLAN",), reconciliation_complete=True,
                reconciliation_clear=True, bootstrap_clear=True, checkpoint_mismatch=False,
                checkpoint_id=checkpoint.checkpoint_id, checkpoint_hash=checkpoint.checkpoint_hash,
            )
            codes = _preflight_reason_codes(preflight, at)
            assert codes == ("NO_PENDING_PLAN",)
            assert not {"RECONCILIATION_NOT_CLEAR", "BOOTSTRAP_NOT_CLEAR"} & set(codes)
            outer.rollback()
    finally:
        engine.dispose()
