"""Protection reporting never renews trade observation or grants admission."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest
from test_protected_exit_degradation import _degraded
from test_worker import NOW, FakeFactory, _plan, _preflight, _runtime, _settings, _stable_exit_work

from swing_trading_assistant.execution import PaperExitPhase, PaperExitTransition
from swing_trading_assistant.exit_capabilities import (
    ProtectionReportingContext,
    protection_observation,
)
from swing_trading_assistant.worker import (
    PaperExitRecoveryBatch,
    _completed_capability_assessment,
    _degraded_exit_assessment,
    run_worker_cycle,
)


def _limited():
    work = _stable_exit_work(_plan())
    current = replace(work.exit, last_observed_at=NOW - timedelta(seconds=144))
    work = replace(work, previous_exit=current, transition=PaperExitTransition(current))
    return work, _degraded(work)


@pytest.mark.parametrize("verified", [True, False])
def test_limited_report_after_eight_second_cycle_never_reaches_claim(verified):
    work, facts = _limited()
    events = []
    runtime, claims = _runtime(
        events, exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=facts,
        preflight=_preflight(checkpoint_hash="a" * 64),
    )
    verifier = Mock()
    preflight = _preflight(checkpoint_hash="a" * 64)
    verifier.reporting_context.return_value = ProtectionReportingContext(
        preflight.checkpoint_id, preflight.checkpoint_hash, NOW,
    )
    verifier.verify.return_value = verified
    runtime = replace(runtime, protection_reporting_verifier=verifier)
    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True), factory=FakeFactory(paper=runtime),
        now=NOW, clock=lambda: NOW + timedelta(seconds=8),
    )
    assert report.status == "BLOCKED" and not report.claimed_new_intent
    assert not report.submission_attempted and "claim" not in events
    assert report.reason_codes == ("PROTECTED_DATA_LIMITED",)
    assert report.exit_application_statuses == ("DATA_LIMITED",)
    assert report.data_limited_exit_symbols == (work.plan.symbol,)
    assert work.exit.last_observed_at == NOW - timedelta(seconds=144)
    assert _degraded_exit_assessment(work, facts, NOW)[0] is None
    verifier.verify.assert_called_once()
    if verified:
        proof = report.capability_assessment
        assert proof is not None and not proof.new_entry_authorized
        assert proof.classification_as_of == (NOW + timedelta(seconds=8)).isoformat()
        assert proof.holdings[0].protection_verified_at == NOW.isoformat()
        assert proof.holdings[0].last_full_observed_at == work.exit.last_observed_at.isoformat()
        assert proof.holdings[0].unavailable_actions == (
            "TARGET_EVALUATION", "TRADE_THRESHOLD_HISTORY",
        )
        # Completion does not extend the reporting window or revive execution proof.
        completed = _completed_capability_assessment(report, NOW + timedelta(seconds=10))
        assert completed.capability_assessment.reporting_valid_until == proof.reporting_valid_until
        assert _completed_capability_assessment(
            report, NOW + timedelta(seconds=130),
        ).capability_assessment is None
    else:
        assert report.capability_assessment is None


@pytest.mark.parametrize("failure", [
    "stop_gap", "trigger", "event", "emergency", "day11", "pending", "missing_stop",
    "quote_old", "quote_future", "unknown_events", "bad_stop", "bad_quantity", "wide_quote",
])
def test_protection_unknown_or_obligation_cannot_get_limited_proof(failure):
    work, facts = _limited()
    if failure in {"trigger", "event", "emergency", "day11"}:
        changes = {"trigger": {"protective_triggered_or_filled": True},
                   "event": {"mandatory_event_exit_due": True},
                   "emergency": {"emergency_exit_required": True}, "day11": {"holding_day": 11}}
        facts = replace(facts, observation=replace(facts.observation, **changes[failure]))
    elif failure == "pending":
        changed = replace(work.exit, pending_command_id="x")
        work = replace(work, transition=PaperExitTransition(changed))
    elif failure == "missing_stop":
        facts = replace(facts, broker_snapshot=replace(facts.broker_snapshot, protective_orders=()))
    elif failure in {"quote_old", "quote_future"}:
        age = -6 if failure == "quote_old" else 1
        facts = replace(facts, quote_at=NOW + timedelta(seconds=age))
    elif failure == "unknown_events":
        facts = replace(facts, observation=replace(facts.observation, event_snapshot_current=False))
    elif failure == "bad_stop":
        facts = replace(facts, observation=replace(facts.observation, confirmed_stop=Decimal(1)))
    elif failure == "bad_quantity":
        facts = replace(facts, observation=replace(
            facts.observation, confirmed_protective_quantity=1,
        ))
    elif failure == "wide_quote":
        facts = replace(facts, ask=facts.ask + 20)
    else:
        facts = replace(facts, bid=work.plan.initial_stop)
    assert protection_observation(work, facts, limited=True) is None


def test_quote_above_target_does_not_claim_target_history_observed():
    work, facts = _limited()
    facts = replace(facts, bid=work.exit.first_target + 1,
                    ask=work.exit.first_target + Decimal("1.1"))
    proof = protection_observation(work, facts, limited=True)
    assert proof is not None
    assert "TRADE_THRESHOLD_HISTORY" in proof.report.unavailable_actions
    assert _degraded_exit_assessment(work, facts, NOW)[0] is None


def test_runner_reporting_does_not_grant_legacy_admission():
    work, facts = _limited()
    current = replace(work.exit, phase=PaperExitPhase.RUNNER)
    work = replace(work, previous_exit=current, transition=PaperExitTransition(current))
    proof = protection_observation(work, facts, limited=True)
    assert proof is not None
    assert proof.report.unavailable_actions == ("RUNNER_STOP_EVALUATION", "TRADE_THRESHOLD_HISTORY")
    assert _degraded_exit_assessment(work, facts, NOW)[0] is None
