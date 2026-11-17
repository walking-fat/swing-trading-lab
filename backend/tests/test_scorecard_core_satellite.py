"""W-23: the two labelled hypothetical scorecard lines.

Line A renders the W-01b "Paper + cash yield" series; line B re-runs the Paper
sleeve's fills through the W-06 core+satellite reconstruction. Both are "not
available yet" when any input is missing and never feed the observed outputs."""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from test_scorecard import (
    SEPTEMBER_SERIES,
    _m,
    _reading,
    _september_facts,
    _trades,
)

from swing_trading_assistant.owner_advice import is_trading_day
from swing_trading_assistant.scorecard import (
    CHECKPOINT_3M,
    CHECKPOINT_6M,
    HYPOTHETICAL_PREFIXES,
    MAX_BODY_LINES,
    MISSING_DATA_SENTENCE,
    PAPER_CASH_YIELD,
    SeriesGap,
    WindowScore,
    collect_scorecard_facts,
    render_scorecard_email,
)
from swing_trading_assistant.scorecard_core_satellite import (
    CASH_FACTOR_SOURCE,
    SLEEVE_FILLS_SQL,
    SLEEVE_MARKS_SQL,
    CoreSatelliteLine,
)
from swing_trading_assistant.strategy.core_satellite import (
    AVAILABLE,
    UNAVAILABLE,
    CoreSatelliteInputs,
    EventKind,
    FillSide,
    SleeveFill,
    qqq_comparator_curve,
    reconstruct_core_satellite,
)

CASH_NA = "If idle cash had earned T-bills: not available yet"
CORE_NA = "If the money not in trades had been held in QQQ: not available yet"
AS_OF = datetime(2026, 11, 2, 16, tzinfo=UTC)
FULL = [{"symbol": s, "requested_start": date(2021, 9, 29), "requested_end": date(2027, 1, 1)}
        for s in ("SPY", "QQQ", "IEF", "AGG", "BIL")]


# ---------------------------------------------------------------------------
# Line A: "If idle cash had earned T-bills" (W-01b series)


def _facts_with_cash_yield(month: float | None, since: float | None) -> Any:
    since_window = WindowScore("Since 09-10", date(2026, 9, 9), date(2026, 10, 30),
                               dict(SEPTEMBER_SERIES, **{PAPER_CASH_YIELD: _m(since)}),
                               excess_drawdown_vs_qqq=0.005)
    month_window = WindowScore("MTD 2026-10", date(2026, 9, 30), date(2026, 10, 30),
                               dict(SEPTEMBER_SERIES, **{PAPER_CASH_YIELD: _m(month)}),
                               excess_drawdown_vs_qqq=0.005)
    return _september_facts(since=since_window, month=month_window)


def test_line_a_renders_the_known_cash_yield_series_exactly() -> None:
    _, body = render_scorecard_email(_facts_with_cash_yield(0.011, 0.023), month="2026-10")
    assert body.splitlines()[3] == ("If idle cash had earned T-bills: Paper +1.1% this month, "
                                    "+2.3% since start (hypothetical).")
    _, body = render_scorecard_email(_facts_with_cash_yield(-0.0004, 0.0), month="2026-10")
    assert body.splitlines()[3] == ("If idle cash had earned T-bills: Paper 0.0% this month, "
                                    "0.0% since start (hypothetical).")


def test_line_a_is_not_available_when_either_window_is_unknown() -> None:
    for month, since in ((None, 0.023), (0.011, None), (None, None)):
        _, body = render_scorecard_email(_facts_with_cash_yield(month, since), month="2026-10")
        assert body.splitlines()[3] == CASH_NA


# ---------------------------------------------------------------------------
# Line B rendering from a known CoreSatelliteLine


def test_line_b_renders_the_known_values_exactly() -> None:
    line = CoreSatelliteLine(AVAILABLE, since_start=0.012, month=-0.059,
                             qqq_since_start=0.02, qqq_month=-0.067)
    facts = dataclasses.replace(_september_facts(), core_satellite=line)
    _, body = render_scorecard_email(facts, month="2026-10")
    assert body.splitlines()[4] == (
        "If the money not in trades had been held in QQQ: -5.9% this month (QQQ alone -6.7%), "
        "+1.2% since start (QQQ alone +2.0%) (hypothetical, after 0.10% trading costs).")
    for missing in (None, CoreSatelliteLine.unavailable("2026-10-15 QQQ_LEVEL"),
                    dataclasses.replace(line, qqq_month=None)):
        facts = dataclasses.replace(_september_facts(), core_satellite=missing)
        assert render_scorecard_email(facts, month="2026-10")[1].splitlines()[4] == CORE_NA


# ---------------------------------------------------------------------------
# Line B from the collection: three trades, one open at month end


def _days() -> list[date]:
    days, day = [], date(2026, 9, 9)
    while day <= date(2026, 10, 30):
        if is_trading_day(day):
            days.append(day)
        day += timedelta(days=1)
    return days


DAYS = _days()
SEPTEMBER_END = max(day for day in DAYS if day.month == 9)
N = len(DAYS)
CLOSES: dict[str, list[float]] = {
    "SPY": [600 + 1.3 * i - (4 if i % 5 == 2 else 0) for i in range(N)],
    "QQQ": [500 + 1.9 * i - (6 if i % 6 == 1 else 0) for i in range(N)],
    "IEF": [95 + 0.03 * i for i in range(N)],
    "BIL": [91.5 + 0.004 * i for i in range(N)],
    "AAA": [50 + 0.4 * i for i in range(N)],
    "BBB": [30 - 0.05 * i for i in range(N)],
    "CCC": [80 + 0.7 * (i % 9) for i in range(N)],
}
EQUITY = [100000 + 120.0 * i for i in range(N)]
INVESTED = [0.0] + [25000 + 300.0 * (i % 7) for i in range(1, N)]
OPEN_ENTRY = 30  # CCC entry index (October), still open on the last session
# (plan, symbol, purpose, maximum entry, quantity, price, session index)
TRADES: list[tuple[str, str, str, str | None, str, str, int]] = [
    ("plan-a", "AAA", "ENTRY", "51.20", "200", "50.90", 2),
    ("plan-a", "AAA", "EXIT_SUBMIT_MARKET_SELL", None, "200", "52.35", 6),
    ("plan-b", "BBB", "ENTRY", "30.10", "300", "29.80", 4),
    ("plan-b", "BBB", "ENSURE_PROTECTIVE_STOP", None, "150", "28.95", 24),
    ("plan-b", "BBB", "EXIT_SUBMIT_STOP_SELL", None, "150", "28.70", 26),
    ("plan-c", "CCC", "ENTRY", "82.00", "150", "81.40", OPEN_ENTRY),
]


def _fill_rows(trades: list[tuple[str, str, str, str | None, str, str, int]] = TRADES,
               ) -> list[dict[str, Any]]:
    return [{"plan_id": plan, "symbol": symbol, "purpose": purpose,
             "maximum_entry": None if limit is None else Decimal(limit),
             "quantity": Decimal(quantity), "price": Decimal(price),
             "executed_at": datetime.combine(DAYS[index], datetime.min.time(), UTC)
             + timedelta(hours=15),
             "fill_session": DAYS[index]}
            for plan, symbol, purpose, limit, quantity, price, index in trades]


def _runner(closes: dict[str, list[float | None]] | None = None,
            fills: list[dict[str, Any]] | None = None, *, equity: list[float | None] | None = None,
            fills_error: bool = False) -> Any:
    closes = closes if closes is not None else dict(CLOSES)
    equity = equity if equity is not None else list(EQUITY)
    fills = _fill_rows() if fills is None else fills
    series = [{"session_date": d, "equity": e, "invested": v}
              for d, e, v in zip(DAYS, equity, INVESTED, strict=True)]
    bars = [{"symbol": s, "session_date": d, "close": c}
            for s in ("SPY", "QQQ", "IEF", "BIL")
            for d, c in zip(DAYS, closes[s], strict=True) if c is not None]
    traded = {row["symbol"] for row in fills}
    marks = [{"symbol": s, "session_date": d, "close": c}
             for s in sorted(traded) for d, c in zip(DAYS, closes[s], strict=True)
             if c is not None]

    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        if sql == SLEEVE_FILLS_SQL:
            if fills_error:
                raise RuntimeError("relation does not exist")
            return fills
        if sql == SLEEVE_MARKS_SQL:
            return marks
        if "benchmark_dividend_fetches" in sql:
            return FULL
        if "benchmark_dividends" in sql:
            return []
        if "market_sessions" in sql:
            return series
        if "daily_bars" in sql:
            return bars
        raise RuntimeError("not available")
    return run


def _collect(run: Any) -> Any:
    return collect_scorecard_facts(run, month_end=AS_OF, generated_at=AS_OF,
                                   dividend_source="massive")


def _direct_inputs() -> CoreSatelliteInputs:
    """The same inputs built by hand, independently of the scorecard reader."""
    def level(value: float) -> Decimal:
        return Decimal(repr(float(value)))
    fills = []
    for plan, _, purpose, limit, quantity, price, index in TRADES:
        if purpose == "ENTRY":
            assert limit is not None
            fills.append(SleeveFill(DAYS[index], plan, FillSide.BUY, Decimal(quantity),
                                    Decimal(price), Decimal(limit)))
        else:
            fills.append(SleeveFill(DAYS[index], plan, FillSide.SELL, Decimal(quantity),
                                    Decimal(price)))
    symbols = {"plan-a": "AAA", "plan-b": "BBB", "plan-c": "CCC"}
    return CoreSatelliteInputs(
        calendar=tuple(DAYS),
        qqq_levels={d: level(c) for d, c in zip(DAYS, CLOSES["QQQ"], strict=True)},
        cash_factors={DAYS[i]: level(CLOSES["BIL"][i]) / level(CLOSES["BIL"][i - 1])
                      for i in range(1, N)},
        fills=tuple(fills),
        marks={d: {plan: Decimal(str(CLOSES[symbol][i])) for plan, symbol in symbols.items()}
               for i, d in enumerate(DAYS)},
        initial_equity=level(EQUITY[0]),
    )


def test_line_b_equals_a_direct_reconstruction_on_the_same_inputs() -> None:
    facts = _collect(_runner())
    line = facts.core_satellite
    assert line is not None and line.status == AVAILABLE, line
    inputs = _direct_inputs()
    result = reconstruct_core_satellite(inputs)
    assert result.status == AVAILABLE
    curve = result.curve()
    start, end = DAYS[0], DAYS[-1]
    assert (line.start, line.month_start, line.end) == (start, SEPTEMBER_END, end)
    assert line.since_start == float(curve[end] / curve[start]) - 1
    assert line.month == float(curve[end] / curve[SEPTEMBER_END]) - 1
    comparator = qqq_comparator_curve(inputs.calendar, inputs.qqq_levels, inputs.initial_equity)
    assert line.qqq_since_start == float(comparator.curve[end] / comparator.curve[start]) - 1
    assert line.qqq_month == float(comparator.curve[end] / comparator.curve[SEPTEMBER_END]) - 1
    assert line.initial_equity == inputs.initial_equity
    assert line.fills == 6 and line.costs_usd == result.costs()
    assert line.funding_shortfalls == 0 and line.cash_factor_source == CASH_FACTOR_SOURCE
    # Three round trips through the sleeve; the CCC position is still open at month end.
    assert [e.kind for e in result.events].count(EventKind.SLEEVE_BUY) == 3
    assert [e.kind for e in result.events].count(EventKind.SLEEVE_SELL) == 3
    assert result.marks[-1].sleeve_value == Decimal("150") * Decimal(str(CLOSES["CCC"][-1]))
    # The QQQ comparator's month figure is the mailed QQQ month figure.
    assert line.qqq_month == pytest.approx(facts.performance.month["QQQ"].total_return,
                                           rel=1e-12)
    data = line.as_data()
    assert data["hypothetical"] is True and data["status"] == AVAILABLE
    assert data["cash_factor_source"] == CASH_FACTOR_SOURCE


FIXTURE_LINES = [
    "Oct 2026: Paper +2.6%, QQQ +6.8%, Paper behind QQQ by 4.2 pts",
    "Since Sep 10 (7 weeks, simulated money): Paper +4.4%, QQQ +12.9%, Paper behind QQQ by "
    "8.5 pts",
    "Same risk as Paper, in SPY: +1.9%",
    "If idle cash had earned T-bills: Paper +2.7% this month, +4.6% since start "
    "(hypothetical).",
    "If the money not in trades had been held in QQQ: +6.0% this month (QQQ alone +6.8%), "
    "+11.5% since start (QQQ alone +12.9%) (hypothetical, after 0.10% trading costs).",
    "Lab status: no Shadow generation registered yet; next formal review 2026-12-10",
]


def test_fixture_mail_with_both_lines_is_within_the_budget() -> None:
    subject, body = render_scorecard_email(_collect(_runner()), month="2026-10")
    assert subject == "[Swing] Monthly scorecard Oct 2026: Paper behind QQQ by 8.5 pts"
    assert body.splitlines() == FIXTURE_LINES
    assert len(body.splitlines()) <= MAX_BODY_LINES


def _without(index: int, symbol: str) -> dict[str, list[float | None]]:
    closes: dict[str, list[float | None]] = {k: list(v) for k, v in CLOSES.items()}
    closes[symbol][index] = None
    return closes


@pytest.mark.parametrize(("case", "reason"), [
    ("no_limit", "entry fill of plan plan-c without a plan maximum entry"),
    ("missing_mark", f"{DAYS[OPEN_ENTRY + 2].isoformat()} MARK:plan-c"),
    ("qqq_gap", f"{DAYS[20].isoformat()} QQQ_LEVEL"),
    ("bil_gap", f"{DAYS[20].isoformat()} CASH_FACTOR"),
    ("fills_unreadable", "sleeve fills unreadable (RuntimeError)"),
    ("no_base_equity", "Paper equity missing at the base session"),
    ("oversold", "reconstruction refused the inputs: Sell of plan-a exceeds the Shadow position."),
    ("off_calendar", "fill of plan plan-a on 2026-09-12 is off the calendar"),
])
def test_any_missing_input_makes_line_b_not_available_never_partial(case: str,
                                                                      reason: str) -> None:
    closes: dict[str, list[float | None]] = {k: list(v) for k, v in CLOSES.items()}
    fills = _fill_rows()
    kwargs: dict[str, Any] = {}
    if case == "no_limit":
        fills[-1]["maximum_entry"] = None
    elif case == "missing_mark":
        closes = _without(OPEN_ENTRY + 2, "CCC")
    elif case == "qqq_gap":
        closes = _without(20, "QQQ")
    elif case == "bil_gap":
        closes = _without(20, "BIL")
    elif case == "fills_unreadable":
        kwargs["fills_error"] = True
    elif case == "no_base_equity":
        kwargs["equity"] = [None] + EQUITY[1:]
    elif case == "oversold":
        fills[1]["quantity"] = Decimal("250")
    elif case == "off_calendar":
        fills[0]["fill_session"] = date(2026, 9, 12)  # a Saturday
    facts = _collect(_runner(closes, fills, **kwargs))
    line = facts.core_satellite
    assert line is not None and line.status == UNAVAILABLE
    assert reason in line.reasons, line.reasons
    assert (line.since_start, line.month, line.qqq_since_start, line.qqq_month) == (
        None, None, None, None)
    _, body = render_scorecard_email(facts, month="2026-10")
    assert CORE_NA in body.splitlines()
    # The hypothetical line never feeds the observed outputs: identical to the same
    # data with no sleeve fills at all.
    plain = _collect(_runner(closes, [], **{k: v for k, v in kwargs.items()
                                           if k != "fills_error"}))
    assert facts.performance == plain.performance
    assert facts.safety_flags == plain.safety_flags
    assert facts.eligibility == plain.eligibility
    assert facts.windows == plain.windows and facts.flags == plain.flags


def test_fills_after_the_last_session_belong_to_a_later_report() -> None:
    fills = _fill_rows()
    late = dict(fills[-1], plan_id="plan-late", fill_session=date(2026, 11, 2))
    line = _collect(_runner(fills=[*fills, late])).core_satellite
    assert line is not None and line.status == AVAILABLE and line.fills == 6


@pytest.mark.parametrize("target", ["reconstruct_core_satellite", "qqq_comparator_curve",
                                    "build_inputs"])
def test_unexpected_error_in_line_b_still_renders_the_mail(
        target: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    # Another test's logging setup may disable existing loggers; keep this one live.
    from swing_trading_assistant import scorecard_core_satellite

    expected_subject, expected_body = render_scorecard_email(_collect(_runner()), month="2026-10")

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("injected")

    monkeypatch.setattr(scorecard_core_satellite, target, boom)
    monkeypatch.setattr(scorecard_core_satellite._LOGGER, "disabled", False)
    with caplog.at_level("ERROR", logger=scorecard_core_satellite.__name__):
        facts = _collect(_runner())
    line = facts.core_satellite
    assert line is not None and line.status == UNAVAILABLE
    assert line.reasons == ("calculation failed: RuntimeError",)
    assert any(record.exc_info and record.exc_info[0] is RuntimeError
               for record in caplog.records)
    subject, body = render_scorecard_email(facts, month="2026-10")
    assert subject == expected_subject
    expected = [CORE_NA if line.startswith(HYPOTHETICAL_PREFIXES[1]) else line
                for line in expected_body.splitlines()]
    assert body.splitlines() == expected
    assert CORE_NA in body.splitlines() and expected != expected_body.splitlines()


def test_hypothetical_line_does_not_change_any_observed_output() -> None:
    with_fills = _collect(_runner())
    without = _collect(_runner(fills=[]))
    assert with_fills.core_satellite != without.core_satellite
    assert with_fills.performance == without.performance
    assert with_fills.safety_flags == without.safety_flags
    assert with_fills.eligibility == without.eligibility
    assert with_fills.windows == without.windows
    assert with_fills.flags == without.flags
    a = render_scorecard_email(with_fills, month="2026-10")
    b = render_scorecard_email(without, month="2026-10")
    assert a[0] == b[0]
    strip = [line for line in a[1].splitlines() if not line.startswith(HYPOTHETICAL_PREFIXES)]
    assert strip == [line for line in b[1].splitlines()
                     if not line.startswith(HYPOTHETICAL_PREFIXES)]


# ---------------------------------------------------------------------------
# Line budget


def test_worst_case_mail_stays_within_fourteen_lines() -> None:
    gaps = (SeriesGap("SPY", 1, (date(2026, 9, 30),), terminal=True),)
    series = dict(SEPTEMBER_SERIES, Paper=_m(-0.12, 0.13), SPY=_m(None), ExpMatch=_m(None),
                  **{PAPER_CASH_YIELD: _m(-0.11)})
    since = WindowScore("Since 09-10", date(2026, 9, 9), date(2027, 3, 10), series, gaps,
                        excess_drawdown_vs_qqq=0.11)
    readings = (_reading(CHECKPOINT_3M, -0.05, 0.01), _reading(CHECKPOINT_6M, -0.08, 0.02))
    facts = _september_facts(since=since, readings=readings, trades=_trades(160, "-0.2"))
    line = CoreSatelliteLine(AVAILABLE, since_start=0.01, month=0.0, qqq_since_start=0.02,
                             qqq_month=0.01)
    facts = dataclasses.replace(facts, core_satellite=line)
    assert all(flag.triggered for flag in facts.safety_flags.all())
    _, body = render_scorecard_email(facts, month="2027-03")
    lines = body.splitlines()
    # 3 result lines + 2 hypothetical + 4 stop rules + status + missing-data sentence.
    assert len(lines) == 11 and len(lines) <= MAX_BODY_LINES
    assert lines[-1] == MISSING_DATA_SENTENCE
    assert sum(line.startswith(HYPOTHETICAL_PREFIXES) for line in lines) == 2
