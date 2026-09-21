"""Bounded phase attribution cannot move work or change execution results."""

import json

import pytest
from test_worker import NOW, FakeFactory, FakeShadowObserver, _runtime, _settings

from swing_trading_assistant import execution_diagnostics as d
from swing_trading_assistant.worker import run_worker_cycle


@pytest.mark.parametrize("observer_fails", [False, True])
@pytest.mark.parametrize("sink_fails", [False, True])
def test_phase_attribution_preserves_order_result_and_original_inputs(
    monkeypatch, observer_fails, sink_fails,
):
    at = [100.0]
    monkeypatch.setattr(d.time, "monotonic", lambda: at[0])

    def run(timed):
        events, lines = [], []
        observer = FakeShadowObserver(events, fail=observer_fails)
        runtime, _ = _runtime(events, shadow_observer=observer)
        for target, method, seconds in (
            (runtime.exit_recovery, "recoverable_exit_work", .1),
            (runtime.preflight, "run_preflight", .2),
            (runtime.recovery, "recoverable_work", .3),
            (observer, "observe", 2.4),
            (runtime.claims, "claim_next", .05),
        ):
            original = getattr(target, method)

            def delayed(*args, _original=original, _seconds=seconds, **kwargs):
                at[0] += _seconds
                return _original(*args, **kwargs)

            monkeypatch.setattr(target, method, delayed)

        def emit(line):
            if sink_fails:
                raise OSError("private sink failure")
            lines.append(json.loads(line))

        def execute():
            return run_worker_cycle(settings=_settings(provider=True, paper=True),
                                    factory=FakeFactory(paper=runtime), now=NOW, clock=lambda: NOW)

        if timed:
            with d.cycle(emit):
                report = execute()
                assert all(item["event_type"] == "worker_cycle_started" for item in lines)
        else:
            report = execute()
        return report, events, lines

    baseline, baseline_events, _ = run(False)
    report, events, lines = run(True)
    assert report == baseline and events == baseline_events
    if not sink_fails:
        phases = [item for item in lines if item.get("reason") == "PHASE_COMPLETE"]
        assert [(item["stage"], item["elapsed_ms"]) for item in phases] == [
            ("cycle_exit_supervision", 100), ("cycle_entry_preflight", 200),
            ("cycle_entry_recovery", 300), ("cycle_research_observation", 2400),
            ("cycle_entry_claim", 50),
        ]
        assert all(item["symbol"] == "PORTFOLIO" for item in phases)
        assert "private" not in json.dumps(lines)


def test_phase_finalizes_on_exception_without_replacing_it(monkeypatch):
    at, lines = [0.0], []
    monkeypatch.setattr(d.time, "monotonic", lambda: at[0])
    with d.cycle(lines.append):
        d.stage("orders")
        with pytest.raises(ValueError, match="original error"), d.worker_phases() as phase:
            phase("cycle_entry_preflight")
            at[0] = .75
            raise ValueError("original error")
        d.event("COLLECTION_COMPLETE")
    records = [json.loads(line) for line in lines]
    phase_record = next(item for item in records if item.get("reason") == "PHASE_COMPLETE")
    assert phase_record["elapsed_ms"] == 750
    assert next(item for item in records if item.get("reason") == "COLLECTION_COMPLETE")[
        "stage"
    ] == "orders"
    assert "original error" not in "".join(lines)
