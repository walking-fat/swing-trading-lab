"""T3c benchmark scorecard: known-answer math, verdict rule, scheduling and email."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from swing_trading_assistant.scorecard import (
    BEHIND,
    ON_TRACK,
    STOP_OR_PIVOT,
    UNKNOWN,
    ScorecardFacts,
    SeriesMetrics,
    WindowScore,
    collect_scorecard_facts,
    due_scorecard_slot,
    exposure_matched,
    max_drawdown,
    render_scorecard_email,
    score_window,
    sharpe,
    sixty_forty,
    total_return,
    verdict,
)


def test_total_return_and_max_drawdown_known_answers() -> None:
    assert total_return([100, 110, 99, 121]) == pytest.approx(0.21)
    assert max_drawdown([100, 110, 99, 121]) == pytest.approx(0.1)
    assert max_drawdown([100, 120, 60, 130, 65]) == pytest.approx(0.5)
    assert total_return([100]) is None


def test_sharpe_known_answer_and_degenerate_cases() -> None:
    returns = [0.01, -0.01, 0.02, 0.0]
    mean = 0.005
    sd = math.sqrt(sum((r - mean) ** 2 for r in returns) / 3)
    assert sharpe(returns) == pytest.approx(mean / sd * math.sqrt(252))
    rf = [0.0001] * 4
    assert sharpe(returns, rf) == pytest.approx((mean - 0.0001) / sd * math.sqrt(252))
    assert sharpe([0.01, 0.01]) is None  # zero variance
    assert sharpe([0.01]) is None


def test_sixty_forty_rebalances_monthly() -> None:
    sessions = [date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 1), date(2026, 10, 2)]
    spy = [100.0, 110.0, 110.0, 121.0]
    bonds = [100.0, 100.0, 100.0, 100.0]
    path = sixty_forty(sessions, spy, bonds)
    assert path[1] == pytest.approx(1.06)
    # 10-01 close: no move, then rebalance to 60/40 of 1.06; 10-02 SPY +10%.
    assert path[3] == pytest.approx(1.06 * (1 + 0.6 * 0.1))


def test_exposure_matched_uses_prior_close_fraction_and_bil() -> None:
    path = exposure_matched([0.5, 0.0, 1.0], [100.0, 110.0, 121.0], [100.0, 100.0, 101.0])
    assert path[1] == pytest.approx(1 + 0.5 * 0.10)
    assert path[2] == pytest.approx(path[1] * 1.01)  # fully cash on day 2 prior close
    no_cash = exposure_matched([0.5, 0.5], [100.0, 110.0], None)
    assert no_cash[1] == pytest.approx(1.05)


def _series(total: float, dd: float) -> SeriesMetrics:
    return SeriesMetrics(total, dd, None)


def _window(paper: SeriesMetrics, spy: SeriesMetrics, blend: SeriesMetrics) -> WindowScore:
    empty = SeriesMetrics(None, None, None)
    return WindowScore("Since", date(2026, 9, 9), date(2027, 3, 10), {
        "Paper": paper, "SPY": spy, "QQQ": empty, "60/40": blend, "T-bill": empty,
        "ExpMatch": empty,
    })


def test_verdict_rule_before_and_at_six_month_checkpoint() -> None:
    lagging = _window(_series(0.02, 0.10), _series(0.05, 0.10), _series(0.03, 0.06))
    early, note = verdict(lagging, as_of=date(2026, 10, 30))
    assert early == BEHIND and "insufficient time" in note
    assert verdict(lagging, as_of=date(2027, 3, 10))[0] == STOP_OR_PIVOT
    safer = _window(_series(0.02, 0.04), _series(0.05, 0.10), _series(0.03, 0.06))
    assert verdict(safer, as_of=date(2027, 3, 10))[0] == BEHIND  # risk clearly lower
    leading = _window(_series(0.08, 0.10), _series(0.05, 0.10), _series(None, None))  # type: ignore[arg-type]
    assert verdict(leading, as_of=date(2026, 12, 11)) == (
        ON_TRACK, "3-month checkpoint reached; 6-month decision 2027-03-10 (vs SPY +5.0%)"
    )
    missing = _window(_series(None, None), _series(0.05, 0.1), _series(None, None))  # type: ignore[arg-type]
    assert verdict(missing, as_of=date(2027, 3, 10))[0] == UNKNOWN


def test_score_window_marks_missing_bonds_and_bil_unknown() -> None:
    sessions = [date(2026, 9, 9), date(2026, 9, 10), date(2026, 9, 11)]
    window, flags = score_window(
        "Since", sessions, [100.0, 101.0, None], [0.0, 50.0, 50.0],
        {"SPY": [10.0, 10.5, 10.4], "QQQ": [20.0, 20.0, 21.0]},
    )
    assert window.series["Paper"].total_return == pytest.approx(0.01)  # carried forward
    assert window.series["60/40"].total_return is None
    assert window.series["T-bill"].total_return is None
    assert window.series["ExpMatch"].total_return is not None
    assert any("BIL" in flag for flag in flags)


def test_scorecard_slot_first_trading_day_0800_pt_and_dedupe() -> None:
    # 2026-11-01 is a Sunday: first trading day is Monday 11-02, 08:00 PST = 16:00 UTC.
    assert due_scorecard_slot(datetime(2026, 11, 2, 15, 59, tzinfo=UTC)) is None
    slot = due_scorecard_slot(datetime(2026, 11, 2, 16, 0, tzinfo=UTC))
    assert slot is not None and slot.month == "2026-10"
    assert slot.dedupe_key == "scorecard:2026-10"
    assert due_scorecard_slot(datetime(2026, 11, 2, 16, 0, tzinfo=UTC) + timedelta(days=3)) is None
    january = due_scorecard_slot(datetime(2027, 1, 4, 16, 30, tzinfo=UTC))
    assert january is not None and january.month == "2026-12"  # 01-01 holiday, 01-02/03 weekend


def _runner(rows: dict[str, list[dict[str, Any]]]) -> Any:
    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        return rows["series"] if "market_sessions" in sql else rows["bars"]
    return run


def test_collect_and_render_email_is_at_most_twelve_lines() -> None:
    days = [date(2026, 9, 9), date(2026, 9, 10), date(2026, 9, 30), date(2026, 10, 1)]
    series = [{"session_date": d, "equity": e, "invested": i}
              for d, e, i in zip(days, [100000, 100500, 101000, 102000], [0, 20000, 40000, 40000],
                                 strict=True)]
    bars = []
    for symbol, closes in {"SPY": [600, 603, 606, 612], "QQQ": [500, 505, 505, 510],
                           "IEF": [95, 95, 95.5, 95.5], "BIL": [91.5, 91.51, 91.52, 91.53]}.items():
        bars += [{"symbol": symbol, "session_date": d, "close": c}
                 for d, c in zip(days, closes, strict=True)]
    facts = collect_scorecard_facts(_runner({"series": series, "bars": bars}),
                                    month_end=datetime(2026, 10, 2, tzinfo=UTC),
                                    generated_at=datetime(2026, 10, 2, tzinfo=UTC))
    since, mtd = facts.windows
    assert since.series["Paper"].total_return == pytest.approx(0.02)
    assert since.series["SPY"].total_return == pytest.approx(0.02)
    assert mtd.label == "MTD 2026-10"
    assert mtd.series["Paper"].total_return == pytest.approx(102000 / 101000 - 1)
    assert facts.verdict == BEHIND  # not strictly above SPY
    subject, body = render_scorecard_email(facts, month="2026-10")
    # Paper +2.0% vs QQQ +2.0%: level with the owner's bar.
    assert subject == "[Swing] Monthly scorecard Oct 2026: Paper level with QQQ"
    lines = body.splitlines()
    assert len(lines) <= 14
    assert lines[0] == "Paper lab, Sep 10 \u2013 Oct 1 (3 weeks, simulated money):"
    assert "This month: Paper +1.0%, QQQ +1.0%" in lines
    assert "Sharpe" not in body and "UNKNOWN" not in body
    assert "Verdict: LEVEL with QQQ. Too early to judge" in body


SEPTEMBER_PREVIEW = """\
Paper lab, Sep 10 \u2013 Sep 30 (3 weeks, simulated money):
  Paper       -0.7%
  QQQ         +3.3%   (the bar to beat)
  SPY          0.0%
  60/40       -1.1%   (60% SPY, 40% bonds)
  Cash        +0.2%   (T-bills)
  Same risk as Paper, in SPY: -0.1%
Biggest drop: Paper 1.1%, QQQ 1.6%
Trades closed: 8, won 2 (25%), average -0.68R (R = the planned loss per trade)
Exit rules: no difference yet (all 8 trades used the 10-day exit)
Verdict: BEHIND QQQ by 4.0 pts. Too early to judge; first checkpoint Dec 10, 2026.
Real account: not connected yet."""


def _september_facts(**extra: Any) -> ScorecardFacts:
    def m(total: float | None, dd: float | None = None) -> SeriesMetrics:
        return SeriesMetrics(total, dd, 1.23)

    series = {"Paper": m(-0.007, 0.011), "SPY": m(0.0, 0.012), "QQQ": m(0.033, 0.016),
              "60/40": m(-0.011, 0.013), "T-bill": m(0.002, 0.0), "ExpMatch": m(-0.001, 0.004)}
    windows = (WindowScore("Since 09-10", date(2026, 9, 9), date(2026, 9, 30), series),
               WindowScore("MTD 2026-09", date(2026, 9, 9), date(2026, 9, 30), series))
    trades = {"closed": 8, "won": 2, "average_r": "-0.6812", "paired": 8,
              "fixed_actual": 8, "conditional_actual": 0,
              "fixed_average_r": "-0.6812", "conditional_average_r": "-0.6812"}
    return ScorecardFacts(datetime(2026, 10, 1, 15, tzinfo=UTC), windows, BEHIND,
                          "insufficient time (vs SPY +0.0%)",
                          extra={"exit_comparison": "Exit A/B n=8", "closed_trades": trades,
                                 **extra})


def test_september_plain_english_preview() -> None:
    subject, body = render_scorecard_email(_september_facts(), month="2026-09")
    assert subject == "[Swing] Monthly scorecard Sep 2026: Paper behind QQQ by 4.0 pts"
    assert body == SEPTEMBER_PREVIEW
    assert len(body.splitlines()) <= 14


def test_plain_english_missing_values_and_exit_difference() -> None:
    facts = _september_facts()
    since = facts.windows[0]
    series = dict(since.series)
    series["QQQ"] = SeriesMetrics(None, None, None)
    series["T-bill"] = SeriesMetrics(None, None, None)
    trades = dict(facts.extra["closed_trades"])
    trades.update(conditional_actual=2, fixed_actual=6, conditional_average_r="-0.41")
    facts = ScorecardFacts(facts.as_of, (WindowScore(since.label, since.start, since.end,
                                                     series),),
                           UNKNOWN, "n/a", ("BIL bars missing",),
                           extra={"closed_trades": trades})
    subject, body = render_scorecard_email(facts, month="2026-09")
    assert subject.endswith("Paper vs QQQ not available yet")
    assert "  QQQ       not available yet   (the bar to beat)" in body
    assert "  Cash      not available yet   (T-bills)" in body
    assert "Biggest drop: Paper 1.1%, QQQ not available yet" in body
    assert ("Exit rules: 10-day exit -0.68R vs flexible exit (may hold past day 10) -0.41R "
            "per trade (6 used the 10-day exit, 2 the flexible exit; the other is replayed)"
            ) in body
    assert "Verdict: QQQ comparison not available yet." in body
    assert body.splitlines()[-1].startswith("Note: some market data was missing")
    assert "UNKNOWN" not in body
    _, empty = render_scorecard_email(
        ScorecardFacts(facts.as_of, (), UNKNOWN, "n/a"), month="2026-09")
    assert "Paper lab results: not available yet." in empty
    assert "Trades closed: not available yet" in empty
    assert "Exit rules: not available yet" in empty


def test_six_month_stop_or_pivot_wording() -> None:
    facts = _september_facts()
    late = tuple(WindowScore(w.label, w.start, date(2027, 3, 31), w.series)
                 for w in facts.windows)
    stop = ScorecardFacts(facts.as_of, late, STOP_OR_PIVOT, "x", extra=facts.extra)
    assert "Stop or change the strategy." in render_scorecard_email(stop, month="2027-03")[1]
