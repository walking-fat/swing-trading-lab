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


class _ClaimConflict(RuntimeError):
    pass


def test_swallowed_cycle_exception_is_logged_without_message_and_stays_fail_closed(
    monkeypatch,
):
    events, lines = [], []
    runtime, _ = _runtime(events)

    def conflict(*args, **kwargs):
        try:
            raise KeyError("private cause https://paper-api.example/secret-token")
        except KeyError as cause:
            raise _ClaimConflict("private claim text secret-token") from cause

    monkeypatch.setattr(runtime.claims, "claim_next", conflict)
    with d.cycle(lambda line: lines.append(json.loads(line))):
        report = run_worker_cycle(settings=_settings(provider=True, paper=True),
                                  factory=FakeFactory(paper=runtime), now=NOW,
                                  clock=lambda: NOW)
    assert (report.mode, report.status, report.reason_codes) == (
        "DISABLED", "FAILED_CLOSED", ("WORKER_CYCLE_FAILED",))
    [record] = [item for item in lines if item["event_type"] == "worker_cycle_exception"]
    assert record["phase"] == "cycle_entry_claim"
    assert record["exception_type"].endswith("test_worker_phase_timing._ClaimConflict")
    chain = record["exception_chain"]
    assert [item["exception_type"] for item in chain] == [
        record["exception_type"], "builtins.KeyError"]
    assert chain[0]["traceback"][-1].endswith(":conflict")
    assert any(frame.startswith("swing_trading_assistant/worker.py:")
               and frame.endswith(":_run_paper_cycle") for frame in chain[0]["traceback"])
    assert record["cycle_id"] == lines[0]["cycle_id"]
    # Emitted at once, before the buffered cycle records, and never the message text.
    assert lines.index(record) == 1
    text = json.dumps(lines)
    assert "private" not in text and "secret" not in text and "example" not in text


def test_cycle_exception_logging_is_inert_without_a_cycle_and_never_raises(monkeypatch):
    d.worker_cycle_exception(ValueError("outside any cycle"))

    def broken(record):
        raise OSError("sink down")

    with d.cycle(lambda line: None):
        with monkeypatch.context() as patch:
            patch.setattr(d, "_write", broken)
            d.worker_cycle_exception(ValueError("x"))
