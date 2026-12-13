"""Sector-rotation harness (docs/25 C1, W-22): synthetic fixtures only, never real data.

Test names carry the docs/25 section 1.3 group they cover: ``test_d1_*`` Rebalance, ``test_d2_*``
Drift, ``test_d3_*`` Admission and ranking, ``test_d4_*`` Grid, ``test_schedule_*`` Schedule,
``test_corporate_action_*``, ``test_d5_*`` Tax, ``test_pinning_*``, ``test_admission_mode_*``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import random
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from scripts import core_accumulation_backtest as cb
from scripts import research_overlays as ro
from scripts import research_sector_rotation as rsr
from swing_trading_assistant.strategy import capital_eligibility as ce

TOL = 1e-12
C = 0.001

# --------------------------------------------------------------------------- synthetic grid
#
# Two sessions per month (the 10th and the 20th), March 1999 .. December 2001 = 68 sessions.
# Month index j (0 = March 1999) holds sessions 2j and 2j+1; 2j+1 is the month end m(j).
# Signal month k (12 = March 2000 .. 32 = November 2001): m(k) = 2k+1, execution 2k+2,
# anchor m(k-12) = 2k-23, lookback end m(k-1) = 2k-1. s0 = 26 (2000-04-10), e = 67.


def _grid(start: tuple[int, int] = (1999, 3), months: int = 34) -> list[date]:
    out: list[date] = []
    year, month = start
    for _ in range(months):
        out += [date(year, month, 10), date(year, month, 20)]
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


GRID = _grid()
S0, END = 26, 67
OVERLAY = replace(ro.FROZEN, performance_end=(2001, 12),
                  sub_windows=(("2000-04..2000-12", (2000, 4), (2000, 12)),
                               ("2001", (2001, 1), (2001, 12))))
PARAMS = rsr.Params(
    overlay=OVERLAY,
    grid=rsr.GridSpec(first=date(1999, 3, 10), last=date(2001, 12, 20), sessions=68,
                      performance_first=date(2000, 4, 10), performance_levels=42,
                      performance_returns=41),
    expected_first_eligibility=(("XLRE", (2000, 6)), ("XLC", (2001, 1))),
    event_window=(date(2000, 9, 1), date(2000, 9, 30)),
)


def _factors(rate: float, dates: list[date]) -> list[float]:
    return cb.cash_growth_factors(dates, {dates[0] - timedelta(days=30): rate})


def _market(tr: dict[str, list[float]], *, rate: float = 0.0,
            first: dict[str, date] | None = None,
            div_frac: dict[str, list[float]] | None = None,
            dates: list[date] | None = None) -> rsr.SectorMarket:
    dates = dates or GRID
    first = first or {}
    sectors = tuple(t for t in tr if t not in (rsr.QQQ, rsr.SPY))
    fracs = {t: (div_frac or {}).get(t, [0.0] * len(dates)) for t in tr}
    valid = {t: [math.isfinite(x) for x in tr[t]] for t in tr}
    observed = {t: first.get(t, date(1998, 12, 10)) for t in tr}
    base = ro.Market(dates, {t: list(v) for t, v in tr.items()}, fracs, _factors(rate, dates))
    return rsr.SectorMarket(base, sectors, observed, valid)


def _monthly(anchors: list[float], perf: float = 1.0, months: int = 34) -> list[float]:
    """TR flat within each month: months 0..len(anchors)-1 at ``anchors``, then ``perf``."""
    out: list[float] = []
    for j in range(months):
        level = anchors[j] if j < len(anchors) else perf
        out += [level, level]
    return out


# Scenario for D1/D3/schedule: five originals; perf levels flat at 1.0, so every holding keeps
# exactly its traded value and the score at signal k is 1 / anchor(k-12) - 1 (rate 0: hurdle 0).
_HI = 1.25  # score -0.2
SCENARIO: dict[str, list[float]] = {
    #        j:  0     1     2     3     4     5     6    7    8    9    10
    "XLB": [_HI, 0.5, 0.5, 0.5, 0.5, 0.8, _HI, _HI, _HI, _HI, _HI],
    "XLE": [_HI, 0.8, 0.8, 0.8, 0.8, 0.5, _HI, _HI, _HI, _HI, _HI],
    "XLF": [_HI, _HI, 0.9, _HI, _HI, _HI, _HI, _HI, _HI, _HI, _HI],
    "XLI": [_HI, _HI, _HI, 0.9, _HI, _HI, _HI, _HI, _HI, _HI, _HI],
    "XLK": [_HI] * 11,
}


def _scenario() -> tuple[rsr.BookRun, list[dict[str, Any]]]:
    m = _market({t: _monthly(a) for t, a in SCENARIO.items()})
    return rsr.simulate_sr(m, PARAMS)


def _by_month(months: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["signal_month"]: r for r in months}


# --------------------------------------------------------------------------- D1 rebalance


def test_d1_membership_transitions_follow_items_8_and_9() -> None:
    _, months = _scenario()
    rows = _by_month(months)
    expect = {
        "2000-03": ([], "9(c)"),  # initial all-cash target
        "2000-04": (["XLB", "XLE"], "9(a)"),  # all-cash book becomes invested
        "2000-05": (["XLB", "XLE", "XLF"], "9(a)"),  # two increased to three
        "2000-06": (["XLB", "XLE", "XLI"], "9(a)"),  # one member replaced, two remain
        "2000-07": (["XLB", "XLE"], "9(a)"),  # three reduced to two
        "2000-08": (["XLB", "XLE"], "9(c)"),  # members exchange rank: no trade
        "2000-09": ([], "9(a)"),  # all members fail the hurdle: sell to cash
    }
    for month, (members, rule) in expect.items():
        assert rows[month]["membership"] == members, month
        assert rows[month]["rule"] == rule, month
        assert rows[month]["trade"] is (rule != "9(c)")
    assert len(months) == 21


def test_d1_one_member_replaced_while_two_remain() -> None:
    _, months = _scenario()
    r = _by_month(months)["2000-06"]
    assert set(r["weights_before"]) == {"XLB", "XLE", "XLF"}
    assert set(r["weights_after"]) == {"XLB", "XLE", "XLI"}
    for w in r["weights_after"].values():
        assert w == pytest.approx(1 / 3, abs=TOL)


def test_d1_three_members_reduced_to_two() -> None:
    _, months = _scenario()
    r = _by_month(months)["2000-07"]
    assert set(r["weights_after"]) == {"XLB", "XLE"}
    assert r["cash_weight_after"] == pytest.approx(1 / 3, abs=TOL)


def test_d1_two_members_increased_to_three() -> None:
    _, months = _scenario()
    r = _by_month(months)["2000-05"]
    assert set(r["weights_before"]) == {"XLB", "XLE"}
    assert set(r["weights_after"]) == {"XLB", "XLE", "XLF"}
    assert r["cash_weight_after"] == pytest.approx(0.0, abs=TOL)


def test_d1_all_members_fail_the_cash_hurdle() -> None:
    _, months = _scenario()
    r = _by_month(months)["2000-09"]
    assert all(not s["above_hurdle"] and s["target"] == "CASH" for s in r["ranked_slots"])
    assert r["weights_after"] == {} and r["cash_weight_after"] == pytest.approx(1.0, abs=TOL)


def test_d1_all_cash_book_becomes_invested() -> None:
    _, months = _scenario()
    r = _by_month(months)["2000-04"]
    assert r["weights_before"] == {} and r["cash_weight_before"] == 1.0
    v_after = 1.0 / (1.0 + C * 2 / 3)  # V' = 1 - c x 2/3 V'
    assert r["value_after"] == pytest.approx(v_after, abs=TOL)
    assert r["weights_after"] == pytest.approx({"XLB": 1 / 3, "XLE": 1 / 3}, abs=TOL)
    assert r["cost"] == pytest.approx(C * 2 / 3 * v_after, abs=TOL)


def test_d1_members_exchange_rank_with_membership_unchanged_is_no_trade() -> None:
    _, months = _scenario()
    before, after = _by_month(months)["2000-07"], _by_month(months)["2000-08"]
    assert [s["ticker"] for s in before["ranked_slots"]][:2] == ["XLB", "XLE"]
    assert [s["ticker"] for s in after["ranked_slots"]][:2] == ["XLE", "XLB"]
    assert after["rule"] == "9(c)" and after["notional"] == 0.0 and after["cost"] == 0.0


def test_d1_rotation_is_charged_on_both_sold_and_bought_notional() -> None:
    _, months = _scenario()
    r = _by_month(months)["2000-06"]
    v = r["value_before"]
    v2 = v * (1 - C) / (1 - C / 3)  # V'' = V - c (V/3 sold + V''/3 bought + 2(V - V'')/3)
    assert r["value_after"] == pytest.approx(v2, rel=TOL)
    sold, bought, trims = v / 3, v2 / 3, 2 * (v - v2) / 3
    assert r["notional"] == pytest.approx(sold + bought + trims, rel=1e-9)
    assert r["cost"] == pytest.approx(C * (sold + bought + trims), rel=1e-9)
    assert r["cost"] > C * (sold + bought) * (1 - 1e-9)


def test_d1_holdings_plus_cash_plus_cost_reconcile_to_pre_trade_wealth() -> None:
    run, months = _scenario()
    for r in months:
        assert r["value_after"] + r["cost"] == pytest.approx(r["value_before"], rel=TOL)
    assert run.trades == sum(r["trade"] for r in months)
    assert run.costs == pytest.approx(math.fsum(r["cost"] for r in months), rel=TOL)


# --------------------------------------------------------------------------- D2 drift

_T = 1 / 3


def test_d2_exactly_five_points_does_not_trade() -> None:
    rule, dev = rsr.trade_rule(["A", "B", "C"], {"A": _T + 0.05, "B": _T - 0.05, "C": _T}, 1.0)
    assert rule == "9(c)" and max(dev.values()) == pytest.approx(0.05, abs=1e-15)


def test_d2_deviation_clearly_above_five_points_trades() -> None:
    rule, _ = rsr.trade_rule(["A", "B", "C"], {"A": 0.40, "B": 0.30, "C": 0.30}, 1.0)
    assert rule == "9(b)"


def test_d2_smaller_deviation_does_not_trade() -> None:
    rule, _ = rsr.trade_rule(["A", "B", "C"], {"A": 0.36, "B": 0.32, "C": 0.32}, 1.0)
    assert rule == "9(c)"


def test_d2_two_members_three_points_over_with_cash_six_under_do_not_trade() -> None:
    rule, dev = rsr.trade_rule(["A", "B"], {"A": _T + 0.03, "B": _T + 0.03}, 1.0)
    assert rule == "9(c)"
    assert set(dev) == {"A", "B"}  # cash has no drift test of its own


def test_d2_rank_change_alone_does_not_trade() -> None:
    values = {"A": _T, "B": _T, "C": _T}
    assert rsr.trade_rule(["C", "B", "A"], values, 1.0)[0] == "9(c)"
    _, months = _scenario()
    assert _by_month(months)["2000-08"]["rule"] == "9(c)"


def _drift_market(jump_session: int) -> rsr.SectorMarket:
    anchors = {"XLB": 0.5, "XLE": 0.6, "XLF": 0.7, "XLI": _HI, "XLK": _HI}
    tr = {t: _monthly([_HI] + [a] * 10) for t, a in anchors.items()}
    tr["XLB"] = [x * (1.3 if i >= jump_session else 1.0) for i, x in enumerate(tr["XLB"])]
    return _market(tr)


def test_d2_triggered_trade_goes_to_the_full_target() -> None:
    _, months = rsr.simulate_sr(_drift_market(30), PARAMS)  # XLB +30 % at 2000-06-10
    rows = _by_month(months)
    assert rows["2000-05"]["rule"] == "9(c)"
    jun = rows["2000-06"]  # signal 2000-06-20: XLB 1.3/3.3 = 0.394
    assert jun["rule"] == "9(b)"
    assert jun["drift_deviations"]["XLB"] == pytest.approx(1.3 / 3.3 - 1 / 3, abs=TOL)
    assert jun["weights_after"] == pytest.approx({"XLB": _T, "XLE": _T, "XLF": _T}, abs=TOL)
    assert rows["2000-07"]["rule"] == "9(c)"


def test_d2_drift_is_measured_at_the_signal_close() -> None:
    # XLB jumps at 2000-07-10, the execution close of the June signal: June does not trade
    # (no drift at its signal close); July sees the drift and trades at 2000-08-10.
    _, months = rsr.simulate_sr(_drift_market(32), PARAMS)
    rows = _by_month(months)
    assert rows["2000-06"]["rule"] == "9(c)"
    assert rows["2000-06"]["weights_before"]["XLB"] > 1 / 3 + 0.05  # seen only at execution
    assert rows["2000-07"]["rule"] == "9(b)"


# --------------------------------------------------------------------------- D3 admission


def test_d3_first_bar_on_the_lookback_anchor_is_not_enough() -> None:
    tr = {t: _monthly(a) for t, a in SCENARIO.items()}
    tr["XLRE"] = [math.nan] * 3 + [1.0] * 65  # first observed session = GRID[3] = m(April 1999)
    m = _market(tr, first={"XLRE": GRID[3]})
    sched = rsr.scheduled_evaluations(GRID, PARAMS)
    apr, may = sched[1], sched[2]  # April 2000 anchor m(April 1999) = GRID[3]
    assert GRID[apr.anchor] == GRID[3]
    assert not rsr.is_eligible(m, "XLRE", apr)
    assert rsr.is_eligible(m, "XLRE", may)


def test_d3_first_bar_before_the_anchor_with_complete_coverage_is_eligible() -> None:
    tr = {"XLB": [1.0] * 68, "XLRE": [math.nan] * 2 + [1.0] * 66}
    m = _market(tr, first={"XLRE": GRID[2]})
    sched = rsr.scheduled_evaluations(GRID, PARAMS)
    assert rsr.is_eligible(m, "XLRE", sched[1])  # GRID[2] < anchor GRID[3]
    tr["XLRE"][10] = math.nan  # a gap inside the lookback breaks coverage
    m = _market(tr, first={"XLRE": GRID[2]})
    assert not rsr.is_eligible(m, "XLRE", sched[1])


def test_d3_gap_after_listing_is_a_data_fault() -> None:
    late = GRID[10:]
    raw = _raw("XLRE", [d for d in late if d != GRID[40]])
    with pytest.raises(SystemExit, match=f"XLRE: missing required session {GRID[40]}"):
        rsr.check_sector_coverage(raw, GRID, late=True)


def test_d3_late_fund_is_absent_from_earlier_rankings(tmp_path: Path) -> None:
    result = _run_e2e(tmp_path)
    for r in result["months"]:
        if r["signal_month"] < "2000-06":
            assert "XLRE" not in r["eligible"] and "XLRE" not in r["scores"]
        else:
            assert "XLRE" in r["eligible"] and "XLRE" in r["scores"]
        assert ("XLC" in r["eligible"]) is (r["signal_month"] >= "2001-01")
    first = result["first_eligibility"]
    assert first["XLRE"] == {"expected_first_signal": "2000-06", "actual_first_signal": "2000-06",
                             "matches_expectation": True}
    assert first["XLC"]["actual_first_signal"] == "2001-01"


def test_d3_no_qualifying_sector_leaves_full_cash() -> None:
    run, months = _scenario()
    for r in months[6:]:  # September 2000 onwards: nothing beats cash
        assert r["membership"] == []
        assert r["weights_after"] == {} and r["cash_weight_after"] == pytest.approx(1.0)
    assert run.final_levels == {"XLB": 1.0, "XLE": 1.0, "XLF": 1.0, "XLI": 1.0}


def test_d3_score_equal_to_the_hurdle_leaves_the_slot_in_cash() -> None:
    slots, members = rsr.rank_slots({"XLB": 0.05, "XLE": 0.04, "XLF": 0.06}, 0.05)
    assert members == ["XLF"]
    assert [(s["ticker"], s["target"]) for s in slots] == [
        ("XLF", "XLF"), ("XLB", "CASH"), ("XLE", "CASH")]
    _, months = _scenario()  # from February 2001 every score is exactly 0 = hurdle 0
    jan = _by_month(months)["2001-02"]
    assert jan["hurdle"] == 0.0 and set(jan["scores"].values()) == {0.0}
    assert jan["membership"] == [] and all(s["target"] == "CASH" for s in jan["ranked_slots"])


def test_d3_equal_scores_resolve_by_ascending_ticker() -> None:
    slots, members = rsr.rank_slots({"XLK": 0.1, "XLB": 0.1, "XLF": 0.1, "XLE": 0.1}, 0.0)
    assert [s["ticker"] for s in slots] == ["XLB", "XLE", "XLF"]
    assert members == ["XLB", "XLE", "XLF"]


def test_d3_score_skips_the_signal_month() -> None:
    # April 2000 signal (k = 13): m(t) = session 27, m(t-1) = 25, m(t-12) = 3.
    # XLE rose in March 2000 (month 12); XLB doubles only inside April 2000 (month 13).
    xle = [1.0] * 24 + [1.2] * 44
    xlb = [1.0] * 26 + [2.0] * 42
    m = _market({"XLB": xlb, "XLE": xle, "XLF": [1.0] * 68})
    s = rsr.scheduled_evaluations(GRID, PARAMS)[1]
    assert (s.signal, s.last, s.anchor) == (27, 25, 3)
    assert rsr.momentum_score(xlb, s) == xlb[25] / xlb[3] - 1.0 == 0.0
    assert rsr.momentum_score(xle, s) == xle[25] / xle[3] - 1.0
    _, months = rsr.simulate_sr(m, PARAMS)
    apr = _by_month(months)["2000-04"]
    assert apr["scores"] == {"XLB": 0.0, "XLE": 1.2 / 1.0 - 1.0, "XLF": 0.0}
    assert apr["membership"] == ["XLE"]  # including April would have admitted XLB too


def test_d3_hurdle_compounds_the_cash_factors_over_the_score_dates() -> None:
    m = _market({t: _monthly(a) for t, a in SCENARIO.items()}, rate=4.0)
    s = rsr.scheduled_evaluations(GRID, PARAMS)[0]
    assert (GRID[s.anchor], GRID[s.last]) == (date(1999, 3, 20), date(2000, 2, 20))
    expected = math.prod(m.base.cash[j] for j in range(s.anchor + 1, s.last + 1)) - 1.0
    assert rsr.cash_hurdle(m.base.cash, s) == pytest.approx(expected, abs=1e-15)
    assert rsr.momentum_score(m.base.tr["XLB"], s) == pytest.approx(1.0 / _HI - 1.0)


# --------------------------------------------------------------------------- yahoo fixtures


def _ts(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, 14, 30, tzinfo=UTC).timestamp())


@dataclass
class Fund:
    dates: list[date]
    close: list[float | None]
    dividends: dict[date, float] = field(default_factory=dict)
    splits: dict[date, str] = field(default_factory=dict)
    adj: list[float | None] | None = None


def _adj(f: Fund) -> list[float | None]:
    keep = [k for k, c in enumerate(f.close) if c is not None and c > 0]
    dates = [f.dates[k] for k in keep]
    close = [float(f.close[k]) for k in keep]  # type: ignore[arg-type]
    tr = cb.total_return_index(dates, close, f.dividends)
    out: list[float | None] = [None] * len(f.close)
    for k, t in zip(keep, tr, strict=True):
        out[k] = t * close[0]
    for k, c in enumerate(f.close):
        if c is not None and c <= 0:
            out[k] = 1.0
    return out


def _yahoo(symbol: str, f: Fund) -> dict[str, Any]:
    adj = f.adj if f.adj is not None else _adj(f)
    return {"chart": {"result": [{
        "meta": {"symbol": symbol},
        "timestamp": [_ts(d) for d in f.dates],
        "events": {
            "dividends": {f"{_ts(d)}-{a}": {"amount": a, "date": _ts(d)}
                          for d, a in f.dividends.items()},
            "splits": {str(_ts(d)): {"date": _ts(d), "splitRatio": r}
                       for d, r in f.splits.items()},
        },
        "indicators": {"quote": [{"close": f.close}], "adjclose": [{"adjclose": adj}]},
    }]}}


def _walk(n: int, seed: int) -> list[float]:
    rng = random.Random(seed)
    drift = rng.uniform(-0.01, 0.015)
    out = [50.0 + seed]
    for _ in range(n - 1):
        out.append(out[-1] * math.exp(rng.gauss(drift, 0.03)))
    return out


def _quarterly(dates: list[date], close: list[float | None]) -> dict[date, float]:
    return {d: round(0.004 * c, 4) for d, c in zip(dates, close, strict=True)
            if c is not None and d.month in (3, 6, 9, 12) and d.day == 20}


PRE_GRID = [date(1998, 12, 10), date(1998, 12, 20), date(1999, 1, 10), date(1999, 1, 20),
            date(1999, 2, 10), date(1999, 2, 20)]
XLF_EVENT = date(2000, 9, 20)


def _spec() -> dict[str, Fund]:
    spec: dict[str, Fund] = {}
    q = _walk(len(GRID), 1)
    spec["QQQ"] = Fund(list(GRID), list(q), _quarterly(GRID, list(q)))
    s_dates = [date(1999, 3, 5), *GRID]  # SPY's extra session before the first grid session
    s = _walk(len(s_dates), 2)
    spec["SPY"] = Fund(s_dates, list(s), _quarterly(s_dates, list(s)))
    for n, t in enumerate(rsr.SECTORS):
        if t == "XLRE":
            dates = [d for d in GRID if d >= date(1999, 6, 10)]
        elif t == "XLC":
            dates = [d for d in GRID if d >= date(2000, 1, 10)]
        else:
            dates = PRE_GRID + GRID
        close: list[float | None] = list(_walk(len(dates), 10 + n))
        divs = _quarterly(dates, close)
        if t == "XLF":  # the item 3 event: a 14 % distribution, represented as a dividend
            k = dates.index(XLF_EVENT)
            prev = close[k - 1]
            assert prev is not None
            close = close[:k] + [None if c is None else c * 0.86 for c in close[k:]]
            divs[XLF_EVENT] = round(0.14 * prev, 4)
        spec[t] = Fund(dates, close, divs)
    spec["XLB"].close[2] = None  # a null bar before the first grid session (1999-01-10)
    return spec


def _write(root: Path, spec: dict[str, Fund]) -> tuple[Path, Path]:
    data, sectors = root / "data", root / "sectors"
    data.mkdir(exist_ok=True)
    sectors.mkdir(exist_ok=True)
    for t, f in spec.items():
        folder = sectors if t in rsr.SECTORS else data
        (folder / f"{t}.json").write_text(json.dumps(_yahoo(t, f)))
    rows = ["observation_date,DTB3"]
    d = date(1999, 1, 4)
    while d <= date(2001, 12, 31):
        if d.weekday() < 5:
            rows.append(f"{d.isoformat()},4.50")
        d += timedelta(days=1)
    (data / "DTB3.csv").write_text("\n".join(rows) + "\n")
    return data, sectors


def _hashes(data: Path, sectors: Path) -> dict[str, str | None]:
    return {n: rsr.file_sha256(p) for n, p in rsr.input_paths(data, sectors).items()}


def _blobs() -> dict[str, str | None]:
    return {n: rsr.git_blob(p) for n, p in rsr.code_paths().items()}


def _load(tmp_path: Path, spec: dict[str, Fund] | None = None, params: rsr.Params = PARAMS
          ) -> tuple[rsr.SectorMarket, dict[str, Any]]:
    data, sectors = _write(tmp_path, spec or _spec())
    record: dict[str, Any] = {}
    return rsr.load_and_check(data, sectors, params, record), record


def _run_e2e(tmp_path: Path, name: str = "out.json") -> dict[str, Any]:
    data, sectors = _write(tmp_path, _spec())
    return rsr.run(data, sectors, tmp_path / name, PARAMS,
                   expected_inputs=_hashes(data, sectors), expected_blobs=_blobs())


def _raw(ticker: str, dates: list[date], nulls: tuple[date, ...] = ()) -> rsr.RawFund:
    return rsr.RawFund(ticker, f"{ticker}.json", list(dates),
                       [None if d in nulls else 10.0 for d in dates],
                       [None if d in nulls else 10.0 for d in dates], [], [], {})


# --------------------------------------------------------------------------- D4 grid


def test_d4_grid_figures_are_checked_and_recorded(tmp_path: Path) -> None:
    market, record = _load(tmp_path)
    cal = record["calendar"]
    assert (cal["first"], cal["last"], cal["sessions"]) == ("1999-03-10", "2001-12-20", 68)
    assert (cal["performance_first"], cal["performance_sessions"],
            cal["performance_daily_intervals"]) == ("2000-04-10", 42, 41)
    joined = "\n".join(d.isoformat() for d in GRID).encode()
    assert cal["session_list_sha256"] == hashlib.sha256(joined).hexdigest()
    assert market.dates == GRID


def test_d4_canonical_grid_defaults_are_the_frozen_docs25_figures() -> None:
    g = rsr.FROZEN.grid
    assert (g.first, g.last, g.sessions) == (date(1999, 3, 10), date(2021, 12, 31), 5743)
    assert (g.performance_first, g.performance_levels, g.performance_returns) == (
        date(2000, 4, 3), 5473, 5472)


def test_d4_wrong_grid_count_stops(tmp_path: Path) -> None:
    params = replace(PARAMS, grid=replace(PARAMS.grid, sessions=67))
    with pytest.raises(SystemExit, match="session grid: .* 68 sessions; expected .* 67"):
        _load(tmp_path, params=params)
    params = replace(PARAMS, grid=replace(PARAMS.grid, performance_levels=41))
    with pytest.raises(SystemExit, match="performance span"):
        _load(tmp_path, params=params)


def test_d4_observations_before_the_first_grid_session_do_not_count(tmp_path: Path) -> None:
    _, record = _load(tmp_path)
    cov = record["funds"]["XLB"]["coverage"]
    assert cov["observations_before_first_grid_session"] == 6
    assert cov["null_bars_before_first_grid_session"] == 1
    assert record["funds"]["XLB"]["source"]["null_bar_dates"] == ["1999-01-10"]
    assert record["calendar"]["sessions_outside_common_grid"] == {"QQQ": 0, "SPY": 0}
    assert record["funds"]["SPY"]["coverage"]["first_observed_session"] == "1999-03-05"


def _mutated(**changes: Any) -> dict[str, Fund]:
    spec = _spec()
    for t, fn in changes.items():
        fn(spec[t])
    return spec


def _drop(d: date) -> Any:
    def fn(f: Fund) -> None:
        k = f.dates.index(d)
        del f.dates[k]
        del f.close[k]
    return fn


def _late_original(f: Fund) -> None:
    """An original fund whose first bar is the fifth grid session (1999-05-10)."""
    k = f.dates.index(GRID[4])
    gone = set(f.dates[:k])
    f.dates, f.close = f.dates[k:], f.close[k:]
    f.dividends = {d: a for d, a in f.dividends.items() if d not in gone}


def test_d4_original_fund_must_cover_the_whole_grid(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match=f"XLB: missing required session {GRID[0]}"):
        _load(tmp_path, _mutated(XLB=_late_original))
    (tmp_path / "adm").mkdir()
    data, sectors = _write(tmp_path / "adm", _mutated(XLB=_late_original))
    manifest = _manifest(tmp_path / "m.sha256", _hashes(data, sectors))
    with pytest.raises(SystemExit, match="XLB: missing required session"):
        rsr.admit(data, sectors, manifest, tmp_path / "adm.json", PARAMS)
    rec = json.loads((tmp_path / "adm.json").read_text())
    assert rec["status"] == "DATA_FAULT"
    assert rec["fault"] == f"XLB: missing required session {GRID[0]}"


def test_d4_missing_required_session_stops(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match=f"XLE: missing required session {GRID[40]}"):
        _load(tmp_path, _mutated(XLE=_drop(GRID[40])))


def test_d4_duplicate_session_stops(tmp_path: Path) -> None:
    def dup(f: Fund) -> None:
        k = f.dates.index(GRID[30])
        f.dates.insert(k, GRID[30])
        f.close.insert(k, f.close[k])
    with pytest.raises(SystemExit, match=f"XLI: duplicate session {GRID[30]}"):
        _load(tmp_path, _mutated(XLI=dup))


def test_d4_invalid_bar_on_a_required_session_stops(tmp_path: Path) -> None:
    def bad(f: Fund) -> None:
        f.close[f.dates.index(GRID[30])] = -5.0
    with pytest.raises(SystemExit, match=f"XLK: invalid observation on {GRID[30]}"):
        _load(tmp_path, _mutated(XLK=bad))


def test_d4_null_bar_on_a_required_session_stops(tmp_path: Path) -> None:
    def null(f: Fund) -> None:
        f.close[f.dates.index(GRID[30])] = None
    with pytest.raises(SystemExit,
                       match=f"XLP: null bar on required session {GRID[30]} .a missing session"):
        _load(tmp_path, _mutated(XLP=null))


def test_d4_in_range_off_grid_sector_date_stops(tmp_path: Path) -> None:
    def extra(f: Fund) -> None:
        k = f.dates.index(date(2000, 5, 20))
        f.dates.insert(k, date(2000, 5, 15))
        f.close.insert(k, f.close[k])
    with pytest.raises(SystemExit, match="XLU: bar dated 2000-05-15 inside the grid range is not"):
        _load(tmp_path, _mutated(XLU=extra))


def test_d4_in_range_ex_date_without_a_session_stops(tmp_path: Path) -> None:
    def exd(f: Fund) -> None:
        f.dividends[date(2000, 5, 15)] = 0.1
    with pytest.raises(SystemExit, match="XLV: dividend ex-date 2000-05-15 inside the grid range"):
        _load(tmp_path, _mutated(XLV=exd))


def test_d4_pre_inception_absence_of_a_late_fund_does_not_stop(tmp_path: Path) -> None:
    _, record = _load(tmp_path)
    xlre = record["funds"]["XLRE"]["coverage"]
    assert xlre["first_observed_session"] == "1999-06-10"
    assert xlre["pre_inception_grid_sessions"] == 6
    assert (xlre["pre_inception_first"], xlre["pre_inception_last"]) == ("1999-03-10",
                                                                         "1999-05-20")
    assert record["funds"]["XLC"]["coverage"]["pre_inception_grid_sessions"] == 20


def test_d4_null_first_bar_of_a_late_fund_sets_its_first_session_and_stops(tmp_path: Path
                                                                           ) -> None:
    def null_first(f: Fund) -> None:
        f.close[0] = None
        f.dividends.pop(f.dates[0], None)
    raw_first = _spec()["XLC"].dates[0]
    with pytest.raises(SystemExit,
                       match=f"XLC: null bar on required session {raw_first} .a missing"):
        _load(tmp_path, _mutated(XLC=null_first))
    raw = _raw("XLC", GRID[20:], nulls=(GRID[20],))
    assert rsr.check_raw(raw)["first_observed_session"] == GRID[20].isoformat()


def test_d4_dtb3_starting_after_the_first_grid_session_stops(tmp_path: Path) -> None:
    data, sectors = _write(tmp_path, _spec())
    lines = (data / "DTB3.csv").read_text().splitlines()
    (data / "DTB3.csv").write_text("\n".join([lines[0]] + [r for r in lines[1:]
                                                            if r >= "1999-03-11"]) + "\n")
    with pytest.raises(SystemExit, match="DTB3 starts 1999-03-11, after the first session"):
        rsr.load_and_check(data, sectors, PARAMS, {})


def test_d4_tr_guards_run_on_every_sector_fund(tmp_path: Path) -> None:
    def jump(f: Fund) -> None:
        k = f.dates.index(GRID[40])
        f.close = f.close[:k] + [None if c is None else c * 1.5 for c in f.close[k:]]
    with pytest.raises(SystemExit, match="XLY: single-day close move"):
        _load(tmp_path, _mutated(XLY=jump))


# --------------------------------------------------------------------------- schedule


def test_schedule_initial_all_cash_target_and_final_no_trade_month_are_recorded() -> None:
    run, months = _scenario()
    first, last = months[0], months[-1]
    assert (first["signal_date"], first["execution_date"]) == ("2000-03-20", "2000-04-10")
    assert first["membership"] == [] and first["rule"] == "9(c)" and not first["trade"]
    assert (last["signal_month"], last["execution_date"]) == ("2001-11", "2001-12-10")
    assert last["rule"] == "9(c)" and last["notional"] == 0.0
    assert len(run.levels) == 42


def test_schedule_missing_scheduled_evaluation_stops() -> None:
    dates = [d for d in GRID if _ym(d) != (2000, 3)]
    with pytest.raises(SystemExit, match="missing scheduled evaluation: no month-end session "
                                         "for 2000-03"):
        rsr.scheduled_evaluations(dates, PARAMS)


def test_schedule_missing_execution_opportunity_stops() -> None:
    dates = [d for d in GRID if _ym(d) != (2000, 8)]
    with pytest.raises(SystemExit, match="missing execution opportunity for the 2000-07 signal"):
        rsr.scheduled_evaluations(dates, PARAMS)


def test_schedule_signal_without_its_full_lookback_stops() -> None:
    dates = [d for d in GRID if _ym(d) != (1999, 3)]
    with pytest.raises(SystemExit, match="2000-03 .* without its full lookback"):
        rsr.scheduled_evaluations(dates, PARAMS)
    tr = {t: _monthly(a) for t, a in SCENARIO.items()}
    tr["XLB"][5] = math.nan  # an original missing inside its first lookback
    with pytest.raises(SystemExit, match="XLB: not eligible at the 2000-03 signal"):
        rsr.simulate_sr(_market(tr), PARAMS)


def _ym(d: date) -> tuple[int, int]:
    return (d.year, d.month)


# --------------------------------------------------------------------------- corporate action


def _event_series(close: list[float], adj: list[float], dividends: dict[date, float],
                  splits: list[tuple[date, str]]) -> tuple[cb.PriceSeries, list[float]]:
    dates = [date(2016, 8, 31), date(2016, 9, 16), date(2016, 9, 19), date(2016, 9, 20)]
    s = cb.PriceSeries("XLF", dates, close, adj, dividends, splits)
    return s, cb.total_return_index(dates, close, dividends)


WINDOW = (date(2016, 9, 1), date(2016, 9, 30))


def test_corporate_action_dividend_and_split_representations_reconcile() -> None:
    # Economic event: a holder of one share worth 100 receives 15 in kind and keeps 85 + a
    # 1 % move on the ex-date. Yahoo's adjclose multiplies earlier prices by (1 - D/close_prev).
    ex = date(2016, 9, 19)
    as_div, tr_div = _event_series([100.0, 100.0, 85.85, 85.85],
                                   [85.0, 85.0, 85.85, 85.85], {ex: 15.0}, [])
    as_split, tr_split = _event_series([85.0, 85.0, 85.85, 85.85],
                                       [85.0, 85.0, 85.85, 85.85], {}, [(ex, "100:85")])
    rec_div = rsr.event_record(as_div, tr_div, WINDOW)
    rec_split = rsr.event_record(as_split, tr_split, WINDOW)
    assert rec_div["representation"] == "dividend"
    assert rec_split["representation"] == "split"
    assert rec_div["dividend_entries"] == [["2016-09-19", 15.0]]
    assert rec_split["split_entries"] == [["2016-09-19", "100:85"]]
    economic = (85.85 + 15.0) / 100.0  # no double counting, no omission
    assert tr_div[-1] / tr_div[0] == pytest.approx(economic, rel=1e-12)
    assert tr_split[-1] / tr_split[0] == pytest.approx(85.85 / 85.0, rel=1e-12)
    assert tr_split[-1] / tr_split[0] == pytest.approx(economic, rel=2e-3)
    assert abs(rec_div["discrepancy_across_window"]) < 2e-3
    assert abs(rec_split["discrepancy_across_window"]) < 1e-12


def test_corporate_action_unexplained_discrepancy_stops() -> None:
    ex = date(2016, 9, 19)
    double, tr = _event_series([85.0, 85.0, 85.85, 85.85], [85.0, 85.0, 85.85, 85.85],
                               {ex: 15.0}, [(ex, "100:85")])  # split-adjusted AND a dividend
    with pytest.raises(SystemExit, match="XLF: unexplained TR-vs-adjclose discrepancy"):
        rsr.event_record(double, tr, WINDOW)
    wrong_adj, tr = _event_series([100.0, 100.0, 85.85, 85.85], [100.0, 100.0, 85.85, 85.85],
                                  {ex: 15.0}, [])  # adjclose does not carry the distribution
    with pytest.raises(SystemExit, match="XLF: unexplained TR-vs-adjclose discrepancy"):
        rsr.event_record(wrong_adj, tr, WINDOW)
    bad, tr = _event_series([85.0, 85.0, 85.85, 85.85], [85.0, 85.0, 85.85, 85.85], {},
                            [(ex, "a:b")])
    with pytest.raises(SystemExit, match="split entry 'a:b' on 2016-09-19 cannot be processed"):
        rsr.event_record(bad, tr, WINDOW)


def test_corporate_action_no_event_entry_in_the_window_stops() -> None:
    # Omitted from the source (prices unadjusted) or folded into prices without an entry:
    # both are data faults, whatever the TR-versus-adjclose figures say.
    for close in ([100.0, 100.0, 85.85, 85.85], [85.0, 85.0, 85.85, 85.85]):
        series, tr = _event_series(close, [85.0, 85.0, 85.85, 85.85], {}, [])
        with pytest.raises(SystemExit, match=re.escape(
                "XLF: the source shows no dividend or split entry in the event window "
                "2016-09-01..2016-09-30; the event cannot be reconciled")):
            rsr.event_record(series, tr, WINDOW)


def test_corporate_action_no_event_entry_is_an_admission_data_fault(tmp_path: Path) -> None:
    def no_event(f: Fund) -> None:
        f.dividends.pop(XLF_EVENT)  # adjclose is rebuilt to match, so only the new rule fires
    data, sectors = _write(tmp_path, _mutated(XLF=no_event))
    manifest = _manifest(tmp_path / "m.sha256", _hashes(data, sectors))
    with pytest.raises(SystemExit, match="XLF: the source shows no dividend or split entry"):
        rsr.admit(data, sectors, manifest, tmp_path / "adm.json", PARAMS)
    rec = json.loads((tmp_path / "adm.json").read_text())
    assert rec["status"] == "DATA_FAULT"
    assert rec["fault"] == ("XLF: the source shows no dividend or split entry in the event "
                            "window 2000-09-01..2000-09-30; the event cannot be reconciled")
    with pytest.raises(SystemExit, match="XLF: the source shows no dividend or split entry"):
        _load(tmp_path, _mutated(XLF=no_event))


def test_corporate_action_split_represented_event_passes_admission(tmp_path: Path) -> None:
    def as_split(f: Fund) -> None:
        # Back-adjust earlier closes by the event ratio and drop the dividend entry.
        k = f.dates.index(XLF_EVENT)
        prev = f.close[k - 1]
        assert prev is not None
        div = f.dividends.pop(XLF_EVENT)
        ratio = prev / (prev - div)
        f.close = [None if c is None else (c / ratio if j < k else c)
                   for j, c in enumerate(f.close)]
        f.dividends = {d: (a / ratio if d < XLF_EVENT else a) for d, a in f.dividends.items()}
        f.splits[XLF_EVENT] = f"{prev}:{prev - div}"
    data, sectors = _write(tmp_path, _mutated(XLF=as_split))
    manifest = _manifest(tmp_path / "m.sha256", _hashes(data, sectors))
    rec = rsr.admit(data, sectors, manifest, tmp_path / "adm.json", PARAMS)
    assert rec["status"] == "ADMITTED"
    assert rec["data_checks"]["funds"]["XLF"]["event_record"]["representation"] == "split"


def test_corporate_action_event_record_is_written_for_xlf(tmp_path: Path) -> None:
    _, record = _load(tmp_path)
    ev = record["funds"]["XLF"]["event_record"]
    assert ev["representation"] == "dividend"
    assert [d for d, _ in ev["dividend_entries"]] == ["2000-09-20"]
    assert ev["base_session"] == "2000-08-20" and ev["last_session"] == "2000-09-20"
    assert abs(ev["discrepancy_across_window"]) < 1e-12


# --------------------------------------------------------------------------- D5 tax


def _run_from(ledger: rsr.LotLedger, final: float, cash: float, levels: dict[str, float]
              ) -> rsr.BookRun:
    return rsr.BookRun("T", [1.0, final], [], ledger, final_cash=cash, final_levels=levels)


def test_d5_january_gain_and_equal_december_loss_net_to_zero_tax() -> None:
    led = rsr.LotLedger()
    led.buy("XLB", date(2001, 1, 3), 1.0, 1.0, 0.0)
    led.sell("XLB", date(2001, 1, 25), 1.25, 1.25, 0.0, close_all=True)
    led.buy("XLE", date(2001, 12, 3), 1.0, 1.0, 0.0)
    led.sell("XLE", date(2001, 12, 20), 0.75, 0.75, 0.0, close_all=True)
    row = rsr.tax_row(_run_from(led, 1.0, 1.0, {}), ce.ST37_LT23_8, True, date(2001, 1, 3),
                      date(2001, 12, 31))
    assert row["realised_gains"] == {"short_term": 0.0, "long_term": 0.0}
    assert row["total_tax_paid"] == 0.0


def test_d5_first_in_first_out_order() -> None:
    led = rsr.LotLedger()
    led.buy("XLB", date(2000, 4, 10), 1.0, 1.0, C)
    led.buy("XLB", date(2000, 5, 10), 1.0, 2.0, C)
    led.sell("XLB", date(2000, 6, 10), 1.5, 2.0, C, close_all=False)  # lot 1 is worth 2.0
    assert [(s["lot"], s["value"]) for s in led.sales] == [(1, 1.5)]
    assert led.sales[0]["basis"] == pytest.approx((1 + C) * 0.75)
    led.sell("XLB", date(2000, 6, 20), 1.0, 2.0, C, close_all=False)
    assert [(s["lot"], round(s["value"], 12)) for s in led.sales[1:]] == [(1, 0.5), (2, 0.5)]
    assert [lot.lot_id for lot in led.lots["XLB"]] == [2]


def test_d5_anniversary_boundary() -> None:
    def row(sold: date) -> dict[str, Any]:
        led = rsr.LotLedger()
        led.buy("XLB", date(2000, 4, 10), 1.0, 1.0, 0.0)
        led.sell("XLB", sold, 1.5, 1.5, 0.0, close_all=True)
        return rsr.tax_row(_run_from(led, 1.5, 1.5, {}), ce.ST37_LT23_8, True,
                           date(2000, 4, 10), date(2001, 12, 31))
    on = row(date(2001, 4, 10))  # on the first anniversary: still short-term
    after = row(date(2001, 4, 11))
    assert on["realised_gains"] == {"short_term": 0.5, "long_term": 0.0}
    assert after["realised_gains"] == {"short_term": 0.0, "long_term": 0.5}
    assert on["total_tax_paid"] == pytest.approx(0.5 * 0.37)
    assert after["total_tax_paid"] == pytest.approx(0.5 * 0.238)


def test_d5_losses_net_within_character_first_and_carry_forward_with_it() -> None:
    led = rsr.LotLedger()
    led.buy("XLB", date(2000, 1, 10), 1.0, 1.0, 0.0)  # long-term gain in 2001
    led.buy("XLE", date(2000, 2, 10), 1.0, 1.0, 0.0)  # short-term loss in 2000
    led.sell("XLE", date(2000, 6, 10), 0.5, 0.5, 0.0, close_all=True)
    led.buy("XLF", date(2001, 2, 10), 1.0, 1.0, 0.0)  # short-term gain in 2001
    led.sell("XLF", date(2001, 5, 10), 1.25, 1.25, 0.0, close_all=True)
    led.sell("XLB", date(2001, 6, 10), 1.75, 1.75, 0.0, close_all=True)
    row = rsr.tax_row(_run_from(led, 3.0, 3.0, {}), ce.ST37_LT23_8, True, date(2000, 1, 10),
                      date(2001, 12, 31))
    y2000, y2001 = row["years"]
    assert (y2000["short_term_carryforward"], y2000["long_term_carryforward"]) == (0.5, 0.0)
    assert y2000["tax"] == 0.0
    # 2001: ST 0.25 - carried ST 0.5 = -0.25, which then offsets LT 0.75 -> LT 0.5 taxable.
    assert (y2001["short_term_taxable"], y2001["long_term_taxable"]) == (0.0, 0.5)
    assert y2001["tax"] == pytest.approx(0.5 * 0.238)
    assert row["unused_loss_carryforward"] == {"short_term": 0.0, "long_term": 0.0}


def test_d5_reinvested_distribution_opens_its_own_lot() -> None:
    tr = [1.0] * 68
    frac = [0.0] * 68
    frac[S0 + 1] = 0.1
    m = _market({"XLB": tr}, div_frac={"XLB": frac})
    eng = rsr.Engine(m, "T", S0, C)
    eng.trade(S0, {"XLB": 1.0})
    eng.mark(S0)
    before = eng.total(S0)
    eng.accrue(S0 + 1)
    assert eng.total(S0 + 1) == before
    lots = eng.run.ledger.lots["XLB"]
    assert [(lot.lot_id, lot.acquired) for lot in lots] == [(1, GRID[S0]), (2, GRID[S0 + 1])]
    assert lots[1].basis == pytest.approx(0.1 * before) and lots[1].units * 1.0 == lots[1].basis
    assert eng.run.ledger.distributions == [{"date": GRID[S0 + 1].isoformat(), "fund": "XLB",
                                             "amount": lots[1].basis, "new_lot": 2}]


def _one_fund_engine(e: int = S0 + 4) -> rsr.BookRun:
    """Buy XLB at s0 (TR 1.0); ex-date at s0+1 (TR 1.1, distribution share 0.1); sell to a
    half weight at s0+2; hold to the terminal close e."""
    tr = [1.0] * 68
    for i in range(S0 + 1, 68):
        tr[i] = 1.1
    frac = [0.0] * 68
    frac[S0 + 1] = 0.1
    m = _market({"XLB": tr}, div_frac={"XLB": frac})
    eng = rsr.Engine(m, "T", S0, C)
    for i in range(S0, e + 1):
        eng.accrue(i)
        if i == S0:
            eng.trade(i, {"XLB": 1.0})
        if i == S0 + 2:
            eng.trade(i, {"XLB": 0.5})
        eng.mark(i)
    return eng.finish(e)


def test_d5_one_fund_distribution_partial_sale_and_liquidation_reconcile() -> None:
    run = _one_fund_engine()
    v1 = 1.0 / (1.0 + C)  # bought at s0, basis v1 (1 + c) = 1.0
    w = 1.1 * v1  # value after the ex-date return; unchanged by the distribution split
    assert run.levels[1] == pytest.approx(w, rel=TOL)
    dist = 0.1 * w
    w2 = w * (1 - C) / (1 - C / 2)  # post-cost value of the partial sale
    sold = w - w2 / 2
    led = run.ledger
    assert led.purchases[0]["basis"] == pytest.approx(1.0, rel=TOL)
    assert led.distributions[0]["amount"] == pytest.approx(dist, rel=TOL)
    assert len(led.sales) == 1 and led.sales[0]["lot"] == 1  # FIFO: the oldest lot first
    assert led.sales[0]["value"] == pytest.approx(sold, rel=1e-12)
    assert led.sales[0]["basis"] == pytest.approx(sold / (0.9 * w), rel=1e-12)
    assert led.sales[0]["proceeds"] == pytest.approx(sold * (1 - C), rel=1e-12)
    open_lots = led.open_lots(run.final_levels)
    assert [o["lot"] for o in open_lots] == [1, 2]
    assert open_lots[0]["value"] == pytest.approx(0.9 * w - sold, rel=1e-12)
    assert open_lots[0]["basis"] == pytest.approx(1.0 - sold / (0.9 * w), rel=1e-12)
    assert (open_lots[1]["value"], open_lots[1]["basis"]) == pytest.approx((dist, dist), rel=1e-12)
    assert run.final_cash == pytest.approx(w2 / 2, rel=1e-12)
    assert sum(o["value"] for o in open_lots) + run.final_cash == pytest.approx(run.levels[-1])
    row = rsr.tax_row(run, ce.FLAT_23_8, True, GRID[S0], GRID[S0 + 4])
    gain_sale = sold * (1 - C) - sold / (0.9 * w)
    gain_liq = sum(o["value"] * (1 - C) - o["basis"] for o in open_lots)
    assert row["realised_gains"]["short_term"] == pytest.approx(gain_sale + gain_liq, rel=1e-9)
    # The old lot keeps its full basis while giving up the distribution, so the realised
    # result is a loss; it never offsets the distribution, and carries forward instead.
    assert gain_sale + gain_liq < 0
    assert row["total_tax_paid"] == pytest.approx(0.238 * dist, rel=1e-9)
    assert row["unused_loss_carryforward"]["short_term"] == pytest.approx(
        -(gain_sale + gain_liq), rel=1e-9)
    assert row["liquidation_cost"] == pytest.approx(C * sum(o["value"] for o in open_lots))
    assert row["terminal_proceeds_after_liquidation_cost_and_terminal_tax"] == pytest.approx(
        run.levels[-1] - row["liquidation_cost"] - row["total_tax_paid"], rel=1e-12)


def test_d5_annual_payments_on_31_december_and_terminal_tax_at_terminal_date(tmp_path: Path
                                                                            ) -> None:
    result = _run_e2e(tmp_path)
    for row in result["tax_stresses"]["rows"].values():
        for item in row.values():
            pays = item["annual_tax_payments"]
            assert [(p["year"], p["paid_on"]) for p in pays] == [(2000, "2000-12-31"),
                                                                 (2001, "2001-12-20")]
            terminal_tax = pays[-1]["tax"]
            flows = item["investor_flows"]
            assert flows[0] == ["2000-04-10", -1.0]
            assert flows[-1][0] == "2001-12-20"
            assert flows[-1][1] == pytest.approx(item["pre_tax_ending_value"]
                                                 - item["liquidation_cost"] - terminal_tax,
                                                 rel=1e-12)
            assert all(d != "2001-12-20" for d, _ in flows[:-1])  # deducted once only


def test_d5_terminal_liquidation_is_identical_for_sr_and_both_comparators(tmp_path: Path
                                                                         ) -> None:
    result = _run_e2e(tmp_path)
    for row in result["tax_stresses"]["rows"].values():
        assert set(row) == {"SR", "BH-QQQ", "BH-SPY"}
        for name, item in row.items():
            lots = result["lot_ledgers"][name]["open_lots_at_end"]
            assert item["liquidation_cost"] == pytest.approx(
                0.001 * sum(o["value"] for o in lots), rel=1e-12)
            assert item["investor_flows"][-1][0] == "2001-12-20"


def test_d5_trade_list_is_the_same_with_and_without_the_tax_computation() -> None:
    m = _market({t: _monthly(a) for t, a in SCENARIO.items()}, rate=3.0)
    run, months = rsr.simulate_sr(m, PARAMS)
    snapshot = copy.deepcopy((run.executions, months, run.levels))
    rsr.tax_report({"SR": run, "BH-QQQ": run, "BH-SPY": run}, GRID[S0], GRID[END])
    assert (run.executions, months, run.levels) == snapshot
    fresh, fresh_months = rsr.simulate_sr(m, PARAMS)
    assert (fresh.executions, fresh_months, fresh.levels) == snapshot


def test_d5_money_weighted_return_uses_every_tax_payment(tmp_path: Path) -> None:
    result = _run_e2e(tmp_path)
    item = result["tax_stresses"]["rows"]["ST37_LT23_8"]["SR"]
    flows = [(date.fromisoformat(d), Decimal(a)) for d, a in item["investor_flows"]]
    payments = [p for p in item["annual_tax_payments"] if p["paid_on"] != "2001-12-20"]
    assert payments and all([date.fromisoformat(p["paid_on"]), -p["tax"]] in
                            [[d, float(a)] for d, a in flows] for p in payments)
    rate = item["money_weighted_return"]["rate"]
    t0 = flows[0][0]
    npv = math.fsum(float(a) * (1 + rate) ** (-(d - t0).days / 365) for d, a in flows)
    assert abs(npv) < 1e-9
    without = [f for f in flows if f[0] != date(2000, 12, 31)]
    assert ce.money_weighted_return(without).rate != pytest.approx(rate, abs=1e-9)


def test_d5_unavailable_money_weighted_return_is_reported_with_its_reason() -> None:
    dead = rsr.BookRun("SR", [1.0, 0.0], [], rsr.LotLedger(), final_cash=0.0)
    alive = rsr.BookRun("BH-QQQ", [1.0, 1.1], [], rsr.LotLedger(), final_cash=1.1)
    rep = rsr.tax_report({"SR": dead, "BH-QQQ": alive, "BH-SPY": alive}, GRID[S0], GRID[END])
    sr = rep["rows"]["FLAT_23_8"]["SR"]
    assert sr["money_weighted_return"]["rate"] is None
    assert sr["money_weighted_return"]["unavailable_reason"] == "NO_ROOT_IN_BRACKET"
    assert sr["mwr_gap_to_BH-QQQ"] is None
    assert sr["mwr_gap_unavailable_reason"] == "SR money-weighted return unavailable"


def test_d5_non_qualified_row_differs_only_in_distribution_tax() -> None:
    run = _one_fund_engine(e=S0 + 30)  # spans 2000 and 2001
    q = rsr.tax_row(run, ce.ST37_LT23_8, True, GRID[S0], GRID[S0 + 30])
    n = rsr.tax_row(run, ce.ST37_LT23_8, False, GRID[S0], GRID[S0 + 30])
    assert q["realised_gains"] == n["realised_gains"]
    assert q["liquidation_cost"] == n["liquidation_cost"]
    for yq, yn in zip(q["years"], n["years"], strict=True):
        assert yq["qualified_distributions"] == yn["ordinary_distributions"]
        for k in ("short_term_taxable", "long_term_taxable", "cash_interest",
                  "short_term_carryforward", "long_term_carryforward"):
            assert yq[k] == yn[k]
        dist = yq["qualified_distributions"]
        assert yn["tax"] - yq["tax"] == pytest.approx((0.37 - 0.238) * dist, abs=1e-15)
    assert q["years"][0]["qualified_distributions"] > 0


def test_d5_lot_ledger_reconciles_to_the_gated_book_at_every_trade(tmp_path: Path) -> None:
    result = _run_e2e(tmp_path)
    for name, curve in result["curves"].items():
        lots = result["lot_ledgers"][name]["open_lots_at_end"]
        cash_rows = result["tax_stresses"]["rows"]["FLAT_23_8"][name]
        assert sum(o["value"] for o in lots) <= cash_rows["pre_tax_ending_value"] * (1 + 1e-12)
        assert curve["final_level"] == cash_rows["pre_tax_ending_value"]
    sr = result["lot_ledgers"]["SR"]
    assert sr["purchases"] and sr["sales"] and sr["distributions"] and sr["cash_interest"]


def test_d5_ledger_mismatch_stops() -> None:
    m = _market({"XLB": [1.0] * 68})
    eng = rsr.Engine(m, "T", S0, C)
    eng.trade(S0, {"XLB": 1.0})
    eng.run.ledger.lots["XLB"][0].units *= 0.5
    with pytest.raises(SystemExit, match="T: lot ledger for XLB differs from the book"):
        eng.reconcile(S0, "trade")


# --------------------------------------------------------------------------- full run


def test_run_writes_one_deterministic_json_with_the_item_15_contents(tmp_path: Path) -> None:
    a = _run_e2e(tmp_path, "a.json")
    b = json.loads((tmp_path / "a.json").read_text())
    _run_e2e(tmp_path, "c.json")
    c = json.loads((tmp_path / "c.json").read_text())
    b.pop("generated_utc")
    c.pop("generated_utc")
    assert b == c
    assert a["status"] == "COMPLETED"
    for key in ("inputs", "data_checks", "performance", "first_eligibility", "months", "curves",
                "gates_vs_BH-QQQ", "lot_ledgers", "tax_stresses", "multiplicity", "summary"):
        assert key in b
    assert set(b["curves"]) == {"SR", "BH-QQQ", "BH-SPY"}
    assert b["data_checks"]["calendar"]["session_list_sha256"]
    for t in rsr.FUNDS:
        assert {"coverage", "source", "tr_guards"} <= set(b["data_checks"]["funds"][t])
    month = b["months"][5]
    for key in ("scores", "hurdle", "eligible", "ranked_slots", "membership", "weights_before",
                "weights_after", "cash_weight_after", "turnover", "cost", "rule"):
        assert key in month
    assert set(b["tax_stresses"]["rows"]) == {"FLAT_23_8", "ST37_LT23_8",
                                              "ST37_LT23_8_NONQUALIFIED"}
    assert b["performance"] == {"start": "2000-04-10", "end": "2001-12-20", "sessions": 42,
                                "years": (date(2001, 12, 20) - date(2000, 4, 10)).days / 365.25}


def test_run_gates_use_the_docs23_code_and_report_signed_distances(tmp_path: Path) -> None:
    result = _run_e2e(tmp_path)
    m, _ = _load(tmp_path)  # the same synthetic files
    sr = ro.evaluate(m.base, S0, rsr.simulate_sr(m, PARAMS)[0].levels, OVERLAY)
    qqq = ro.evaluate(m.base, S0, ro.run_design(m.base, "BH-QQQ", S0, END, OVERLAY).levels,
                      OVERLAY)
    g = ro.gates(sr, qqq, OVERLAY)
    got = result["gates_vs_BH-QQQ"]
    assert got["pass"] == g["pass"] and got["sharpe"] == g["sharpe"]
    d = got["signed_distance_from_threshold"]
    assert d["sharpe"] == g["sharpe"]["value"] - g["sharpe"]["threshold"]
    assert d["max_drawdown"] == g["max_drawdown"]["threshold"] - g["max_drawdown"]["value"]
    assert d["cagr"] == g["cagr"]["value"] - g["cagr"]["threshold"]
    assert (d["sharpe"] >= 0) is g["sharpe"]["pass"]
    assert result["curves"]["BH-QQQ"]["full"]["sharpe"] == qqq.full.sharpe


def test_run_buy_and_hold_replay_equals_the_docs23_curve(tmp_path: Path) -> None:
    m, _ = _load(tmp_path)
    for asset in ("QQQ", "SPY"):
        run = rsr.simulate_buy_and_hold(m, asset, PARAMS)
        docs23 = ro.run_design(m.base, f"BH-{asset}", S0, END, OVERLAY)
        assert run.levels == docs23.levels
        assert run.trades == 1 and run.costs == pytest.approx(docs23.costs)


# --------------------------------------------------------------------------- pinning


def test_pinning_unset_input_hash_stops_before_any_portfolio_result(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data, sectors = _write(tmp_path, _spec())

    def boom(*_: Any, **__: Any) -> Any:
        raise AssertionError("strategy code reached")
    monkeypatch.setattr(rsr, "study", boom)
    monkeypatch.setattr(rsr, "load_and_check", boom)
    unset: dict[str, str | None] = _hashes(data, sectors)
    unset["QQQ.json"] = None
    with pytest.raises(SystemExit, match="QQQ.json: pinned SHA-256 is unset"):
        rsr.run(data, sectors, tmp_path / "o.json", PARAMS, expected_inputs=unset,
                expected_blobs=_blobs())
    record = json.loads((tmp_path / "o.json").read_text())
    assert record["status"] == "STOPPED" and record["stage"] == "pinning"
    assert "curves" not in record and "months" not in record


def test_pinning_wrong_input_hash_stops_before_any_portfolio_result(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data, sectors = _write(tmp_path, _spec())
    expected = _hashes(data, sectors)
    expected["XLC.json"] = "0" * 64
    monkeypatch.setattr(rsr, "study", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError))
    with pytest.raises(SystemExit, match="XLC.json: SHA-256 .* differs from the pinned value"):
        rsr.run(data, sectors, tmp_path / "o.json", PARAMS, expected_inputs=expected,
                expected_blobs=_blobs())
    (sectors / "XLC.json").unlink()
    with pytest.raises(SystemExit, match="XLC.json: input file missing"):
        rsr.run(data, sectors, tmp_path / "o.json", PARAMS, expected_inputs=expected,
                expected_blobs=_blobs())


def test_pinning_unset_or_wrong_code_blob_stops(tmp_path: Path) -> None:
    data, sectors = _write(tmp_path, _spec())
    assert rsr.PINNED_CODE_BLOBS["backend/scripts/research_overlays.py"] == (
        "9d9665e729a593377d5a756087523dd49eac022f")
    blobs = _blobs()
    blobs["backend/scripts/core_accumulation_backtest.py"] = None
    with pytest.raises(SystemExit, match="core_accumulation_backtest.py: pinned code blob is "
                                         "unset"):
        rsr.run(data, sectors, tmp_path / "o.json", PARAMS,
                expected_inputs=_hashes(data, sectors), expected_blobs=blobs)
    blobs = _blobs()
    blobs["backend/scripts/research_overlays.py"] = "f" * 40
    with pytest.raises(SystemExit, match="research_overlays.py: code blob .* differs"):
        rsr.run(data, sectors, tmp_path / "o.json", PARAMS,
                expected_inputs=_hashes(data, sectors), expected_blobs=blobs)


def test_pinning_cli_refuses_synthetic_files_against_the_pinned_constants(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data, sectors = _write(tmp_path, _spec())

    def boom(*_: Any, **__: Any) -> Any:
        raise AssertionError("strategy code reached")
    monkeypatch.setattr(rsr, "study", boom)
    monkeypatch.setattr(rsr, "load_and_check", boom)
    pinned = rsr.PINNED_INPUT_SHA256["QQQ.json"]
    with pytest.raises(SystemExit) as stop:
        rsr.main(["--data", str(data), "--sectors", str(sectors), "--out",
                  str(tmp_path / "o.json")])
    assert stop.value.code not in (0, None)
    assert re.fullmatch(rf"QQQ\.json: SHA-256 [0-9a-f]{{64}} differs from the pinned value "
                        rf"{pinned}", str(stop.value.code))
    record = json.loads((tmp_path / "o.json").read_text())
    assert record["status"] == "STOPPED" and record["stage"] == "pinning"
    assert "curves" not in record and "months" not in record
    with pytest.raises(SystemExit) as usage:
        rsr.main(["--data", str(data), "--sectors", str(sectors), "--out", "x", "--admit"])
    assert usage.value.code == 2


def test_pinned_constants_are_complete_and_match_the_executed_dependencies() -> None:
    hashes = rsr.PINNED_INPUT_SHA256
    assert list(hashes) == list(rsr.INPUT_FILES) and len(hashes) == 14
    assert set(hashes) == {"QQQ.json", "SPY.json", "DTB3.csv", "XLB.json", "XLE.json",
                           "XLF.json", "XLI.json", "XLK.json", "XLP.json", "XLU.json",
                           "XLV.json", "XLY.json", "XLRE.json", "XLC.json"}
    for name, value in hashes.items():
        assert value is not None and re.fullmatch(r"[0-9a-f]{64}", value), name
    blobs = rsr.PINNED_CODE_BLOBS
    assert set(blobs) == {"backend/scripts/research_overlays.py",
                          "backend/scripts/core_accumulation_backtest.py",
                          "backend/src/swing_trading_assistant/strategy/capital_eligibility.py"}
    for name, value in blobs.items():
        assert value is not None and re.fullmatch(r"[0-9a-f]{40}", value), name
    assert rsr.verify_code_blobs(rsr.PINNED_CODE_BLOBS) == blobs


# --------------------------------------------------------------------------- admission mode

FORBIDDEN = re.compile(r"score|hurdle|rank|member|weight|turnover|sharpe|drawdown|gate|cagr|"
                       r"level|return|portfolio|month|slot|curve|tax|cost", re.IGNORECASE)


def _keys(obj: Any) -> list[str]:
    if isinstance(obj, dict):
        return [k for k in obj] + [x for v in obj.values() for x in _keys(v)]
    if isinstance(obj, list):
        return [x for v in obj for x in _keys(v)]
    return []


def _manifest(path: Path, hashes: dict[str, str | None]) -> Path:
    path.write_text("".join(f"{h}  {n}\n" for n, h in hashes.items()))
    return path


def test_admission_mode_validates_against_the_manifest_and_writes_the_data_record(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data, sectors = _write(tmp_path, _spec())
    manifest = _manifest(tmp_path / "manifest.sha256", _hashes(data, sectors))

    def boom(*_: Any, **__: Any) -> Any:
        raise AssertionError("admission reached strategy code")
    for name in ("scheduled_evaluations", "eligibility_table", "is_eligible", "momentum_score",
                 "cash_hurdle", "rank_slots", "trade_rule", "simulate_sr",
                 "simulate_buy_and_hold", "study", "tax_report", "tax_row", "Engine",
                 "gate_distances"):
        monkeypatch.setattr(rsr, name, boom)
    for name in ("rebalance", "simulate", "run_design", "evaluate", "gates", "cash_return",
                 "o3_target"):
        monkeypatch.setattr(ro, name, boom)
    for name in ("simulate_taxes", "money_weighted_return"):
        monkeypatch.setattr(ce, name, boom)
    out = tmp_path / "admission.json"
    record = rsr.admit(data, sectors, manifest, out, PARAMS)
    assert record["status"] == "ADMITTED"
    written = json.loads(out.read_text())
    assert written["inputs"]["XLRE.json"]["matches"] == "manifest"
    assert written["data_checks"]["calendar"]["sessions"] == 68
    assert written["data_checks"]["funds"]["XLF"]["event_record"]["representation"] == "dividend"
    assert written["data_checks"]["dtb3"]["covers_first_grid_session"] is True


def test_admission_mode_output_holds_no_strategy_figure(tmp_path: Path) -> None:
    data, sectors = _write(tmp_path, _spec())
    manifest = _manifest(tmp_path / "manifest.sha256", _hashes(data, sectors))
    rsr.admit(data, sectors, manifest, tmp_path / "a.json", PARAMS)
    written = json.loads((tmp_path / "a.json").read_text())
    bad = [k for k in _keys(written) if FORBIDDEN.search(k)]
    assert bad == []
    assert FORBIDDEN.search("total_return") and FORBIDDEN.search("weights_after")  # the net works


def test_admission_mode_failed_admission_is_recorded_as_a_data_fault(tmp_path: Path) -> None:
    data, sectors = _write(tmp_path, _spec())
    hashes = _hashes(data, sectors)
    hashes["XLK.json"] = "a" * 64
    manifest = _manifest(tmp_path / "manifest.sha256", hashes)
    with pytest.raises(SystemExit, match="XLK.json: SHA-256 .* differs from the manifest"):
        rsr.admit(data, sectors, manifest, tmp_path / "bad.json", PARAMS)
    rec = json.loads((tmp_path / "bad.json").read_text())
    assert rec["status"] == "DATA_FAULT" and "XLK.json" in rec["fault"]
    # A data fault inside the files: hashes match the manifest, coverage fails.
    (tmp_path / "two").mkdir()
    data, sectors = _write(tmp_path / "two", _mutated(XLE=_drop(GRID[40])))
    manifest = _manifest(tmp_path / "m2.sha256", _hashes(data, sectors))
    with pytest.raises(SystemExit, match="XLE: missing required session"):
        rsr.admit(data, sectors, manifest, tmp_path / "bad2.json", PARAMS)
    rec = json.loads((tmp_path / "bad2.json").read_text())
    assert rec["status"] == "DATA_FAULT"
    assert rec["fault"] == f"XLE: missing required session {GRID[40]}"
    assert "calendar" in rec["data_checks"]  # the checks done before the fault are kept
    # The CLI uses the frozen canonical grid, which this synthetic grid fails: also a data
    # fault, recorded, with a non-zero exit.
    with pytest.raises(SystemExit) as stop:
        rsr.main(["--admit", "--manifest", str(manifest), "--data", str(data), "--sectors",
                  str(sectors), "--out", str(tmp_path / "bad3.json")])
    assert stop.value.code not in (0, None)
    rec = json.loads((tmp_path / "bad3.json").read_text())
    assert rec["status"] == "DATA_FAULT" and rec["fault"].startswith("session grid:")


def test_admission_mode_manifest_must_name_exactly_the_fourteen_files(tmp_path: Path) -> None:
    data, sectors = _write(tmp_path, _spec())
    hashes = _hashes(data, sectors)
    hashes.pop("XLY.json")
    manifest = _manifest(tmp_path / "m.sha256", hashes)
    with pytest.raises(SystemExit, match=r"missing \['XLY.json'\]"):
        rsr.admit(data, sectors, manifest, tmp_path / "x.json", PARAMS)
    assert json.loads((tmp_path / "x.json").read_text())["status"] == "DATA_FAULT"
