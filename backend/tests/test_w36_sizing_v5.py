"""W-36: champion-paper-research-40-v5 for new Champion Paper plans from a session.

40-v5 is 40-v4 with one change: the single-plan notional cap is 2.5 % instead
of 10 %, so 40 slots and the 100 % gross cap are reached together. The real
effective session is set at release; these tests move it with monkeypatch.
Research, replay, Shadow, Generation-1 and B0 stay on signed 15-v2 (YELLOW 0.50).
"""

from __future__ import annotations

from dataclasses import fields
from datetime import date, timedelta
from decimal import Decimal

import pytest
from test_entry_portfolio_policy_gate import _evidence
from test_paper_worker_runtime import _plan
from test_sector_champion_workflow import _snapshots
from test_w24_sizing_v3 import (
    EQUITY,
    SESSIONS,
    SHADOW_PLANNING_POLICY_HASH,
    SHADOW_RISK_ENVELOPE_HASH,
    _candidate,
    _claim,
    _commitment,
    _workflow_run,
)

import swing_trading_assistant.portfolio_policy as portfolio_policy
from swing_trading_assistant.paper_worker_runtime import _lifecycle_allows_candidate
from swing_trading_assistant.persistence.paper_execution import _commitment_slot_bound
from swing_trading_assistant.planning import PortfolioSnapshot, build_paper_trade_plan
from swing_trading_assistant.planning.champion import plan_snapshot
from swing_trading_assistant.portfolio_policy import (
    ACCEPTED_PLAN_POLICY_VERSIONS,
    MAX_CHAMPION_ACTIVE_OR_PENDING_POSITIONS,
    MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION,
    PAPER_DATA_VOLUME_15_SLOT_POLICY,
    PAPER_RESEARCH_20_SLOT_POLICY,
    PAPER_RESEARCH_40_SLOT_POLICY,
    PAPER_RESEARCH_40_SLOT_V5_POLICY,
    RESEARCH_SIZING_POLICY,
    SIZING_V3_EFFECTIVE_SESSION,
    SIZING_V4_EFFECTIVE_SESSION,
    SIZING_V5_EFFECTIVE_SESSION,
    YELLOW_REGIME_SIZING_MULTIPLIER,
    PaperSizingPolicy,
    PortfolioCandidate,
    PortfolioSelectionSeed,
    champion_sizing_policy,
    claim_limits_policy,
    select_ranked_portfolio_candidates,
    sizing_policy,
)
from swing_trading_assistant.strategy import shadow_challenger
from swing_trading_assistant.strategy.champion_v1 import Regime, SignalCandidate
from swing_trading_assistant.strategy.shadow_generation_manifest import (
    B0_SIZING_POLICY_VERSION,
)

V2 = "champion-paper-research-15-v2"
V3 = "champion-paper-research-20-v3"
V4 = "champion-paper-research-40-v4"
V5 = "champion-paper-research-40-v5"
# A real near date for the switch (the coordinator sets the real one at release).
V5_SWITCH = date(2026, 12, 4)
HUNDRED_K = Decimal("100000")


@pytest.fixture
def v5_from_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(portfolio_policy, "SIZING_V5_EFFECTIVE_SESSION", V5_SWITCH)


# --- the policy --------------------------------------------------------------


def test_v5_is_v4_with_only_the_single_plan_notional_cap_changed() -> None:
    policy = sizing_policy(V5)
    assert policy is PAPER_RESEARCH_40_SLOT_V5_POLICY
    assert policy.single_plan_notional_fraction == Decimal("0.025")
    assert policy.per_trade_risk_fraction == Decimal("0.005")
    assert policy.active_or_pending_positions == 40
    assert policy.portfolio_planned_risk_fraction == Decimal("0.12")
    assert policy.yellow_regime_multiplier == Decimal("1.00")
    changed = {
        item.name
        for item in fields(PaperSizingPolicy)
        if getattr(policy, item.name) != getattr(PAPER_RESEARCH_40_SLOT_POLICY, item.name)
    }
    assert changed == {"version", "single_plan_notional_fraction"}
    # 40 plans at the cap fill exactly the 100 % gross cap.
    assert (
        policy.active_or_pending_positions * policy.single_plan_notional_fraction
        == MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION
    )
    # 40-v4 is untouched.
    assert PAPER_RESEARCH_40_SLOT_POLICY.single_plan_notional_fraction == Decimal("0.10")
    assert V5 in ACCEPTED_PLAN_POLICY_VERSIONS and V4 in ACCEPTED_PLAN_POLICY_VERSIONS
    assert MAX_CHAMPION_ACTIVE_OR_PENDING_POSITIONS == 40


def test_v5_limits_snapshot_records_the_yellow_multiplier_like_v4() -> None:
    snapshot = PAPER_RESEARCH_40_SLOT_V5_POLICY.limits_snapshot()
    assert snapshot == {
        "active_or_pending_positions": 40,
        "portfolio_planned_risk_fraction": "0.12",
        "portfolio_gross_notional_fraction": "1.00",
        "positions_per_bucket": 5,
        "technology_etfs": 2,
        "correlation_lookback_returns": 60,
        "maximum_pairwise_correlation": "0.95",
        "yellow_regime_multiplier": "1.00",
    }
    # The portfolio limits evidence is the same as 40-v4's; the plan's own
    # notional cap is recorded on the plan (hash-bound `notional_cap`).
    assert snapshot == PAPER_RESEARCH_40_SLOT_POLICY.limits_snapshot()


# --- the session switches ----------------------------------------------------


def test_placeholder_keeps_v4_no_behaviour_change(monkeypatch: pytest.MonkeyPatch) -> None:
    # Holds for the source value as built (placeholder) and for any release
    # date after 2026-12-03.
    assert SIZING_V5_EFFECTIVE_SESSION > SIZING_V4_EFFECTIVE_SESSION
    assert champion_sizing_policy(date(2026, 12, 3)) is PAPER_RESEARCH_40_SLOT_POLICY
    # The placeholder date(2099, 1, 1) means "off".
    monkeypatch.setattr(portfolio_policy, "SIZING_V5_EFFECTIVE_SESSION", date(2099, 1, 1))
    assert champion_sizing_policy(date(2026, 12, 3)) is PAPER_RESEARCH_40_SLOT_POLICY
    assert champion_sizing_policy(date(2026, 12, 4)) is PAPER_RESEARCH_40_SLOT_POLICY
    assert champion_sizing_policy(date(2098, 12, 31)) is PAPER_RESEARCH_40_SLOT_POLICY


def test_policy_selection_across_the_three_switches(v5_from_switch: None) -> None:
    assert SIZING_V3_EFFECTIVE_SESSION < SIZING_V4_EFFECTIVE_SESSION < V5_SWITCH
    assert champion_sizing_policy(SIZING_V3_EFFECTIVE_SESSION - timedelta(days=1)).version == V2
    assert champion_sizing_policy(SIZING_V3_EFFECTIVE_SESSION).version == V3
    assert champion_sizing_policy(SIZING_V4_EFFECTIVE_SESSION - timedelta(days=1)).version == V3
    assert champion_sizing_policy(SIZING_V4_EFFECTIVE_SESSION).version == V4
    assert champion_sizing_policy(V5_SWITCH - timedelta(days=1)).version == V4
    assert champion_sizing_policy(V5_SWITCH).version == V5
    assert champion_sizing_policy(V5_SWITCH + timedelta(days=4)).version == V5
    # The portfolio-row identity and the research pin do not move.
    assert portfolio_policy.CHAMPION_PORTFOLIO_POLICY_VERSION == V2
    assert RESEARCH_SIZING_POLICY is PAPER_DATA_VOLUME_15_SLOT_POLICY


# --- sizing a new plan -------------------------------------------------------


def _build(
    policy: PaperSizingPolicy,
    regime: Regime = Regime.GREEN,
    stop: str = "99.50",
    *,
    equity: Decimal = HUNDRED_K,
    candidate: SignalCandidate | None = None,
):  # type: ignore[no-untyped-def]
    return build_paper_trade_plan(
        symbol="TEST",
        candidate=_candidate(stop) if candidate is None else candidate,
        regime=regime,
        portfolio=PortfolioSnapshot(equity, equity),
        activation_sessions=SESSIONS,
        policy=policy,
    )


@pytest.mark.parametrize("regime", [Regime.GREEN, Regime.YELLOW])
def test_v5_notional_cap_binds_at_two_and_a_half_percent(regime: Regime) -> None:
    # Entry 100, tight stop 99.50: risk per share 0.60, risk budget 500 (not binding).
    plan = _build(PAPER_RESEARCH_40_SLOT_V5_POLICY, regime)
    assert plan is not None
    assert plan.notional_cap == Decimal("2500")  # 2.5 % of 100,000; YELLOW x 1.00
    assert plan.risk_budget == Decimal("500")  # 0.5 % of 100,000
    assert plan.quantity == 25  # floor(2,500 / 100)
    assert plan.maximum_notional == Decimal("2500")
    assert plan.planned_risk == Decimal("12.50")
    assert plan.portfolio_policy_version == V5
    assert plan_snapshot(plan)["portfolio_policy_version"] == V5
    assert Decimal(str(plan_snapshot(plan)["notional_cap"])) == Decimal("2500")
    # The same setup under 40-v4 is four times the size.
    v4 = _build(PAPER_RESEARCH_40_SLOT_POLICY, regime)
    assert v4 is not None and v4.quantity == 100


def test_v5_quantity_floors_to_whole_shares() -> None:
    # Maximum entry 100 on 99,990 equity: cap 2,499.75 -> 24 shares, not 25.
    plan = _build(PAPER_RESEARCH_40_SLOT_V5_POLICY, equity=Decimal("99990"))
    assert plan is not None and plan.quantity == 24


def test_v5_risk_budget_binds_only_beyond_a_twenty_percent_stop() -> None:
    # Stop 85 (15 %): risk per share 15.10 -> 33 by risk, capped at 25 by notional.
    wide = _build(PAPER_RESEARCH_40_SLOT_V5_POLICY, stop="85.00")
    assert wide is not None and wide.quantity == 25
    # Stop 75 (25 %): risk per share 25.10 -> floor(500 / 25.10) = 19 < 25.
    for regime in (Regime.GREEN, Regime.YELLOW):
        bound = _build(PAPER_RESEARCH_40_SLOT_V5_POLICY, regime, stop="75.00")
        assert bound is not None and bound.quantity == 19
        assert bound.maximum_notional == Decimal("1900") < bound.notional_cap


def _priced_candidate(maximum_entry: str) -> SignalCandidate:
    entry = Decimal(maximum_entry)
    return SignalCandidate(
        pivot_session=date(2025, 3, 6),
        signal_session=date(2025, 3, 7),
        pivot_high=entry,
        pullback_low=entry * Decimal("0.95"),
        pullback_depth=Decimal("0.05"),
        atr14=Decimal("20"),
        confirmation_count=3,
        confirmation_predicates=(True, True, True),
        entry_trigger=entry - Decimal("1"),
        maximum_entry=entry,
        initial_stop=entry * Decimal("0.98"),
    )


def test_v5_gives_no_plan_below_two_shares_at_a_high_price() -> None:
    # 2.5 % of 100,000 = 2,500: 1,250 is two shares, 1,300 is one (no plan).
    at_limit = _build(PAPER_RESEARCH_40_SLOT_V5_POLICY, candidate=_priced_candidate("1250"))
    assert at_limit is not None and at_limit.quantity == 2
    assert _build(PAPER_RESEARCH_40_SLOT_V5_POLICY, candidate=_priced_candidate("1300")) is None
    # The same setup still plans under 40-v4 (10 % cap: 7 shares).
    v4 = _build(PAPER_RESEARCH_40_SLOT_POLICY, candidate=_priced_candidate("1300"))
    assert v4 is not None and v4.quantity == 7


# --- selection ---------------------------------------------------------------


def _seed(
    *, active: int = 0, risk: str = "0", notional: str = "0",
) -> PortfolioSelectionSeed:
    committed = Decimal(notional)
    return PortfolioSelectionSeed(
        active_plan_count=active,
        committed_risk=Decimal(risk),
        committed_notional=committed,
        equity=HUNDRED_K,
        available_cash=HUNDRED_K - committed,
        available_buying_power=HUNDRED_K - committed,
        policy_evidence=tuple(
            _evidence(f"H{index:02d}", f"held_{index:02d}") for index in range(active)
        ),
    )


def _candidates_sized_by(policy: PaperSizingPolicy, count: int):  # type: ignore[no-untyped-def]
    plan = _build(policy)
    assert plan is not None
    evidence = tuple(_evidence(f"S{index:02d}", f"bucket_{index:02d}") for index in range(count))
    return tuple(
        (
            PortfolioCandidate(
                symbol=item.symbol, bucket=item.bucket, planned_risk=plan.planned_risk,
                maximum_notional=plan.maximum_notional, closes=item.closes,
            ),
            item,
        )
        for item in evidence
    )


def test_v5_admits_forty_at_the_cap_where_v4_admits_ten() -> None:
    v5 = select_ranked_portfolio_candidates(
        _candidates_sized_by(PAPER_RESEARCH_40_SLOT_V5_POLICY, 41), seed=_seed(),
        policy=PAPER_RESEARCH_40_SLOT_V5_POLICY,
    )
    # Slot cap (40) and gross cap (40 x 2,500 = 100,000) are reached together.
    assert len(v5.selected_symbols) == 40
    assert v5.skipped_reasons == {
        "S40": (
            "PORTFOLIO_SLOT_LIMIT",
            "PORTFOLIO_GROSS_NOTIONAL_LIMIT",
            "PORTFOLIO_SETTLED_CASH_LIMIT",
            "PORTFOLIO_BUYING_POWER_LIMIT",
        ),
    }
    v4 = select_ranked_portfolio_candidates(
        _candidates_sized_by(PAPER_RESEARCH_40_SLOT_POLICY, 41), seed=_seed(),
        policy=PAPER_RESEARCH_40_SLOT_POLICY,
    )
    assert len(v4.selected_symbols) == 10  # 10 x 10,000 fills the gross cap
    assert v4.skipped_reasons["S10"] == (
        "PORTFOLIO_GROSS_NOTIONAL_LIMIT",
        "PORTFOLIO_SETTLED_CASH_LIMIT",
        "PORTFOLIO_BUYING_POWER_LIMIT",
    )


def test_committed_v4_plans_count_at_their_size_and_v5_fills_the_rest() -> None:
    # Seed: 8 committed 40-v4 plans at about 10 % each (79,000 of 100,000).
    seed = _seed(active=8, risk="800", notional="79000")
    selection = select_ranked_portfolio_candidates(
        _candidates_sized_by(PAPER_RESEARCH_40_SLOT_V5_POLICY, 12), seed=seed,
        policy=PAPER_RESEARCH_40_SLOT_V5_POLICY,
    )
    # 21,000 left: 8 more plans in 2,500 steps (99,000), the ninth would be 101,500.
    assert len(selection.selected_symbols) == 8
    assert selection.skipped_reasons["S08"] == (
        "PORTFOLIO_GROSS_NOTIONAL_LIMIT",
        "PORTFOLIO_SETTLED_CASH_LIMIT",
        "PORTFOLIO_BUYING_POWER_LIMIT",
    )
    assert set(selection.skipped_reasons) == {"S08", "S09", "S10", "S11"}


# --- coexistence at the claim and worker gates --------------------------------


def test_claim_limits_policy_maps_v5_to_v5_and_keeps_v4() -> None:
    assert claim_limits_policy(V5) is PAPER_RESEARCH_40_SLOT_V5_POLICY
    assert claim_limits_policy(V4) is PAPER_RESEARCH_40_SLOT_POLICY
    assert claim_limits_policy(V3) is PAPER_RESEARCH_20_SLOT_POLICY
    assert claim_limits_policy(V2) is PAPER_DATA_VOLUME_15_SLOT_POLICY


def test_v4_plan_keeps_its_recorded_terms_beside_v5_plans() -> None:
    v4_plan, v5_plan = _plan(V4), _plan(V5)
    # Equity 20,000, entry 100, stop 94.50: v4 is risk-bound at 17 shares
    # (notional 1,700 <= cap 2,000); v5 is capped at 500 notional (5 shares).
    assert (v4_plan.quantity, v4_plan.notional_cap) == (17, Decimal("2000.0000"))
    assert (v5_plan.quantity, v5_plan.notional_cap) == (5, Decimal("500.0000"))
    assert plan_snapshot(v4_plan)["portfolio_policy_version"] == V4
    # The committed v4 book counts at its recorded notional: 19,500 committed
    # leaves exactly room for the 500 v5 plan; one cent more does not.
    assert _claim(v5_plan, _commitment(39, "1000", "19500")) == ()
    assert "PORTFOLIO_GROSS_NOTIONAL_LIMIT" in _claim(v5_plan, _commitment(39, "1000", "19500.01"))
    # A v4 candidate (1,700) behind the same book is gross-limited at its own size.
    assert "PORTFOLIO_GROSS_NOTIONAL_LIMIT" in _claim(v4_plan, _commitment(30, "1000", "19500"))
    assert _claim(v4_plan, _commitment(30, "1000", "18300")) == ()
    # Slot and planned-risk limits are the same for both versions.
    for plan in (v4_plan, v5_plan):
        assert _claim(plan, _commitment(39, "1000", "1000")) == ()
        assert "PORTFOLIO_SLOT_LIMIT" in _claim(plan, _commitment(40, "1000", "1000"))
        limit = EQUITY * Decimal("0.12") - plan.planned_risk
        assert _claim(plan, _commitment(10, str(limit), "1000")) == ()
        assert "PORTFOLIO_PLANNED_RISK_LIMIT" in _claim(
            plan, _commitment(10, str(limit + Decimal("0.01")), "1000")
        )


def test_worker_lifecycle_gate_admits_v5_under_v5_limits() -> None:
    def allowed(plan, active: int, risk: str, notional: str = "1000") -> bool:  # type: ignore[no-untyped-def]
        return _lifecycle_allows_candidate(
            {
                "active_plan_count": active, "active_same_symbol_count": 0,
                "candidate_intent_count": 0, "active_planned_risk": Decimal(risk),
                "active_maximum_notional": Decimal(notional),
            },
            plan_snapshot(plan),
        ).allowed

    v5_plan = _plan(V5)
    assert allowed(v5_plan, 39, "100") and not allowed(v5_plan, 40, "100")
    assert allowed(v5_plan, 10, "100", "19500") and not allowed(v5_plan, 10, "100", "19500.01")


def test_commitment_ledger_bound_with_v5_plans() -> None:
    def rows(*versions: str) -> list[dict[str, object]]:
        return [{"decision_snapshot": {"portfolio_policy_version": v}} for v in versions]

    assert _commitment_slot_bound(rows(V4, V5)) == 40
    assert _commitment_slot_bound(rows(V2, V5)) == 40
    assert _commitment_slot_bound(rows(V2)) == 15


# --- the Champion workflow -----------------------------------------------------


def test_workflow_publishes_v5_plans_and_evidence_from_the_switch(
    v5_from_switch: None,
) -> None:
    summary, repository, plans = _workflow_run(V5_SWITCH)
    assert plans and summary.published_plan_symbols
    assert {plan.portfolio_policy_version for plan in plans} == {V5}  # type: ignore[union-attr]
    for plan in plans:
        # 2.5 % of the fixture's 20,000 equity.
        assert plan.notional_cap == Decimal("500.0000")  # type: ignore[union-attr]
        assert plan.maximum_notional <= Decimal("500")  # type: ignore[union-attr]
    for symbol in summary.published_plan_symbols:
        selection = _snapshots(repository)[symbol]["portfolio_selection"]
        assert selection["policy_version"] == V5  # type: ignore[index]
        assert selection["limits"] == PAPER_RESEARCH_40_SLOT_V5_POLICY.limits_snapshot()  # type: ignore[index]
    _, _, before = _workflow_run(V5_SWITCH - timedelta(days=1))
    assert {plan.portfolio_policy_version for plan in before} == {V4}  # type: ignore[union-attr]


# --- research, replay, Shadow, Generation 1 and B0 stay pinned ------------------


def test_research_shadow_and_b0_stay_pinned_after_the_v5_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(portfolio_policy, "SIZING_V5_EFFECTIVE_SESSION", date(2000, 1, 1))
    assert champion_sizing_policy(date(2026, 12, 14)) is PAPER_RESEARCH_40_SLOT_V5_POLICY
    assert RESEARCH_SIZING_POLICY is PAPER_DATA_VOLUME_15_SLOT_POLICY
    assert RESEARCH_SIZING_POLICY.yellow_regime_multiplier == YELLOW_REGIME_SIZING_MULTIPLIER
    assert Decimal("0.50") == YELLOW_REGIME_SIZING_MULTIPLIER
    assert shadow_challenger.PRODUCTION_RISK_ENVELOPE_HASH == SHADOW_RISK_ENVELOPE_HASH
    assert shadow_challenger.PRODUCTION_PLANNING_POLICY_HASH == SHADOW_PLANNING_POLICY_HASH
    assert B0_SIZING_POLICY_VERSION == V2
    assert portfolio_policy.CHAMPION_PORTFOLIO_POLICY_VERSION == V2
    # The research sizing default is signed 15-v2 with YELLOW 0.50.
    yellow = _build(RESEARCH_SIZING_POLICY, Regime.YELLOW, stop="94.50", equity=Decimal("20000"))
    assert yellow is not None and yellow.risk_budget == Decimal("50")
    assert yellow.portfolio_policy_version == V2
    # A workflow pinned to the research policy (Shadow, replay) ignores the switch.
    _, _, pinned = _workflow_run(date(2026, 12, 14), sizing=RESEARCH_SIZING_POLICY)
    assert pinned
    assert {plan.portfolio_policy_version for plan in pinned} == {V2}  # type: ignore[union-attr]


def test_replay_keeps_signed_sizing_after_the_v5_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace as dc_replace

    from test_strategy_backtest import _portfolio_opportunity, _varying_bars

    from swing_trading_assistant.strategy.backtest import (
        PLAN_NOTIONAL_CAP_FRACTION,
        _select_portfolio_trades,
    )

    monkeypatch.setattr(portfolio_policy, "SIZING_V5_EFFECTIVE_SESSION", date(2000, 1, 1))
    assert Decimal("0.15") == PLAN_NOTIONAL_CAP_FRACTION
    bars = _varying_bars(1)
    green = _portfolio_opportunity("ONE", "core_test", bars, priority=1)
    yellow = dc_replace(green, regime="YELLOW")
    session = bars[61].session
    green_trade = _select_portfolio_trades({session: [green]}, {"ONE": bars})[0]
    yellow_trade = _select_portfolio_trades({session: [yellow]}, {"ONE": bars})[0]
    # 100,000 x 0.5 % = 500 risk / 10.10 per share = 49; YELLOW x 0.50 = 24.
    assert (green_trade.quantity, yellow_trade.quantity) == (49, 24)
