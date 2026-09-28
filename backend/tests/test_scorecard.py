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
    assert subject == "[swing] Monthly scorecard 2026-10: BEHIND"
    assert len(body.splitlines()) <= 12
    assert "EXCLUDED" in body and "Paper" in body.splitlines()[1]
