"""T3c benchmark scorecard: known-answer math, data gaps (W-01c), the three outputs
(W-01d: performance, safety flags, eligibility), the costs data block (W-01f),
scheduling and the owner email."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any

import pytest

from swing_trading_assistant.model_usage import MODEL_USAGE_BY_MODEL_SQL, RESERVED, ModelPrice
from swing_trading_assistant.scorecard import (
    BENCHMARK_SYMBOLS,
    CAPITAL_ELIGIBILITY_UNKNOWN,
    CHECKPOINTS,
    HYPOTHETICAL_PREFIXES,
    MISSING_DATA_SENTENCE,
    PAPER_ELIGIBILITY_UNREGISTERED,
    UNKNOWN,
    CheckpointReading,
    CostInputs,
    Costs,
    Eligibility,
    Performance,
    SafetyFlags,
    ScorecardFacts,
    SeriesGap,
    SeriesMetrics,
    WindowScore,
    collect_scorecard_facts,
    daily_returns,
    due_scorecard_slot,
    excess_drawdown,
    exposure_matched,
    last_session_on_or_before,
    max_drawdown,
    performance_from_windows,
    render_scorecard_email,
    safety_flags,
    score_window,
    sharpe,
    six_months_before,
    sixty_forty,
    total_return,
)
from swing_trading_assistant.scorecard_core_satellite import SLEEVE_FILLS_SQL, SLEEVE_MARKS_SQL

# ---------------------------------------------------------------------------
# Pure math


def test_total_return_and_max_drawdown_known_answers() -> None:
    assert total_return([100, 110, 99, 121]) == pytest.approx(0.21)
    assert max_drawdown([100, 110, 99, 121]) == pytest.approx(0.1)
    assert max_drawdown([100, 120, 60, 130, 65]) == pytest.approx(0.5)
    assert total_return([100]) is None


def test_excess_drawdown_is_same_session_not_max_vs_max() -> None:
    # Paper 10% off its high while QQQ sits at a new high: 10 pp excess on that day.
    assert excess_drawdown([100, 110, 99], [100, 101, 102]) == pytest.approx(0.10)
    # Both drop together: no excess even though both have a 10% max drawdown.
    assert excess_drawdown([100, 90, 95], [100, 90, 95]) == pytest.approx(0.0)
    assert excess_drawdown([100], [100]) is None
    assert excess_drawdown([100, 90], [100]) is None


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


def test_six_months_before_handles_year_wrap_and_short_months() -> None:
    assert six_months_before(date(2026, 12, 10)) == date(2026, 6, 10)
    assert six_months_before(date(2027, 3, 10)) == date(2026, 9, 10)
    assert six_months_before(date(2027, 8, 31)) == date(2027, 2, 28)


# ---------------------------------------------------------------------------
# Data gaps (W-01c)

SESSIONS = [date(2026, 9, 9), date(2026, 9, 10), date(2026, 9, 11), date(2026, 9, 14)]
CLEAN = {
    "equity": [100.0, 101.0, 100.0, 103.0],
    "invested": [0.0, 50.0, 50.0, 60.0],
    "closes": {"SPY": [10.0, 10.5, 10.4, 10.6], "QQQ": [20.0, 20.0, 21.0, 21.5],
               "IEF": [95.0, 95.0, 95.5, 95.5], "BIL": [91.5, 91.51, 91.52, 91.53]},
}


def _clean_window(**overrides: Any) -> tuple[WindowScore, tuple[str, ...]]:
    inputs: dict[str, Any] = {k: v for k, v in CLEAN.items()}
    inputs["closes"] = dict(CLEAN["closes"])
    for key, value in overrides.items():
        if key in inputs["closes"]:
            inputs["closes"][key] = value
        else:
            inputs[key] = value
    return score_window("Since", SESSIONS, inputs["equity"], inputs["invested"],
                        inputs["closes"])


def _reference(path: Sequence[float], bil: Sequence[float]) -> SeriesMetrics:
    return SeriesMetrics(total_return(path), max_drawdown(path),
                         sharpe(daily_returns(path), daily_returns(bil)))


def test_no_gap_window_records_nothing_and_metrics_are_unchanged() -> None:
    window, flags = _clean_window()
    assert window.gaps == ()
    assert flags == ()
    bil = CLEAN["closes"]["BIL"]
    assert window.series["Paper"] == _reference(CLEAN["equity"], bil)
    assert window.series["QQQ"] == _reference(CLEAN["closes"]["QQQ"], bil)
    assert window.series["Paper"].total_return == pytest.approx(0.03)
    # 09-11: Paper 100 off its 101 high while QQQ sits at a new high.
    assert window.excess_drawdown_vs_qqq == pytest.approx(1 - 100 / 101)


def test_interior_gap_is_carried_for_display_and_flagged_with_dates() -> None:
    window, _ = _clean_window(QQQ=[20.0, None, None, 21.5], equity=[100.0, 101.0, None, 103.0])
    assert window.gaps == (
        SeriesGap("Paper", 1, (date(2026, 9, 11),), terminal=False),
        SeriesGap("QQQ", 2, (date(2026, 9, 10), date(2026, 9, 11)), terminal=False),
    )
    # Carried values: Paper 100, 101, 101, 103; QQQ 20, 20, 20, 21.5.
    assert window.series["Paper"].total_return == pytest.approx(0.03)
    assert window.series["Paper"].max_drawdown == pytest.approx(0.0)
    assert window.series["QQQ"].total_return == pytest.approx(0.075)
    assert window.series["ExpMatch"].total_return is not None


def test_terminal_gap_makes_the_series_and_its_dependents_unknown() -> None:
    window, _ = _clean_window(SPY=[10.0, 10.5, 10.4, None])
    (gap,) = window.gaps
    assert gap == SeriesGap("SPY", 1, (date(2026, 9, 14),), terminal=True)
    assert window.series["SPY"] == SeriesMetrics(None, None, None)
    assert window.series["60/40"] == SeriesMetrics(None, None, None)  # needs SPY
    assert window.series["ExpMatch"] == SeriesMetrics(None, None, None)  # needs SPY
    assert window.series["Paper"].total_return == pytest.approx(0.03)  # unaffected
    paper_stale, _ = _clean_window(equity=[100.0, 101.0, 100.0, None])
    assert paper_stale.series["Paper"] == SeriesMetrics(None, None, None)
    assert paper_stale.excess_drawdown_vs_qqq is None
    assert paper_stale.gaps[0].terminal is True


def test_missing_invested_value_is_a_recorded_gap_not_weight_zero() -> None:
    clean, _ = _clean_window()
    # Interior: 09-11 has equity but no invested value; weight carried from 09-10.
    carried, _ = _clean_window(invested=[0.0, 50.0, None, 60.0])
    assert carried.gaps == (SeriesGap("invested", 1, (date(2026, 9, 11),), terminal=False),)
    same_weight, _ = _clean_window(invested=[0.0, 50.0, 50.0 * 100.0 / 101.0, 60.0])
    assert carried.series["ExpMatch"] == same_weight.series["ExpMatch"]
    assert carried.series["ExpMatch"] != clean.series["ExpMatch"]
    # Terminal: ExpMatch UNKNOWN; Paper itself is unaffected.
    stale, _ = _clean_window(invested=[0.0, 50.0, 50.0, None])
    assert stale.gaps == (SeriesGap("invested", 1, (date(2026, 9, 14),), terminal=True),)
    assert stale.series["ExpMatch"] == SeriesMetrics(None, None, None)
    assert stale.series["Paper"] == clean.series["Paper"]
    # Equity and invested both missing on a day: that is a Paper gap only.
    both, _ = _clean_window(equity=[100.0, 101.0, None, 103.0], invested=[0.0, 50.0, None, 60.0])
    assert [gap.symbol for gap in both.gaps] == ["Paper"]


def test_score_window_marks_missing_bonds_and_bil_unknown() -> None:
    sessions = [date(2026, 9, 9), date(2026, 9, 10), date(2026, 9, 11)]
    window, flags = score_window(
        "Since", sessions, [100.0, None, 101.0], [0.0, 50.0, 50.0],
        {"SPY": [10.0, 10.5, 10.4], "QQQ": [20.0, 20.0, 21.0]},
    )
    assert window.series["Paper"].total_return == pytest.approx(0.01)  # interior carried
    assert window.series["60/40"].total_return is None
    assert window.series["T-bill"].total_return is None
    assert window.series["ExpMatch"].total_return is not None
    assert any("BIL" in flag for flag in flags)


# ---------------------------------------------------------------------------
# Scheduling


def test_scorecard_slot_first_trading_day_0800_pt_and_dedupe() -> None:
    # 2026-11-01 is a Sunday: first trading day is Monday 11-02, 08:00 PST = 16:00 UTC.
    assert due_scorecard_slot(datetime(2026, 11, 2, 15, 59, tzinfo=UTC)) is None
    slot = due_scorecard_slot(datetime(2026, 11, 2, 16, 0, tzinfo=UTC))
    assert slot is not None and slot.month == "2026-10"
    assert slot.dedupe_key == "scorecard:2026-10"
    assert due_scorecard_slot(datetime(2026, 11, 2, 16, 0, tzinfo=UTC) + timedelta(days=3)) is None
    january = due_scorecard_slot(datetime(2027, 1, 4, 16, 30, tzinfo=UTC))
    assert january is not None and january.month == "2026-12"  # 01-01 holiday, 01-02/03 weekend


# ---------------------------------------------------------------------------
# Output 1: performance


def _m(total: float | None, dd: float | None = None, sr: float | None = 1.23) -> SeriesMetrics:
    return SeriesMetrics(total, dd, sr)


SEPTEMBER_SERIES = {"Paper": _m(-0.007, 0.011), "SPY": _m(0.0, 0.012), "QQQ": _m(0.033, 0.016),
                    "60/40": _m(-0.011, 0.013), "T-bill": _m(0.002, 0.0),
                    "ExpMatch": _m(-0.001, 0.004)}


def test_performance_reports_both_windows_and_points_gap_without_verdict() -> None:
    month = dict(SEPTEMBER_SERIES, Paper=_m(0.021), QQQ=_m(0.01))
    windows = (WindowScore("Since 09-10", date(2026, 9, 9), date(2026, 10, 30), SEPTEMBER_SERIES),
               WindowScore("MTD 2026-10", date(2026, 9, 30), date(2026, 10, 30), month))
    performance = performance_from_windows(windows)
    assert performance.since_start is SEPTEMBER_SERIES and performance.month is month
    assert performance.since_start_vs_qqq_pp == -4.0
    assert performance.month_vs_qqq_pp == 1.1
    assert performance.since_start["Paper"].sharpe == 1.23  # Sharpe kept in the facts
    assert not any(hasattr(performance, name) for name in ("verdict", "code"))
    missing = performance_from_windows(
        (WindowScore("Since", None, None, dict(SEPTEMBER_SERIES, QQQ=_m(None))),))
    assert missing.since_start_vs_qqq_pp is None and missing.month is missing.since_start
    assert performance_from_windows(()) == Performance.empty()


# ---------------------------------------------------------------------------
# Output 2: safety flags


def _reading(checkpoint: date, paper: float | None, qqq: float | None) -> CheckpointReading:
    return CheckpointReading(checkpoint, date(2026, 9, 9), checkpoint, paper, qqq)


def _since(paper_dd: float = 0.011, qqq_dd: float = 0.016,
           excess: float | None = 0.005) -> WindowScore:
    series = dict(SEPTEMBER_SERIES, Paper=_m(-0.007, paper_dd), QQQ=_m(0.033, qqq_dd))
    return WindowScore("Since 09-10", date(2026, 9, 9), date(2026, 9, 30), series,
                       excess_drawdown_vs_qqq=excess)


def _trades(closed: int, average_r: str | None) -> dict[str, Any]:
    return {"closed": closed, "won": 0, "average_r": average_r, "paired": 0,
            "fixed_actual": 0, "conditional_actual": 0,
            "fixed_average_r": None, "conditional_average_r": None}


def test_safety_flags_are_unknown_when_inputs_are_missing_never_false() -> None:
    flags = safety_flags(None, (), None)
    assert flags == SafetyFlags.unknown()
    statuses = {flag.name: flag.status for flag in flags.all()}
    assert statuses == {
        "behind_qqq_two_checkpoints": "FALSE",  # no checkpoint reached: not a missing input
        "average_r_below_floor": UNKNOWN,
        "no_edge_after_many_trades": UNKNOWN,
        "drawdown_excess_vs_qqq": UNKNOWN,
    }
    assert flags.behind_qqq_two_checkpoints.inputs["checkpoints_reached"] == 0
    # A reading with QQQ missing at one of the two checkpoints is UNKNOWN, not False.
    stale = safety_flags(_since(excess=None), [
        _reading(date(2026, 12, 10), -0.05, 0.02), _reading(date(2027, 3, 10), -0.05, None),
    ], _trades(120, None))
    assert stale.behind_qqq_two_checkpoints.status == UNKNOWN
    assert stale.average_r_below_floor.status == UNKNOWN  # 120 trades but no average
    assert stale.drawdown_excess_vs_qqq.status == UNKNOWN


def test_safety_flags_false_below_thresholds() -> None:
    flags = safety_flags(_since(), [_reading(date(2026, 12, 10), -0.05, 0.02)],
                         _trades(8, "-0.6812"))
    assert [flag.status for flag in flags.all()] == ["FALSE"] * 4
    assert flags.behind_qqq_two_checkpoints.inputs["readings"][0]["gap_pp"] == -7.0
    assert flags.average_r_below_floor.inputs == {
        "closed_trades": 8, "minimum_trades": 100, "average_r": "-0.6812"}
    # Two checkpoints, only the latest behind by more than 3 pp: not consecutive.
    one_bad = safety_flags(_since(), [
        _reading(date(2026, 12, 10), 0.01, 0.02), _reading(date(2027, 3, 10), -0.05, 0.02),
    ], _trades(0, None))
    assert one_bad.behind_qqq_two_checkpoints.status == "FALSE"
    assert one_bad.average_r_below_floor.status == "FALSE"  # 0 trades < 100, average not needed


def test_safety_flags_true_at_each_kill_condition_independently() -> None:
    behind = safety_flags(_since(), [
        _reading(date(2026, 12, 10), -0.02, 0.015), _reading(date(2027, 3, 10), -0.05, 0.02),
    ], _trades(120, "-0.15"))
    assert behind.behind_qqq_two_checkpoints.triggered is True  # -3.5 pp then -7.0 pp
    assert behind.average_r_below_floor.triggered is True
    assert behind.no_edge_after_many_trades.triggered is False  # 120 < 150
    assert behind.drawdown_excess_vs_qqq.triggered is False
    no_edge = safety_flags(_since(excess=0.081), (), _trades(150, "0.00"))
    assert no_edge.no_edge_after_many_trades.triggered is True
    assert no_edge.average_r_below_floor.triggered is False  # 0.00 is not < -0.10
    assert no_edge.drawdown_excess_vs_qqq.triggered is True
    assert no_edge.drawdown_excess_vs_qqq.inputs["max_excess_drawdown"] == 0.081
    assert safety_flags(_since(excess=0.08), (), None).drawdown_excess_vs_qqq.triggered is False


def test_rolling_flag_compares_unrounded_returns_at_the_boundary() -> None:
    # -3.04 pp displays as -3.0 but is below the -3 pp threshold.
    just_over = safety_flags(_since(), [
        _reading(date(2026, 12, 10), 0.0, 0.0304), _reading(date(2027, 3, 10), 0.0, 0.0304),
    ], None).behind_qqq_two_checkpoints
    assert just_over.triggered is True
    assert just_over.inputs["readings"][1]["gap_pp"] == -3.0
    assert just_over.inputs["readings"][1]["gap_raw_pp"] == pytest.approx(-3.04)
    exactly = safety_flags(_since(), [
        _reading(date(2026, 12, 10), 0.0, 0.03), _reading(date(2027, 3, 10), 0.0, 0.03),
    ], None).behind_qqq_two_checkpoints
    assert exactly.triggered is False  # strict "<"
    # -2.96 pp would round to -3.0 as well, and is not below the threshold.
    under = safety_flags(_since(), [
        _reading(date(2026, 12, 10), 0.0, 0.0296), _reading(date(2027, 3, 10), 0.0, 0.0296),
    ], None).behind_qqq_two_checkpoints
    assert under.triggered is False


# ---------------------------------------------------------------------------
# Output 3: eligibility


def test_eligibility_placeholders_have_fixed_vocabulary() -> None:
    eligibility = Eligibility()
    assert eligibility.paper_eligibility == PAPER_ELIGIBILITY_UNREGISTERED == "UNREGISTERED"
    assert eligibility.capital_eligibility == CAPITAL_ELIGIBILITY_UNKNOWN == UNKNOWN
    with pytest.raises(ValueError):
        Eligibility(paper_eligibility="REGISTERED")
    for value in ("NONE", "SOME", "ELIGIBLE"):  # W-10 supplies the real vocabulary
        with pytest.raises(ValueError):
            Eligibility(capital_eligibility=value)


# ---------------------------------------------------------------------------
# Collection


FULL_COVERAGE = [{"symbol": s, "requested_start": date(2021, 9, 29),
                   "requested_end": date(2027, 12, 31)} for s in BENCHMARK_SYMBOLS]


def _runner(rows: dict[str, list[dict[str, Any]]]) -> Any:
    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        if sql == SLEEVE_FILLS_SQL:  # W-23 sleeve fills and marks (none unless given)
            return rows.get("fills", [])
        if sql == SLEEVE_MARKS_SQL:
            return rows.get("marks", [])
        if "benchmark_dividend_fetches" in sql:
            return rows.get("coverage", FULL_COVERAGE)
        if "benchmark_dividends" in sql:
            return rows.get("dividends", [])
        return rows["series"] if "market_sessions" in sql else rows["bars"]
    return run


# Every collection below reads total-return levels from the configured source;
# with no distributions stored they equal the price closes.
_collect = partial(collect_scorecard_facts, dividend_source="massive")


def _fixture(days: list[date], equity: list[float | None], invested: list[float],
             closes: dict[str, list[float | None]]) -> Any:
    series = [{"session_date": d, "equity": e, "invested": i}
              for d, e, i in zip(days, equity, invested, strict=True)]
    bars = [{"symbol": symbol, "session_date": d, "close": c}
            for symbol, values in closes.items()
            for d, c in zip(days, values, strict=True) if c is not None]
    return _runner({"series": series, "bars": bars})


def test_collect_facts_has_three_outputs_and_no_verdict() -> None:
    days = [date(2026, 9, 9), date(2026, 9, 10), date(2026, 9, 30), date(2026, 10, 1)]
    run = _fixture(days, [100000, 100500, 101000, 102000], [0, 20000, 40000, 40000],
                   {"SPY": [600, 603, 606, 612], "QQQ": [500, 505, 505, 510],
                    "IEF": [95, 95, 95.5, 95.5], "BIL": [91.5, 91.51, 91.52, 91.53]})
    facts = _collect(run, month_end=datetime(2026, 10, 2, tzinfo=UTC),
                                    generated_at=datetime(2026, 10, 2, tzinfo=UTC))
    since, mtd = facts.windows
    assert since.series["Paper"].total_return == pytest.approx(0.02)
    assert since.series["SPY"].total_return == pytest.approx(0.02)
    assert mtd.label == "MTD 2026-10"
    assert mtd.series["Paper"].total_return == pytest.approx(102000 / 101000 - 1)
    assert not hasattr(facts, "verdict") and not hasattr(facts, "verdict_note")
    assert facts.performance.since_start is since.series
    assert facts.performance.since_start_vs_qqq_pp == 0.0
    assert facts.performance.month_vs_qqq_pp == 0.0  # +1.0% vs +1.0%
    assert facts.safety_flags.behind_qqq_two_checkpoints.status == "FALSE"
    assert facts.safety_flags.behind_qqq_two_checkpoints.inputs["checkpoints_reached"] == 0
    assert facts.safety_flags.drawdown_excess_vs_qqq.status == "FALSE"
    # This runner cannot answer the exit comparison query: trade inputs missing = UNKNOWN.
    assert facts.safety_flags.average_r_below_floor.status == UNKNOWN
    assert facts.safety_flags.average_r_below_floor.inputs["closed_trades"] is None
    assert facts.extra["closed_trades"] is None
    assert facts.eligibility == Eligibility()
    assert facts.data_gaps == ()
    subject, body = render_scorecard_email(facts, month="2026-10")
    assert subject == "[Swing] Monthly scorecard Oct 2026: Paper level with QQQ"
    assert body.splitlines() == [
        "Oct 2026: Paper +1.0%, QQQ +1.0%, Paper level with QQQ",
        "Since Sep 10 (3 weeks, simulated money): Paper +2.0%, QQQ +2.0%, Paper level with QQQ",
        "Same risk as Paper, in SPY: +0.5%",
        CASH_LINE_OCTOBER,
        CORE_LINE_OCTOBER,
        "Lab status: no Shadow generation registered yet; next formal review 2026-12-10",
    ]
    assert "Sharpe" not in body and "UNKNOWN" not in body


def test_collect_records_gaps_and_reads_two_checkpoints_for_the_rolling_flag() -> None:
    days = [date(2026, 9, 9), date(2026, 9, 10), date(2026, 10, 15), date(2026, 12, 10),
            date(2027, 1, 15), date(2027, 3, 10)]
    run = _fixture(
        days, [100000, 100000, 99000, 96000, 95000, 92000], [0, 50000, 50000, 50000, 50000, 50000],
        {"SPY": [600, 600, 610, 620, 625, 630], "QQQ": [500, 500, None, 520, 530, 540],
         "IEF": [95, 95, 95, 95, 95, 95], "BIL": [91.5, 91.5, 91.6, 91.7, 91.8, 91.9]},
    )
    facts = _collect(run, month_end=datetime(2027, 3, 11, tzinfo=UTC),
                                    generated_at=datetime(2027, 3, 11, tzinfo=UTC))
    assert facts.data_gaps == (SeriesGap("QQQ", 1, (date(2026, 10, 15),), terminal=False),)
    assert "QQQ bars incomplete in Since 09-10" in facts.flags
    flag = facts.safety_flags.behind_qqq_two_checkpoints
    readings = flag.inputs["readings"]
    assert [r["checkpoint"] for r in readings] == ["2026-12-10", "2027-03-10"]
    # 3-month checkpoint: fewer than 6 months of history, window clipped to the base close.
    assert (readings[0]["start"], readings[0]["end"]) == (date(2026, 9, 9), date(2026, 12, 10))
    assert readings[0]["gap_pp"] == pytest.approx(-4.0 - 4.0)  # Paper -4.0%, QQQ +4.0%
    # 6-month checkpoint: rolling window from the session on/before 2026-09-10.
    assert (readings[1]["start"], readings[1]["end"]) == (date(2026, 9, 10), date(2027, 3, 10))
    assert readings[1]["gap_pp"] == pytest.approx(-8.0 - 8.0)
    assert flag.triggered is True
    assert facts.safety_flags.drawdown_excess_vs_qqq.triggered is False  # 8.0 pp is not > 8
    _, body = render_scorecard_email(facts, month="2027-03")
    lines = body.splitlines()
    # The interior QQQ gap leaves no QQQ level that session: the core+sleeve line is
    # not available (never a partial number); the reason stays in the data.
    assert lines[4] == CORE_LINE_NA
    assert facts.core_satellite is not None
    assert facts.core_satellite.reasons == ("2026-10-15 QQQ_LEVEL",)
    assert lines[5].startswith("Stop rule: Paper has trailed QQQ by more than 3 points")
    assert lines[6] == ("Lab status: no Shadow generation registered yet; next formal review "
                        "2027-09-10")
    assert len(lines) == 7  # an interior gap is data, not mail


def test_reached_checkpoint_without_data_is_unknown_never_false() -> None:
    assert last_session_on_or_before(date(2026, 12, 12)) == date(2026, 12, 11)  # Saturday
    assert last_session_on_or_before(date(2027, 3, 10)) == date(2027, 3, 10)
    days = [date(2026, 9, 9), date(2026, 9, 10), date(2026, 10, 15), date(2026, 12, 10)]
    run = _fixture(days, [100000, 100000, 99000, 96000], [0, 0, 0, 0],
                   {"SPY": [600, 600, 610, 620], "QQQ": [500, 500, 510, 520],
                    "IEF": [95] * 4, "BIL": [91.5, 91.5, 91.6, 91.7]})
    # Slot date 2027-03-11: both checkpoints reached, but sessions stop on 2026-12-10.
    facts = _collect(run, month_end=datetime(2027, 3, 11, tzinfo=UTC),
                                    generated_at=datetime(2027, 3, 11, tzinfo=UTC))
    flag = facts.safety_flags.behind_qqq_two_checkpoints
    assert flag.status == UNKNOWN
    readings = flag.inputs["readings"]
    assert flag.inputs["checkpoints_reached"] == 2
    assert readings[0]["gap_raw_pp"] == pytest.approx(-8.0)  # 12-10 has data
    assert readings[1] == {"checkpoint": "2027-03-10", "start": None, "end": date(2026, 12, 10),
                           "paper_return": None, "qqq_return": None,
                           "gap_raw_pp": None, "gap_pp": None}
    # Data through 12-09 only: the 12-10 checkpoint session itself is missing -> UNKNOWN.
    short = _fixture(days[:3] + [date(2026, 12, 9)], [100000, 100000, 99000, 96000], [0] * 4,
                     {"SPY": [600, 600, 610, 620], "QQQ": [500, 500, 510, 520],
                      "IEF": [95] * 4, "BIL": [91.5, 91.5, 91.6, 91.7]})
    facts = _collect(short, month_end=datetime(2026, 12, 11, tzinfo=UTC),
                                    generated_at=datetime(2026, 12, 11, tzinfo=UTC))
    reading = facts.safety_flags.behind_qqq_two_checkpoints.inputs["readings"][0]
    assert (reading["end"], reading["gap_raw_pp"]) == (date(2026, 12, 9), None)
    # Not reached by slot date: no reading at all, even though data exists on 12-10.
    early = _collect(run, month_end=datetime(2026, 12, 9, tzinfo=UTC),
                                    generated_at=datetime(2026, 12, 9, tzinfo=UTC))
    assert early.safety_flags.behind_qqq_two_checkpoints.inputs["checkpoints_reached"] == 0


def test_third_checkpoint_keeps_the_rolling_flag_reading_after_six_months() -> None:
    assert (date(2026, 12, 10), date(2027, 3, 10), date(2027, 9, 10)) == CHECKPOINTS
    days = [date(2026, 9, 9), date(2026, 9, 10), date(2026, 12, 10), date(2027, 3, 10),
            date(2027, 6, 15), date(2027, 9, 10)]
    # Behind at the first two checkpoints, then level with QQQ over the last rolling window.
    run = _fixture(
        days, [100000, 100000, 96000, 92000, 95000, 101200], [0, 0, 0, 0, 0, 0],
        {"SPY": [600, 600, 620, 630, 640, 650], "QQQ": [500, 500, 520, 540, 560, 594],
         "IEF": [95] * 6, "BIL": [91.5, 91.5, 91.6, 91.7, 91.8, 91.9]},
    )
    facts = _collect(run, month_end=datetime(2027, 9, 11, tzinfo=UTC),
                                    generated_at=datetime(2027, 9, 11, tzinfo=UTC))
    flag = facts.safety_flags.behind_qqq_two_checkpoints
    readings = flag.inputs["readings"]
    assert [r["checkpoint"] for r in readings] == ["2026-12-10", "2027-03-10", "2027-09-10"]
    # 12-month checkpoint: rolling window from the 2027-03-10 session.
    assert (readings[2]["start"], readings[2]["end"]) == (date(2027, 3, 10), date(2027, 9, 10))
    assert readings[2]["gap_pp"] == pytest.approx(0.0)  # Paper +10.0%, QQQ +10.0%
    assert readings[0]["gap_pp"] < -3 and readings[1]["gap_pp"] < -3
    assert flag.triggered is False  # only the two most recent checkpoints count
    assert flag.inputs["checkpoints_reached"] == 3
    _, body = render_scorecard_email(facts, month="2027-09")
    assert body.splitlines()[-1] == ("Lab status: no Shadow generation registered yet; next "
                                     "formal review none pre-registered after 2027-09-10")


def test_collect_without_sessions_is_unknown_everywhere() -> None:
    facts = _collect(_runner({"series": [], "bars": []}),
                                    month_end=datetime(2026, 9, 1, tzinfo=UTC),
                                    generated_at=datetime(2026, 9, 1, tzinfo=UTC))
    assert facts.windows == () and facts.flags == ("NO_SESSIONS",)
    assert facts.performance == Performance.empty()
    assert facts.safety_flags == SafetyFlags.unknown()
    _, body = render_scorecard_email(facts, month="2026-08")
    assert body.splitlines() == [
        "Paper lab results: not available yet.",
        "Lab status: no Shadow generation registered yet; next formal review 2026-12-10",
    ]


# ---------------------------------------------------------------------------
# Owner email


# W-23 hypothetical lines of the October collection fixture (no sleeve fills: the
# reconstruction is the QQQ core alone, so it matches QQQ).
CASH_LINE_OCTOBER = ("If idle cash had earned T-bills: Paper +1.0% this month, +2.0% since "
                     "start (hypothetical).")
CORE_LINE_OCTOBER = ("If the money not in trades had been held in QQQ: +1.0% this month "
                     "(QQQ alone +1.0%), +2.0% since start (QQQ alone +2.0%) (hypothetical, "
                     "after 0.10% trading costs).")
CASH_LINE_NA = "If idle cash had earned T-bills: not available yet"
CORE_LINE_NA = "If the money not in trades had been held in QQQ: not available yet"

SEPTEMBER_PREVIEW = """\
Sep 2026: Paper -0.7%, QQQ +3.3%, Paper behind QQQ by 4.0 pts
Since Sep 10 (3 weeks, simulated money): Paper -0.7%, QQQ +3.3%, Paper behind QQQ by 4.0 pts
Same risk as Paper, in SPY: -0.1%
If idle cash had earned T-bills: not available yet
If the money not in trades had been held in QQQ: not available yet
Lab status: no Shadow generation registered yet; next formal review 2026-12-10"""


def _september_facts(
    *, since: WindowScore | None = None, month: WindowScore | None = None,
    readings: Sequence[CheckpointReading] = (), trades: dict[str, Any] | None = None,
) -> ScorecardFacts:
    since = since or WindowScore("Since 09-10", date(2026, 9, 9), date(2026, 9, 30),
                                 SEPTEMBER_SERIES, excess_drawdown_vs_qqq=0.005)
    month = month or WindowScore("MTD 2026-09", since.start, since.end, since.series,
                                 since.gaps, since.excess_drawdown_vs_qqq)
    trades = trades if trades is not None else _trades(8, "-0.6812")
    windows = (since, month)
    return ScorecardFacts(datetime(2026, 10, 1, 15, tzinfo=UTC), windows,
                          performance=performance_from_windows(windows),
                          safety_flags=safety_flags(since, readings, trades),
                          extra={"exit_comparison": "Exit A/B n=8", "closed_trades": trades})


def test_september_plain_english_preview() -> None:
    subject, body = render_scorecard_email(_september_facts(), month="2026-09")
    assert subject == "[Swing] Monthly scorecard Sep 2026: Paper behind QQQ by 4.0 pts"
    assert body == SEPTEMBER_PREVIEW
    assert len(body.splitlines()) <= 14
    assert "Sharpe" not in body and "UNKNOWN" not in body and "Verdict" not in body


def test_email_line_order_with_true_flags_and_data_gaps() -> None:
    gaps = (SeriesGap("QQQ", 4, (date(2026, 9, 15), date(2026, 9, 16), date(2026, 9, 17),
                                 date(2026, 9, 18))),
            SeriesGap("SPY", 1, (date(2026, 9, 30),), terminal=True))
    series = dict(SEPTEMBER_SERIES, Paper=_m(-0.12, 0.13), QQQ=_m(0.033, 0.016),
                  SPY=_m(None), ExpMatch=_m(None))
    since = WindowScore("Since 09-10", date(2026, 9, 9), date(2026, 9, 30), series, gaps,
                        excess_drawdown_vs_qqq=0.11)
    month = WindowScore("MTD 2026-09", date(2026, 9, 9), date(2026, 9, 30),
                        dict(series, Paper=_m(-0.02), QQQ=_m(0.01)), gaps, 0.11)
    facts = _september_facts(since=since, month=month, trades=_trades(160, "-0.2"))
    subject, body = render_scorecard_email(facts, month="2026-09")
    assert subject == "[Swing] Monthly scorecard Sep 2026: Paper behind QQQ by 15.3 pts"
    lines = body.splitlines()
    assert len(lines) <= 14
    assert lines == [
        "Sep 2026: Paper -2.0%, QQQ +1.0%, Paper behind QQQ by 3.0 pts",
        "Since Sep 10 (3 weeks, simulated money): Paper -12.0%, QQQ +3.3%, "
        "Paper behind QQQ by 15.3 pts",
        "Same risk as Paper, in SPY: not available yet",
        CASH_LINE_NA,
        CORE_LINE_NA,
        "Stop rule: after 160 closed trades the average trade lost 0.20 times its planned risk "
        "(worse than the 0.10 limit).",
        "Stop rule: 160 trades closed and the average trade has not made money.",
        "Stop rule: Paper's drop from its high was 11.0 points worse than QQQ's on the same day "
        "(limit 8); biggest drops Paper 13.0%, QQQ 1.6%.",
        "Lab status: no Shadow generation registered yet; next formal review 2026-12-10",
        MISSING_DATA_SENTENCE,
    ]
    assert "Sharpe" not in body and "UNKNOWN" not in body and "Sep 15" not in body
    assert facts.data_gaps == gaps  # the details stay in the data


def test_missing_data_sentence_only_for_terminal_gaps_in_displayed_numbers() -> None:
    def body_with(*gaps: SeriesGap) -> str:
        since = WindowScore("Since 09-10", date(2026, 9, 9), date(2026, 9, 30),
                            SEPTEMBER_SERIES, gaps, excess_drawdown_vs_qqq=0.005)
        return render_scorecard_email(_september_facts(since=since), month="2026-09")[1]

    interior = SeriesGap("QQQ", 2, (date(2026, 9, 15), date(2026, 9, 16)))
    cash = SeriesGap("BIL", 1, (date(2026, 9, 30),), terminal=True)  # not mailed
    assert MISSING_DATA_SENTENCE not in body_with(interior, cash)
    for symbol in ("Paper", "QQQ", "SPY", "invested"):
        body = body_with(SeriesGap(symbol, 1, (date(2026, 9, 30),), terminal=True))
        assert body.splitlines()[-1] == MISSING_DATA_SENTENCE, symbol


def test_email_handles_missing_values_without_jargon() -> None:
    series = dict(SEPTEMBER_SERIES, QQQ=_m(None), ExpMatch=_m(None))
    since = WindowScore("Since 09-10", date(2026, 9, 9), date(2026, 9, 30), series)
    facts = _september_facts(since=since, trades=None)
    subject, body = render_scorecard_email(facts, month="2026-09")
    assert subject.endswith("Paper vs QQQ not available yet")
    assert body.splitlines() == [
        "Sep 2026: Paper -0.7%, QQQ not available yet, Paper vs QQQ not available yet",
        "Since Sep 10 (3 weeks, simulated money): Paper -0.7%, QQQ not available yet, "
        "Paper vs QQQ not available yet",
        "Same risk as Paper, in SPY: not available yet",
        CASH_LINE_NA,
        CORE_LINE_NA,
        "Lab status: no Shadow generation registered yet; next formal review 2026-12-10",
    ]
    assert facts.safety_flags.drawdown_excess_vs_qqq.status == UNKNOWN  # no excess input
    assert "UNKNOWN" not in body


# ---------------------------------------------------------------------------
# Costs data block (W-01f; data only, never mailed)

PRICES = {"model-a": ModelPrice(Decimal("2"), Decimal("8"), date(2026, 10, 1))}
FIXED = CostInputs(Decimal("40.25"), date(2026, 10, 5), None)
PRICED = CostInputs(Decimal("40.25"), date(2026, 10, 5), PRICES)
OCTOBER_DAYS = [date(2026, 9, 9), date(2026, 9, 10), date(2026, 9, 30), date(2026, 10, 1)]
OCTOBER_LINES = [
    "Oct 2026: Paper +1.0%, QQQ +1.0%, Paper level with QQQ",
    "Since Sep 10 (3 weeks, simulated money): Paper +2.0%, QQQ +2.0%, Paper level with QQQ",
    "Same risk as Paper, in SPY: +0.5%",
    CASH_LINE_OCTOBER,
    CORE_LINE_OCTOBER,
    "Lab status: no Shadow generation registered yet; next formal review 2026-12-10",
]


def _usage(model: str = "model-a", *, attempts: int = 2, unknown: int = 0,
           input_tokens: int = 1_000_000, output_tokens: int = 250_000) -> dict[str, Any]:
    return {"model": model, "attempts": attempts, "completed": attempts - unknown,
            "failed": 0, "incomplete": 0, "pending_or_unknown": unknown,
            "unknown_usage_attempts": unknown, "known_input_tokens": input_tokens,
            "known_output_tokens": output_tokens}


def _october_facts(inputs: CostInputs | None, usage: list[dict[str, Any]] | None = None,
                   calls: list[Any] | None = None, month: str | None = None) -> ScorecardFacts:
    base = _fixture(OCTOBER_DAYS, [100000, 100500, 101000, 102000], [0, 20000, 40000, 40000],
                    {"SPY": [600, 603, 606, 612], "QQQ": [500, 505, 505, 510],
                     "IEF": [95, 95, 95.5, 95.5], "BIL": [91.5, 91.51, 91.52, 91.53]})

    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        if sql == MODEL_USAGE_BY_MODEL_SQL:
            if calls is not None:
                calls.append(params)
            if usage is None:
                raise RuntimeError("usage table unreadable")
            return usage
        return base(sql, params)

    return _collect(run, month_end=datetime(2026, 10, 2, tzinfo=UTC),
                                   generated_at=datetime(2026, 10, 2, tzinfo=UTC),
                                   month=month, cost_inputs=inputs)


def test_costs_without_config_are_unknown_never_zero() -> None:
    calls: list[Any] = []
    for facts in (_october_facts(None, [_usage()], calls), ScorecardFacts(
            datetime(2026, 10, 1, tzinfo=UTC), ())):
        costs = facts.costs
        assert costs.total_monthly_usd is None and costs.total_status == UNKNOWN
        assert costs.fixed_usd is None and costs.token_usd is None
        assert costs.token_status == UNKNOWN
        data = costs.as_data()
        for key in ("total_monthly_usd", "fixed_usd", "fixed_as_of", "token_usd"):
            assert data[key] == UNKNOWN, key
        assert data["incremental_by_account"] == {"paper_lab": UNKNOWN, "t11": UNKNOWN}
    assert calls == []  # no price table: usage is not even read


def test_costs_known_when_fixed_and_fully_reported_tokens_are_priced() -> None:
    calls: list[Any] = []
    costs = _october_facts(PRICED, [_usage()], calls).costs
    # tokens: 1.0M x 2 + 0.25M x 8 = 4.00 USD for the reported month to date
    assert costs.token_usd == Decimal("4") and costs.token_status == "KNOWN"
    assert costs.fixed_usd == Decimal("40.25") and costs.fixed_as_of == date(2026, 10, 5)
    assert costs.total_monthly_usd == Decimal("44.25") and costs.total_status == "KNOWN"
    assert costs.incremental_by_account == {"paper_lab": Decimal("44.25"), "t11": None}
    assert costs.token_price_as_of == {"model-a": "2026-10-01"}
    start, until = datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC)
    assert costs.token_period == (start, until)
    assert calls == [{"action": RESERVED, "since": start, "as_of": until}]
    data = costs.as_data()
    assert data["total_monthly_usd"] == "44.25" and data["fixed_as_of"] == "2026-10-05"
    assert data["incremental_by_account"] == {"paper_lab": "44.25", "t11": UNKNOWN}


def test_costs_partial_when_some_attempts_did_not_report_usage() -> None:
    costs = _october_facts(PRICED, [_usage(attempts=3, unknown=1)]).costs
    assert costs.token_status == "PARTIAL" and costs.token_usd == Decimal("4")
    assert costs.total_status == "PARTIAL"  # a lower bound, not an invoice
    assert costs.total_monthly_usd == Decimal("44.25")
    assert costs.incremental_by_account["paper_lab"] == Decimal("44.25")


def test_costs_unknown_when_either_part_is_unknown() -> None:
    fixed_only = _october_facts(FIXED, [_usage()]).costs
    assert fixed_only.fixed_usd == Decimal("40.25") and fixed_only.token_usd is None
    assert fixed_only.total_monthly_usd is None and fixed_only.total_status == UNKNOWN
    tokens_only = _october_facts(CostInputs(None, None, PRICES), [_usage()]).costs
    assert tokens_only.token_usd == Decimal("4") and tokens_only.fixed_usd is None
    assert tokens_only.total_monthly_usd is None and tokens_only.total_status == UNKNOWN
    unpriced = _october_facts(PRICED, [_usage(), _usage("model-x")]).costs
    assert unpriced.token_status == UNKNOWN and unpriced.unpriced_models == ("model-x",)
    assert unpriced.total_monthly_usd is None
    unreadable = _october_facts(PRICED, None).costs
    assert unreadable.token_status == UNKNOWN and unreadable.total_monthly_usd is None
    assert unreadable.incremental_by_account == {"paper_lab": None, "t11": None}


def test_costs_cover_the_reported_month_only() -> None:
    calls: list[Any] = []
    costs = _october_facts(PRICED, [], calls, month="2026-09").costs
    end = datetime(2026, 10, 1, tzinfo=UTC) - timedelta(microseconds=1)
    assert costs.token_period == (datetime(2026, 9, 1, tzinfo=UTC), end)
    assert calls[0]["as_of"] == end
    assert costs.token_usd == Decimal(0) and costs.token_status == "KNOWN"
    assert costs.total_monthly_usd == Decimal("40.25")


def test_owner_mail_is_unchanged_by_costs() -> None:
    plain = _october_facts(None)
    for inputs, usage in ((PRICED, [_usage()]), (PRICED, [_usage(unknown=1)]), (FIXED, [])):
        facts = _october_facts(inputs, usage)
        assert facts.costs != Costs()
        assert render_scorecard_email(facts, month="2026-10") == render_scorecard_email(
            plain, month="2026-10")
        subject, body = render_scorecard_email(facts, month="2026-10")
        assert body.splitlines() == OCTOBER_LINES
        # Running costs are never mailed; the only "costs" word is the W-23 line B's
        # "after 0.10% trading costs" (stripped by its HYPOTHETICAL_PREFIXES entry).
        assert "cost" not in _without_hypothetical(body).lower()
        assert "$" not in body and "USD" not in body and "running" not in body.lower()


# ---------------------------------------------------------------------------
# W-23 snapshot: every pre-existing mail line is byte-identical


# Bodies rendered by main (cdbfdcd) before W-23, copied verbatim from the assertions above.
PRE_W23_SEPTEMBER = """\
Sep 2026: Paper -0.7%, QQQ +3.3%, Paper behind QQQ by 4.0 pts
Since Sep 10 (3 weeks, simulated money): Paper -0.7%, QQQ +3.3%, Paper behind QQQ by 4.0 pts
Same risk as Paper, in SPY: -0.1%
Lab status: no Shadow generation registered yet; next formal review 2026-12-10"""
PRE_W23_OCTOBER = """\
Oct 2026: Paper +1.0%, QQQ +1.0%, Paper level with QQQ
Since Sep 10 (3 weeks, simulated money): Paper +2.0%, QQQ +2.0%, Paper level with QQQ
Same risk as Paper, in SPY: +0.5%
Lab status: no Shadow generation registered yet; next formal review 2026-12-10"""


def _without_hypothetical(body: str) -> str:
    return "\n".join(line for line in body.splitlines()
                     if not line.startswith(HYPOTHETICAL_PREFIXES))


def test_w23_leaves_every_existing_line_and_metric_byte_identical() -> None:
    september = _september_facts()
    subject, body = render_scorecard_email(september, month="2026-09")
    assert subject == "[Swing] Monthly scorecard Sep 2026: Paper behind QQQ by 4.0 pts"
    assert _without_hypothetical(body) == PRE_W23_SEPTEMBER
    october = _october_facts(None)
    subject, body = render_scorecard_email(october, month="2026-10")
    assert subject == "[Swing] Monthly scorecard Oct 2026: Paper level with QQQ"
    assert _without_hypothetical(body) == PRE_W23_OCTOBER
    # The new lines sit right after the same-risk line, in a fixed order.
    assert body.splitlines()[3:5] == [CASH_LINE_OCTOBER, CORE_LINE_OCTOBER]
    assert october.core_satellite is not None and october.core_satellite.status == "AVAILABLE"
