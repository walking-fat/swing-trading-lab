"""The real worker report must satisfy the strict host capability contract."""

import json
from dataclasses import asdict, replace
from datetime import timedelta
from unittest.mock import Mock

from test_broker_protection_readiness import _facts
from test_exit_capability_producer import _limited
from test_worker import NOW, FakeFactory, _preflight, _runtime, _settings

from scripts.cloud_healthcheck import _exit_data_missing_symbols, _worker_capability
from swing_trading_assistant.execution.exit_evidence import ExitActionEvidence, ExitEvidenceAction
from swing_trading_assistant.exit_capabilities import ProtectionReportingContext
from swing_trading_assistant.worker import (
    PaperExitMarketEvidenceFacts,
    PaperExitRecoveryBatch,
    run_worker_cycle,
)


def test_stale_trade_application_reports_limited_status_host_accepts():
    work, broker = _facts()
    _, market = _limited()
    observation = replace(market.observation, market_snapshot_current=True)
    evidence = ExitActionEvidence(
        action=ExitEvidenceAction.BROKER_RECONCILIATION,
        plan_decision_hash=work.plan.decision_hash,
        symbol=work.plan.symbol,
        evaluated_at=NOW,
        broker_observed_at=NOW,
        quote_at=NOW,
        bid=market.bid,
        ask=market.ask,
        trade_at=observation.last_trade_at,
        last_trade=observation.last_trade,
        events_valid_until=market.events_valid_until,
        session_close_at=market.session_close_at,
    )
    facts = PaperExitMarketEvidenceFacts(
        observation=replace(observation, action_evidence=evidence),
        broker_snapshot=market.broker_snapshot,
        quote_at=market.quote_at,
        bid=market.bid,
        ask=market.ask,
        facts_started_at=market.facts_started_at,
        events_valid_until=market.events_valid_until,
        session_close_at=market.session_close_at,
        broker_protection=broker,
    )
    events = []
    preflight = _preflight(checkpoint_hash="a" * 64)
    runtime, _ = _runtime(
        events, exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=facts,
        preflight=preflight,
    )
    verifier = Mock()
    verifier.reporting_context.return_value = ProtectionReportingContext(
        preflight.checkpoint_id, preflight.checkpoint_hash, NOW,
    )
    verifier.verify.return_value = True
    runtime = replace(runtime, protection_reporting_verifier=verifier)
    completed = NOW + timedelta(seconds=8)
    report = run_worker_cycle(
        settings=_settings(provider=True, paper=True), factory=FakeFactory(paper=runtime),
        now=NOW, clock=lambda: completed,
    )
    wire = json.loads(json.dumps(asdict(report)))

    assert "exit-apply" in events
    assert report.status == "BLOCKED" and not report.submission_attempted
    assert report.reason_codes == ("PROTECTED_DATA_LIMITED",)
    assert report.exit_application_statuses == ("DATA_LIMITED",)
    assert report.data_limited_exit_symbols == (work.plan.symbol,)
    assert report.capability_assessment is not None
    assert report.capability_assessment.holdings[0].unavailable_actions
    assert _worker_capability(wire, now=completed) is not None
    # The host attributes the limited holding by identity from the wire report.
    assert _exit_data_missing_symbols(wire) == {work.plan.symbol}
    assert "*" in _exit_data_missing_symbols({**wire, "data_limited_exit_symbols": []})

    wire["exit_application_statuses"] = ["APPLIED"]
    assert _worker_capability(wire, now=completed) is None
