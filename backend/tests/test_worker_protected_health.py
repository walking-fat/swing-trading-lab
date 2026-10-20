"""Producer health proof reports ADR0027 acceptance without granting authority."""

import json
from dataclasses import asdict, replace
from datetime import timedelta

import pytest
from test_protected_exit_degradation import _degraded
from test_worker import (
    NOW,
    FakeFactory,
    _exit_facts,
    _plan,
    _preflight,
    _runtime,
    _settings,
    _stable_exit_work,
)

from scripts.cloud_healthcheck import _runtime_report_healthy
from swing_trading_assistant.worker import (
    PaperExitRecoveryBatch,
    _completed_protected_assessment,
    run_worker_cycle,
    run_worker_loop,
)


def _cycle(*, facts_kind="degraded", other_failure=False):
    work = _stable_exit_work(_plan())
    facts = _degraded(work) if facts_kind == "degraded" else _exit_facts(work)
    if facts_kind == "missing":
        facts = None
    events = []
    runtime, _ = _runtime(
        events, exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=facts,
        preflight=_preflight(
            candidate_plan=None,
            data_eligible=False,
            reason_codes=("RECONCILIATION_NOT_CLEAR",) if other_failure else ("NO_PENDING_PLAN",),
            reconciliation_clear=not other_failure,
        ),
    )
    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True), factory=FakeFactory(paper=runtime),
        now=NOW, clock=lambda: NOW,
    )
    return report, events, work


def test_proof_is_derived_from_validated_degradation_only():
    report, events, work = _cycle()
    proof = report.protected_exit_assessment
    assert proof is not None
    assert asdict(proof) == {
        "schema_version": 1, "status": "ACCEPTED", "observed_at": NOW.isoformat(),
        "valid_until": (NOW + timedelta(seconds=5)).isoformat(), "symbols": ("TEST",),
    }
    assert report.degraded_exit_symbols == proof.symbols
    assert report.exit_application_statuses == ("DEGRADED",)
    assert report.reason_codes == ("NO_PENDING_PLAN", "PROTECTED_EXIT_TRADE_STALE")
    assert not report.submission_attempted and report.exit_broker_calls == 0
    assert "claim" not in events and "exit-apply" not in events
    assert work.exit.last_observed_at == NOW - timedelta(seconds=1)
    wire = json.loads(json.dumps(asdict(report)))
    assert not _runtime_report_healthy("worker", wire)


@pytest.mark.parametrize("facts_kind", ["current", "missing"])
def test_current_or_failed_evidence_never_produces_degradation_proof(facts_kind):
    report, _, _ = _cycle(facts_kind=facts_kind)
    assert report.protected_exit_assessment is None


def test_exit_proof_cannot_erase_concurrent_preflight_failure():
    report, events, _ = _cycle(other_failure=True)
    # This is an exit-assessment proof, not a classifier for the whole cycle.
    assert report.protected_exit_assessment is not None
    assert "RECONCILIATION_NOT_CLEAR" in report.reason_codes
    assert report.status == "BLOCKED"
    assert not report.submission_attempted and "claim" not in events


@pytest.mark.parametrize("other_kind", ["current", "missing", "expired"])
def test_mixed_holdings_require_every_exit_to_be_stable(other_kind):
    first = _stable_exit_work(_plan())
    second = _stable_exit_work(replace(
        _plan(), symbol="OTHER", decision_hash="d" * 64, setup_key="other",
    ))
    second_facts = _exit_facts(second)
    if other_kind == "missing":
        second_facts = None
    elif other_kind == "expired":
        second_facts = replace(_degraded(second), quote_at=NOW - timedelta(seconds=6))

    class Observations:
        def facts_for_exit(self, *, plan, exit, now):
            return _degraded(first) if plan.symbol == "TEST" else second_facts

    runtime, _ = _runtime(
        [], exit_batch=PaperExitRecoveryBatch((first, second)),
        preflight=_preflight(
            candidate_plan=None, data_eligible=False, reason_codes=("NO_PENDING_PLAN",),
        ),
    )
    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True),
        factory=FakeFactory(paper=replace(runtime, exit_observations=Observations())),
        now=NOW, clock=lambda: NOW,
    )
    assert (report.protected_exit_assessment is not None) is (other_kind == "current")
    assert not report.submission_attempted


@pytest.mark.parametrize("seconds", [-1, 0, 4, 5, 60])
def test_completion_timestamp_cannot_extend_original_evidence_or_change_actions(seconds):
    report, _, _ = _cycle()
    completed = _completed_protected_assessment(report, NOW + timedelta(seconds=seconds))
    before, after = asdict(report), asdict(completed)
    before.pop("protected_exit_assessment")
    after.pop("protected_exit_assessment")
    assert before == after
    proof = completed.protected_exit_assessment
    assert (proof is not None) is (0 <= seconds < 5)
    if proof is not None:
        assert proof.observed_at == (NOW + timedelta(seconds=seconds)).isoformat()
        assert proof.valid_until == report.protected_exit_assessment.valid_until
    assert _completed_protected_assessment(report, NOW.replace(tzinfo=None))\
        .protected_exit_assessment is None


@pytest.mark.parametrize("completion_seconds,other_failure", [(1, False), (5, False), (1, True)])
def test_real_runloop_emits_completion_asof_or_no_proof(completion_seconds, other_failure):
    work = _stable_exit_work(_plan())
    events = []
    runtime, _ = _runtime(
        events, exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=_degraded(work),
        preflight=_preflight(
            candidate_plan=None, data_eligible=False,
            reason_codes=("RECONCILIATION_NOT_CLEAR",) if other_failure else ("NO_PENDING_PLAN",),
            reconciliation_clear=not other_failure,
        ),
    )
    ticks = iter((NOW, NOW + timedelta(seconds=completion_seconds)))
    output = []
    run_worker_loop(
        settings=_settings(provider=True, paper=True), factory=FakeFactory(paper=runtime),
        clock=lambda: next(ticks), emit=output.append, max_cycles=1,
    )
    reports = [json.loads(line) for line in output if "event_type" not in json.loads(line)]
    assert len(reports) == 1
    proof = reports[0]["protected_exit_assessment"]
    assert (proof is not None) is (completion_seconds < 5)
    if proof is not None:
        assert proof["observed_at"] == (NOW + timedelta(seconds=1)).isoformat()
        assert proof["symbols"] == ["TEST"]
    assert not reports[0]["submission_attempted"]
    assert "claim" not in events and "exit-apply" not in events


def _skip_recorder_loop(recorder=None):
    """One real Paper loop cycle; a slow recorder moves the clock 60 s forward."""
    work = _stable_exit_work(_plan())
    runtime, _ = _runtime(
        [], exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=_degraded(work),
        preflight=_preflight(
            candidate_plan=None, data_eligible=False, reason_codes=("NO_PENDING_PLAN",),
        ),
    )
    state = {"calls": 0, "delay": timedelta(seconds=1)}

    def clock():
        state["calls"] += 1
        return NOW if state["calls"] == 1 else NOW + state["delay"]

    output = []
    run_worker_loop(
        settings=_settings(provider=True, paper=True), factory=FakeFactory(paper=runtime),
        clock=clock, emit=output.append, max_cycles=1,
        quote_skip_recorder=recorder(state, output) if recorder else None,
    )
    reports = [json.loads(line) for line in output if "event_type" not in json.loads(line)]
    assert len(reports) == 1
    reports[0].pop("cycle_id")
    return reports[0], output


@pytest.mark.parametrize("behaviour", ["slow", "raises"])
def test_skip_recorder_cannot_change_the_report_or_assessments(behaviour):
    baseline, _ = _skip_recorder_loop()
    assert baseline["protected_exit_assessment"] is not None

    class Recorder:
        def __init__(self, state, output):
            self.state, self.output, self.calls = state, output, 0

        def record(self, **_values):
            self.calls += 1
            self.state["delay"] = timedelta(seconds=60)  # a hung write, seen by the clock
            if behaviour == "raises":
                raise TimeoutError("connect timeout")
            return True

    made = []

    def build(state, output):
        made.append(Recorder(state, output))
        return made[0]

    report, _ = _skip_recorder_loop(build)  # never raises
    assert made[0].calls == 1
    assert report == baseline


def test_skip_recorder_runs_only_after_the_report_and_diagnostics_are_emitted():
    seen = []

    class Recorder:
        def __init__(self, state, output):
            self.output = output

        def record(self, **values):
            seen.append([json.loads(line) for line in self.output])
            return True

    _skip_recorder_loop(Recorder)
    assert len(seen) == 1
    emitted = seen[0]
    reports = [item for item in emitted if "event_type" not in item]
    assert len(reports) == 1 and reports[0]["protected_exit_assessment"] is not None
    assert emitted[0]["event_type"] == "worker_cycle_started"
    # The cycle's diagnostics (incl. CYCLE_COMPLETE) were flushed before telemetry ran.
    assert any(item.get("reason") == "CYCLE_COMPLETE" for item in emitted)
