"""W-01a/W-01b scorecard: total-return benchmarks, labelled price-only series, the
hypothetical "Paper + cash yield" line, and the observed-Paper snapshot."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from swing_trading_assistant.owner_advice import is_trading_day
from swing_trading_assistant.scorecard import (
    BENCHMARK_SYMBOLS,
    HYPOTHETICAL_PREFIXES,
    MISSING_DATA_SENTENCE,
    PAPER_CASH_YIELD,
    PRICE_ONLY_KEYS,
    SeriesMetrics,
    collect_scorecard_facts,
    paper_plus_cash_yield,
    render_scorecard_email,
    score_window,
)
from swing_trading_assistant.total_return import total_return_closes

AS_OF = datetime(2026, 11, 2, 16, tzinfo=UTC)
FULL = [{"symbol": s, "requested_start": date(2021, 9, 29), "requested_end": date(2027, 1, 1)}
        for s in BENCHMARK_SYMBOLS]


def _days() -> list[date]:
    days, day = [], date(2026, 9, 8)
    while day <= date(2026, 10, 30):
        if is_trading_day(day):
            days.append(day)
        day += timedelta(days=1)
    return days


def _snapshot_inputs() -> tuple[list[date], list[dict[str, Any]], list[dict[str, Any]]]:
    """The fixture whose values were captured from main (318a419) before W-01a."""
    days = _days()
    n = len(days)
    equity: list[float | None] = [100000 + 137.0 * i - (900 if i % 7 == 3 else 0)
                                  for i in range(n)]
    equity[5] = None
    invested: list[float | None] = [0 if i == 0 else 20000 + 500 * (i % 11) for i in range(n)]
    invested[9] = None
    closes: dict[str, list[float | None]] = {
        "SPY": [600 + 1.3 * i - (4 if i % 5 == 2 else 0) for i in range(n)],
        "QQQ": [500 + 1.9 * i - (6 if i % 6 == 1 else 0) for i in range(n)],
        "IEF": [95 + 0.03 * i for i in range(n)],
        "BIL": [91.5 + (0.01 * (i % 20)) for i in range(n)],
    }
    closes["QQQ"][12] = None
    series = [{"session_date": a, "equity": e, "invested": v}
              for a, e, v in zip(days, equity, invested, strict=True)]
    bars = [{"symbol": s, "session_date": a, "close": c}
            for s, values in closes.items() for a, c in zip(days, values, strict=True)
            if c is not None]
    return days, series, bars


def _runner(series: list[dict[str, Any]], bars: list[dict[str, Any]], *,
            dividends: list[dict[str, Any]] | None = None,
            coverage: list[dict[str, Any]] | None = None,
            dividend_error: bool = False) -> Any:
    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        if "benchmark_dividend" in sql and dividend_error:
            raise RuntimeError("relation does not exist")
        if "benchmark_dividend_fetches" in sql:
            return FULL if coverage is None else coverage
        if "benchmark_dividends" in sql:
            return dividends or []
        if "market_sessions" in sql:
            return series
        if "daily_bars" in sql:
            return bars
        raise RuntimeError("not available")
    return run


# Captured on main (318a419, before W-01a) with scripts that only print reprs.
MAIN_SINCE = {
    "Paper": SeriesMetrics(0.041632962840908005, 0.007609150926461528, 3.4485844715153253),
    "SPY": SeriesMetrics(0.07999334774654909, 0.004490271079327979, 7.526420104317978),
    "QQQ": SeriesMetrics(0.1538616656583991, 0.008017207665232728, 9.024571551555892),
    "60/40": SeriesMetrics(0.052426280035551276, 0.002567886734727187, 8.109303547148343),
    "T-bill": SeriesMetrics(0.0018577204677083792, 0.0020721998036863365, 2.2232990413435227),
    "ExpMatch": SeriesMetrics(0.018411079809756314, 0.0014856340020104053, 7.507304978969355),
}
MAIN_MONTH = {
    "Paper": SeriesMetrics(0.02068655080632542, 0.007466337873806128, 2.927929445881231),
    "SPY": SeriesMetrics(0.04606958762886593, 0.00434922680412364, 7.400273422905885),
    "QQQ": SeriesMetrics(0.07880844645550544, 0.007675028079371038, 7.921144000736315),
    "60/40": SeriesMetrics(0.030456023343614858, 0.0024838553116320883, 8.038201253191877),
    "T-bill": SeriesMetrics(0.00021819768710473753, 0.0020721998036863365, 0.3420322186592443),
    "ExpMatch": SeriesMetrics(0.009896320395965885, 0.0014856340020107384, 7.178175501184323),
}
MAIN_BODY = (
    "Oct 2026: Paper +2.1%, QQQ +7.9%, Paper behind QQQ by 5.8 pts\n"
    "Since Sep 10 (7 weeks, simulated money): Paper +4.2%, QQQ +15.4%, Paper behind QQQ by "
    "11.2 pts\n"
    "Same risk as Paper, in SPY: +1.8%\n"
    "Lab status: no Shadow generation registered yet; next formal review 2026-12-10")
MAIN_FLAGS = ("QQQ bars incomplete in Since 09-10",
              "Paper equity missing on some sessions in Since 09-10")


def _facts(**kwargs: Any) -> Any:
    _, series, bars = _snapshot_inputs()
    source = kwargs.pop("source", "massive")
    return collect_scorecard_facts(_runner(series, bars, **kwargs), month_end=AS_OF,
                                   generated_at=AS_OF, dividend_source=source)


def test_without_distributions_everything_equals_main_byte_for_byte() -> None:
    facts = _facts()
    since, month = facts.windows
    for window, main in ((since, MAIN_SINCE), (month, MAIN_MONTH)):
        for key, metrics in main.items():
            assert window.series[key] == metrics, key  # exact float equality
            if key != "Paper":  # the labelled price-only copy is the legacy value too
                assert window.series[f"{key}_price_only"] == metrics, key
    assert facts.flags == MAIN_FLAGS
    body = render_scorecard_email(facts, month="2026-10")[1]
    # W-23 adds two labelled hypothetical lines; every other line is main's, byte for byte.
    assert "\n".join(line for line in body.splitlines()
                     if not line.startswith(HYPOTHETICAL_PREFIXES)) == MAIN_BODY
    assert facts.total_return_unknown == ()


def test_distributions_change_benchmarks_but_never_observed_paper() -> None:
    days = _days()
    dividends = [
        {"symbol": "SPY", "ex_date": days[10], "split_adjusted_cash_amount": "1.90"},
        {"symbol": "QQQ", "ex_date": days[25], "split_adjusted_cash_amount": "0.80"},
        {"symbol": "BIL", "ex_date": days[16], "split_adjusted_cash_amount": "0.33"},
        {"symbol": "BIL", "ex_date": days[37], "split_adjusted_cash_amount": "0.31"},
    ]
    facts = _facts(dividends=dividends)
    since, month = facts.windows
    # Observed Paper: total return and drawdown byte-identical to main; only its
    # Sharpe moves, because the risk-free rate is now BIL's total return (M-01).
    for window, main in ((since, MAIN_SINCE), (month, MAIN_MONTH)):
        assert window.series["Paper"].total_return == main["Paper"].total_return
        assert window.series["Paper"].max_drawdown == main["Paper"].max_drawdown
        for key in ("SPY", "QQQ", "60/40", "T-bill", "ExpMatch"):
            assert window.series[f"{key}_price_only"] == main[key], key
    assert since.series["SPY"].total_return > MAIN_SINCE["SPY"].total_return
    assert since.series["T-bill"].total_return > MAIN_SINCE["T-bill"].total_return
    # Known answer for SPY: closes with 1.90 reinvested at the ex-date close.
    spy_closes = [600 + 1.3 * i - (4 if i % 5 == 2 else 0) for i in range(len(days))]
    level = total_return_closes(days[1:], spy_closes[1:], {days[10]: 1.90})
    assert since.series["SPY"].total_return == pytest.approx(level[-1] / level[0] - 1, abs=1e-15)
    assert level[-1] / level[0] - 1 == pytest.approx(
        spy_closes[-1] / spy_closes[1] * (spy_closes[10] + 1.90) / spy_closes[10] - 1)
    assert facts.total_return_unknown == ()


def test_uncovered_dividends_make_total_return_unknown_visibly_never_price_only() -> None:
    coverage = [w for w in FULL if w["symbol"] != "QQQ"] + [
        {"symbol": "QQQ", "requested_start": date(2021, 9, 29),
         "requested_end": date(2026, 9, 25)}]
    facts = _facts(coverage=coverage)
    since, _ = facts.windows
    assert since.series["QQQ"] == SeriesMetrics(None, None, None)
    assert since.series["QQQ_price_only"] == MAIN_SINCE["QQQ"]
    assert "QQQ" in facts.total_return_unknown
    assert any(flag.startswith("QQQ dividends (massive) not covered through 2026-10-30")
               for flag in facts.flags)
    body = render_scorecard_email(facts, month="2026-10")[1]
    assert "QQQ not available yet" in body and MISSING_DATA_SENTENCE in body


def test_unconfigured_or_unreadable_source_is_unknown_and_flagged() -> None:
    unconfigured = _facts(source=None)
    assert set(unconfigured.total_return_unknown) == set(BENCHMARK_SYMBOLS)
    assert any("BENCHMARK_DIVIDEND_SOURCE not configured" in f for f in unconfigured.flags)
    since, _ = unconfigured.windows
    assert since.series["SPY"].total_return is None
    # Observed Paper is unchanged; its Sharpe uses rf = 0 (flagged), never price-only BIL.
    assert since.series["Paper"].total_return == MAIN_SINCE["Paper"].total_return
    assert since.series["Paper"].max_drawdown == MAIN_SINCE["Paper"].max_drawdown
    assert any(f.startswith("BIL total return UNKNOWN") for f in unconfigured.flags)
    unreadable = _facts(dividend_error=True)
    assert any(f.startswith("benchmark dividends unreadable") for f in unreadable.flags)
    assert unreadable.windows[0].series["QQQ"].total_return is None
    for facts in (unconfigured, unreadable):
        for key in PRICE_ONLY_KEYS:
            assert facts.windows[0].series[key] == MAIN_SINCE[key.removesuffix("_price_only")]


def test_paper_plus_cash_yield_is_a_separate_hypothetical_line() -> None:
    # Flat cash (nothing invested): the line compounds at the cash level's return.
    paper = [100000.0] * 5
    cash = [100.0 * 1.0002 ** i for i in range(5)]
    line = paper_plus_cash_yield(paper, [0.0] * 5, cash)
    assert line[-1] == pytest.approx(100000.0 * 1.0002 ** 4, rel=1e-12)
    assert paper == [100000.0] * 5  # observed values are never modified
    # Fully invested (or over-invested, clamped): no idle cash, no interest.
    assert paper_plus_cash_yield(paper, [1.0, 1.3, 1.0, 1.0, 1.0], cash) == paper
    sessions = [date(2026, 9, 9) + timedelta(days=i) for i in range(5)]
    window, _ = score_window("Since", sessions, paper, [0.0] * 5,
                             {"SPY": cash, "QQQ": cash, "IEF": cash, "BIL": cash})
    assert window.series["Paper"].total_return == 0.0
    assert window.series[PAPER_CASH_YIELD].total_return == pytest.approx(1.0002 ** 4 - 1)
    # Without a cash level the hypothetical line is UNKNOWN, never observed Paper.
    no_bil, _ = score_window("Since", sessions, paper, [0.0] * 5, {"SPY": cash, "QQQ": cash})
    assert no_bil.series[PAPER_CASH_YIELD] == SeriesMetrics(None, None, None)


def test_paper_plus_cash_yield_is_mailed_only_as_the_labelled_hypothetical_line() -> None:
    # W-23 (owner 2026-11-11): the W-01b series is mailed as its own labelled line.
    facts = _facts()
    month = facts.windows[1].series[PAPER_CASH_YIELD].total_return
    since = facts.windows[0].series[PAPER_CASH_YIELD].total_return
    assert month is not None and since is not None
    body = render_scorecard_email(facts, month="2026-10")[1]
    assert body.splitlines()[3] == (
        f"If idle cash had earned T-bills: Paper {month * 100:+.1f}% this month, "
        f"{since * 100:+.1f}% since start (hypothetical).")
    assert "cash yield" not in body and "price-only" not in body
