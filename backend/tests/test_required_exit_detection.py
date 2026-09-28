"""Mandatory obligations remain visible when price-trigger data is unusable."""

from dataclasses import replace
from datetime import timedelta

import pytest
from test_paper_exit_observation import NOW, Broker, Emergency, Events, Market, _plan, _source

from swing_trading_assistant.execution import new_paper_exit
from swing_trading_assistant.worker import PaperExitRequiredBlockedFacts


@pytest.mark.parametrize("action", ["EMERGENCY_EXIT", "EVENT_EXIT", "TIME_EXIT"])
@pytest.mark.parametrize("market_failure", ["old_quote", "unavailable"])
def test_required_exit_is_detected_before_market_rejection(monkeypatch, action, market_failure):
    plan = _plan()
    at = NOW.replace(hour=19, minute=45)
    market = Market()
    market.snapshot = replace(market.snapshot, quote_at=at, trade_at=at)
    if market_failure == "old_quote":
        market.snapshot = replace(market.snapshot, quote_at=at - timedelta(seconds=11))
    else:
        def unavailable(*args, **kwargs):
            raise RuntimeError("provider unavailable")
        market.activation_snapshot = unavailable
    source = _source(Broker(plan), market, Events(), Emergency(action == "EMERGENCY_EXIT"),
                     clock=lambda: at)
    original = source._slow_facts

    def slow(**kwargs):
        value = original(**kwargs)
        assert value is not None
        return replace(value, mandatory_event_exit=action == "EVENT_EXIT")

    monkeypatch.setattr(source, "_slow_facts", slow)
    if action == "TIME_EXIT":
        monkeypatch.setattr("swing_trading_assistant.paper_exit_observation._holding_day",
                            lambda *_args: 10)
    result = source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=at)
    assert isinstance(result, PaperExitRequiredBlockedFacts)
    assert result.required_action == action and result.detected_at == at
    assert not hasattr(result, "observation")  # Cannot enter the execution state machine.


@pytest.mark.parametrize("action", ["EMERGENCY_EXIT", "EVENT_EXIT", "TIME_EXIT"])
def test_required_exit_with_sparse_trade_uses_fresh_quote(monkeypatch, action):
    """Owner decision 2: a stale last trade no longer blocks a required exit."""
    plan = _plan()
    at = NOW.replace(hour=19, minute=45)
    market = Market()
    market.snapshot = replace(market.snapshot, quote_at=at, trade_at=at - timedelta(seconds=11))
    source = _source(Broker(plan), market, Events(), Emergency(action == "EMERGENCY_EXIT"),
                     clock=lambda: at)
    original = source._slow_facts

    def slow(**kwargs):
        value = original(**kwargs)
        assert value is not None
        return replace(value, mandatory_event_exit=action == "EVENT_EXIT")

    monkeypatch.setattr(source, "_slow_facts", slow)
    if action == "TIME_EXIT":
        monkeypatch.setattr("swing_trading_assistant.paper_exit_observation._holding_day",
                            lambda *_args: 10)
    result = source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=at)
    assert result is not None
    assert not isinstance(result, PaperExitRequiredBlockedFacts)
    assert result.observation.market_snapshot_current
    assert result.observation.last_trade_at == at


@pytest.mark.parametrize("future", [False, True])
def test_unknown_or_future_event_evidence_does_not_invent_event_clearance(monkeypatch, future):
    plan = _plan()
    market = Market()
    market.snapshot = replace(market.snapshot, quote_at=NOW - timedelta(seconds=11))
    source = _source(Broker(plan), market, Events())
    original = source._slow_facts

    def slow(**kwargs):
        value = original(**kwargs)
        if not future:
            return None
        return replace(value, mandatory_event_exit=True, refreshed_at=NOW + timedelta(seconds=1))

    monkeypatch.setattr(source, "_slow_facts", slow)
    assert source.facts_for_exit(plan=plan, exit=new_paper_exit(plan), now=NOW) is None


def test_current_market_preserves_original_mandatory_execution_facts():
    plan = _plan()
    result = _source(Broker(plan), Market(), Events(), Emergency(True)).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=NOW,
    )
    assert not isinstance(result, PaperExitRequiredBlockedFacts)
    assert result.observation.emergency_exit_required
    assert result.observation.market_snapshot_current
