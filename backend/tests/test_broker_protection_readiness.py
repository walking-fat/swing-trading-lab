"""Order-presence evidence is not price-action permission or guaranteed protection."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest
from test_exit_capability_producer import _limited
from test_worker import NOW, FakeFactory, _preflight, _runtime, _settings

from swing_trading_assistant.execution import PaperExitTransition
from swing_trading_assistant.exit_capabilities import (
    BrokerProtectionFacts,
    broker_protection_observation,
)
from swing_trading_assistant.worker import (
    PaperExitRecoveryBatch,
    PaperExitRequiredBlockedFacts,
    run_worker_cycle,
)


def _facts():
    work, old = _limited()
    o = old.observation
    facts = BrokerProtectionFacts(
        work.plan.setup_key, work.plan.decision_hash, work.exit.entry_client_order_id,
        old.broker_snapshot, o.entry_fills, o.first_reduction_filled_quantity,
        o.confirmed_protective_quantity, o.confirmed_stop, o.entry_intent_status,
        NOW, NOW, 0, NOW + timedelta(minutes=5), NOW + timedelta(hours=1),
        2, False, False, False,
    )
    return work, facts


def test_no_prices_needed_and_proof_expiry_anchored_to_broker_collection():
    work, facts = _facts()
    proof = broker_protection_observation(work, facts, now=NOW + timedelta(seconds=8))
    assert proof is not None
    assert not hasattr(facts, "observation") and not hasattr(facts, "last_trade")
    assert proof.report.protection_verified_at == NOW.isoformat()
    assert proof.monitoring_deadline == NOW + timedelta(minutes=2)
    assert broker_protection_observation(work, facts, now=NOW + timedelta(minutes=2)) is None


@pytest.mark.parametrize("failure", [
    "old_broker", "future_broker", "slow_collection", "skew", "expired", "event",
    "emergency", "trigger", "quantity", "partial_stop", "pending_stop", "missing_stop",
    "pending_command", "changed_fills", "unknown_events", "wrong_plan",
])
def test_broker_only_report_rejects_actual_uncertainty_or_contradiction(failure):
    work, facts = _facts()
    changes = {
        "old_broker": {"broker_clock_at": NOW - timedelta(seconds=6)},
        "future_broker": {"broker_clock_at": NOW + timedelta(seconds=1)},
        "slow_collection": {"collection_started_at": NOW - timedelta(seconds=6),
                            "collection_seconds": 6},
        "skew": {"collection_seconds": 1},
        "expired": {"session_close_at": NOW},
        "event": {"mandatory_event_exit_due": True},
        "emergency": {"emergency_exit_required": True},
        "trigger": {"protective_triggered_or_filled": True},
        "quantity": {"confirmed_protective_quantity": 1},
        "changed_fills": {"entry_fills": ()},
        "unknown_events": {"events_valid_until": NOW},
        "wrong_plan": {"plan_decision_hash": "bad"},
    }
    if failure in changes:
        facts = replace(facts, **changes[failure])
    elif failure == "pending_command":
        work = replace(work, transition=PaperExitTransition(
            replace(work.exit, pending_command_id="pending"),
        ))
    else:
        orders = facts.broker_snapshot.protective_orders
        if failure == "missing_stop":
            orders = ()
        else:
            order = replace(orders[0], status="partially_filled" if failure == "partial_stop"
                            else "pending_replace", filled_quantity=Decimal(1))
            orders = (order,)
        facts = replace(facts, broker_snapshot=replace(facts.broker_snapshot,
                                                       protective_orders=orders))
    assert broker_protection_observation(work, facts, now=NOW) is None


@pytest.mark.parametrize("verified", [False, True])
def test_broker_only_path_never_applies_or_claims_and_requires_final_portfolio_proof(verified):
    work, facts = _facts()
    events = []
    runtime, claims = _runtime(
        events, exit_batch=PaperExitRecoveryBatch((work,)), exit_facts=facts,
        preflight=_preflight(checkpoint_hash="a" * 64),
    )
    verifier = Mock()
    from swing_trading_assistant.exit_capabilities import ProtectionReportingContext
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
    assert not report.submission_attempted and report.exit_broker_calls == 0
    assert "claim" not in events and report.exit_application_statuses == ("DATA_LIMITED",)
    assert report.data_limited_exit_symbols == (work.plan.symbol,)
    assert report.degraded_exit_symbols == ()
    assert (report.capability_assessment is not None) is verified
    if verified:
        assert report.capability_assessment.reporting_valid_until == (
            NOW + timedelta(minutes=2)
        ).isoformat()
    assert work.exit.last_observed_at == NOW - timedelta(seconds=144)


@pytest.mark.parametrize("failure", ["quote_old", "market_unavailable", "known_stop_gap"])
def test_source_retains_original_broker_observation_when_prices_unusable(monkeypatch, failure):
    from test_paper_exit_observation import NOW as AT
    from test_paper_exit_observation import Broker, Events, Market, _plan, _source

    from swing_trading_assistant.execution import new_paper_exit

    plan, market = _plan(), Market()
    broker = Broker(plan)
    monkeypatch.setattr(broker, "clock", lambda: {"is_open": True, "timestamp": AT.isoformat()})
    market.snapshot = replace(market.snapshot, quote_at=AT - timedelta(seconds=12))
    if failure == "known_stop_gap":
        market.snapshot = replace(market.snapshot, bid=plan.initial_stop)
    if failure == "market_unavailable":
        def unavailable(symbol):
            raise RuntimeError("offline market unavailable")
        monkeypatch.setattr(market, "activation_snapshot", unavailable)
    facts = _source(broker, market, Events()).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=AT,
    )
    if failure == "known_stop_gap":
        assert facts is None
    else:
        assert isinstance(facts, BrokerProtectionFacts)
        assert facts.broker_snapshot.observed_at == AT
        assert not hasattr(facts, "observation")


@pytest.mark.parametrize("mandatory", [False, True])
def test_slow_market_response_never_restamps_broker_or_masks_time_exit(monkeypatch, mandatory):
    from test_paper_exit_observation import NOW as ORIGINAL
    from test_paper_exit_observation import Broker, Events, Market, _plan, _source

    from swing_trading_assistant.execution import new_paper_exit

    at = ORIGINAL.replace(hour=19, minute=44, second=58) if mandatory else ORIGINAL
    wall = [at]
    plan, market = _plan(), Market()
    broker = Broker(plan)
    monkeypatch.setattr(broker, "clock", lambda: {"is_open": True, "timestamp": at.isoformat()})
    if mandatory:
        monkeypatch.setattr("swing_trading_assistant.paper_exit_observation._holding_day",
                            lambda *_args: 10)

    def delayed(symbol):
        wall[0] = at + timedelta(seconds=6)
        raise RuntimeError("offline provider timeout")

    monkeypatch.setattr(market, "activation_snapshot", delayed)
    facts = _source(broker, market, Events(), clock=lambda: wall[0]).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=at,
    )
    if mandatory:
        assert isinstance(facts, PaperExitRequiredBlockedFacts)
        assert facts.required_action == "TIME_EXIT" and facts.detected_at == wall[0]
    else:
        assert isinstance(facts, BrokerProtectionFacts)
        assert facts.broker_snapshot.observed_at == at


def test_unknown_events_never_produce_broker_only_success(monkeypatch):
    from test_paper_exit_observation import NOW as AT
    from test_paper_exit_observation import Broker, Events, Market, _plan, _source

    from swing_trading_assistant.execution import new_paper_exit

    plan = _plan()
    broker = Broker(plan)
    monkeypatch.setattr(broker, "clock", lambda: {"is_open": True, "timestamp": AT.isoformat()})
    source = _source(broker, Market(), Events())
    monkeypatch.setattr(source, "_slow_facts", lambda **kwargs: None)
    assert source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=AT) is None
