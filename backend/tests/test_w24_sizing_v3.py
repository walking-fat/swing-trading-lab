"""W-24: champion-paper-research-20-v3 for new Champion Paper plans from a session.

The real effective session is set at release; these tests move it into the past
with monkeypatch. Research, replay and Shadow stay pinned to 15-v2.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from test_champion_workflow import (
    FakeRepository,
    FakeSource,
    _candidate_response,
    _sensor_response,
    _sessions_ending,
)
from test_entry_portfolio_policy_gate import _evidence
from test_paper_worker_runtime import PORTFOLIO_COMMITMENT_HASH, PORTFOLIO_ID, _plan
from test_sector_champion_workflow import _snapshots

import swing_trading_assistant.portfolio_policy as portfolio_policy
import swing_trading_assistant.strategy.backtest as backtest_module
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.paper_worker_runtime import _lifecycle_allows_candidate
from swing_trading_assistant.persistence import PortfolioCommitment
from swing_trading_assistant.persistence.paper_execution import (
    _commitment_slot_bound,
    entry_portfolio_claim_reasons,
    entry_portfolio_policy_reasons,
)
from swing_trading_assistant.planning import PortfolioSnapshot, build_paper_trade_plan
from swing_trading_assistant.planning.champion import plan_snapshot
from swing_trading_assistant.portfolio_policy import (
    ACCEPTED_PLAN_POLICY_VERSIONS,
    CHAMPION_PORTFOLIO_POLICY_VERSION,
    LEGACY_12_SLOT_POLICY,
    MAX_CHAMPION_ACTIVE_OR_PENDING_POSITIONS,
    MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION,
    MAX_POSITIONS_PER_BUCKET,
    MAX_POSITIONS_PER_SECTOR,
    MAX_TECHNOLOGY_ETFS,
    PAPER_DATA_VOLUME_15_SLOT_POLICY,
    PAPER_RESEARCH_20_SLOT_POLICY,
    RESEARCH_SIZING_POLICY,
    SIZING_V3_EFFECTIVE_SESSION,
    YELLOW_REGIME_SIZING_MULTIPLIER,
    PaperSizingPolicy,
    champion_sizing_policy,
    claim_limits_policy,
    sizing_policy,
)
from swing_trading_assistant.strategy import shadow_challenger
from swing_trading_assistant.strategy.champion_v1 import Regime, SignalCandidate
from swing_trading_assistant.strategy.shadow_generation_manifest import (
    B0_SIZING_POLICY_VERSION,
)
from swing_trading_assistant.workflows import ChampionDailyWorkflow

V2 = "champion-paper-research-15-v2"
V3 = "champion-paper-research-20-v3"
PAST = date(2000, 1, 1)
SIGNAL = date(2026, 11, 13)  # first signal session after the W-24 deploy (2026-11-12 PT)
LAST_V2 = date(2026, 11, 12)  # last signal session planned before the deploy (published 15-v2)
# Computed on main (cdbfdcd) before W-24; must never follow the Champion switch.
SHADOW_RISK_ENVELOPE_HASH = "60796dd64833da95f38ae878dad97c6c1fe705aece920cc0722d717344876f26"
SHADOW_PLANNING_POLICY_HASH = "a17d28c07a28817e661c764e7bdb49498456675915f84b6717cf818dd569b292"


@pytest.fixture
def switch_in_past(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(portfolio_policy, "SIZING_V3_EFFECTIVE_SESSION", PAST)


# --- the policy and the session switch ---------------------------------------


def test_v3_values_and_unchanged_portfolio_rules() -> None:
    policy = sizing_policy(V3)
    assert policy is PAPER_RESEARCH_20_SLOT_POLICY
    assert policy.per_trade_risk_fraction == Decimal("0.010")
    assert policy.single_plan_notional_fraction == Decimal("0.30")
    assert policy.active_or_pending_positions == 20
    assert policy.portfolio_planned_risk_fraction == Decimal("0.12")
    # Only the four numbers change; every other rule is shared.
    assert Decimal("0.50") == YELLOW_REGIME_SIZING_MULTIPLIER
    assert Decimal("1.00") == MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION
    assert (MAX_POSITIONS_PER_BUCKET, MAX_POSITIONS_PER_SECTOR, MAX_TECHNOLOGY_ETFS) == (5, 5, 2)
    v2_limits = PAPER_DATA_VOLUME_15_SLOT_POLICY.limits_snapshot()
    v3_limits = policy.limits_snapshot()
    assert {k for k in v3_limits if v3_limits[k] != v2_limits[k]} == {
        "active_or_pending_positions", "portfolio_planned_risk_fraction",
    }
    # W-34 adds 40-v4 (test_w34_sizing_v4.py), W-36 40-v5 (test_w36_sizing_v5.py);
    # every recorded version stays accepted.
    assert {
        LEGACY_12_SLOT_POLICY.version, V2, V3, "champion-paper-research-40-v4",
        "champion-paper-research-40-v5",
    } == ACCEPTED_PLAN_POLICY_VERSIONS
    with pytest.raises(FrozenInstanceError):
        policy.per_trade_risk_fraction = Decimal("1")  # type: ignore[misc]


def test_activation_date_is_the_first_session_after_deploy() -> None:
    # Owner decision 2026-11-11: v3 from the next signal session after deploy.
    assert SIGNAL == SIZING_V3_EFFECTIVE_SESSION
    assert champion_sizing_policy(LAST_V2) is PAPER_DATA_VOLUME_15_SLOT_POLICY
    assert champion_sizing_policy(date(2026, 11, 11)).version == V2
    assert champion_sizing_policy(date(2026, 11, 12)).version == V2
    assert champion_sizing_policy(SIGNAL) is PAPER_RESEARCH_20_SLOT_POLICY
    assert champion_sizing_policy(date(2026, 11, 13)).version == V3
    assert champion_sizing_policy(date(2026, 11, 16)).version == V3
    # Portfolio-row identity and research pin do not move with the switch.
    assert CHAMPION_PORTFOLIO_POLICY_VERSION == V2
    assert RESEARCH_SIZING_POLICY is PAPER_DATA_VOLUME_15_SLOT_POLICY



def test_switch_applies_from_the_effective_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(portfolio_policy, "SIZING_V3_EFFECTIVE_SESSION", SIGNAL)
    assert champion_sizing_policy(SIGNAL - timedelta(days=1)).version == V2
    assert champion_sizing_policy(SIGNAL).version == V3
    assert champion_sizing_policy(SIGNAL + timedelta(days=1)).version == V3


# --- sizing of a new plan ----------------------------------------------------


SESSIONS = (
    MarketSession(
        date(2025, 3, 10),
        datetime(2025, 3, 10, 13, 30, tzinfo=UTC),
        datetime(2025, 3, 10, 20, 0, tzinfo=UTC),
    ),
    MarketSession(
        date(2025, 3, 11),
        datetime(2025, 3, 11, 13, 30, tzinfo=UTC),
        datetime(2025, 3, 11, 20, 0, tzinfo=UTC),
    ),
)


def _candidate(initial_stop: str = "94.50") -> SignalCandidate:
    return SignalCandidate(
        pivot_session=date(2025, 3, 6),
        signal_session=date(2025, 3, 7),
        pivot_high=Decimal("100"),
        pullback_low=Decimal("95"),
        pullback_depth=Decimal("0.05"),
        atr14=Decimal("2"),
        confirmation_count=3,
        confirmation_predicates=(True, True, True),
        entry_trigger=Decimal("99.01"),
        maximum_entry=Decimal("100.00"),
        initial_stop=Decimal(initial_stop),
    )


def _build(policy: PaperSizingPolicy, regime: Regime = Regime.GREEN, stop: str = "94.50"):
    plan = build_paper_trade_plan(
        symbol="TEST",
        candidate=_candidate(stop),
        regime=regime,
        portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
        activation_sessions=SESSIONS,
        policy=policy,
    )
    assert plan is not None
    return plan


def test_v3_plan_sizes_at_one_percent_risk_and_halves_in_yellow() -> None:
    # Risk per share 100 - 94.50 + 0.10 slippage = 5.60.
    v2 = _build(PAPER_DATA_VOLUME_15_SLOT_POLICY)
    v3 = _build(PAPER_RESEARCH_20_SLOT_POLICY)
    v3_yellow = _build(PAPER_RESEARCH_20_SLOT_POLICY, Regime.YELLOW)
    assert (v2.risk_budget, v2.quantity) == (Decimal("100.000"), 17)
    assert (v3.risk_budget, v3.quantity) == (Decimal("200.000"), 35)  # 1.0 % of 20,000
    assert v3.notional_cap == Decimal("6000.00")  # 30 %
    assert (v3_yellow.risk_budget, v3_yellow.quantity) == (Decimal("100.00000"), 17)
    assert v3_yellow.notional_cap == Decimal("3000.0000")
    assert v3.portfolio_policy_version == V3 and v2.portfolio_policy_version == V2
    assert plan_snapshot(v3)["portfolio_policy_version"] == V3
    assert v3.decision_hash != v2.decision_hash


def test_v3_notional_cap_binds_at_thirty_percent() -> None:
    # Tight stop: risk per share 0.60, so the notional cap binds.
    assert _build(PAPER_DATA_VOLUME_15_SLOT_POLICY, stop="99.50").quantity == 30
    assert _build(PAPER_RESEARCH_20_SLOT_POLICY, stop="99.50").quantity == 60
    assert _build(PAPER_RESEARCH_20_SLOT_POLICY, Regime.YELLOW, stop="99.50").quantity == 30


# --- the Champion workflow chooses by signal session; Shadow is pinned --------


BUCKETS = {"TEST": "core_technology", "TWIN": "dynamic_candidate"}


def _workflow_run(signal_session: date, *, sizing: PaperSizingPolicy | None = None):
    all_sessions = _sessions_ending(signal_session)
    history = all_sessions[:252]
    source = FakeSource({
        **{symbol: _sensor_response(symbol, history) for symbol in ("SPY", "QQQ", "XLK")},
        "TEST": _candidate_response("TEST", history),
        "TWIN": _candidate_response("TWIN", history),
    })
    repository = FakeRepository()
    summary = ChampionDailyWorkflow(source, repository, sizing_policy=sizing).run(
        symbols=("TWIN", "TEST"),
        universe_version="core-test-v1",
        universe_buckets=BUCKETS,
        history_sessions=history,
        activation_sessions=(all_sessions[252], all_sessions[253]),
        portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
        now=history[-1].close_at + timedelta(minutes=20),
    )
    plans = [outcome["plan"] for outcome in repository.outcomes if outcome["plan"] is not None]
    return summary, repository, plans


def test_workflow_publishes_v3_plans_and_records_v3_selection(switch_in_past: None) -> None:
    summary, repository, plans = _workflow_run(SIGNAL)
    assert plans and summary.published_plan_symbols
    assert {plan.portfolio_policy_version for plan in plans} == {V3}  # type: ignore[union-attr]
    for symbol in summary.published_plan_symbols:
        selection = _snapshots(repository)[symbol]["portfolio_selection"]
        assert selection["policy_version"] == V3  # type: ignore[index]
        assert selection["limits"] == PAPER_RESEARCH_20_SLOT_POLICY.limits_snapshot()  # type: ignore[index]


def test_workflow_before_the_switch_is_byte_identical_to_v2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The real switch: the last pre-deploy session (2026-11-12) is pure 15-v2.
    default_summary, default_repository, _ = _workflow_run(LAST_V2)
    pinned_summary, pinned_repository, _ = _workflow_run(
        LAST_V2, sizing=PAPER_DATA_VOLUME_15_SLOT_POLICY
    )
    assert default_summary.published_plan_hashes == pinned_summary.published_plan_hashes
    assert _snapshots(default_repository) == _snapshots(pinned_repository)
    # Moving the switch to the next session changes nothing for this one.
    monkeypatch.setattr(
        portfolio_policy, "SIZING_V3_EFFECTIVE_SESSION", SIGNAL + timedelta(days=1)
    )
    later_summary, _, plans = _workflow_run(SIGNAL)
    pinned_signal, _, _ = _workflow_run(SIGNAL, sizing=PAPER_DATA_VOLUME_15_SLOT_POLICY)
    assert later_summary.published_plan_hashes == pinned_signal.published_plan_hashes
    assert {plan.portfolio_policy_version for plan in plans} == {V2}  # type: ignore[union-attr]


def test_workflow_on_the_effective_session_publishes_v3_without_monkeypatch() -> None:
    summary, repository, plans = _workflow_run(SIGNAL)
    assert plans and summary.published_plan_symbols
    assert {plan.portfolio_policy_version for plan in plans} == {V3}  # type: ignore[union-attr]
    for symbol in summary.published_plan_symbols:
        selection = _snapshots(repository)[symbol]["portfolio_selection"]
        assert selection["policy_version"] == V3  # type: ignore[index]
        assert selection["limits"] == PAPER_RESEARCH_20_SLOT_POLICY.limits_snapshot()  # type: ignore[index]


def test_shadow_pin_keeps_v2_after_the_switch(switch_in_past: None) -> None:
    switched, _, _ = _workflow_run(SIGNAL)
    pinned, repository, plans = _workflow_run(SIGNAL, sizing=RESEARCH_SIZING_POLICY)
    assert {plan.portfolio_policy_version for plan in plans} == {V2}  # type: ignore[union-attr]
    assert pinned.published_plan_hashes != switched.published_plan_hashes
    for symbol in pinned.published_plan_symbols:
        assert _snapshots(repository)[symbol]["portfolio_selection"]["policy_version"] == V2  # type: ignore[index]


def test_v3_selection_admits_twenty_slots_and_twelve_percent() -> None:
    evidence = tuple(_evidence(f"S{index:02d}", f"bucket_{index:02d}") for index in range(22))
    seed = portfolio_policy.PortfolioSelectionSeed(
        active_plan_count=0, committed_risk=Decimal("0"), committed_notional=Decimal("0"),
        equity=Decimal("100000"), available_cash=Decimal("100000"),
        available_buying_power=Decimal("100000"),
    )
    candidates = tuple(
        (
            portfolio_policy.PortfolioCandidate(
                symbol=item.symbol, bucket=item.bucket, planned_risk=Decimal("500"),
                maximum_notional=Decimal("4000"), closes=item.closes,
            ),
            item,
        )
        for item in evidence
    )
    v2 = portfolio_policy.select_ranked_portfolio_candidates(candidates, seed=seed)
    v3 = portfolio_policy.select_ranked_portfolio_candidates(
        candidates, seed=seed, policy=PAPER_RESEARCH_20_SLOT_POLICY
    )
    # v2: 6 % of 100,000 = 6,000 planned risk -> 12 plans of 500.
    assert len(v2.selected_symbols) == 12
    assert v2.skipped_reasons["S12"] == ("PORTFOLIO_PLANNED_RISK_LIMIT",)
    # v3: 12 % = 12,000 would admit 24 x 500; the 20 slots bind first
    # (gross notional 20 x 4,000 = 80,000 <= 100,000).
    assert len(v3.selected_symbols) == 20
    assert v3.skipped_reasons["S20"] == ("PORTFOLIO_SLOT_LIMIT",)


# --- coexistence: claim, candidate, holdings and lifecycle gates -------------


EQUITY = Decimal("20000")


def _commitment(active: int, risk: str, notional: str = "10000") -> PortfolioCommitment:
    symbols = tuple(f"A{index:02d}" for index in range(active))
    return PortfolioCommitment(
        portfolio_id=PORTFOLIO_ID,
        positions={},
        active_plan_count=active,
        decision_hashes=tuple(f"{index:064x}" for index in range(active)),
        symbols=symbols,
        signal_sessions=tuple("2026-11-10" for _ in symbols),
        planned_risk=Decimal(risk),
        maximum_notional=Decimal(notional),
        complete=True,
        snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        policy_evidence=tuple(
            _evidence(symbol, f"bucket_{index:02d}") for index, symbol in enumerate(symbols)
        ),
    )


def _claim(plan, commitment: PortfolioCommitment) -> tuple[str, ...]:  # type: ignore[no-untyped-def]
    reasons = entry_portfolio_claim_reasons(
        plan=plan,
        commitment=commitment,
        candidate_policy_evidence=_evidence(plan.symbol, "core_test"),
        equity=EQUITY,
        cash=Decimal("1000000"),
        buying_power=Decimal("1000000"),
    )
    gate = entry_portfolio_policy_reasons(
        plan=plan,
        commitment=commitment,
        candidate_policy_evidence=_evidence(plan.symbol, "core_test"),
    )
    assert set(gate) <= set(reasons)  # the candidate gate never admits what the claim rejects
    return reasons


def test_mixed_commitments_slot_rule_follows_the_candidate_version() -> None:
    v2_plan, v3_plan = _plan(V2), _plan(V3)
    legacy_plan = _plan(LEGACY_12_SLOT_POLICY.version)
    fifteen = _commitment(15, "1000")
    assert "PORTFOLIO_SLOT_LIMIT" in _claim(v2_plan, fifteen)
    assert "PORTFOLIO_SLOT_LIMIT" in _claim(legacy_plan, fifteen)
    assert _claim(v3_plan, fifteen) == ()
    assert _claim(v2_plan, _commitment(14, "1000")) == ()
    assert _claim(legacy_plan, _commitment(14, "1000")) == ()  # 15-v2 limits, as since T5
    assert _claim(v3_plan, _commitment(19, "1000")) == ()
    assert "PORTFOLIO_SLOT_LIMIT" in _claim(v3_plan, _commitment(20, "1000"))


def test_mixed_commitments_planned_risk_counts_each_plan_at_its_recorded_size() -> None:
    v2_plan, v3_plan = _plan(V2), _plan(V3)
    assert (v2_plan.planned_risk, v3_plan.planned_risk) == (Decimal("93.50"), Decimal("192.50"))
    # 6 % of 20,000 = 1,200 for a v2 candidate; 12 % = 2,400 for a v3 candidate.
    assert _claim(v2_plan, _commitment(10, "1106.50")) == ()
    assert "PORTFOLIO_PLANNED_RISK_LIMIT" in _claim(v2_plan, _commitment(10, "1106.51"))
    assert _claim(v3_plan, _commitment(10, "1106.51")) == ()
    assert _claim(v3_plan, _commitment(10, "2207.50")) == ()
    assert "PORTFOLIO_PLANNED_RISK_LIMIT" in _claim(v3_plan, _commitment(10, "2207.51"))
    # Gross notional stays 100 % for both.
    assert "PORTFOLIO_GROSS_NOTIONAL_LIMIT" in _claim(v3_plan, _commitment(5, "100", "16500.01"))


def test_claim_limits_policy_maps_every_recorded_version() -> None:
    assert claim_limits_policy(V3) is PAPER_RESEARCH_20_SLOT_POLICY
    assert claim_limits_policy(V2) is PAPER_DATA_VOLUME_15_SLOT_POLICY
    assert claim_limits_policy(LEGACY_12_SLOT_POLICY.version) is PAPER_DATA_VOLUME_15_SLOT_POLICY
    assert claim_limits_policy("unknown") is PAPER_DATA_VOLUME_15_SLOT_POLICY
    assert claim_limits_policy(None) is PAPER_DATA_VOLUME_15_SLOT_POLICY
    assert "PORTFOLIO_PLAN_POLICY_VERSION_UNACCEPTED" in _claim(
        replace(_plan(V2), portfolio_policy_version="unknown"), _commitment(1, "10")
    )


def test_worker_lifecycle_gate_uses_the_same_rule() -> None:
    def allowed(plan, active: int, risk: str) -> bool:  # type: ignore[no-untyped-def]
        return _lifecycle_allows_candidate(
            {
                "active_plan_count": active, "active_same_symbol_count": 0,
                "candidate_intent_count": 0, "active_planned_risk": Decimal(risk),
                "active_maximum_notional": Decimal("1000"),
            },
            plan_snapshot(plan),
        ).allowed

    v2_plan, v3_plan = _plan(V2), _plan(V3)
    assert not allowed(v2_plan, 15, "100") and allowed(v3_plan, 15, "100")
    assert allowed(v3_plan, 19, "100") and not allowed(v3_plan, 20, "100")
    assert allowed(v2_plan, 10, "1106.50") and not allowed(v2_plan, 10, "1106.51")
    assert allowed(v3_plan, 10, "2207.50") and not allowed(v3_plan, 10, "2207.51")


def test_commitment_ledger_bound_follows_its_own_plans() -> None:
    def rows(*versions: str) -> list[dict[str, object]]:
        return [{"decision_snapshot": {"portfolio_policy_version": v}} for v in versions]

    assert _commitment_slot_bound([]) == 15
    assert _commitment_slot_bound(rows(V2, LEGACY_12_SLOT_POLICY.version)) == 15
    assert _commitment_slot_bound(rows(V2, V3)) == 20
    assert _commitment_slot_bound([{"decision_snapshot": None}]) == 15
    # W-34: the largest accepted envelope is 40-v4 (40 slots).
    assert MAX_CHAMPION_ACTIVE_OR_PENDING_POSITIONS == 40


def test_v2_plan_published_before_the_switch_keeps_its_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _plan(V2)
    snapshot = plan_snapshot(before)
    monkeypatch.setattr(portfolio_policy, "SIZING_V3_EFFECTIVE_SESSION", PAST)
    after = _plan(V2)
    assert plan_snapshot(after) == snapshot and after.quantity == 17
    assert sizing_policy(snapshot["portfolio_policy_version"]) is PAPER_DATA_VOLUME_15_SLOT_POLICY
    limits = claim_limits_policy(snapshot["portfolio_policy_version"])
    assert limits.active_or_pending_positions == 15


# --- research, replay and Shadow are pinned ----------------------------------


def test_shadow_payload_and_replay_constants_unchanged(switch_in_past: None) -> None:
    assert shadow_challenger.PRODUCTION_RISK_ENVELOPE_HASH == SHADOW_RISK_ENVELOPE_HASH
    assert shadow_challenger.PRODUCTION_PLANNING_POLICY_HASH == SHADOW_PLANNING_POLICY_HASH
    envelope = shadow_challenger.PRODUCTION_RISK_ENVELOPE
    assert envelope["portfolio_policy_version"] == V2
    assert (envelope["per_trade_risk_fraction"], envelope["active_or_pending_positions"]) == (
        "0.005", 15,
    )
    assert Decimal("0.005") == backtest_module.PLAN_RISK_BUDGET_FRACTION
    assert Decimal("0.15") == backtest_module.PLAN_NOTIONAL_CAP_FRACTION
    assert backtest_module.MAX_ACTIVE_OR_PENDING_POSITIONS == 15
    assert Decimal("0.06") == backtest_module.MAX_PORTFOLIO_PLANNED_RISK_FRACTION
    # Generation-1 programs keep 15-v2 sizing on their own ledgers (N-02).
    assert B0_SIZING_POLICY_VERSION == V2
    assert portfolio_policy.portfolio_capacity_reasons(
        active_plan_count=15, committed_risk=Decimal("0"), committed_notional=Decimal("0"),
        candidate_risk=Decimal("1"), candidate_notional=Decimal("1"), equity=Decimal("100"),
        cash=Decimal("100"), buying_power=Decimal("100"),
    ) == ("PORTFOLIO_SLOT_LIMIT",)


def test_replay_evidence_records_v2_after_the_switch(switch_in_past: None) -> None:
    from test_strategy_backtest import _bars

    from swing_trading_assistant.strategy.backtest import evaluate_challenger
    from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS

    bars = _bars()
    result = evaluate_challenger(
        bars_by_symbol={"SPY": bars, "QQQ": bars, "XLK": bars, "TEST": bars},
        base_parameters=DEFAULT_PARAMETERS,
        challenger_parameters=DEFAULT_PARAMETERS,
        source_set_hash="a" * 64,
    )
    portfolio = result.metrics_value()["portfolio_replay"]
    assert portfolio["sizing_policy_version"] == V2
    assert portfolio["active_or_pending_positions"] == 15
    assert portfolio["portfolio_planned_risk_fraction"] == "0.06"
