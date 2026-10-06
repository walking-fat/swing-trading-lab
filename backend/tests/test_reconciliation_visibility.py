"""PS-100: a broker-checkpoint mismatch on the idle path reaches health.

Before PS-100 an explicit preflight reason (NO_PENDING_PLAN, MARKET_SESSION_CLOSED,
KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE, ...) replaced RECONCILIATION_NOT_CLEAR, and
the KNOWN_*/UNKNOWN_RECENT checkpoint codes were outside the health vocabulary, so a
sustained real mismatch in a cycle without an actionable candidate never became
``reconciliation_mismatch`` (09-24: 307 idle MISMATCH checkpoints, 13:30-16:53Z).
Reporting only: the worker blocks, submits and gates exactly as before.
"""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import timedelta

import pytest
from test_paper_worker_runtime import (
    CHECKPOINT_ID,
    PORTFOLIO_COMMITMENT_HASH,
    PORTFOLIO_ID,
    FakeBootstrapBroker,
    FakeRepository,
    FixedInputs,
    _inputs,
)
from test_paper_worker_runtime import NOW as RUNTIME_NOW
from test_paper_worker_runtime import _plan as _runtime_plan
from test_worker import NOW, FakeFactory, _preflight, _runtime, _settings

from scripts import cloud_healthcheck
from scripts.cloud_health_alert import HealthAlertState, step
from swing_trading_assistant.paper_worker_runtime import (
    PaperBootstrapInputs,
    PostgresPaperPreflightAdapter,
)
from swing_trading_assistant.worker import (
    PaperCyclePreflight,
    _preflight_reason_codes,
    run_worker_cycle,
)
from swing_trading_assistant.workflows import PaperBootstrapWorkflow

NOT_CLEAR = ("RECONCILIATION_NOT_CLEAR", "BOOTSTRAP_NOT_CLEAR")


# --- runtime: which checkpoints count as a mismatch ---------------------------


def _idle_inputs(**changes: object) -> PaperBootstrapInputs:
    values: dict[str, object] = {
        "portfolio_id": PORTFOLIO_ID,
        "instrument_ids": {},
        "expected_positions": {},
        "portfolio_commitment_snapshot_hash": PORTFOLIO_COMMITMENT_HASH,
        "kill_switch_engaged": False,
    }
    values.update(changes)
    return PaperBootstrapInputs(**values)  # type: ignore[arg-type]


def _run(
    inputs: PaperBootstrapInputs, *, status: str = "CLEAR", codes: tuple[str, ...] = (),
    repository: FakeRepository | None = None,
) -> tuple[PaperCyclePreflight, FakeBootstrapBroker]:
    repository = repository or FakeRepository()
    repository.checkpoint = replace(
        repository.checkpoint, status=status, discrepancy_codes=codes,
    )
    broker = FakeBootstrapBroker()
    result = PostgresPaperPreflightAdapter(
        repository=repository,
        bootstrap=PaperBootstrapWorkflow(broker),
        inputs=FixedInputs(inputs),
    ).run_preflight(now=RUNTIME_NOW)
    return result, broker


def test_ps_100_idle_checkpoint_mismatch_is_reported_beside_no_pending_plan() -> None:
    result, broker = _run(
        _idle_inputs(), status="MISMATCH",
        codes=("POSITION_CONTENT_MISMATCH", "PORTFOLIO_COMMITMENT_SNAPSHOT_MISMATCH"),
    )
    assert broker.events == ["account", "positions", "orders", "orders"]
    assert result.reason_codes == ("NO_PENDING_PLAN",)
    assert result.checkpoint_id == CHECKPOINT_ID
    assert result.checkpoint_mismatch is True
    assert not result.reconciliation_clear and not result.bootstrap_clear
    assert not result.safe_for_new_entry
    assert _preflight_reason_codes(result, RUNTIME_NOW) == ("NO_PENDING_PLAN", *NOT_CLEAR)


def test_ps_100_clear_idle_checkpoint_adds_nothing() -> None:
    result, _ = _run(_idle_inputs())
    assert result.reconciliation_clear is True
    assert result.checkpoint_mismatch is False
    assert _preflight_reason_codes(result, RUNTIME_NOW) == ("NO_PENDING_PLAN",)


def test_ps_100_throttled_cycle_reads_no_broker_and_claims_no_mismatch() -> None:
    result, broker = _run(
        _idle_inputs(checkpoint_refresh_due=False), status="MISMATCH",
        codes=("POSITION_CONTENT_MISMATCH",),
    )
    assert broker.events == []
    assert result.checkpoint_id is None
    assert result.checkpoint_mismatch is False
    assert _preflight_reason_codes(result, RUNTIME_NOW) == ("NO_PENDING_PLAN",)


def test_ps_100_known_terminal_orders_incomplete_reports_the_mismatch_too() -> None:
    """10-05 19:46:15Z shape: an exit fill the bounded journal read cannot verify yet."""
    repository = FakeRepository()
    repository.known_orders = replace(
        repository.known_orders, complete=False, discrepancy_codes=("JOURNAL_INCOMPLETE",),
    )
    result, _ = _run(
        _idle_inputs(), repository=repository, status="MISMATCH",
        codes=("KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE", "UNKNOWN_RECENT_ORDERS_PRESENT"),
    )
    assert result.reason_codes == ("NO_PENDING_PLAN", "KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE")
    assert result.checkpoint_mismatch is True
    assert _preflight_reason_codes(result, RUNTIME_NOW) == (
        "NO_PENDING_PLAN", "KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE", *NOT_CLEAR,
    )


@pytest.mark.parametrize("codes", [
    ("INSUFFICIENT_CASH",),
    ("INSUFFICIENT_CASH", "INSUFFICIENT_NON_MARGINABLE_BUYING_POWER"),
])
def test_ps_100_cash_only_checkpoint_keeps_the_gate_closed_but_is_no_mismatch(codes) -> None:
    """A pending plan larger than cash outside the session is an entry gate, not a
    broker/journal disagreement: no overnight reconciliation page. The entry gate is
    unchanged (the checkpoint is still not clear)."""
    plan = _runtime_plan()
    result, _ = _run(
        _inputs(plan, market_session_open=False), status="MISMATCH", codes=codes,
    )
    assert result.reason_codes == ("MARKET_SESSION_CLOSED",)
    assert not result.reconciliation_clear and not result.bootstrap_clear
    assert not result.safe_for_new_entry
    assert result.checkpoint_mismatch is False
    assert _preflight_reason_codes(result, RUNTIME_NOW) == ("MARKET_SESSION_CLOSED",)


def test_ps_100_cash_code_beside_a_real_mismatch_still_counts() -> None:
    plan = _runtime_plan()
    result, _ = _run(
        _inputs(plan, market_session_open=False), status="MISMATCH",
        codes=("INSUFFICIENT_CASH", "OPEN_ORDER_CONTENT_MISMATCH"),
    )
    assert result.checkpoint_mismatch is True
    assert _preflight_reason_codes(result, RUNTIME_NOW) == ("MARKET_SESSION_CLOSED", *NOT_CLEAR)


def test_ps_100_mismatch_flag_requires_a_recorded_not_clear_checkpoint() -> None:
    with pytest.raises(ValueError):
        PaperCyclePreflight(checkpoint_mismatch=True, reason_codes=("NO_PENDING_PLAN",))
    with pytest.raises(ValueError):
        _preflight(checkpoint_mismatch=True)  # CLEAR checkpoint


def test_ps_100_derived_reasons_are_unchanged_without_explicit_codes() -> None:
    preflight = _preflight(
        reconciliation_clear=False, bootstrap_clear=False, checkpoint_mismatch=True,
    )
    codes = _preflight_reason_codes(preflight, NOW)
    assert codes.count("RECONCILIATION_NOT_CLEAR") == 1
    assert codes.count("BOOTSTRAP_NOT_CLEAR") == 1


# --- worker cycle: reporting only -------------------------------------------


def _idle_cycle(**changes: object) -> tuple[dict[str, object], list[str]]:
    events: list[str] = []
    # The real idle preflight: no candidate, so every candidate gate is closed.
    preflight = _preflight(
        candidate_plan=None, market_session_open=False, data_eligible=False,
        event_eligible=False, research_eligible=False, cash_eligible=False,
        exposure_eligible=False, reason_codes=("NO_PENDING_PLAN",), **changes,
    )
    runtime, _ = _runtime(events, preflight=preflight)
    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=runtime), now=NOW,
    )
    assert report.submission_attempted is False
    assert report.claimed_new_intent is False
    assert not any(event.startswith("claim") for event in events)
    return json.loads(json.dumps(asdict(report))), events


def test_ps_100_idle_cycle_with_mismatch_reports_not_clear_and_does_nothing_else() -> None:
    clean, clean_events = _idle_cycle()
    dirty, dirty_events = _idle_cycle(
        reconciliation_clear=False, bootstrap_clear=False, checkpoint_mismatch=True,
    )
    assert clean["status"] == dirty["status"] == "BLOCKED"
    assert clean["reason_codes"] == ["NO_PENDING_PLAN"]
    assert dirty["reason_codes"] == ["NO_PENDING_PLAN", *NOT_CLEAR]
    # Same work either way: the flag changes the report, not the cycle.
    assert clean_events == dirty_events
    assert cloud_healthcheck._runtime_report_healthy("worker", clean)
    assert not cloud_healthcheck._runtime_report_healthy("worker", dirty)


# --- health: vocabulary, classification and the 600 s sustain ----------------


def test_ps_100_checkpoint_codes_are_known_vocabulary() -> None:
    codes = sorted(cloud_healthcheck.CHECKPOINT_MISMATCH_REASONS)
    summary = cloud_healthcheck._worker_failure_summary(
        {"status": "BLOCKED", "reason_codes": ["NO_PENDING_PLAN", *codes]}
    )
    assert summary["reason_codes"] == ["NO_PENDING_PLAN", *codes]
    assert cloud_healthcheck.CHECKPOINT_MISMATCH_REASONS <= cloud_healthcheck.RECONCILIATION_REASONS
    # Exactly the KNOWN_*/UNKNOWN_RECENT codes the checkpoint and preflight produce.
    assert set(codes) == {
        "KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE", "KNOWN_OPEN_ORDERS_INCOMPLETE",
        "KNOWN_OPEN_ORDER_SNAPSHOT_MISMATCH", "KNOWN_RECENT_ORDER_WINDOW_MISMATCH",
        "KNOWN_RECENT_ORDER_SNAPSHOT_MISMATCH", "UNKNOWN_RECENT_ORDERS_PRESENT",
    }


def _health(*failures: dict[str, object], session_open: bool = True) -> dict[str, object]:
    report: dict[str, object] = {
        "checks": {}, "failed": [], "session_open": session_open,
        "worker_failure_reports": [
            cloud_healthcheck._worker_failure_summary(item) for item in failures
        ],
    }
    report["conditions"] = cloud_healthcheck.classify(report, now=NOW)
    return report


IDLE_MISMATCH = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
                 "reason_codes": ["NO_PENDING_PLAN", *NOT_CLEAR]}
EXIT_FILL_TRANSIENT = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
                       "reason_codes": ["NO_PENDING_PLAN",
                                        "KNOWN_TERMINAL_RECENT_ORDERS_INCOMPLETE", *NOT_CLEAR]}


@pytest.mark.parametrize("failure", [IDLE_MISMATCH, EXIT_FILL_TRANSIENT])
def test_ps_100_idle_mismatch_is_reconciliation_mismatch_with_600s_sustain(failure) -> None:
    conditions = {item["key"]: item for item in _health(failure)["conditions"]}
    assert set(conditions) == {"reconciliation_mismatch"}
    assert conditions["reconciliation_mismatch"]["severity"] == "critical"
    assert conditions["reconciliation_mismatch"]["sustain_seconds"] == 600
    assert timedelta(minutes=10) == cloud_healthcheck.RECONCILIATION_SUSTAIN


def test_ps_100_no_pending_plan_alone_stays_benign() -> None:
    clean = {"mode": "PAPER", "status": "BLOCKED", "submission_attempted": False,
             "reason_codes": ["NO_PENDING_PLAN"]}
    # A healthy cycle is never collected as a failure, so nothing is classified.
    assert cloud_healthcheck._runtime_report_healthy("worker", clean)
    assert _health()["conditions"] == []


def _pages(samples: list[dict[str, object]]) -> list[tuple[str, ...]]:
    state = HealthAlertState()
    pages = []
    for index, report in enumerate(samples):
        state, _, page = step(report, state, now=NOW + timedelta(minutes=index))
        pages.append(page)
    return pages


@pytest.mark.parametrize("minutes,paged", [(9, False), (10, True)])
def test_ps_100_sustained_idle_mismatch_pages_only_after_the_sustain(minutes, paged) -> None:
    pages = _pages([_health(IDLE_MISMATCH)] * (minutes + 1))
    assert all(page == () for page in pages[:-1])
    assert (pages[-1] == ("reconciliation_mismatch",)) is paged


def test_ps_100_one_cycle_exit_fill_transient_does_not_page() -> None:
    """10-05 19:46:15Z replay: one MISMATCH checkpoint, CLEAR 47 s later. The cycle
    stays in the 2-minute classification window for at most 3 one-minute samples."""
    healthy = _health()
    samples = [_health(EXIT_FILL_TRANSIENT)] * 3 + [healthy] * 15
    assert all(page == () for page in _pages(samples))


def test_ps_100_flapping_short_mismatches_do_not_add_up_to_a_page() -> None:
    healthy = _health()
    samples = ([_health(IDLE_MISMATCH)] * 3 + [healthy] * 2) * 6
    assert all(page == () for page in _pages(samples))
