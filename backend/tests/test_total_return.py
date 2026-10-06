"""W-01a total-return levels and the P-01 cash proxy (pure functions)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from scripts import core_accumulation_backtest as cb
from swing_trading_assistant import total_return as tr


def _days(n: int, start: date = date(2026, 9, 1)) -> list[date]:
    out, day = [], start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def test_level_is_the_close_without_distributions_and_reinvests_at_the_ex_date_close() -> None:
    days = _days(4)
    closes = [100.0, 99.0, 99.5, 100.0]
    assert tr.total_return_closes(days, closes, {}) == closes
    levels = tr.total_return_closes(days, closes, {days[1]: 1.0})
    # (99 + 1) / 100 on the ex-date, then the price path with 100/99 more units.
    assert levels == pytest.approx([100.0, 100.0, 99.5 * 100 / 99, 100.0 * 100 / 99])
    # The growth path equals the docs/22 index (same reinvestment rule).
    index = tr.total_return_index(days, closes, {days[1]: 1.0})
    assert [v / levels[0] for v in levels if v is not None] == pytest.approx(index)


def test_gap_sessions_stay_none_and_a_gap_ex_date_is_reinvested_at_the_next_close() -> None:
    days = _days(4)
    levels = tr.total_return_closes(days, [100.0, None, 99.5, 100.0], {days[1]: 1.0})
    assert levels[1] is None
    assert levels[2] == pytest.approx(99.5 * (99.5 + 1.0) / 99.5)  # 100.5
    assert levels[3] == pytest.approx(100.0 * 100.5 / 99.5)


def test_distributions_before_the_first_close_belong_to_the_base() -> None:
    days = _days(3)
    before = {days[0] - timedelta(days=3): 5.0, days[0]: 2.0}
    assert tr.total_return_closes(days, [50.0, 51.0, 52.0], before) == [50.0, 51.0, 52.0]
    assert tr.total_return_closes(days, [None, 51.0, 52.0], {days[0]: 2.0}) == [None, 51.0, 52.0]


def test_an_implausible_distribution_stops_instead_of_becoming_income() -> None:
    days = _days(2)
    with pytest.raises(tr.TotalReturnError, match="wrong split basis"):
        tr.total_return_closes(days, [10.0, 10.0], {days[1]: 4.0})  # 40 % of the close


def test_cash_proxy_is_the_docs22_formula_shared_with_the_backtest() -> None:
    assert cb.cash_growth_factors is tr.cash_growth_factors
    assert cb.load_dtb3 is tr.load_dtb3
    assert cb.total_return_index is tr.total_return_index
    days = [date(2026, 1, 2), date(2026, 1, 5), date(2026, 1, 6)]
    rates = {date(2025, 12, 31): 3.65, date(2026, 1, 5): 7.30}
    # Latest rate dated no later than the previous session; calendar days / 365.
    assert tr.cash_growth_factors(days, rates) == pytest.approx(
        [1.0, 1 + 0.0365 * 3 / 365, 1 + 0.0730 / 365])
    assert tr.parse_dtb3_csv("observation_date,DTB3\n2026-01-02,3.65\n2026-01-05,.\n") == {
        date(2026, 1, 2): 3.65}


def test_flat_cash_compounds_exactly_like_dtb3() -> None:
    days = _days(30, date(2026, 1, 2))
    rates = {date(2026, 1, 1): 4.0, **{day: 4.0 for day in days}}
    factors = tr.checked_cash_growth_factors(days, rates)
    expected = 1.0
    for previous, current in zip(days, days[1:], strict=False):
        expected *= 1 + 0.04 * (current - previous).days / 365
    assert tr.compounded(factors) == pytest.approx(expected, rel=1e-14)


def test_checked_cash_factors_refuse_uncovered_or_stale_rates() -> None:
    days = _days(3, date(2026, 1, 5))
    with pytest.raises(tr.TotalReturnError, match="does not cover"):
        tr.checked_cash_growth_factors(days, {date(2026, 1, 6): 4.0})
    with pytest.raises(tr.TotalReturnError, match="stale"):
        tr.checked_cash_growth_factors(days, {date(2025, 12, 1): 4.0})


def test_cross_check_reports_the_worst_date_and_fails_on_missing_reference() -> None:
    days = _days(3)
    reference = {days[0]: 10.0, days[1]: 10.1, days[2]: 10.2}
    check = tr.adjclose_cross_check("X", "t", days, [1.0, 1.01, 1.0201], reference, 0.001)
    assert check.passed
    assert check.max_relative_discrepancy == pytest.approx(1.0201 / 1.02 - 1, rel=1e-9)
    assert check.worst_date == days[2]
    off = tr.adjclose_cross_check("X", "t", days, [1.0, 1.01, 1.03], reference, 0.001)
    assert not off.passed
    missing = tr.adjclose_cross_check("X", "t", days, [1.0, 1.0, 1.0],
                                      {days[0]: 1.0, days[2]: 1.0}, 0.001)
    assert not missing.passed and missing.missing_reference_dates == (days[1],)
