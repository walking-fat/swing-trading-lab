"""Identify reporting rejection without converting incomplete proof into authority."""

import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest
from test_broker_protection_readiness import _facts
from test_worker import NOW, _preflight, _runtime

from swing_trading_assistant import execution_diagnostics as d
from swing_trading_assistant.execution import PaperExitPhase, PaperExitTransition
from swing_trading_assistant.exit_capabilities import broker_protection_observation
from swing_trading_assistant.worker import PaperExitSupervisorResult, _limited_capability_report


def reasons(lines):
    return [json.loads(line)["reason"] for line in lines
            if json.loads(line).get("stage") == "capability_reporting"]


def context():
    work, facts = _facts()
    proof = broker_protection_observation(work, facts, now=NOW)
    assert proof is not None
    runtime, _ = _runtime([])
    verifier = Mock()
    verifier.verify.return_value = True
    return replace(runtime, protection_reporting_verifier=verifier), proof, verifier


def result(proofs, recovered=1):
    return PaperExitSupervisorResult(
        recovered_exits=recovered, stable=False, reason_codes=("PROTECTED_DATA_LIMITED",),
        application_statuses=("APPLIED",) * (recovered - 1) + ("DATA_LIMITED",),
        protection_observations=proofs,
    )


def test_nine_accepted_exit_statuses_do_not_prove_nine_protection_observations():
    # Mirrors retained cycle cardinality, not a claim to reconstruct lost runtime facts.
    runtime, proof, verifier = context()
    proofs = tuple(replace(proof, report=replace(proof.report, symbol=f"T{i}")) for i in range(8))
    cycle = replace(result(proofs, 9),
                    application_statuses=("APPLIED",) * 6 + ("DATA_LIMITED",) * 3)
    lines = []
    with d.cycle(lines.append):
        assessment = _limited_capability_report(runtime, _preflight(checkpoint_hash="a" * 64),
                                                cycle, clock=lambda: NOW)
    assert assessment is None
    verifier.verify.assert_not_called()
    assert reasons(lines) == ["CAPABILITY_COVERAGE_INCOMPLETE"]


@pytest.mark.parametrize("failure,expected", [
    ("preflight", "CAPABILITY_PREFLIGHT_INVALID"),
    ("verifier", "CAPABILITY_VERIFIER_REJECTED"),
    ("exception", "CAPABILITY_EXCEPTION"),
    ("expired", "CAPABILITY_EXPIRED"),
])
def test_final_rejection_stage_visible_without_payloads(failure, expected):
    runtime, proof, verifier = context()
    preflight = _preflight(checkpoint_hash="a" * 64)
    if failure == "preflight":
        preflight = replace(preflight, reconciliation_clear=False)
    if failure == "verifier":
        verifier.verify.return_value = False
    if failure == "exception":
        verifier.verify.side_effect = RuntimeError("secret-account-and-provider-url")
    if failure == "expired":
        proof = replace(proof, monitoring_deadline=NOW)
    lines = []
    with d.cycle(lines.append):
        assert _limited_capability_report(runtime, preflight, result((proof,)),
                                          clock=lambda: NOW) is None
    assert reasons(lines) == [expected]
    assert "secret-account-and-provider-url" not in "".join(lines)


@pytest.mark.parametrize("failure,expected", [
    ("time", "PROOF_TIME_INVALID"), ("quantity", "PROOF_STATE_INVALID"),
    ("entry", "PROOF_ENTRY_INVALID"), ("fills", "PROOF_ENTRY_INVALID"),
    ("runner_fills", "PROOF_FILLS_INVALID"),
])
def test_symbol_specific_proof_failure_is_visible(failure, expected):
    work, facts = _facts()
    if failure == "time":
        facts = replace(facts, broker_clock_at=NOW - timedelta(seconds=6))
    elif failure == "quantity":
        facts = replace(facts, confirmed_protective_quantity=1)
    elif failure == "entry":
        facts = replace(facts, broker_snapshot=replace(facts.broker_snapshot, entry_order=None))
    else:
        if failure == "runner_fills":
            work = replace(work, transition=PaperExitTransition(
                replace(work.exit, phase=PaperExitPhase.RUNNER),
            ))
        facts = replace(facts, broker_snapshot=replace(facts.broker_snapshot, recent_fills=()))
    lines = []
    with d.cycle(lines.append):
        assert broker_protection_observation(work, facts, now=NOW) is None
    assert reasons(lines) == [expected]
    assert next(json.loads(line) for line in lines
                if json.loads(line).get("reason") == expected)["symbol"] == work.plan.symbol


def test_diagnostic_failure_cannot_change_proof_rejection(monkeypatch):
    monkeypatch.setattr(d, "collection", Mock(side_effect=RuntimeError("sink failed")))
    assert d.reporting_rejection("PROOF_TIME_INVALID") is None
