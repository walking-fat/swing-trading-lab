"""Immutable baseline compatibility and conditional execution safety contract."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from test_paper_exit import _frozen_exit, _observation, _plan
from test_planning import _candidate

from swing_trading_assistant.execution import PaperExitCommandKind, apply_exit_observation
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.persistence.paper_execution import (
    _hydrate_paper_trade_plan,
    canonical_hash,
)
from swing_trading_assistant.planning import PortfolioSnapshot, build_paper_trade_plan
from swing_trading_assistant.planning.champion import plan_snapshot
from swing_trading_assistant.strategy.champion_v1 import Regime
from swing_trading_assistant.strategy.champion_v1.models import TrendPullbackParameters
from swing_trading_assistant.strategy.exit_policy import extension_conditions_met, time_exit_due
from swing_trading_assistant.strategy.release import BASELINE_RELEASE

D = Decimal
AT = datetime(2026, 9, 2, 19, 45, tzinfo=UTC)
CLOSE = datetime(2026, 9, 1, 20, tzinfo=UTC)
CLOSES = tuple(map(D, ("100", "101", "102", "103", "104", "106")))


def _conditional_plan():
    plan = _plan()
    return replace(
        plan, exit_lifecycle=replace(plan.exit_lifecycle, exit_policy="conditional-hold-v1")
    )


def _facts(plan, *, day=10, at=AT):
    return replace(
        _observation(plan=plan, observed_at=at, holding_day=day),
        completed_closes=CLOSES,
        completed_closes_at=CLOSE,
        completed_closes_expected_at=CLOSE,
    )


def test_legacy_parameter_hash_and_default_serialization_remain_exact():
    old = TrendPullbackParameters()
    assert len(old.as_json_value()) == 8
    assert old.parameter_hash == "0418757d8dad857383e72b0637361d51829622fc78380b1c0536fcb29515c1dd"
    assert TrendPullbackParameters.from_mapping(old.as_json_value()) == old
    new = replace(old, exit_policy="conditional-hold-v1")
    assert new.parameter_hash != old.parameter_hash
    assert new.changed_fields(old) == ("exit_policy",)
    assert old.changed_fields(new) == ("exit_policy",)
    assert TrendPullbackParameters.from_mapping(new.as_json_value()) == new
    with pytest.raises(ValueError):
        replace(old, exit_policy="indefinite-hold")


@pytest.mark.parametrize("policy", ["fixed-10-v1", "conditional-hold-v1"])
def test_plan_roundtrip_binds_policy_without_rewriting_legacy_snapshot(policy):
    sessions = tuple(
        MarketSession(
            date(2025, 3, day),
            datetime(2025, 3, day, 13, 30, tzinfo=UTC),
            datetime(2025, 3, day, 20, tzinfo=UTC),
        )
        for day in (10, 11)
    )
    parameters = replace(BASELINE_RELEASE.parameters, exit_policy=policy)
    release = replace(
        BASELINE_RELEASE, parameters=parameters, parameter_hash=parameters.parameter_hash
    )
    plan = build_paper_trade_plan(
        symbol="TEST",
        candidate=_candidate(),
        regime=Regime.GREEN,
        portfolio=PortfolioSnapshot(D("20000"), D("20000")),
        activation_sessions=sessions,
        release=release,
    )
    assert plan is not None
    snapshot = plan_snapshot(plan)
    assert ("exit_policy" in snapshot["exit_lifecycle"]) == (policy != "fixed-10-v1")
    hydrated = _hydrate_paper_trade_plan(
        {"decision_snapshot": snapshot, "decision_hash": plan.decision_hash, "symbol": plan.symbol}
    )
    assert hydrated == plan
    if policy == "fixed-10-v1":
        assert plan.decision_hash == canonical_hash(
            {
                k: v
                for k, v in snapshot.items()
                if k
                not in {
                    "decision_hash",
                    "state",
                    "pullback_low",
                    "planned_risk",
                    "maximum_notional",
                }
            }
        )


def test_same_observation_baseline_exits_conditional_holds_without_stop_relaxation():
    for policy, expected in [("fixed-10-v1", True), ("conditional-hold-v1", False)]:
        plan = _conditional_plan() if policy == "conditional-hold-v1" else _plan()
        initial = _frozen_exit(plan)
        result = apply_exit_observation(initial, plan, _facts(plan))
        assert bool(result.commands) is expected
        if expected:
            assert result.commands[0].kind is PaperExitCommandKind.TIME_EXIT
        else:
            assert result.exit.previous_confirmed_stop == initial.previous_confirmed_stop
            assert result.exit.initial_risk == initial.initial_risk


@pytest.mark.parametrize(
    "change",
    [
        {"completed_closes": ()},
        {"completed_closes_at": None},
        {"completed_closes_expected_at": CLOSE - timedelta(days=1)},
        {"completed_closes": tuple(map(D, ("106", "105", "104", "103", "102", "101")))},
        {"completed_closes": tuple(map(D, ("99", "100", "101", "102", "103", "104")))},
    ],
)
def test_missing_stale_losing_or_failed_trend_does_not_extend(change):
    plan = _conditional_plan()
    result = apply_exit_observation(_frozen_exit(plan), plan, replace(_facts(plan), **change))
    assert result.commands[0].kind is PaperExitCommandKind.TIME_EXIT


@pytest.mark.parametrize(
    "kind,field",
    [
        (PaperExitCommandKind.EVENT_EXIT, "mandatory_event_exit_due"),
        (PaperExitCommandKind.EMERGENCY_EXIT, "emergency_exit_required"),
    ],
)
def test_higher_priority_exit_cannot_be_hidden_by_successful_continuation(kind, field):
    plan = _conditional_plan()
    result = apply_exit_observation(
        _frozen_exit(plan), plan, replace(_facts(plan), **{field: True})
    )
    assert result.commands[0].kind is kind


def test_day_fifteen_hard_bound_and_short_session_cutoff():
    args = dict(
        policy="conditional-hold-v1",
        entry=D("100"),
        initial_risk=D("10"),
        closes=CLOSES,
        complete_at=CLOSE,
        expected_complete_at=CLOSE,
    )
    assert not time_exit_due(**args, holding_day=14, observed_at=AT)
    assert time_exit_due(**args, holding_day=15, observed_at=AT)
    assert time_exit_due(**args, holding_day=16, observed_at=AT.replace(hour=14))
    close = AT.replace(hour=17, minute=0)
    assert time_exit_due(
        **args, holding_day=15, observed_at=close - timedelta(minutes=15), session_close_at=close
    )
    assert not time_exit_due(
        **args,
        holding_day=15,
        observed_at=close - timedelta(minutes=15, seconds=1),
        session_close_at=close,
    )


def test_shared_predicate_requires_exact_six_complete_closes_and_positive_progress():
    assert extension_conditions_met(CLOSES, D("100"), D("10"))
    assert not extension_conditions_met(CLOSES[-5:], D("100"), D("10"))
    assert not extension_conditions_met(CLOSES, D("110"), D("10"))
    assert not extension_conditions_met((*CLOSES[:-1], D("NaN")), D("100"), D("10"))


@pytest.mark.parametrize("missing", [False, True])
def test_runtime_provider_selects_same_conditional_obligation_and_preserves_action_gate(
    monkeypatch,
    missing,
):
    from test_paper_exit_observation import Broker, Events, Market, _source
    from test_paper_exit_observation import _plan as source_plan

    from swing_trading_assistant.execution import new_paper_exit
    from swing_trading_assistant.execution.exit_evidence import ExitEvidenceAction
    from swing_trading_assistant.worker import PaperExitMarketEvidenceFacts

    plan = source_plan()
    plan = replace(
        plan, exit_lifecycle=replace(plan.exit_lifecycle, exit_policy="conditional-hold-v1")
    )
    from swing_trading_assistant.providers.alpaca_market_data import AlpacaExitSnapshot

    class ExitMarket(Market):
        def exit_snapshot(self, symbol):
            return AlpacaExitSnapshot(
                symbol,
                "iex",
                self.snapshot.bid,
                self.snapshot.ask,
                self.snapshot.last_trade,
                self.snapshot.quote_at,
                self.snapshot.trade_at,
                (),
                (),
            )

    market = ExitMarket()
    market.snapshot = replace(market.snapshot, quote_at=AT, trade_at=AT)
    source = _source(
        Broker(plan), market, Events(), clock=lambda: AT, action_specific_evidence_enabled=True
    )
    original = source._slow_facts

    def slow(**kwargs):
        facts = original(**kwargs)
        assert facts is not None
        return replace(
            facts,
            completed_closes=() if missing else CLOSES,
            completed_closes_at=None if missing else CLOSE,
            completed_closes_expected_at=CLOSE,
        )

    monkeypatch.setattr(source, "_slow_facts", slow)
    monkeypatch.setattr(
        "swing_trading_assistant.paper_exit_observation._holding_day", lambda *_args: 10
    )
    state = new_paper_exit(plan)
    result = source.facts_for_exit(plan=plan, exit=state, now=AT)
    assert isinstance(result, PaperExitMarketEvidenceFacts)
    assert result.observation.completed_closes == (() if missing else CLOSES)
    assert result.observation.action_evidence.action is (
        ExitEvidenceAction.MANDATORY_EXIT if missing else ExitEvidenceAction.TRADE_TARGET
    )
    transition = apply_exit_observation(state, plan, result.observation)
    assert not transition.discrepancy_codes
    assert bool(transition.commands) is missing
    if missing:
        assert transition.commands[0].kind is PaperExitCommandKind.TIME_EXIT


@pytest.mark.parametrize("day", [10, 15])
def test_conditional_protection_reporting_expires_at_short_session_cutoff(day):
    from test_broker_protection_readiness import _facts as broker_facts
    from test_worker import NOW

    from swing_trading_assistant.exit_capabilities import broker_protection_observation

    work, facts = broker_facts()
    plan = replace(
        work.plan,
        exit_lifecycle=replace(work.plan.exit_lifecycle, exit_policy="conditional-hold-v1"),
    )
    work = replace(work, plan=plan)
    facts = replace(
        facts,
        holding_day=day,
        completed_closes=CLOSES if day == 15 else (),
        completed_closes_at=NOW - timedelta(days=3),
        completed_closes_expected_at=NOW - timedelta(days=3),
        session_close_at=NOW + timedelta(minutes=15, seconds=30),
    )
    proof = broker_protection_observation(work, facts, now=NOW)
    assert proof is not None
    assert proof.monitoring_deadline == NOW + timedelta(seconds=30)
    assert "BOUND_SESSION_CLOSE" in proof.deadline_sources
    assert broker_protection_observation(work, facts, now=NOW + timedelta(seconds=30)) is None


@pytest.mark.parametrize("day", [10, 15])
def test_conditional_legacy_protection_path_uses_same_short_session_cutoff(day):
    from test_exit_capability_producer import _limited
    from test_worker import NOW

    from swing_trading_assistant.exit_capabilities import protection_observation

    work, facts = _limited()
    work = replace(
        work,
        plan=replace(
            work.plan,
            exit_lifecycle=replace(work.plan.exit_lifecycle, exit_policy="conditional-hold-v1"),
        ),
    )
    facts = replace(
        facts,
        observation=replace(
            facts.observation,
            holding_day=day,
            completed_closes=CLOSES if day == 15 else (),
            completed_closes_at=NOW - timedelta(days=3),
            completed_closes_expected_at=NOW - timedelta(days=3),
        ),
        session_close_at=NOW + timedelta(minutes=15, seconds=30),
    )
    proof = protection_observation(work, facts, limited=True)
    assert proof is not None
    assert proof.monitoring_deadline == NOW + timedelta(seconds=30)
    assert "BOUND_SESSION_CLOSE" in proof.deadline_sources


@pytest.mark.parametrize("context", ["missing", "later"])
def test_legacy_reporting_cannot_extend_past_known_early_close_cutoff(context):
    from test_exit_capability_producer import _limited
    from test_worker import NOW

    from swing_trading_assistant.exit_capabilities import protection_observation

    work, facts = _limited()
    work = replace(
        work,
        plan=replace(
            work.plan,
            exit_lifecycle=replace(work.plan.exit_lifecycle, exit_policy="conditional-hold-v1"),
        ),
    )
    close = NOW + timedelta(minutes=15)
    observation = replace(
        facts.observation,
        holding_day=15,
        completed_closes=CLOSES,
        completed_closes_at=NOW - timedelta(days=3),
        completed_closes_expected_at=NOW - timedelta(days=3),
        session_close_at=None if context == "missing" else close + timedelta(hours=1),
    )
    facts = replace(facts, observation=observation, session_close_at=close)
    assert protection_observation(work, facts, limited=True) is None
