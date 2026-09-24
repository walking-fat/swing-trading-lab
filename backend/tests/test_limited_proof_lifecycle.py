"""A post-apply limited proof binds the persisted state, not fresh trade authority."""

from dataclasses import replace

import pytest
from test_broker_protection_readiness import _facts
from test_exit_capability_producer import _limited
from test_worker import NOW

from swing_trading_assistant.execution import PaperExitTransition
from swing_trading_assistant.exit_capabilities import protection_observation


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("post_apply", [False, True])
def test_broker_limited_proof_binds_expected_lifecycle_without_renewing_trade(version, post_apply):
    work, broker = _facts()
    _, market = _limited()
    last_full = work.exit.last_observed_at
    if version:
        current = replace(work.exit, observation_evidence_version=1,
                          last_full_trade_observed_at=last_full)
        work = replace(work, previous_exit=current, transition=PaperExitTransition(current))
    facts = replace(market, broker_protection=broker)
    before = protection_observation(work, facts, limited=True)
    assert before is not None
    applied = replace(work.exit, last_observed_at=NOW, observation_evidence_version=1,
                      last_full_trade_observed_at=last_full)
    proof = protection_observation(
        work, facts, limited=True, expected_exit=applied if post_apply else None,
    )
    assert proof is not None
    assert proof.expected_exit == (applied if post_apply else work.exit)
    assert proof.report == before.report
    assert proof.report.last_full_observed_at == last_full.isoformat()
    assert proof.report.missing_observation_since == before.report.missing_observation_since
    assert proof.report.unavailable_actions == before.report.unavailable_actions
    assert proof.monitoring_deadline == before.monitoring_deadline
    assert proof.orders == before.orders


def test_expected_lifecycle_does_not_bypass_broker_protection_validation():
    work, broker = _facts()
    _, market = _limited()
    facts = replace(market, broker_protection=replace(broker, confirmed_protective_quantity=0))
    assert protection_observation(
        work, facts, limited=True, expected_exit=replace(work.exit, last_observed_at=NOW),
    ) is None
