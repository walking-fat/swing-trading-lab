"""CORE Phase 1 backtest (docs/22): tranche math, accelerator, cash floor, IRR, data helpers."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from scripts import core_accumulation_backtest as cb


def _weekdays(start: date, n: int) -> list[date]:
    out: list[date] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _asset(prices: list[float], start: date = date(2020, 1, 1)) -> cb.Asset:
    dates = _weekdays(start, len(prices))
    return cb.Asset("T", dates, list(prices), [(1.0, list(prices))])


def _run(asset: cb.Asset, rule: cb.Rule, **kw: float) -> cb.Sim:
    factors = [1.0] * len(asset.dates)
    return cb.simulate(asset, rule, 0, factors, set(cb.month_starts(asset.dates)), **kw)


# --- accelerator and tranche math


def test_multiplier_thresholds_are_inclusive() -> None:
    assert cb.multiplier(0.05, cb.CORE) == 1.0
    assert cb.multiplier(0.0999, cb.CORE) == 1.0
    assert cb.multiplier(0.10, cb.CORE) == 1.5
    assert cb.multiplier(0.1999, cb.CORE) == 1.5
    assert cb.multiplier(0.20, cb.CORE) == 2.0
    assert cb.multiplier(0.83, cb.CORE) == 2.0


def test_tranche_amount_caps_at_remaining_and_cash_floor() -> None:
    assert cb.tranche_amount(base=100.0, mult=2.0, remaining=1200.0, cash=1200.0) == 200.0
    assert cb.tranche_amount(base=100.0, mult=2.0, remaining=150.0, cash=1200.0) == 150.0
    assert cb.tranche_amount(base=100.0, mult=1.0, remaining=0.0, cash=1200.0) == 0.0
    # cash floor: only cash above the floor may be spent; nothing when at or below it
    assert cb.tranche_amount(base=100.0, mult=2.0, remaining=1200.0, cash=1150.0,
                             floor=1000.0) == 150.0
    assert cb.tranche_amount(base=100.0, mult=1.0, remaining=1200.0, cash=1000.0,
                             floor=1000.0) == 0.0
    assert cb.tranche_amount(base=100.0, mult=1.0, remaining=1200.0, cash=900.0,
                             floor=1000.0) == 0.0


def test_plain_dca_is_twelve_equal_tranches_summing_to_the_plan() -> None:
    asset = _asset([100.0] * 400)
    sim = _run(asset, cb.DCA12)
    assert len(sim.buys) == 12
    assert all(b.amount == pytest.approx(1 / 12) for b in sim.buys)
    assert sim.deployed[-1] == pytest.approx(1.0)
    assert sim.cash[-1] == pytest.approx(0.0, abs=1e-12)


def test_core_equals_plain_dca_in_a_rising_market() -> None:
    prices = [100.0 * 1.001 ** i for i in range(400)]
    asset = _asset(prices)
    core = _run(asset, cb.CORE)
    dca = _run(asset, cb.DCA12)
    assert [(b.k, b.amount) for b in core.buys] == [(b.k, b.amount) for b in dca.buys]
    assert all(b.mult == 1.0 for b in core.buys)
    # dip-only never buys when there is no dip
    assert _run(asset, cb.DIP).buys == []


def test_accelerator_pulls_forward_and_finishes_early_with_total_capped() -> None:
    # 260 sessions at a high, then a 25% drop held for a year: every month is x2
    prices = [100.0] * 260 + [75.0] * 300
    asset = _asset(prices)
    factors = [1.0] * len(asset.dates)
    month_idx = set(cb.month_starts(asset.dates))
    start = min(i for i in month_idx if i >= 260)
    sim = cb.simulate(asset, cb.CORE, start, factors, month_idx)
    assert [b.mult for b in sim.buys] == [2.0] * 6
    assert [round(b.amount, 9) for b in sim.buys] == [round(2 / 12, 9)] * 6
    assert sim.deployed[-1] == pytest.approx(1.0)
    assert max(sim.deployed) <= 1.0 + 1e-12
    # a partial last tranche: remaining is what caps the buy, never more than the plan
    sim15 = cb.simulate(asset, cb.Rule("t", "core", multipliers=(1.5, 1.8)), start, factors,
                        month_idx)
    assert [b.mult for b in sim15.buys] == [1.8] * 7
    assert sim15.buys[-1].amount == pytest.approx(1.0 - 6 * 1.8 / 12)
    assert sim15.deployed[-1] == pytest.approx(1.0)


def test_core_never_deploys_after_month_eleven() -> None:
    prices = [100.0] * 600
    asset = _asset(prices)
    sim = _run(asset, cb.CORE)
    assert max(b.k for b in sim.buys) == 11
    assert sim.deployed[-1] == pytest.approx(1.0)


def test_dip_only_uses_accelerated_tranches_and_waits_otherwise() -> None:
    prices = [100.0] * 260 + [85.0] * 60 + [100.0] * 300
    asset = _asset(prices)
    month_idx = set(cb.month_starts(asset.dates))
    start = min(i for i in month_idx if i >= 260)
    sim = cb.simulate(asset, cb.DIP, start, [1.0] * len(prices), month_idx)
    assert sim.buys and all(b.mult == 1.5 for b in sim.buys)
    assert all(b.amount == pytest.approx(1.5 / 12) for b in sim.buys)
    assert sim.deployed[-1] < 1.0  # the plan is never completed once the dip is over


def test_cash_floor_is_never_breached() -> None:
    prices = [100.0] * 260 + [70.0] * 300
    asset = _asset(prices)
    month_idx = set(cb.month_starts(asset.dates))
    start = min(i for i in month_idx if i >= 260)
    sim = cb.simulate(asset, cb.CORE, start, [1.0] * len(prices), month_idx, total=1.0,
                      floor=0.4)
    assert min(sim.cash) >= 0.4 - 1e-12
    assert sim.deployed[-1] == pytest.approx(1.0)


def test_idle_cash_accrues_the_tbill_rate() -> None:
    dates = [date(2020, 1, 1), date(2020, 1, 11)]
    factors = cb.cash_growth_factors(dates, {date(2019, 12, 31): 3.65})
    assert factors == [1.0, pytest.approx(1.001)]
    # forward-fill: a rate published after the interval start is not used yet
    factors = cb.cash_growth_factors(dates, {date(2019, 12, 31): 3.65, date(2020, 1, 5): 36.5})
    assert factors[1] == pytest.approx(1.001)


# --- money-weighted return


def test_irr_single_flow_matches_closed_form() -> None:
    d0 = date(2020, 1, 1)
    r = cb.irr([(d0, -1.0), (cb.add_years(d0, 2), 2.0)])
    assert r == pytest.approx(2 ** (365.25 / 731) - 1, abs=1e-6)


def test_irr_multiple_flows_known_answer() -> None:
    d0 = date(2020, 1, 1)
    flows = [(d0, -100.0), (d0 + timedelta(days=365), -100.0), (d0 + timedelta(days=730), 231.0)]
    r = cb.irr(flows)
    assert r == pytest.approx(0.10, abs=2e-3)  # 365-day steps vs the 365.25 convention
    npv = sum(a / (1 + r) ** ((d - d0).days / 365.25) for d, a in flows)
    assert npv == pytest.approx(0.0, abs=1e-6)


def test_irr_negative_outcome() -> None:
    d0 = date(2020, 1, 1)
    d1 = cb.add_years(d0, 1)
    expected = 0.5 ** (365.25 / (d1 - d0).days) - 1
    assert cb.irr([(d0, -1.0), (d1, 0.5)]) == pytest.approx(expected, abs=1e-6)


# --- data helpers


def test_total_return_reinvests_dividends_at_the_ex_date_close() -> None:
    dates = _weekdays(date(2020, 1, 1), 3)
    tr = cb.total_return_index(dates, [100.0, 100.0, 110.0], {dates[1]: 5.0})
    assert tr == [1.0, pytest.approx(1.05), pytest.approx(1.155)]


def test_rolling_high_and_blend_signal() -> None:
    assert cb.rolling_max([1, 3, 2, 1, 1], 2) == [1, 3, 3, 2, 1]
    blend = cb.blend_signal([100.0, 120.0], [100.0, 80.0])
    assert blend == [1.0, pytest.approx(1.0)]


def test_max_drawdown_and_recovery() -> None:
    values = [1.0, 2.0, 1.0, 1.5, 2.0, 2.5]
    dates = _weekdays(date(2020, 1, 1), len(values))
    depth, peak, trough = cb.max_drawdown(values)
    assert (depth, peak, trough) == (0.5, 1, 2)
    assert cb.recovery_days(dates, values, peak, trough) == (dates[4] - dates[1]).days
    assert cb.recovery_days(dates, [1.0, 2.0, 1.0, 1.5], 1, 2) is None


def test_horizon_lookup_and_percentile() -> None:
    dates = _weekdays(date(2020, 1, 1), 600)
    i = cb.index_on_or_before(dates, cb.add_years(dates[0], 1))
    assert i is not None and dates[i] <= date(2021, 1, 1) < dates[i + 1]
    assert cb.index_on_or_before(dates, date(2030, 1, 1)) is None
    assert cb.percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.5) == 3.0
    assert cb.percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.05) == pytest.approx(1.2)
