"""C2 wiring (docs/26 items 1, 2, 15-18, sections 2-4): loaders, admission, pinning, the study.

Synthetic fixtures only: every Yahoo chart file and DTB3 file is written by the test into a
temporary directory. No market data file under ``backups/`` is opened.
"""

from __future__ import annotations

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
from scripts import research_a2 as a2
from scripts import research_etf_trend as et
from scripts import research_overlays as ro
from swing_trading_assistant.strategy import capital_eligibility as ce

# --------------------------------------------------------------------------- synthetic grid
#
# Weekdays 2002-01-02 .. 2004-12-31 (no holidays). Performance January 2003 .. December 2004 (s0
# is the first January 2003 session, 2003-01-01 here), two sub-windows. The XLF event window is
# September 2003.


def _weekdays(a: date, b: date) -> list[date]:
    out, d = [], a
    while d <= b:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


GRID = _weekdays(date(2002, 1, 2), date(2004, 12, 31))
OVERLAY = replace(ro.FROZEN, warmup_start=(2002, 1), performance_start=(2003, 1),
                  performance_end=(2004, 12),
                  sub_windows=(("2003-01..2003-12", (2003, 1), (2003, 12)),
                               ("2004-01..2004-12", (2004, 1), (2004, 12))))
EVENT = date(2003, 9, 15)
PARAMS = et.Params(overlay=OVERLAY,
                   grid=et.GridSpec(first=GRID[0], last=GRID[-1], sessions=len(GRID)),
                   event_window=(date(2003, 9, 1), date(2003, 9, 30)))
LATE_START = date(2002, 6, 3)  # EEM: a late fund


def _ts(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, 14, 30, tzinfo=UTC).timestamp())


@dataclass
class Fund:
    dates: list[date]
    open: list[float | None]
    high: list[float | None]
    low: list[float | None]
    close: list[float | None]
    dividends: dict[date, float] = field(default_factory=dict)
    splits: dict[date, str] = field(default_factory=dict)
    adj: list[float | None] | None = None


def _adj(f: Fund) -> list[float | None]:
    keep = [k for k, c in enumerate(f.close) if c is not None]
    dates = [f.dates[k] for k in keep]
    close = [float(f.close[k]) for k in keep]  # type: ignore[arg-type]
    tr = cb.total_return_index(dates, close, f.dividends)
    out: list[float | None] = [None] * len(f.close)
    for k, t in zip(keep, tr, strict=True):
        out[k] = t * close[0]
    return out


def _yahoo(symbol: str, f: Fund) -> dict[str, Any]:
    return {"chart": {"result": [{
        "meta": {"symbol": symbol},
        "timestamp": [_ts(d) for d in f.dates],
        "events": {
            "dividends": {f"{_ts(d)}": {"amount": a, "date": _ts(d)}
                          for d, a in f.dividends.items()},
            "splits": {str(_ts(d)): {"date": _ts(d), "splitRatio": r}
                       for d, r in f.splits.items()},
        },
        "indicators": {"quote": [{"open": f.open, "high": f.high, "low": f.low,
                                  "close": f.close}],
                       "adjclose": [{"adjclose": f.adj if f.adj is not None else _adj(f)}]},
    }]}}


def _walk(dates: list[date], seed: int) -> Fund:
    rng = random.Random(seed)
    o, h, lo, c = [], [], [], []
    prev = 40.0 + seed
    drift = 0.0
    for k in range(len(dates)):
        if k % 90 == 0:
            drift = rng.choice([-0.002, 0.001, 0.003, 0.005])
        op = prev * math.exp(rng.gauss(0.0, 0.004))
        cl = op * math.exp(rng.gauss(drift, 0.012))
        o.append(op)
        h.append(max(op, cl) * math.exp(abs(rng.gauss(0.0, 0.004))))
        lo.append(min(op, cl) * math.exp(-abs(rng.gauss(0.0, 0.004))))
        c.append(cl)
        prev = cl
    divs = {d: round(0.003 * c[k], 4) for k, d in enumerate(dates)
            if d.month in (3, 6, 9, 12) and 15 <= d.day <= 19 and d.weekday() == 2}
    return Fund(list(dates), list(o), list(h), list(lo), list(c), divs)


def _spec(xlf: str = "split") -> dict[str, Fund]:
    spec: dict[str, Fund] = {}
    for n, t in enumerate(et.FUNDS):
        if t == "SPY":
            dates = [date(2001, 12, 28), date(2001, 12, 31), *GRID]  # pre-grid sessions
        elif t == "EEM":
            dates = [d for d in GRID if d >= LATE_START]
        else:
            dates = list(GRID)
        spec[t] = _walk(dates, 10 + 3 * n)
    f = spec["XLF"]
    k = f.dates.index(EVENT)
    if xlf == "split":
        # The source represents the event as a split entry; every earlier price is already
        # adjusted to post-event units, so the series is continuous (docs/25 section 2.1).
        f.splits[EVENT] = "1231:1000"
    else:
        # ...or as a 14 % dividend with the matching drop in the unadjusted prices.
        prev = f.close[k - 1]
        assert prev is not None
        for name in ("open", "high", "low", "close"):
            col = getattr(f, name)
            for j in range(k, len(col)):
                col[j] = col[j] * 0.86
        f.dividends[EVENT] = round(0.14 * prev, 4)
    return spec


def _write(root: Path, spec: dict[str, Fund]) -> tuple[Path, Path, Path]:
    dirs = [root / "data", root / "sectors", root / "etfs"]
    for d in dirs:
        d.mkdir(exist_ok=True)
    for t, f in spec.items():
        folder = (dirs[0] if t in ("QQQ", "SPY") else dirs[1] if t in et.SECTOR_FUNDS
                  else dirs[2])
        (folder / f"{t}.json").write_text(json.dumps(_yahoo(t, f)))
    rows = ["observation_date,DTB3"]
    for d in _weekdays(date(2001, 12, 3), date(2004, 12, 31)):
        rows.append(f"{d.isoformat()},1.50")
    (dirs[0] / "DTB3.csv").write_text("\n".join(rows) + "\n")
    return dirs[0], dirs[1], dirs[2]


def _hashes(dirs: tuple[Path, Path, Path]) -> dict[str, str | None]:
    return {n: et.rsr.file_sha256(p) for n, p in et.input_paths(*dirs).items()}


def _blobs() -> dict[str, str | None]:
    return {n: et.rsr.git_blob(p) for n, p in et.code_paths().items()}


def _manifest(path: Path, hashes: dict[str, str | None]) -> Path:
    path.write_text("".join(f"{h}  {n}\n" for n, h in hashes.items()))
    return path


def _load(tmp_path: Path, spec: dict[str, Fund] | None = None
          ) -> tuple[et.EtfMarket, dict[str, Any]]:
    dirs = _write(tmp_path, spec or _spec())
    record: dict[str, Any] = {}
    return et.load_and_check(*dirs, PARAMS, record), record


def _admitted(tmp_path: Path, spec: dict[str, Fund] | None = None
              ) -> tuple[tuple[Path, Path, Path], dict[str, Any]]:
    dirs = _write(tmp_path, spec or _spec())
    manifest = _manifest(tmp_path / "manifest.sha256", _hashes(dirs))
    record = et.admit(*dirs, manifest, tmp_path / "admission.json", PARAMS)
    return dirs, record


_E2E: dict[str, Any] = {}


def _e2e(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    if "out" not in _E2E:
        root = tmp_path_factory.mktemp("e2e")
        dirs, record = _admitted(root)
        _E2E["out"] = et.run(*dirs, root / "out.json", PARAMS, expected_inputs=_hashes(dirs),
                             expected_blobs=_blobs(),
                             expected_admission=record["frozen_figures_for_pinning"])
        _E2E["written"] = json.loads((root / "out.json").read_text())
        _E2E["dirs"] = dirs
    return _E2E


def _mutated(**changes: Any) -> dict[str, Fund]:
    spec = _spec()
    for t, fn in changes.items():
        fn(spec[t])
    return spec


# --------------------------------------------------------------------------- items 1, 2


def test_universe_is_the_frozen_nineteen_in_the_registered_order() -> None:
    assert et.FUNDS == ("SPY", "QQQ", "DIA", "IWM", "EFA", "EEM", "XLB", "XLE", "XLF", "XLI",
                        "XLK", "XLP", "XLU", "XLV", "XLY", "TLT", "IEF", "LQD", "IYR")
    assert len(set(et.FUNDS)) == 19 and "GLD" not in et.FUNDS and "XOP" not in et.FUNDS
    assert len(et.INPUT_FILES) == 20 and et.INPUT_FILES[:3] == ("QQQ.json", "SPY.json",
                                                                 "DTB3.csv")


def test_market_bars_are_in_the_registered_order(tmp_path: Path) -> None:
    market, _ = _load(tmp_path)
    assert tuple(market.bars) == et.FUNDS


def test_loader_cap_drops_everything_after_2021_12_31(tmp_path: Path) -> None:
    dates = [date(2021, 12, 30), date(2021, 12, 31), date(2022, 1, 3), date(2022, 1, 4)]
    f = Fund(dates, [10.0] * 4, [11.0] * 4, [9.0] * 4, [10.0] * 4,
             {date(2022, 1, 3): 0.1}, {date(2022, 1, 4): "2:1"})
    path = tmp_path / "SPY.json"
    path.write_text(json.dumps(_yahoo("SPY", f)))
    raw = et.read_raw_bars(path, "SPY")
    assert date(2021, 12, 31) == et.CAP_DATE
    assert raw.dates == dates[:2] and raw.dividends == [] and raw.splits == []
    assert raw.cap == {"file": "SPY.json", "cap": "2021-12-31", "kept": 2, "dropped": 2,
                       "first_dropped": "2022-01-03", "last_dropped": "2022-01-04",
                       "dividends_dropped": 1, "splits_dropped": 1}


def test_grid_figures_are_checked_and_a_wrong_count_stops(tmp_path: Path) -> None:
    market, record = _load(tmp_path)
    cal = record["calendar"]
    s0 = GRID.index(date(2003, 1, 1))
    assert (cal["first"], cal["last"], cal["sessions"]) == (
        GRID[0].isoformat(), GRID[-1].isoformat(), len(GRID))
    assert cal["performance_first"] == "2003-01-01"
    assert cal["performance_sessions"] == len(GRID) - s0
    assert cal["performance_daily_intervals"] == len(GRID) - s0 - 1
    assert cal["session_list_sha256"] == et.rsr.calendar_sha256(GRID)
    assert et.GridSpec() == et.GridSpec(date(1999, 3, 10), date(2021, 12, 31), 5743)
    bad = replace(PARAMS, grid=replace(PARAMS.grid, sessions=len(GRID) + 1))
    with pytest.raises(SystemExit, match="session grid"):
        et.load_and_check(*_write(tmp_path, _spec()), bad, {})


def test_late_fund_coverage_and_coverage_based_eligibility(tmp_path: Path) -> None:
    market, record = _load(tmp_path)
    cov = record["funds"]["EEM"]["coverage"]
    first = GRID.index(LATE_START)
    assert cov["first_observed_session"] == LATE_START.isoformat()
    assert cov["pre_inception_grid_sessions"] == first
    assert cov["first_eligible_session"] == GRID[first + 200].isoformat()
    assert market.bars["EEM"].first_index == first
    assert all(math.isnan(x) for x in market.bars["EEM"].close[:first])
    spy = record["funds"]["SPY"]["coverage"]
    assert spy["observations_before_first_grid_session"] == 2  # ignored for coverage
    assert spy["first_eligible_session"] == GRID[200].isoformat()


def _set(field_: str, k: int, value: float | None) -> Any:
    def fn(f: Fund) -> None:
        getattr(f, field_)[k] = value
    return fn


@pytest.mark.parametrize("change, message", [
    (_set("low", 300, 1e6), "XLK: invalid bar on"),  # low above the close
    (_set("high", 300, 1.0), "XLK: invalid bar on"),  # high below the open
    (_set("open", 300, None), "XLK: null value on required session"),
    (_set("open", 300, math.nan), "XLK: invalid open nan"),
    (_set("high", 300, -1.0), "XLK: invalid high -1.0"),
])
def test_bar_validity_on_every_required_bar(tmp_path: Path, change: Any, message: str) -> None:
    with pytest.raises(SystemExit, match=message):
        _load(tmp_path, _mutated(XLK=change))


def test_timestamps_and_array_lengths_are_checked_before_filtering(tmp_path: Path) -> None:
    def short(f: Fund) -> None:
        f.high = f.high[:-1]
    with pytest.raises(SystemExit, match=r"IEF: timestamp \(\d+\) and price array lengths"):
        _load(tmp_path, _mutated(IEF=short))


@pytest.mark.parametrize("change, message", [
    (lambda f: (f.dates.pop(400), f.open.pop(400), f.high.pop(400), f.low.pop(400),
                f.close.pop(400)), "TLT: missing required session"),
    (lambda f: (f.dates.insert(401, f.dates[400]), f.open.insert(401, 1.0),
                f.high.insert(401, 1.0), f.low.insert(401, 1.0), f.close.insert(401, 1.0)),
     "TLT: duplicate session"),
    (lambda f: f.dividends.update({date(2003, 3, 15): 0.1}),
     "TLT: dividend ex-date 2003-03-15 inside the grid range has no grid session"),
])
def test_coverage_faults_stop(tmp_path: Path, change: Any, message: str) -> None:
    with pytest.raises(SystemExit, match=message):
        _load(tmp_path, _mutated(TLT=change))


def test_pre_inception_absence_of_a_late_fund_does_not_stop_but_a_gap_does(tmp_path: Path
                                                                            ) -> None:
    _load(tmp_path)  # EEM has nothing before 2002-06-03: fine

    def gap(f: Fund) -> None:
        for col in (f.dates, f.open, f.high, f.low, f.close):
            col.pop(5)
    (tmp_path / "g").mkdir()
    with pytest.raises(SystemExit, match="EEM: missing required session"):
        _load(tmp_path / "g", _mutated(EEM=gap))


def test_split_adjusted_ohlc_are_used_as_given_and_never_readjusted(tmp_path: Path) -> None:
    spec = _spec()
    spec["XLK"].splits[date(2003, 6, 16)] = "2:1"  # recorded; the prices are already adjusted
    market, record = _load(tmp_path, spec)
    k = GRID.index(date(2003, 6, 16))
    src = spec["XLK"]
    bars = market.bars["XLK"]
    for name in ("open", "high", "low", "close"):
        assert getattr(bars, name)[k - 1:k + 2] == getattr(src, name)[k - 1:k + 2]
    assert record["funds"]["XLK"]["source"]["split_entries"] == [["2003-06-16", "2:1"]]
    # A source that had NOT adjusted its prices for the split would jump 50 %: the docs/22
    # one-day move guard stops it.
    raw = _spec()
    raw["XLK"].splits[date(2003, 6, 16)] = "2:1"
    for name in ("open", "high", "low", "close"):
        col = getattr(raw["XLK"], name)
        for j in range(k):
            col[j] = col[j] * 2
    (tmp_path / "raw").mkdir()
    with pytest.raises(SystemExit, match="XLK: single-day close move"):
        _load(tmp_path / "raw", raw)


def test_xlf_event_split_representation_reconciles_without_a_distribution(tmp_path: Path
                                                                          ) -> None:
    market, record = _load(tmp_path, _spec("split"))
    ev = record["funds"]["XLF"]["event_record"]
    # the window also holds an ordinary quarterly dividend, as the real one does
    assert ev["representation"] == "dividend+split"
    assert ev["split_entries"] == [[EVENT.isoformat(), "1231:1000"]]
    assert abs(ev["discrepancy_across_window"]) <= ev["tolerance"]
    k = GRID.index(EVENT)
    assert k not in market.bars["XLF"].dividends  # the split is no distribution
    # held across the event: same quantity, continuous marks, no distribution in either stage
    s0 = GRID.index(date(2003, 1, 1))
    xlf = market.bars["XLF"]
    flat = et.FundBars(xlf.open, xlf.high, xlf.low, xlf.close, xlf.dividends, xlf.first_index)
    data = {"XLF": flat}
    sleeve = et.run_sleeve(data, market.base.cash, s0, len(GRID) - 1)
    held_over = [p for p in sleeve.quantities.get(k - 1, {}) if p in sleeve.quantities.get(k, {})]
    for p in held_over:
        assert sleeve.quantities[k - 1][p] == sleeve.quantities[k][p]
    assert not [d for d in sleeve.distributions if d.session == k]


def test_xlf_event_dividend_representation_is_one_distribution(tmp_path: Path) -> None:
    market, record = _load(tmp_path, _spec("dividend"))
    ev = record["funds"]["XLF"]["event_record"]
    assert ev["representation"] == "dividend"
    k = GRID.index(EVENT)
    amount = market.bars["XLF"].dividends[k]
    # a synthetic holder of XLF across the event: credited once, in both stages and the tax
    # inventory, and the stage-2 reconciliation holds on the ex-date
    n = len(GRID)
    close = [50.0 + 0.05 * j for j in range(n)]
    for j in range(k, n):
        close[j] -= 50.0 * 0.0  # unchanged prices: only the entitlement matters here
    bars = et.FundBars(close, [c + 0.05 for c in close], [c - 0.05 for c in close], close,
                       {k: amount}, 0)
    s0 = k - 20
    sleeve = et.run_sleeve({"XLF": bars}, [1.0] * n, s0, n - 1)
    assert [d.session for d in sleeve.distributions] == [k]
    inp = et.Stage2Inputs(GRID, market.base.tr["QQQ"], market.bars["QQQ"].close,
                          [1.0] * n, {"XLF": close, "QQQ": market.bars["QQQ"].close},
                          {"XLF": {k: amount}, "QQQ": market.bars["QQQ"].dividends})
    res = et.reconstruct(sleeve, inp)
    assert [d["session"] for d in res.distributions] == [k]
    xlf_tax = [d for d in res.tax.distributions if d["fund"] == "XLF"]
    assert len(xlf_tax) == 1 and xlf_tax[0]["amount"] == res.distributions[0]["amount"]


def test_xlf_event_without_any_entry_stops(tmp_path: Path) -> None:
    spec = _spec("split")
    spec["XLF"].splits.clear()
    spec["XLF"].dividends = {d: a for d, a in spec["XLF"].dividends.items() if d.month != 9
                             or d.year != 2003}
    with pytest.raises(SystemExit, match="XLF: the source shows no dividend or split entry"):
        _load(tmp_path, spec)


def test_dtb3_starting_after_the_first_grid_session_stops(tmp_path: Path) -> None:
    dirs = _write(tmp_path, _spec())
    rows = ["observation_date,DTB3"] + [f"{d.isoformat()},1.0"
                                        for d in _weekdays(date(2002, 2, 1), date(2004, 12, 31))]
    (dirs[0] / "DTB3.csv").write_text("\n".join(rows) + "\n")
    with pytest.raises(SystemExit, match="DTB3 starts"):
        et.load_and_check(*dirs, PARAMS, {})


# --------------------------------------------------------------------------- admission (18)

FORBIDDEN = re.compile(r"breakout|atr\b|rank|position|fund(ing|ed)|weight|turnover|sharpe|"
                       r"drawdown|gate|cagr|level|return|portfolio|curve|tax|cost|equity|signal|"
                       r"reservation|score", re.IGNORECASE)


def _keys(obj: Any) -> list[str]:
    if isinstance(obj, dict):
        return [k for k in obj] + [x for v in obj.values() for x in _keys(v)]
    if isinstance(obj, list):
        return [x for v in obj for x in _keys(v)]
    return []


def test_admission_mode_computes_no_strategy_figure(tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: Any, **__: Any) -> Any:
        raise AssertionError("admission reached strategy code")
    for name in ("run_sleeve", "reconstruct", "provisional_reservation", "close_reservation",
                 "buy_and_hold", "study", "tax_report", "tax_row", "stage2_inputs"):
        monkeypatch.setattr(et, name, boom)
    for name in ("wilder_atr", "sma", "trend_following"):
        monkeypatch.setattr(a2, name, boom)
    for name in ("rebalance", "simulate", "run_design", "evaluate", "gates", "sharpe"):
        monkeypatch.setattr(ro, name, boom)
    for name in ("simulate_taxes", "money_weighted_return"):
        monkeypatch.setattr(ce, name, boom)
    _, record = _admitted(tmp_path)
    assert record["status"] == "ADMITTED"
    written = json.loads((tmp_path / "admission.json").read_text())
    assert written["inputs"]["EEM.json"]["matches"] == "manifest"
    cov = written["data_checks"]["funds"]["EEM"]["coverage"]
    assert cov["first_eligible_session"] == GRID[GRID.index(LATE_START) + 200].isoformat()
    assert written["frozen_figures_for_pinning"]["coverage"]["EEM"] == {
        "first_observed_session": LATE_START.isoformat(),
        "first_grid_session": LATE_START.isoformat(),
        "required_grid_sessions": len(GRID) - GRID.index(LATE_START),
        "first_eligible_session": cov["first_eligible_session"]}


def test_admission_mode_output_holds_no_strategy_key(tmp_path: Path) -> None:
    _admitted(tmp_path)
    written = json.loads((tmp_path / "admission.json").read_text())
    blobs = written.pop("code_blobs")  # file paths (total_return.py), not figures
    assert "backend/scripts/research_etf_trend.py" in blobs
    bad = [k for k in _keys(written) if FORBIDDEN.search(k)]
    assert bad == []
    assert FORBIDDEN.search("total_return") and FORBIDDEN.search("first_actual_signal")


def test_admission_mode_failed_admission_is_recorded_as_a_data_fault(tmp_path: Path) -> None:
    dirs = _write(tmp_path, _spec())
    hashes = _hashes(dirs)
    hashes["LQD.json"] = "a" * 64
    manifest = _manifest(tmp_path / "m.sha256", hashes)
    with pytest.raises(SystemExit, match="LQD.json: SHA-256 .* differs from the manifest"):
        et.admit(*dirs, manifest, tmp_path / "bad.json", PARAMS)
    rec = json.loads((tmp_path / "bad.json").read_text())
    assert rec["status"] == "DATA_FAULT" and "LQD.json" in rec["fault"]
    hashes.pop("LQD.json")
    with pytest.raises(SystemExit, match=r"missing \['LQD.json'\]"):
        et.admit(*dirs, _manifest(tmp_path / "m2.sha256", hashes), tmp_path / "b2.json",
                 PARAMS)
    # the CLI uses the frozen canonical grid, which this synthetic grid fails: a data fault
    good = _manifest(tmp_path / "m3.sha256", _hashes(dirs))
    with pytest.raises(SystemExit) as stop:
        et.main(["--admit", "--manifest", str(good), "--data", str(dirs[0]), "--sectors",
                 str(dirs[1]), "--etfs", str(dirs[2]), "--out", str(tmp_path / "b3.json")])
    assert stop.value.code not in (0, None)
    rec = json.loads((tmp_path / "b3.json").read_text())
    assert rec["status"] == "DATA_FAULT" and rec["fault"].startswith("session grid:")


# --------------------------------------------------------------------------- pinning (18)


def test_pinned_constants_are_complete_and_match_the_admission_record() -> None:
    """docs/26 section 4 step 6: the pins equal the retained admission record, value for value."""
    # A byte-identical copy of docs/reviews/data/2026-12-16-c2-data-admission.json, kept
    # beside the tests because the test image holds backend/ only. Its SHA-256 is the one
    # docs/26 section 2.2 records for the admission record.
    path = Path(__file__).resolve().parent / "fixtures" / "c2-data-admission-2026-12-16.json"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "91fd87f5d016befd8bead77e85b22a905646e0d4086753e330b78323bb44634d")
    record = json.loads(path.read_text())
    assert record["status"] == "ADMITTED"
    assert tuple(et.PINNED_INPUT_SHA256) == et.INPUT_FILES
    assert {n: v["sha256"] for n, v in record["inputs"].items()} == et.PINNED_INPUT_SHA256
    assert all(re.fullmatch(r"[0-9a-f]{64}", v or "") for v in et.PINNED_INPUT_SHA256.values())
    assert set(et.PINNED_CODE_BLOBS) == set(et.code_paths())
    assert {n: record["code_blobs"][n] for n in et.PINNED_CODE_BLOBS} == et.PINNED_CODE_BLOBS
    # the executed dependencies are the pinned ones
    assert et.verify_code_blobs(et.PINNED_CODE_BLOBS) == et.PINNED_CODE_BLOBS
    assert record["frozen_figures_for_pinning"] == et.PINNED_ADMISSION
    assert set(et.PINNED_ADMISSION["coverage"]) == set(et.FUNDS)


def test_pinning_unset_or_wrong_values_stop_before_any_result(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dirs, record = _admitted(tmp_path)
    frozen = record["frozen_figures_for_pinning"]

    def boom(*_: Any, **__: Any) -> Any:
        raise AssertionError("strategy code reached")
    monkeypatch.setattr(et, "study", boom)
    blobs = _blobs()
    blobs["backend/scripts/research_a2.py"] = None
    with pytest.raises(SystemExit, match="research_a2.py: pinned code blob is unset"):
        et.run(*dirs, tmp_path / "o.json", PARAMS, expected_inputs=_hashes(dirs),
               expected_blobs=blobs, expected_admission=frozen)
    blobs["backend/scripts/research_a2.py"] = "f" * 40
    with pytest.raises(SystemExit, match="research_a2.py: code blob .* differs"):
        et.run(*dirs, tmp_path / "o.json", PARAMS, expected_inputs=_hashes(dirs),
               expected_blobs=blobs, expected_admission=frozen)
    hashes = _hashes(dirs)
    hashes["EEM.json"] = None
    with pytest.raises(SystemExit, match="EEM.json: pinned SHA-256 is unset"):
        et.run(*dirs, tmp_path / "o.json", PARAMS, expected_inputs=hashes,
               expected_blobs=_blobs(), expected_admission=frozen)
    rec = json.loads((tmp_path / "o.json").read_text())
    assert rec["status"] == "STOPPED" and rec["stage"] == "pinning"
    unset = dict(frozen, coverage=None)
    with pytest.raises(SystemExit, match="frozen admission figure coverage is unset"):
        et.run(*dirs, tmp_path / "o.json", PARAMS, expected_inputs=_hashes(dirs),
               expected_blobs=_blobs(), expected_admission=unset)
    assert json.loads((tmp_path / "o.json").read_text())["stage"] == "pinning"
    wrong = dict(frozen, performance_sessions=frozen["performance_sessions"] + 1)
    with pytest.raises(SystemExit, match="admission figure performance_sessions .* differs"):
        et.run(*dirs, tmp_path / "o.json", PARAMS, expected_inputs=_hashes(dirs),
               expected_blobs=_blobs(), expected_admission=wrong)
    rec = json.loads((tmp_path / "o.json").read_text())
    assert rec["status"] == "STOPPED" and rec["stage"] == "data checks"
    assert "curves" not in rec


def test_pinning_cli_refuses_synthetic_files_against_the_pinned_constants(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dirs = _write(tmp_path, _spec())
    monkeypatch.setattr(et, "load_and_check", lambda *_a, **_k: (_ for _ in ()).throw(
        AssertionError("data read")))
    with pytest.raises(SystemExit) as stop:
        et.main(["--data", str(dirs[0]), "--sectors", str(dirs[1]), "--etfs", str(dirs[2]),
                 "--out", str(tmp_path / "o.json")])
    assert re.fullmatch(r"QQQ\.json: SHA-256 [0-9a-f]{64} differs from the pinned value "
                        + et.PINNED_INPUT_SHA256["QQQ.json"], str(stop.value.code))
    rec = json.loads((tmp_path / "o.json").read_text())
    assert rec["status"] == "STOPPED" and rec["stage"] == "pinning"
    assert "curves" not in rec
    with pytest.raises(SystemExit) as usage:
        et.main(["--data", "d", "--sectors", "s", "--etfs", "e", "--out", "x", "--admit"])
    assert usage.value.code == 2


def test_command_line_has_no_tuning_flags() -> None:
    import argparse

    seen: list[str] = []
    original = argparse.ArgumentParser.add_argument

    def spy(self: argparse.ArgumentParser, *names: str, **kw: Any) -> Any:
        seen.extend(names)
        return original(self, *names, **kw)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(argparse.ArgumentParser, "add_argument", spy)
        with pytest.raises(SystemExit):
            et.main(["--help"])
    assert sorted(seen) == sorted(["-h", "--help", "--data", "--sectors", "--etfs", "--out",
                                   "--admit", "--manifest"])


# --------------------------------------------------------------------------- the study


def test_e2e_run_completes_with_gates_comparators_and_tax_rows(
        tmp_path_factory: pytest.TempPathFactory) -> None:
    e2e = _e2e(tmp_path_factory)
    out, written = e2e["out"], e2e["written"]
    assert out["status"] == written["status"] == "COMPLETED"
    assert set(out["curves"]) == {"TS", "BH-QQQ", "BH-SPY", "TS stage 1 (diagnostic)"}
    gate = out["gates_vs_BH-QQQ"]
    assert set(gate["sub_windows"]["windows"]) == {"2003-01..2003-12", "2004-01..2004-12"}
    assert gate["pass"] == all(gate[k]["pass"] for k in ("sharpe", "max_drawdown", "cagr",
                                                           "sub_windows"))
    assert set(out["tax_stresses"]["rows"]) == {"FLAT_23_8", "ST37_LT23_8",
                                                "ST37_LT23_8_NONQUALIFIED"}
    for row in out["tax_stresses"]["rows"].values():
        assert set(row) == {"TS", "BH-QQQ", "BH-SPY"}
    assert out["stage2"]["daily_reconciliations"] == out["performance"]["sessions"]
    assert written["warmup"]["EEM"]["first_eligible_session"] == GRID[
        GRID.index(LATE_START) + 200].isoformat()
    assert len(out["stage1"]["fills"]) > 0
    assert out["multiplicity"]["designs_tested"] == 1


def test_e2e_metrics_and_gates_are_the_docs23_code_on_the_stage2_curve(
        tmp_path_factory: pytest.TempPathFactory) -> None:
    e2e = _e2e(tmp_path_factory)
    market = et.load_and_check(*e2e["dirs"], PARAMS, {})
    s0, e = ro.performance_bounds(market.dates, OVERLAY)
    sleeve = et.run_sleeve(market.bars, market.base.cash, s0, e)
    ts = et.reconstruct(sleeve, et.stage2_inputs(market, PARAMS))
    ev = ro.evaluate(market.base, s0, ts.levels(), OVERLAY)
    bhq = ro.run_design(market.base, "BH-QQQ", s0, e, OVERLAY).levels
    gate = ro.gates(ev, ro.evaluate(market.base, s0, bhq, OVERLAY), OVERLAY)
    out = e2e["out"]
    assert out["curves"]["TS"]["full"]["sharpe"] == ev.full.sharpe
    assert out["gates_vs_BH-QQQ"]["pass"] == gate["pass"]
    assert out["gates_vs_BH-QQQ"]["sharpe"]["threshold"] == gate["sharpe"]["threshold"]


def test_initial_costs_inside_the_first_daily_return_for_every_curve(
        tmp_path_factory: pytest.TempPathFactory) -> None:
    e2e = _e2e(tmp_path_factory)
    market = et.load_and_check(*e2e["dirs"], PARAMS, {})
    s0, e = ro.performance_bounds(market.dates, OVERLAY)
    sleeve = et.run_sleeve(market.bars, market.base.cash, s0, e)
    ts = et.reconstruct(sleeve, et.stage2_inputs(market, PARAMS))
    bh = {a: et.buy_and_hold(market, a, s0, e, PARAMS) for a in ("QQQ", "SPY")}
    for lv in (ts.levels(), bh["QQQ"].levels, bh["SPY"].levels, sleeve.levels()):
        assert lv[0] == 1.0
    tr = market.base.tr
    for a in ("QQQ", "SPY"):
        assert bh[a].levels[1] == pytest.approx(tr[a][s0 + 1] / tr[a][s0] / 1.001, rel=1e-12)
    # TS: the s0 core purchase cost is inside the first return, not in the base
    first_cost = sum((x.cost for x in ts.events if x.session == market.dates[s0]), Decimal(0))
    assert first_cost > 0
    # The harness reaches the post-trade mark as holdings value, not as one subtraction, so
    # the two agree to Decimal context precision (28 digits), not bit for bit.
    assert abs(ts.s0_post_trade_equity - (Decimal(100_000) - first_cost)) <= Decimal("1e-18")
    assert ts.levels()[1] == float(ts.marks[1].equity / Decimal(100_000))
    # the first return is measured from the pre-trade 1.0: it equals the post-trade mark's own
    # move times the post-trade/pre-trade ratio, so it carries the purchase cost
    post = ts.s0_post_trade_equity / Decimal(100_000)
    assert ts.levels()[1] == pytest.approx(float(post * ts.marks[1].equity
                                                 / ts.marks[0].equity), rel=1e-15)
    written = e2e["written"]
    assert written["start_convention"]["TS_s0_post_trade_equity"] == float(
        ts.s0_post_trade_equity)


def test_open_positions_at_the_end_and_exactly_one_hypothetical_tax_liquidation(
        tmp_path_factory: pytest.TempPathFactory) -> None:
    e2e = _e2e(tmp_path_factory)
    out = e2e["written"]
    open_ts = out["stage1"]["open_positions_at_end"]
    opens = [t for t in out["stage1"]["trades"] if t["reason"] == "OPEN"]
    assert open_ts and len(opens) == len(open_ts)  # OPEN positions at the final close
    assert out["stage2"]["daily_marks"][-1]["sleeve_value"] > 0  # still held and marked
    end = out["performance"]["end"]
    # no closing trade forced: nothing in the stage-1 stream sells on the final session
    # except an ordinary channel exit or stop
    assert all(f["reason"] in ("CHANNEL_EXIT", "STOP", "ENTRY") for f in out["stage1"]["fills"])
    for row in out["tax_stresses"]["rows"].values():
        for name, item in row.items():
            assert item["hypothetical_liquidations"] == 1
            flows = item["investor_flows"]
            assert [f[0] for f in flows].count(end) == 1
            assert flows[-1][0] == end and flows[0] == [out["performance"]["start"], -1.0]
            lots = out["lot_ledgers"][name]["open_lots_at_end"]
            assert item["liquidated_open_lots"] == len(lots)
            assert item["liquidation_cost"] == pytest.approx(
                sum(x["value"] for x in lots) / 100_000 * 0.001, rel=1e-12)
            assert item["terminal_proceeds_after_liquidation_cost_and_terminal_tax"] == (
                pytest.approx(item["pre_tax_ending_value"] - item["liquidation_cost"]
                              - next((p["tax"] for p in item["annual_tax_payments"]
                                      if p["paid_on"] == end), 0.0), rel=1e-12))
    # the gated curve keeps its marks: the tax liquidation never touches it
    assert out["curves"]["TS"]["final_level"] == pytest.approx(
        out["stage2"]["daily_marks"][-1]["equity"] / 100_000, rel=1e-15)


def test_tax_rows_one_fifo_inventory_per_fund_and_nonqualified_differs_only_in_distributions(
        tmp_path_factory: pytest.TempPathFactory) -> None:
    out = _e2e(tmp_path_factory)["written"]
    rows = out["tax_stresses"]["rows"]
    for name in ("TS", "BH-QQQ", "BH-SPY"):
        q, nq = rows["ST37_LT23_8"][name], rows["ST37_LT23_8_NONQUALIFIED"][name]
        for yq, ynq in zip(q["years"], nq["years"], strict=True):
            assert yq["short_term_taxable"] == ynq["short_term_taxable"]
            assert yq["long_term_taxable"] == ynq["long_term_taxable"]
            assert yq["qualified_distributions"] == ynq["ordinary_distributions"]
            assert ynq["qualified_distributions"] == 0.0
    ledger = out["lot_ledgers"]["TS"]
    funds = {p["fund"] for p in ledger["purchases"]}
    assert "QQQ" in funds
    for s in ledger["sales"]:  # every sale consumes lots of its own fund only
        lot = next(p for p in ledger["purchases"] if p["lot"] == s["lot"])
        assert lot["fund"] == s["fund"]
    bh = out["lot_ledgers"]["BH-QQQ"]
    assert {p["fund"] for p in bh["purchases"]} == {"QQQ"} and not bh["sales"]
    assert bh["distributions"] and all(d["kind"] == "REINVESTED_CORE"
                                       for d in bh["distributions"])


def test_tax_never_changes_the_trading_path(tmp_path_factory: pytest.TempPathFactory) -> None:
    e2e = _e2e(tmp_path_factory)
    market = et.load_and_check(*e2e["dirs"], PARAMS, {})
    s0, e = ro.performance_bounds(market.dates, OVERLAY)
    sleeve = et.run_sleeve(market.bars, market.base.cash, s0, e)
    ts = et.reconstruct(sleeve, et.stage2_inputs(market, PARAMS))
    assert ts.levels()[-1] == e2e["out"]["curves"]["TS"]["final_level"]
    assert len(ts.events) == len(e2e["out"]["stage2"]["events"])


def test_bh_spy_is_diagnostic_and_stage1_has_no_gate(
        tmp_path_factory: pytest.TempPathFactory) -> None:
    out = _e2e(tmp_path_factory)["out"]
    assert "gates_vs_BH-SPY" not in out
    assert set(k for k in out if k.startswith("gates")) == {"gates_vs_BH-QQQ"}
    assert "no gate" in out["diagnostics_note"]
