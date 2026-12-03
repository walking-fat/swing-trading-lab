"""W-34: champion-paper-research-40-v4 for new Champion Paper plans from a session.

The real effective session is set at release; these tests move it with
monkeypatch. Research, replay, Shadow and Generation-1 B0 stay on 15-v2.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from test_entry_portfolio_policy_gate import _evidence
from test_paper_worker_runtime import _plan
from test_sector_champion_workflow import _snapshots
from test_w24_sizing_v3 import (
    SHADOW_PLANNING_POLICY_HASH,
    SHADOW_RISK_ENVELOPE_HASH,
    _build,
    _claim,
    _commitment,
    _workflow_run,
)

import swing_trading_assistant.portfolio_policy as portfolio_policy
from swing_trading_assistant.paper_worker_runtime import _lifecycle_allows_candidate
from swing_trading_assistant.persistence.paper_execution import _commitment_slot_bound
from swing_trading_assistant.planning.champion import plan_snapshot
from swing_trading_assistant.portfolio_policy import (
    LEGACY_12_SLOT_POLICY,
    MAX_CHAMPION_ACTIVE_OR_PENDING_POSITIONS,
    MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION,
    MAX_POSITIONS_PER_BUCKET,
    MAX_POSITIONS_PER_SECTOR,
    MAX_TECHNOLOGY_ETFS,
    PAPER_DATA_VOLUME_15_SLOT_POLICY,
    PAPER_RESEARCH_20_SLOT_POLICY,
    PAPER_RESEARCH_40_SLOT_POLICY,
    RESEARCH_SIZING_POLICY,
    SECTOR_CONCENTRATION_REASON,
    SIZING_V3_EFFECTIVE_SESSION,
    SIZING_V4_EFFECTIVE_SESSION,
    YELLOW_REGIME_SIZING_MULTIPLIER,
    PortfolioCandidate,
    PortfolioSelectionSeed,
    champion_sizing_policy,
    claim_limits_policy,
    select_ranked_portfolio_candidates,
    sizing_policy,
)
from swing_trading_assistant.strategy import shadow_challenger
from swing_trading_assistant.strategy.champion_v1 import Regime
from swing_trading_assistant.strategy.shadow_generation_manifest import (
    B0_SIZING_POLICY_VERSION,
)

V2 = "champion-paper-research-15-v2"
V3 = "champion-paper-research-20-v3"
V4 = "champion-paper-research-40-v4"
SIGNAL = date(2026, 12, 14)


@pytest.fixture(autouse=True)
def v5_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # W-36: these tests cover 40-v4 at synthetic sessions; keep 40-v5 off
    # whatever its release date (test_w36_sizing_v5.py covers 40-v5).
    monkeypatch.setattr(portfolio_policy, "SIZING_V5_EFFECTIVE_SESSION", date(2099, 1, 1))


@pytest.fixture
def v4_from_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(portfolio_policy, "SIZING_V4_EFFECTIVE_SESSION", SIGNAL)


def test_v4_values_and_unchanged_portfolio_rules() -> None:
    policy = sizing_policy(V4)
    assert policy is PAPER_RESEARCH_40_SLOT_POLICY
    assert policy.per_trade_risk_fraction == Decimal("0.005")
    assert policy.single_plan_notional_fraction == Decimal("0.10")
    assert policy.active_or_pending_positions == 40
    assert policy.portfolio_planned_risk_fraction == Decimal("0.12")
    assert Decimal("0.50") == YELLOW_REGIME_SIZING_MULTIPLIER
    assert Decimal("1.00") == MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION
    # Sector cap stays five (two-model outcome section 8 item 2).
    assert (MAX_POSITIONS_PER_BUCKET, MAX_POSITIONS_PER_SECTOR, MAX_TECHNOLOGY_ETFS) == (5, 5, 2)
    # Section 9 amendment: YELLOW multiplier 1.00 on 40-v4 only.
    assert policy.yellow_regime_multiplier == Decimal("1.00")
    for older in (LEGACY_12_SLOT_POLICY, PAPER_DATA_VOLUME_15_SLOT_POLICY,
                  PAPER_RESEARCH_20_SLOT_POLICY, RESEARCH_SIZING_POLICY):
        assert older.yellow_regime_multiplier == YELLOW_REGIME_SIZING_MULTIPLIER
        assert "yellow_regime_multiplier" not in older.limits_snapshot()
    v3_limits = PAPER_RESEARCH_20_SLOT_POLICY.limits_snapshot()
    v4_limits = policy.limits_snapshot()
    assert set(v4_limits) - set(v3_limits) == {"yellow_regime_multiplier"}
    assert v4_limits["yellow_regime_multiplier"] == "1.00"
    assert {k for k in v3_limits if v4_limits[k] != v3_limits[k]} == {
        "active_or_pending_positions",
    }
    assert MAX_CHAMPION_ACTIVE_OR_PENDING_POSITIONS == 40


def test_limits_snapshots_of_earlier_policies_are_byte_identical() -> None:
    # The exact evidence 15-v2 and 20-v3 plans recorded before W-34.
    common = {
        "portfolio_gross_notional_fraction": "1.00", "positions_per_bucket": 5,
        "technology_etfs": 2, "correlation_lookback_returns": 60,
        "maximum_pairwise_correlation": "0.95",
    }
    assert PAPER_DATA_VOLUME_15_SLOT_POLICY.limits_snapshot() == {
        "active_or_pending_positions": 15, "portfolio_planned_risk_fraction": "0.06", **common,
    }
    assert PAPER_RESEARCH_20_SLOT_POLICY.limits_snapshot() == {
        "active_or_pending_positions": 20, "portfolio_planned_risk_fraction": "0.12", **common,
    }


def test_placeholder_switch_keeps_v3_and_the_order_of_switches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The coordinator sets the real date at release; the placeholder means "off".
    assert SIZING_V4_EFFECTIVE_SESSION > SIZING_V3_EFFECTIVE_SESSION
    monkeypatch.setattr(portfolio_policy, "SIZING_V4_EFFECTIVE_SESSION", date(2099, 1, 1))
    assert champion_sizing_policy(SIGNAL).version == V3
    assert champion_sizing_policy(SIZING_V3_EFFECTIVE_SESSION - timedelta(days=1)).version == V2
    monkeypatch.setattr(portfolio_policy, "SIZING_V4_EFFECTIVE_SESSION", SIGNAL)
    assert champion_sizing_policy(SIGNAL - timedelta(days=1)).version == V3
    assert champion_sizing_policy(SIGNAL).version == V4
    assert champion_sizing_policy(date(2026, 11, 12)).version == V2


def test_v4_plan_sizes_at_half_percent_in_green_and_yellow_alike() -> None:
    # Risk per share 100 - 94.50 + 0.10 slippage = 5.60; equity 20,000.
    v4 = _build(PAPER_RESEARCH_40_SLOT_POLICY)
    v4_yellow = _build(PAPER_RESEARCH_40_SLOT_POLICY, Regime.YELLOW)
    assert (v4.risk_budget, v4.quantity) == (Decimal("100"), 17)  # 0.5 % of 20,000
    assert v4.notional_cap == Decimal("2000")  # 10 %
    # Section 9: the YELLOW twin is sized exactly like the GREEN setup.
    assert (v4_yellow.risk_budget, v4_yellow.quantity) == (Decimal("100"), 17)
    assert v4_yellow.notional_cap == Decimal("2000")
    assert v4.portfolio_policy_version == V4
    assert plan_snapshot(v4)["portfolio_policy_version"] == V4
    # The regime at the signal session is on every plan (hash-bound field).
    assert plan_snapshot(v4_yellow)["effective_regime"] == "YELLOW"
    assert v4.decision_hash != _build(PAPER_DATA_VOLUME_15_SLOT_POLICY).decision_hash


def test_same_yellow_setup_is_full_size_on_v4_and_half_size_on_signed_paths() -> None:
    # Champion policies in force before the switch keep 0.50 in YELLOW.
    v2_yellow = _build(PAPER_DATA_VOLUME_15_SLOT_POLICY, Regime.YELLOW)
    v3_yellow = _build(PAPER_RESEARCH_20_SLOT_POLICY, Regime.YELLOW)
    v4_yellow = _build(PAPER_RESEARCH_40_SLOT_POLICY, Regime.YELLOW)
    assert v2_yellow.risk_budget == Decimal("50")  # 0.5 % x 0.50
    assert v3_yellow.risk_budget == Decimal("100")  # 1.0 % x 0.50
    assert v4_yellow.risk_budget == Decimal("100")  # 0.5 % x 1.00
    assert (v2_yellow.quantity, v4_yellow.quantity) == (8, 17)
    # Shadow and research sizing go through the pinned 15-v2 policy.
    assert _build(RESEARCH_SIZING_POLICY, Regime.YELLOW).risk_budget == Decimal("50")
    # RED still blocks entries whatever the policy.
    from swing_trading_assistant.planning import PortfolioSnapshot
    from swing_trading_assistant.planning.champion import size_paper_plan_values

    with pytest.raises(ValueError, match="entry-eligible regime"):
        size_paper_plan_values(
            maximum_entry=Decimal("100"), initial_stop=Decimal("94.5"), regime=Regime.RED,
            portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            policy=PAPER_RESEARCH_40_SLOT_POLICY,
        )


def test_replay_keeps_the_half_yellow_multiplier(v4_from_signal: None) -> None:
    from dataclasses import replace as dc_replace

    from test_strategy_backtest import _portfolio_opportunity, _varying_bars

    from swing_trading_assistant.strategy.backtest import _select_portfolio_trades

    bars = _varying_bars(1)
    green = _portfolio_opportunity("ONE", "core_test", bars, priority=1)
    yellow = dc_replace(green, regime="YELLOW")
    session = bars[61].session
    green_trade = _select_portfolio_trades({session: [green]}, {"ONE": bars})[0]
    yellow_trade = _select_portfolio_trades({session: [yellow]}, {"ONE": bars})[0]
    # 100,000 x 0.5 % = 500 risk / 10.10 per share = 49; YELLOW x 0.50 = 24.
    assert (green_trade.quantity, yellow_trade.quantity) == (49, 24)


def test_workflow_sizes_a_yellow_session_by_the_policy_in_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from swing_trading_assistant.workflows import champion_daily

    monkeypatch.setattr(champion_daily, "effective_regime", lambda *_: Regime.YELLOW)
    monkeypatch.setattr(portfolio_policy, "SIZING_V4_EFFECTIVE_SESSION", SIGNAL)
    _, _, v4_plans = _workflow_run(SIGNAL)
    _, _, v2_plans = _workflow_run(date(2026, 11, 12))
    assert v4_plans and v2_plans
    for plan in v4_plans:
        assert plan.portfolio_policy_version == V4  # type: ignore[union-attr]
        assert plan.effective_regime is Regime.YELLOW  # type: ignore[union-attr]
        assert plan.risk_budget == Decimal("100")  # type: ignore[union-attr]  # 0.5 % x 1.00
    for plan in v2_plans:
        assert plan.portfolio_policy_version == V2  # type: ignore[union-attr]
        assert plan.risk_budget == Decimal("50")  # type: ignore[union-attr]  # 0.5 % x 0.50


def test_v4_notional_cap_binds_at_ten_percent() -> None:
    # Tight stop: risk per share 0.60, so the notional cap binds.
    assert _build(PAPER_RESEARCH_40_SLOT_POLICY, stop="99.50").quantity == 20
    assert _build(PAPER_RESEARCH_40_SLOT_POLICY, Regime.YELLOW, stop="99.50").quantity == 20
    assert _build(PAPER_RESEARCH_20_SLOT_POLICY, Regime.YELLOW, stop="99.50").quantity == 30
    assert _build(PAPER_RESEARCH_20_SLOT_POLICY, stop="99.50").quantity == 60


def _seed(equity: str = "100000") -> PortfolioSelectionSeed:
    return PortfolioSelectionSeed(
        active_plan_count=0, committed_risk=Decimal("0"), committed_notional=Decimal("0"),
        equity=Decimal(equity), available_cash=Decimal(equity),
        available_buying_power=Decimal(equity),
    )


def _candidates(count: int, *, risk: str, notional: str, bucket: str | None = None):  # type: ignore[no-untyped-def]
    evidence = tuple(
        _evidence(f"S{index:02d}", bucket or f"bucket_{index:02d}") for index in range(count)
    )
    return tuple(
        (
            PortfolioCandidate(
                symbol=item.symbol, bucket=item.bucket, planned_risk=Decimal(risk),
                maximum_notional=Decimal(notional), closes=item.closes,
            ),
            item,
        )
        for item in evidence
    )


def test_v4_selection_admits_forty_slots() -> None:
    selection = select_ranked_portfolio_candidates(
        _candidates(42, risk="250", notional="2000"), seed=_seed(),
        policy=PAPER_RESEARCH_40_SLOT_POLICY,
    )
    assert len(selection.selected_symbols) == 40
    assert selection.skipped_reasons["S40"] == ("PORTFOLIO_SLOT_LIMIT",)
    v3 = select_ranked_portfolio_candidates(
        _candidates(42, risk="250", notional="2000"), seed=_seed(),
        policy=PAPER_RESEARCH_20_SLOT_POLICY,
    )
    assert len(v3.selected_symbols) == 20


def test_v4_selection_planned_risk_binds_at_twelve_percent() -> None:
    # 12 % of 100,000 = 12,000 planned risk: 24 plans of 500, then the cap.
    selection = select_ranked_portfolio_candidates(
        _candidates(30, risk="500", notional="2000"), seed=_seed(),
        policy=PAPER_RESEARCH_40_SLOT_POLICY,
    )
    assert len(selection.selected_symbols) == 24
    assert selection.skipped_reasons["S24"] == ("PORTFOLIO_PLANNED_RISK_LIMIT",)


def test_v4_selection_keeps_the_sector_cap_of_five() -> None:
    candidates = _candidates(8, risk="100", notional="1000", bucket="dynamic_candidate")
    selection = select_ranked_portfolio_candidates(
        candidates, seed=_seed(),
        candidate_sectors={candidate.symbol: "xlk" for candidate, _ in candidates},
        policy=PAPER_RESEARCH_40_SLOT_POLICY,
    )
    assert len(selection.selected_symbols) == 5
    assert SECTOR_CONCENTRATION_REASON in selection.skipped_reasons["S05"]
    unknown = select_ranked_portfolio_candidates(
        candidates, seed=_seed(),
        candidate_sectors={candidate.symbol: "unknown" for candidate, _ in candidates},
        policy=PAPER_RESEARCH_40_SLOT_POLICY,
    )
    assert len(unknown.selected_symbols) == 5  # the five-name unknown group


def test_workflow_publishes_v4_plans_from_the_effective_session(v4_from_signal: None) -> None:
    summary, repository, plans = _workflow_run(SIGNAL)
    assert plans and summary.published_plan_symbols
    assert {plan.portfolio_policy_version for plan in plans} == {V4}  # type: ignore[union-attr]
    for symbol in summary.published_plan_symbols:
        selection = _snapshots(repository)[symbol]["portfolio_selection"]
        assert selection["policy_version"] == V4  # type: ignore[index]
        assert selection["limits"] == PAPER_RESEARCH_40_SLOT_POLICY.limits_snapshot()  # type: ignore[index]
    earlier, _, earlier_plans = _workflow_run(SIGNAL - timedelta(days=3))
    assert {plan.portfolio_policy_version for plan in earlier_plans} == {V3}  # type: ignore[union-attr]
    # Shadow / research pin keeps 15-v2 after the switch.
    _, _, pinned = _workflow_run(SIGNAL, sizing=RESEARCH_SIZING_POLICY)
    assert {plan.portfolio_policy_version for plan in pinned} == {V2}  # type: ignore[union-attr]
    assert earlier.published_plan_hashes


# --- coexistence: 15-v2, 20-v3 and 40-v4 plans in one book ---------------------


def test_claim_limits_policy_maps_every_recorded_version() -> None:
    assert claim_limits_policy(V4) is PAPER_RESEARCH_40_SLOT_POLICY
    assert claim_limits_policy(V3) is PAPER_RESEARCH_20_SLOT_POLICY
    assert claim_limits_policy(V2) is PAPER_DATA_VOLUME_15_SLOT_POLICY


def test_mixed_book_slot_rule_follows_the_candidate_version() -> None:
    v2_plan, v3_plan, v4_plan = _plan(V2), _plan(V3), _plan(V4)
    assert v4_plan.planned_risk == Decimal("93.50")
    twenty = _commitment(20, "1000")
    assert "PORTFOLIO_SLOT_LIMIT" in _claim(v3_plan, twenty)
    assert "PORTFOLIO_SLOT_LIMIT" in _claim(v2_plan, twenty)
    assert _claim(v4_plan, twenty) == ()
    assert _claim(v4_plan, _commitment(39, "1000")) == ()
    assert "PORTFOLIO_SLOT_LIMIT" in _claim(v4_plan, _commitment(40, "1000"))
    # A 20-v3 candidate behind a book of 25 (some 40-v4) plans keeps its own 20 slots.
    assert "PORTFOLIO_SLOT_LIMIT" in _claim(v3_plan, _commitment(25, "1000"))


def test_mixed_book_planned_risk_counts_each_plan_at_its_recorded_size() -> None:
    v2_plan, v4_plan = _plan(V2), _plan(V4)
    # 12 % of 20,000 = 2,400 for a v4 candidate; 6 % = 1,200 for a v2 candidate.
    assert _claim(v4_plan, _commitment(10, "2306.50")) == ()
    assert "PORTFOLIO_PLANNED_RISK_LIMIT" in _claim(v4_plan, _commitment(10, "2306.51"))
    assert "PORTFOLIO_PLANNED_RISK_LIMIT" in _claim(v2_plan, _commitment(10, "1106.51"))
    assert "PORTFOLIO_GROSS_NOTIONAL_LIMIT" in _claim(v4_plan, _commitment(5, "100", "18300.01"))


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

    v3_plan, v4_plan = _plan(V3), _plan(V4)
    assert not allowed(v3_plan, 20, "100") and allowed(v4_plan, 20, "100")
    assert allowed(v4_plan, 39, "100") and not allowed(v4_plan, 40, "100")
    assert allowed(v4_plan, 10, "2306.50") and not allowed(v4_plan, 10, "2306.51")


def test_commitment_ledger_bound_follows_its_own_plans() -> None:
    def rows(*versions: str) -> list[dict[str, object]]:
        return [{"decision_snapshot": {"portfolio_policy_version": v}} for v in versions]

    assert _commitment_slot_bound(rows(V2, V3)) == 20
    assert _commitment_slot_bound(rows(V2, V3, V4)) == 40
    assert _commitment_slot_bound(rows(V2)) == 15


def test_research_shadow_and_b0_stay_pinned(v4_from_signal: None) -> None:
    assert RESEARCH_SIZING_POLICY is PAPER_DATA_VOLUME_15_SLOT_POLICY
    assert shadow_challenger.PRODUCTION_RISK_ENVELOPE_HASH == SHADOW_RISK_ENVELOPE_HASH
    assert shadow_challenger.PRODUCTION_PLANNING_POLICY_HASH == SHADOW_PLANNING_POLICY_HASH
    assert B0_SIZING_POLICY_VERSION == V2
    assert portfolio_policy.CHAMPION_PORTFOLIO_POLICY_VERSION == V2
