"""Sector-rotation historical screen (docs/25, agenda C1, work-breakdown W-22): design SR.

Research only, standard library only. One design, SR: long-only top-three sector momentum
with a cash hurdle over the eleven Select Sector SPDR funds, gated against QQQ buy-and-hold
(BH-QQQ); BH-SPY is diagnostic only. The frozen reading is docs/25 section 1.1; the items
reused "as docs/23" run through ``research_overlays`` (imported, never edited) and the docs/22
loaders in ``core_accumulation_backtest``. The tax stresses run the existing W-10 code in
``capital_eligibility`` on a lot ledger recorded during the gated run (no second simulation).
Every bar, dividend, split and DTB3 row after 2021-12-31 is dropped in the loader. Never
touches the DB or a broker. There are no tuning flags.

Two modes (inside the repo test image, network off):

    # docs/25 section 4 step 5: data admission only; validates the fourteen files against a
    # manifest of "<sha256>  <file name>" lines and writes the data record. It cannot reach
    # the strategy code (sections "strategy" and "study" below are never called from it).
    python -m scripts.research_sector_rotation --admit --manifest /sectors/manifest.sha256 \\
        --data /data --sectors /sectors --out /out/admission.json

    # docs/25 section 4 step 8: the single run. Refuses to compute anything unless every
    # pinned input SHA-256 and code blob below is set and matches.
    python -m scripts.research_sector_rotation --data /data --sectors /sectors \\
        --out /out/sector_rotation.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from scripts import core_accumulation_backtest as cb
from scripts import research_overlays as ro
from swing_trading_assistant.strategy import capital_eligibility as ce

# ============================================================================ frozen constants

REGISTRATION = "docs/25 C1 sector rotation (SR), work-breakdown W-22"
CAP_DATE = ro.CAP_DATE  # 2021-12-31: later rows are dropped in the loader (docs/25 Holdout)
QQQ, SPY = ro.QQQ, ro.SPY
# Item 1: the eleven Select Sector SPDR funds; nothing is added or removed.
ORIGINALS = ("XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY")
LATE = ("XLRE", "XLC")
SECTORS = ORIGINALS + LATE
FUNDS = (QQQ, SPY, *SECTORS)  # the thirteen price files
CORE_FILES = ro.FILES  # QQQ.json, SPY.json, DTB3.csv in --data
SECTOR_FILES = tuple(f"{t}.json" for t in SECTORS)  # in --sectors
INPUT_FILES = CORE_FILES + SECTOR_FILES  # the fourteen pinned inputs

# Pinned on 2026-12-13 per docs/25 section 2 and section 4 step 6 (the separate pinning
# commit). Unless every value is set and matches the file, run mode refuses to compute
# anything (item 13, section 1.3 Pinning).
PINNED_INPUT_SHA256: dict[str, str | None] = {
    "QQQ.json": "efe3cd121f31164b9c096f99480942cce7178b620fd5da711ca644cbd90041fc",
    "SPY.json": "b44a0bfb4bb5ce84a01a1f1397f776a8577a016c82ce97d92e26751fbcba53f8",
    "DTB3.csv": "03ec32ba6230e1349f4062a0999a45722059afa2dbb78e7a5170b77e450a67b9",
    "XLB.json": "9f78c6c65c7ff2ed7f0dbcd7f75532bf3cead2a6516c6c4ffdae22d90993a46c",
    "XLE.json": "f5fec7d5db931d076003dde25e266872816d554ce7cb94743a8e4fbc84b864e7",
    "XLF.json": "8e9ee23de0648f0fa15cdee6760c66bbdeab51b57bb19702a220353450e460f8",
    "XLI.json": "b65014b3dab5ebf6c4116f78cefab41b546c6da6fc9cb1728430f18a5e3e2dfb",
    "XLK.json": "138c5706c01503688a49f8c9086294f4388e35fe3a6d2a53f90247226af3c0dc",
    "XLP.json": "dc698fc500bdf7661d6cf19b28d660499beea562643f79162afb2adf28b5debb",
    "XLU.json": "271808124ba0070c28b8654f8f0a6cd1523b46537ded6975f7b30f01338fa115",
    "XLV.json": "0e447c35d92e727a0b2d0ab1f3fe1fc3f2b58c689cd8066901a2ca373ed1b3a4",
    "XLY.json": "3ab79124c827f714eae9a8ea236a5d114dd4b4b31fc9c61a9ff7bd65e28d6afa",
    "XLRE.json": "36b4fd8680f6074ab6bb54de520d71fa21c6f6f688df3abd08687ad84c373688",
    "XLC.json": "52589730145455b4d529d8e1f7f6cf18dbb7a30d4273c6e96809f19747c4c099",
}
# Git blob ids of the calculation-bearing dependencies named in docs/25 section 4 step 6. The
# docs/23 script's blob is fixed by docs/25 section 4 step 2; the other two were pinned on
# 2026-12-13 per docs/25 section 2 and section 4 step 6. This script cannot hold its own
# blob; the registered command checks it (step 6).
PINNED_CODE_BLOBS: dict[str, str | None] = {
    "backend/scripts/research_overlays.py": "9d9665e729a593377d5a756087523dd49eac022f",
    "backend/scripts/core_accumulation_backtest.py": "c92dafd927a02353f4e59b858ee1ca13dc5f5b41",
    "backend/src/swing_trading_assistant/strategy/capital_eligibility.py": (
        "d251b48b6ed7d81f683ddbd1fc2d105bb528dd7c"),
}

LOOKBACK_MONTHS = 12  # item 5: TR(m(t-1)) / TR(m(t-12)) - 1
SKIP_MONTHS = 1  # item 5: the current month is skipped
SLOTS = 3  # item 8
SLOT_WEIGHT = 1.0 / 3.0  # item 8: one third per filled slot
DRIFT_BAND = 0.05  # item 9(b): abs(w - 1/3) > 0.05 + 1e-12
DRIFT_EPS = 1e-12
EVENT_TOLERANCE = cb.MAX_TR_DISCREPANCY  # item 3: the 1 % TR-versus-adjclose guard, per event
SELL_RESIDUE = 1e-12  # FIFO: a sale is complete when this share of it is left (float residue)
LEDGER_TOLERANCE = 1e-9  # lot ledger vs gated book, relative to portfolio value
BH_LEVEL_TOLERANCE = 1e-12  # our comparator replay vs the docs/23 simulate()

TAX_ROWS: tuple[tuple[str, ce.TaxSchedule, bool], ...] = (
    # (row, W-10 schedule, distributions qualified?) -- item 14 Schedules and A2.
    ("FLAT_23_8", ce.FLAT_23_8, True),
    ("ST37_LT23_8", ce.ST37_LT23_8, True),
    ("ST37_LT23_8_NONQUALIFIED", ce.ST37_LT23_8, False),
)
TAX_DISCLOSURE = (
    "Hypothetical stress schedules from the W-10 code, reported, not a gate. They are not an "
    "estimate of anyone's tax liability. The ST37_LT23_8 row treats every distribution as "
    "qualified (an assumption, optimistic for XLRE and the higher-yield sectors) and "
    "ST37_LT23_8_NONQUALIFIED treats every one as non-qualified; together they show the "
    "sensitivity to the two extreme classifications, not a verified classification. Wash "
    "sales are not modelled (W-10 convention). A corporate event is taxed as the source "
    "represents it: a dividend entry is a distribution, a split entry is not taxable."
)


@dataclass(frozen=True)
class GridSpec:
    """Item 2: the canonical docs/23 QQQ/SPY grid figures the rebuilt grid must equal."""

    first: date = date(1999, 3, 10)
    last: date = date(2021, 12, 31)
    sessions: int = 5743
    performance_first: date = date(2000, 4, 3)
    performance_levels: int = 5473
    performance_returns: int = 5472


@dataclass(frozen=True)
class Params:
    """Frozen docs/25 values. Tests substitute small synthetic grids; the CLI never does."""

    overlay: ro.Params = ro.FROZEN  # docs/23 windows, cost, annualisation, gate margins
    grid: GridSpec = GridSpec()
    expected_first_eligibility: tuple[tuple[str, tuple[int, int]], ...] = (
        ("XLRE", (2016, 10)), ("XLC", (2019, 6)))
    event_fund: str = "XLF"  # item 3: the XLF distribution of XLRE shares
    event_window: tuple[date, date] = (date(2016, 9, 1), date(2016, 9, 30))


FROZEN = Params()


def _ym(d: date) -> tuple[int, int]:
    return (d.year, d.month)


def _add_months(month: tuple[int, int], k: int) -> tuple[int, int]:
    n = month[0] * 12 + (month[1] - 1) + k
    return (n // 12, n % 12 + 1)


def _month_str(month: tuple[int, int]) -> str:
    return f"{month[0]:04d}-{month[1]:02d}"


# ============================================================================ pinning


def file_sha256(path: Path) -> str:
    return cb.sha256(path)


def git_blob(path: Path) -> str:
    """Git blob id of a file (sha1 of 'blob <size>\\0' + bytes), as ``git rev-parse``."""
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def input_paths(data: Path, sectors: Path) -> dict[str, Path]:
    paths = {name: data / name for name in CORE_FILES}
    paths.update({name: sectors / name for name in SECTOR_FILES})
    return paths


def code_paths() -> dict[str, Path]:
    return {
        "backend/scripts/research_overlays.py": Path(ro.__file__),
        "backend/scripts/core_accumulation_backtest.py": Path(cb.__file__),
        "backend/src/swing_trading_assistant/strategy/capital_eligibility.py": Path(ce.__file__),
    }


def verify_inputs(paths: Mapping[str, Path], expected: Mapping[str, str | None],
                  label: str = "pinned") -> dict[str, dict[str, Any]]:
    """Stop unless every one of the fourteen files exists and matches its expected SHA-256."""
    if set(expected) != set(INPUT_FILES):
        raise SystemExit(f"{label} input hashes must name exactly {list(INPUT_FILES)}")
    out: dict[str, dict[str, Any]] = {}
    for name in INPUT_FILES:
        want = expected[name]
        if want is None:
            raise SystemExit(f"{name}: {label} SHA-256 is unset; refusing to compute anything")
        path = paths[name]
        if not path.is_file():
            raise SystemExit(f"{name}: input file missing at {path}")
        got = file_sha256(path)
        if got != want:
            raise SystemExit(f"{name}: SHA-256 {got} differs from the {label} value {want}")
        out[name] = {"sha256": got, "bytes": path.stat().st_size, "matches": label}
    return out


def verify_code_blobs(expected: Mapping[str, str | None]) -> dict[str, str]:
    """Stop unless every pinned dependency blob is set and equals the executed file's blob."""
    paths = code_paths()
    if set(expected) != set(paths):
        raise SystemExit(f"pinned code blobs must name exactly {sorted(paths)}")
    out: dict[str, str] = {}
    for name, path in sorted(paths.items()):
        want = expected[name]
        if want is None:
            raise SystemExit(f"{name}: pinned code blob is unset; refusing to compute anything")
        got = git_blob(path)
        if got != want:
            raise SystemExit(f"{name}: code blob {got} differs from the pinned blob {want}")
        out[name] = got
    return out


def code_blob_record() -> dict[str, str]:
    """Blobs of this script and its dependencies as executed (recorded, both modes)."""
    rec = {name: git_blob(path) for name, path in sorted(code_paths().items())}
    rec["backend/scripts/research_sector_rotation.py"] = git_blob(Path(__file__))
    return rec


_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def read_manifest(path: Path) -> dict[str, str | None]:
    """``shasum -a 256`` lines: '<sha256>  <name>' (or '<sha256> *<name>'); '#' comments.

    The manifest must name exactly the fourteen input files, once each.
    """
    if not path.is_file():
        raise SystemExit(f"manifest missing at {path}")
    found: dict[str, str | None] = {}
    for n, line in enumerate(path.read_text().splitlines(), start=1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        parts = text.split(maxsplit=1)
        if len(parts) != 2 or not _SHA_RE.match(parts[0]):
            raise SystemExit(f"manifest line {n} is not '<sha256>  <file name>': {text!r}")
        name = Path(parts[1].strip().lstrip("*")).name
        if name in found:
            raise SystemExit(f"manifest names {name} twice")
        found[name] = parts[0]
    if set(found) != set(INPUT_FILES):
        missing = sorted(set(INPUT_FILES) - set(found))
        extra = sorted(set(found) - set(INPUT_FILES))
        raise SystemExit(f"manifest must name exactly the fourteen inputs; missing {missing}, "
                         f"unexpected {extra}")
    return found


# ============================================================================ data (items 2, 3)
#
# Everything in this section is data admission (docs/25 section 4 step 5): hashes and source
# metadata, calendar membership and coverage, duplicate/missing/null/invalid observations, the
# total-return rebuild and its guards, first observed sessions, event reconciliation, DTB3
# coverage and the canonical calendar. Nothing here computes a score, hurdle, rank,
# membership, weight, portfolio value or metric.


@dataclass
class RawFund:
    """Every source bar on or before the cap, read before the shared loader drops nulls."""

    ticker: str
    file: str
    dates: list[date]
    close: list[float | None]
    adjclose: list[float | None]
    dividends: list[tuple[date, float]]
    splits: list[tuple[date, str]]
    cap: dict[str, Any]

    def is_null(self, k: int) -> bool:
        return self.close[k] is None or self.adjclose[k] is None

    def valid_dates(self) -> list[date]:
        return [d for k, d in enumerate(self.dates) if not self.is_null(k)]


def _raw_value(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return math.nan  # not a number: an invalid observation
    return float(value)


def read_raw_yahoo(path: Path, ticker: str, cap: date = CAP_DATE) -> RawFund:
    """Parse the Yahoo chart file directly, nulls kept, then drop everything after the cap.

    Uses the same UTC-date convention as ``cb.load_yahoo`` (docs/23 item 1).
    """
    if not path.is_file():
        raise SystemExit(f"{ticker}: input file missing at {path}")
    try:
        result = json.loads(path.read_text())["chart"]["result"][0]
        symbol = result["meta"]["symbol"]
        stamps = list(result["timestamp"])
        closes = list(result["indicators"]["quote"][0]["close"])
        adjs = list(result["indicators"]["adjclose"][0]["adjclose"])
        events = result.get("events") or {}
        div_entries = list((events.get("dividends") or {}).values())
        split_entries = list((events.get("splits") or {}).values())
        dividends = [(datetime.fromtimestamp(v["date"], tz=UTC).date(), float(v["amount"]))
                     for v in div_entries]
        splits = [(datetime.fromtimestamp(v["date"], tz=UTC).date(), str(v["splitRatio"]))
                  for v in split_entries]
        dates = [datetime.fromtimestamp(ts, tz=UTC).date() for ts in stamps]
    except (OSError, OverflowError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise SystemExit(f"{ticker}: {path.name} is not a Yahoo chart file the loader can read"
                         f" ({exc!r})") from None
    if symbol != ticker:
        raise SystemExit(f"{ticker}: {path.name} holds symbol {symbol!r}")
    if not len(dates) == len(closes) == len(adjs):
        raise SystemExit(f"{ticker}: timestamp, close and adjclose arrays differ in length")
    keep = [k for k, d in enumerate(dates) if d <= cap]
    dropped = [d for d in dates if d > cap]
    raw = RawFund(
        ticker=ticker, file=path.name,
        dates=[dates[k] for k in keep],
        close=[_raw_value(closes[k]) for k in keep],
        adjclose=[_raw_value(adjs[k]) for k in keep],
        dividends=sorted((d, a) for d, a in dividends if d <= cap),
        splits=sorted((d, r) for d, r in splits if d <= cap),
        cap={
            "file": path.name, "cap": cap.isoformat(), "kept": len(keep),
            "dropped": len(dropped),
            "first_dropped": min(dropped).isoformat() if dropped else None,
            "last_dropped": max(dropped).isoformat() if dropped else None,
            "dividends_dropped": sum(d > cap for d, _ in dividends),
            "splits_dropped": sum(d > cap for d, _ in splits),
        },
    )
    return raw


def check_raw(raw: RawFund) -> dict[str, Any]:
    """Order, duplicate sessions and invalid observations (stop); null bars (recorded).

    A valid observation has a finite positive close and adjusted close. A null bar (close or
    adjusted close null, which the shared loader skips) is recorded here; it becomes a fault
    only on a required session (``check_sector_coverage``). A non-null value that is not
    finite and positive is invalid wherever it appears.
    """
    t = raw.ticker
    if not raw.dates:
        raise SystemExit(f"{t}: no bars on or before the cap")
    seen: set[date] = set()
    for k, d in enumerate(raw.dates):
        if d in seen:
            raise SystemExit(f"{t}: duplicate session {d}")
        if k and d < raw.dates[k - 1]:
            raise SystemExit(f"{t}: bar dated {d} is out of order")
        seen.add(d)
    div_days = [d for d, _ in raw.dividends]
    for d in div_days:
        if div_days.count(d) > 1:
            raise SystemExit(f"{t}: two dividend entries on {d}; the loader keeps only one")
    for k, d in enumerate(raw.dates):
        if raw.is_null(k):
            continue
        c, a = raw.close[k], raw.adjclose[k]
        assert c is not None and a is not None
        if not (math.isfinite(c) and c > 0 and math.isfinite(a) and a > 0):
            raise SystemExit(f"{t}: invalid observation on {d} (close {c}, adjclose {a})")
    for d, amount in raw.dividends:
        if not (math.isfinite(amount) and amount > 0):
            raise SystemExit(f"{t}: invalid dividend amount {amount} on {d}")
    nulls = [d for k, d in enumerate(raw.dates) if raw.is_null(k)]
    return {
        "source_bars": len(raw.dates),
        "first_observed_session": raw.dates[0].isoformat(),  # raw timestamps, nulls included
        "last_observed_session": raw.dates[-1].isoformat(),
        "null_bars": len(nulls),
        "null_bar_dates": [d.isoformat() for d in nulls],
        "dividend_entries": len(raw.dividends),
        "split_entries": [[d.isoformat(), r] for d, r in raw.splits],
    }


def shared_series(raw: RawFund, path: Path, cap: date = CAP_DATE) -> cb.PriceSeries:
    """The docs/22 loader plus the docs/23 cap; it must agree with our own raw read."""
    series, _ = ro.load_yahoo_capped(path, cap)
    if series.dates != raw.valid_dates():
        raise SystemExit(f"{raw.ticker}: shared loader and raw read disagree on the sessions")
    return series


def calendar_sha256(dates: Sequence[date]) -> str:
    """SHA-256 of the ordered session list: ISO dates joined by '\\n', UTF-8, no final '\\n'."""
    return hashlib.sha256("\n".join(d.isoformat() for d in dates).encode()).hexdigest()


def check_grid(market: ro.Market, params: Params = FROZEN) -> dict[str, Any]:
    """Item 2: the rebuilt QQQ/SPY grid must equal the canonical figures, else stop."""
    dates, g = market.dates, params.grid
    if dates[0] != g.first or dates[-1] != g.last or len(dates) != g.sessions:
        raise SystemExit(
            f"session grid: first {dates[0]}, last {dates[-1]}, {len(dates)} sessions; "
            f"expected {g.first}, {g.last}, {g.sessions}")
    s0, e = ro.performance_bounds(dates, params.overlay)
    if (dates[s0] != g.performance_first or e - s0 + 1 != g.performance_levels
            or e - s0 != g.performance_returns):
        raise SystemExit(
            f"performance span: first {dates[s0]}, {e - s0 + 1} session levels, {e - s0} daily "
            f"intervals; expected {g.performance_first}, {g.performance_levels}, "
            f"{g.performance_returns}")
    return {
        "first": dates[0].isoformat(), "last": dates[-1].isoformat(), "sessions": len(dates),
        "performance_first": dates[s0].isoformat(), "performance_last": dates[e].isoformat(),
        "performance_sessions": e - s0 + 1, "performance_daily_intervals": e - s0,
        "session_list_sha256": calendar_sha256(dates),
        "session_list_hash_convention": "sha256 of ISO dates joined by '\\n', UTF-8",
    }


def check_sector_coverage(raw: RawFund, grid: Sequence[date], late: bool) -> dict[str, Any]:
    """Item 2 data faults for one sector fund (each stops the run, naming fund and date).

    Required sessions: every grid session for an original fund; for XLRE and XLC every grid
    session from the first observed session (raw timestamps, nulls included) through the cap.
    Source observations before the first grid session are ignored for coverage.
    """
    t = raw.ticker
    grid_set = set(grid)
    lo, hi = grid[0], grid[-1]
    for d in raw.dates:
        if lo <= d <= hi and d not in grid_set:
            raise SystemExit(f"{t}: bar dated {d} inside the grid range is not a grid session")
    for d, _ in raw.dividends:
        if lo <= d <= hi and d not in grid_set:
            raise SystemExit(f"{t}: dividend ex-date {d} inside the grid range has no grid "
                             "session")
    first = raw.dates[0]
    valid = set(raw.valid_dates())
    nulls = {d for k, d in enumerate(raw.dates) if raw.is_null(k)}
    required = [d for d in grid if d >= first] if late else list(grid)
    for d in required:
        if d not in valid:
            if d in nulls:
                raise SystemExit(f"{t}: null bar on required session {d} (a missing session)")
            raise SystemExit(f"{t}: missing required session {d}")
    pre = [d for d in grid if d < first] if late else []
    return {
        "late_fund": late,
        "first_observed_session": first.isoformat(),
        "required_grid_sessions": len(required),
        "valid_on_required_sessions": len(required),
        "pre_inception_grid_sessions": len(pre),
        "pre_inception_first": pre[0].isoformat() if pre else None,
        "pre_inception_last": pre[-1].isoformat() if pre else None,
        "observations_before_first_grid_session": sum(d < lo for d in raw.dates),
        "null_bars_before_first_grid_session": sum(d < lo for d in nulls),
    }


def fund_total_return(series: cb.PriceSeries) -> tuple[list[float], dict[str, Any]]:
    """Item 3 as docs/23 item 2: TR rebuild on the capped series and the docs/22 guards."""
    t = series.symbol
    if len(series.dates) < 2:
        raise SystemExit(f"{t}: fewer than two valid bars on or before the cap")
    sessions = set(series.dates)
    orphan = sorted(d for d in series.dividends if d not in sessions)
    if orphan:
        raise SystemExit(f"{t}: dividend dated on a non-session day {orphan[0]}")
    tr = cb.total_return_index(series.dates, series.close, series.dividends)
    return tr, cb.check_series(series, tr)  # SystemExit on a guard failure


def _split_ratio(text: str) -> float | None:
    parts = text.split(":")
    if len(parts) != 2:
        return None
    try:
        a, b = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    return a / b if a > 0 and b > 0 and math.isfinite(a / b) else None


def event_record(series: cb.PriceSeries, tr: Sequence[float], window: tuple[date, date]
                 ) -> dict[str, Any]:
    """Item 3: how the source represents the event and the TR-vs-adjclose reconciliation.

    Records the raw dividend and split entries dated inside ``window``; then compares the
    rebuilt TR growth with the adjusted-close growth on every session in the window (base: the
    session before it) and across the whole window. No dividend and no split entry in the
    window is a data fault (the event is known to fall inside it). A split entry whose ratio
    cannot be parsed
    or that is not on a session is a representation the loader cannot process; a discrepancy
    above the 1 % guard is unexplained. Either stops the run.
    """
    t = series.symbol
    lo, hi = window
    idx = {d: k for k, d in enumerate(series.dates)}
    divs = sorted((d, a) for d, a in series.dividends.items() if lo <= d <= hi)
    splits = [(d, r) for d, r in series.splits if lo <= d <= hi]
    for d, r in splits:
        if _split_ratio(r) is None:
            raise SystemExit(f"{t}: split entry {r!r} on {d} cannot be processed")
        if d not in idx:
            raise SystemExit(f"{t}: split entry on {d} is not on a session of the fund")
    if not divs and not splits:
        # The XLF distribution of XLRE shares happened inside the frozen window: a source with
        # neither entry has omitted it or folded it into prices invisibly (data fault).
        raise SystemExit(f"{t}: the source shows no dividend or split entry in the event "
                         f"window {lo}..{hi}; the event cannot be reconciled")
    inside = [k for k, d in enumerate(series.dates) if lo <= d <= hi]
    if not inside or inside[0] == 0:
        raise SystemExit(f"{t}: no base session before the event window {lo}..{hi}")
    base, last = inside[0] - 1, inside[-1]
    adj = series.adjclose
    per_session: list[dict[str, Any]] = []
    worst = 0.0
    event_days = {d for d, _ in divs} | {d for d, _ in splits}
    for k in inside:
        tr_g, adj_g = tr[k] / tr[k - 1], adj[k] / adj[k - 1]
        disc = tr_g / adj_g - 1.0
        worst = max(worst, abs(disc))
        if series.dates[k] in event_days:
            per_session.append({"date": series.dates[k].isoformat(), "tr_growth": tr_g,
                                "adjclose_growth": adj_g, "discrepancy": disc})
        if abs(disc) > EVENT_TOLERANCE:
            raise SystemExit(f"{t}: unexplained TR-vs-adjclose discrepancy {disc:.4%} on "
                             f"{series.dates[k]} in the event window")
    across = (tr[last] / tr[base]) / (adj[last] / adj[base]) - 1.0
    if abs(across) > EVENT_TOLERANCE:
        raise SystemExit(f"{t}: unexplained TR-vs-adjclose discrepancy {across:.4%} across the "
                         f"event window {series.dates[base]}..{series.dates[last]}")
    kinds = (["dividend"] if divs else []) + (["split"] if splits else [])
    return {
        "window": [lo.isoformat(), hi.isoformat()],
        "representation": "+".join(kinds),
        "dividend_entries": [[d.isoformat(), a] for d, a in divs],
        "split_entries": [[d.isoformat(), r] for d, r in splits],
        "event_sessions": per_session,
        "base_session": series.dates[base].isoformat(),
        "last_session": series.dates[last].isoformat(),
        "tr_growth_across_window": tr[last] / tr[base],
        "adjclose_growth_across_window": adj[last] / adj[base],
        "discrepancy_across_window": across,
        "max_session_discrepancy": worst,
        "tolerance": EVENT_TOLERANCE,
    }


def dtb3_record(rates: Mapping[date, float], grid: Sequence[date]) -> dict[str, Any]:
    known = sorted(rates)
    inside = [d for d in known if d <= grid[-1]]
    gaps = [(b - a).days for a, b in zip(inside, inside[1:], strict=False)]
    return {
        "rates": len(known),
        "first": known[0].isoformat(), "last": known[-1].isoformat(),
        "covers_first_grid_session": known[0] <= grid[0],
        "longest_gap_calendar_days": max(gaps) if gaps else None,
    }


@dataclass
class SectorMarket:
    """The aligned grid. ``base`` is a docs/23 Market over all thirteen funds: TR levels
    (NaN where a fund has no valid bar), dividend shares of the ex-date TR level, and the
    DTB3 cash factors. ``valid`` marks sessions with a valid observation per fund."""

    base: ro.Market
    sectors: tuple[str, ...]
    first_observed: dict[str, date]
    valid: dict[str, list[bool]]

    @property
    def dates(self) -> list[date]:
        return self.base.dates


def load_and_check(data: Path, sectors: Path, params: Params = FROZEN,
                   record: dict[str, Any] | None = None) -> SectorMarket:
    """All of item 2, item 3, the DTB3 start (item 13) and the grid; fills ``record`` as it
    goes so that a stop still leaves the checks done so far. Stops before any strategy code."""
    rec: dict[str, Any] = {} if record is None else record
    paths = input_paths(data, sectors)
    cap = CAP_DATE
    funds: dict[str, dict[str, Any]] = {}
    rec["funds"] = funds
    raws: dict[str, RawFund] = {}
    for t in FUNDS:
        raw = read_raw_yahoo(paths[f"{t}.json"], t, cap)
        raws[t] = raw
        funds[t] = {"cap": raw.cap, "source": check_raw(raw)}
    q = shared_series(raws[QQQ], paths["QQQ.json"], cap)
    s = shared_series(raws[SPY], paths["SPY.json"], cap)
    rates, dtb3_cap = ro.load_dtb3_capped(paths["DTB3.csv"], cap)
    rec["dtb3"] = {"cap": asdict(dtb3_cap)}
    # docs/23 item 1 grid, QQQ/SPY TR guards, ex-date rules and the DTB3 start (L174-224).
    qs_market, qs_checks = ro.check_and_align(q, s, rates, params.overlay)
    rec["calendar"] = check_grid(qs_market, params)
    rec["calendar"]["sessions_outside_common_grid"] = qs_checks["grid"][
        "sessions_outside_common_grid"]
    for t in (QQQ, SPY):
        funds[t]["tr_guards"] = qs_checks[t]
        funds[t]["coverage"] = {"first_observed_session": raws[t].dates[0].isoformat(),
                                "defines_the_grid": True}
    grid = qs_market.dates
    rec["dtb3"].update(dtb3_record(rates, grid))
    pos = {d: i for i, d in enumerate(grid)}
    tr_all = dict(qs_market.tr)
    frac_all = dict(qs_market.div_frac)
    valid: dict[str, list[bool]] = {t: [True] * len(grid) for t in (QQQ, SPY)}
    first_observed: dict[str, date] = {t: raws[t].dates[0] for t in (QQQ, SPY)}
    for t in SECTORS:
        raw = raws[t]
        funds[t]["coverage"] = check_sector_coverage(raw, grid, late=t in LATE)
        series = shared_series(raw, paths[f"{t}.json"], cap)
        tr, guards = fund_total_return(series)
        funds[t]["tr_guards"] = guards
        if t == params.event_fund:
            funds[t]["event_record"] = event_record(series, tr, params.event_window)
        level = [math.nan] * len(grid)
        frac = [0.0] * len(grid)
        ok = [False] * len(grid)
        for k, d in enumerate(series.dates):
            i = pos.get(d)
            if i is None:
                continue  # before the first grid session (in-range off-grid dates stopped)
            level[i] = tr[k]
            ok[i] = True
            div = series.dividends.get(d, 0.0)
            frac[i] = div / (series.close[k] + div) if div else 0.0
        tr_all[t], frac_all[t], valid[t] = level, frac, ok
        first_observed[t] = raw.dates[0]
    base = ro.Market(grid, tr_all, frac_all, qs_market.cash)
    rec["status_after_checks"] = "all data checks passed"
    return SectorMarket(base, SECTORS, first_observed, valid)


# ============================================================================ admission mode


ADMISSION_NOTE = (
    "Data admission only (docs/25 section 4 step 5). No score, hurdle, ranking, membership, "
    "weight, portfolio value, turnover, Sharpe, drawdown or gate figure is computed or shown. "
    "A failed admission is a data fault, not a failure of the strategy screen; a correction or "
    "a further attempt needs a two-model amendment."
)


def _write(out: Path, payload: Mapping[str, Any]) -> None:
    out.write_text(json.dumps(payload, indent=1, default=str))


def admit(data: Path, sectors: Path, manifest: Path, out: Path, params: Params = FROZEN
          ) -> dict[str, Any]:
    """Validate the fourteen files against the manifest and write the data record only.

    Calls the pinning and data sections only. A stop writes a retained DATA_FAULT record and
    re-raises (non-zero exit).
    """
    record: dict[str, Any] = {
        "generated_utc": datetime.now(tz=UTC).isoformat(timespec="seconds"),
        "mode": "admission",
        "registration": REGISTRATION,
        "note": ADMISSION_NOTE,
        "status": "IN_PROGRESS",
        "manifest": {"file": manifest.name},
        "code_blobs": code_blob_record(),
    }
    checks: dict[str, Any] = {}
    record["data_checks"] = checks
    try:
        expected = read_manifest(manifest)
        record["manifest"]["sha256"] = file_sha256(manifest)
        record["inputs"] = verify_inputs(input_paths(data, sectors), expected, "manifest")
        load_and_check(data, sectors, params, checks)
    except SystemExit as stop:
        record["status"] = "DATA_FAULT"
        record["fault"] = str(stop.code)
        _write(out, record)
        raise
    record["status"] = "ADMITTED"
    _write(out, record)
    return record


# ============================================================================ strategy (4-11)


@dataclass(frozen=True)
class Scheduled:
    """One scheduled target evaluation: signal month t and its sessions."""

    month: tuple[int, int]
    signal: int  # m(t)
    execute: int  # the next grid session; the trade happens at its close
    anchor: int  # m(t-12)
    last: int  # m(t-1)


def scheduled_evaluations(dates: Sequence[date], params: Params = FROZEN) -> list[Scheduled]:
    """Item 4: every signal month from the month before the performance start through the
    month before the performance end, each with its next-session execution and its lookback
    month ends. A missing evaluation, execution opportunity or lookback month end stops."""
    s0, e = ro.performance_bounds(dates, params.overlay)
    by_month = {_ym(dates[i]): i for i in ro.month_end_indices(dates)}
    first = _add_months(params.overlay.performance_start, -1)
    last = _add_months(params.overlay.performance_end, -1)
    out: list[Scheduled] = []
    month = first
    while month <= last:
        t = by_month.get(month)
        if t is None:
            raise SystemExit(f"missing scheduled evaluation: no month-end session for "
                             f"{_month_str(month)}")
        x = t + 1
        if _ym(dates[x]) != _add_months(month, 1) or not s0 <= x <= e:
            raise SystemExit(f"missing execution opportunity for the {_month_str(month)} signal "
                             f"({dates[t]}): next grid session is {dates[x]}")
        anchor = by_month.get(_add_months(month, -LOOKBACK_MONTHS))
        prev = by_month.get(_add_months(month, -SKIP_MONTHS))
        if anchor is None or prev is None:
            raise SystemExit(f"signal {_month_str(month)} ({dates[t]}) without its full "
                             "lookback: a lookback month end is not on the grid")
        out.append(Scheduled(month, t, x, anchor, prev))
        month = _add_months(month, 1)
    if not out or out[0].execute != s0:
        raise SystemExit("no scheduled evaluation executes at the performance start")
    return out


def is_eligible(market: SectorMarket, ticker: str, s: Scheduled) -> bool:
    """Item 6: first available bar strictly before m(t-12) and a valid observation on every
    grid session from m(t-12) through m(t)."""
    if not market.first_observed[ticker] < market.dates[s.anchor]:
        return False
    ok = market.valid[ticker]
    return all(ok[j] for j in range(s.anchor, s.signal + 1))


def eligibility_table(market: SectorMarket, sched: Sequence[Scheduled]) -> list[list[str]]:
    """Eligible sectors per scheduled month; the nine originals must be eligible throughout."""
    table: list[list[str]] = []
    for s in sched:
        eligible = [t for t in market.sectors if is_eligible(market, t, s)]
        for t in ORIGINALS:
            if t in market.sectors and t not in eligible:
                raise SystemExit(f"{t}: not eligible at the {_month_str(s.month)} signal "
                                 f"({market.dates[s.signal]}): signal without its full lookback")
        table.append(eligible)
    return table


def momentum_score(tr: Sequence[float], s: Scheduled) -> float:
    """Item 5: S_i(t) = TR_i(m(t-1)) / TR_i(m(t-12)) - 1."""
    return tr[s.last] / tr[s.anchor] - 1.0


def cash_hurdle(cash: Sequence[float], s: Scheduled) -> float:
    """Item 7: product of the cash factors over sessions m(t-12)+1 .. m(t-1), minus 1."""
    return ro.cash_return(cash, s.anchor, s.last)


def rank_slots(scores: Mapping[str, float], hurdle: float
               ) -> tuple[list[dict[str, Any]], list[str]]:
    """Item 8: sort by score (highest first, ties by ascending ticker); the top three fill
    slots 1-3; a slot holds its sector only if the score strictly exceeds the hurdle."""
    ranked = sorted(scores, key=lambda t: (-scores[t], t))[:SLOTS]
    slots = [{"slot": k + 1, "ticker": t, "score": scores[t],
              "above_hurdle": scores[t] > hurdle,
              "target": t if scores[t] > hurdle else "CASH"} for k, t in enumerate(ranked)]
    membership = sorted(t for t in ranked if scores[t] > hurdle)
    return slots, membership


def trade_rule(membership: Sequence[str], values: Mapping[str, float], total: float
               ) -> tuple[str, dict[str, float]]:
    """Item 9 at the m(t) close: '9(a)' if M(t) != B(t); '9(b)' if M(t) = B(t) is not empty
    and some held sector's weight is more than 0.05 (+1e-12) from 1/3; else '9(c)'."""
    held = {a for a, v in values.items() if v > 0}
    if set(membership) != held:
        return "9(a)", {}
    if not held:
        return "9(c)", {}
    deviations = {a: abs(values[a] / total - SLOT_WEIGHT) for a in sorted(held)}
    if any(d > DRIFT_BAND + DRIFT_EPS for d in deviations.values()):
        return "9(b)", deviations
    return "9(c)", deviations


# ---------------------------------------------------------------------------- lot ledger (14)


@dataclass
class Lot:
    lot_id: int
    fund: str
    acquired: date
    units: float  # TR units: value = units x TR level
    basis: float


@dataclass
class LotLedger:
    """FIFO lots per fund, recorded during the gated run (item 14). Purchase cost is in the
    basis; selling cost comes off the proceeds; a distribution splits the accrued lot value."""

    lots: dict[str, list[Lot]] = field(default_factory=dict)
    purchases: list[dict[str, Any]] = field(default_factory=list)
    sales: list[dict[str, Any]] = field(default_factory=list)
    distributions: list[dict[str, Any]] = field(default_factory=list)
    cash_interest: list[dict[str, Any]] = field(default_factory=list)
    next_id: int = 1

    def _new_lot(self, fund: str, day: date, units: float, basis: float) -> Lot:
        lot = Lot(self.next_id, fund, day, units, basis)
        self.next_id += 1
        self.lots.setdefault(fund, []).append(lot)
        return lot

    def units(self, fund: str) -> float:
        return math.fsum(lot.units for lot in self.lots.get(fund, []))

    def buy(self, fund: str, day: date, value: float, level: float, cost: float) -> None:
        lot = self._new_lot(fund, day, value / level, value * (1.0 + cost))
        self.purchases.append({"date": day.isoformat(), "fund": fund, "lot": lot.lot_id,
                               "value": value, "cost": value * cost, "basis": lot.basis})

    def sell(self, fund: str, day: date, value: float, level: float, cost: float,
             close_all: bool) -> None:
        """First in, first out. ``close_all`` sells every lot of the fund (target zero)."""
        remaining = value
        lots = self.lots.get(fund, [])
        for lot in lots:
            if not close_all and remaining <= SELL_RESIDUE * value:
                break
            lot_value = lot.units * level
            take = lot_value if close_all or remaining >= lot_value else remaining
            share = take / lot_value
            basis = lot.basis if share >= 1.0 else lot.basis * share
            self.sales.append({
                "date": day.isoformat(), "fund": fund, "lot": lot.lot_id,
                "acquired": lot.acquired.isoformat(), "value": take,
                "proceeds": take * (1.0 - cost), "cost": take * cost, "basis": basis,
            })
            if share >= 1.0:
                lot.units, lot.basis = 0.0, 0.0
            else:
                lot.units -= lot.units * share
                lot.basis -= basis
            remaining -= take
        if not close_all and remaining > SELL_RESIDUE * value:
            raise SystemExit(f"{fund}: lot ledger sale on {day} exceeds the lots held")
        self.lots[fund] = [lot for lot in lots if lot.units > 0.0]

    def distribute(self, fund: str, day: date, frac: float, level: float) -> None:
        """On an ex-date, after that day's TR accrual: each held lot of value V keeps
        V - V x div/(close+div) (``frac``) with its date and basis; the distribution goes to a
        new lot dated the ex-date with basis equal to it. Units only move between lots, so the
        fund's value is unchanged and the distribution is not added to the level twice. The
        new lots of one fund and day would share date and basis-to-value, so they are kept as
        one lot (identical under FIFO, where they would be consumed consecutively)."""
        lots = self.lots.get(fund, [])
        if not lots or frac <= 0:
            return
        parts = [lot.units * frac for lot in lots]
        for lot, part in zip(lots, parts, strict=True):
            lot.units -= part
        moved = math.fsum(parts)
        amount = moved * level
        lot = self._new_lot(fund, day, moved, amount)
        self.distributions.append({"date": day.isoformat(), "fund": fund, "amount": amount,
                                   "new_lot": lot.lot_id})

    def interest(self, day: date, amount: float) -> None:
        if amount != 0.0:
            self.cash_interest.append({"date": day.isoformat(), "amount": amount})

    def open_lots(self, level: Mapping[str, float]) -> list[dict[str, Any]]:
        return [{"fund": f, "lot": lot.lot_id, "acquired": lot.acquired.isoformat(),
                 "units": lot.units, "basis": lot.basis, "value": lot.units * level[f]}
                for f in sorted(self.lots) for lot in self.lots[f]]

    def as_json(self, level: Mapping[str, float]) -> dict[str, Any]:
        return {"purchases": self.purchases, "sales": self.sales,
                "distributions": self.distributions, "cash_interest": self.cash_interest,
                "open_lots_at_end": self.open_lots(level)}


# ---------------------------------------------------------------------------- the gated book


@dataclass
class BookRun:
    """A gated curve: ``levels[k]`` is the value at the close of session s0+k, levels[0] the
    pre-trade 1.0 (docs/23 item 11)."""

    name: str
    levels: list[float]
    executions: list[dict[str, Any]]
    ledger: LotLedger
    trades: int = 0
    notional: float = 0.0
    costs: float = 0.0
    sessions_invested: int = 0
    final_cash: float = 0.0
    final_levels: dict[str, float] = field(default_factory=dict)


class Engine:
    """Multi-fund book on the docs/23 ``Book``/``rebalance`` (cost solved first, 10 bp on all
    traded fund notional, cash leg free), with the lot ledger kept in step."""

    def __init__(self, market: SectorMarket, name: str, s0: int, cost: float) -> None:
        self.m = market
        self.book = ro.Book({}, 1.0, {})
        self.cost = cost
        self.s0 = s0
        self.run = BookRun(name, [1.0], [], LotLedger())

    def values(self, i: int) -> dict[str, float]:
        return self.book.values(self.m.base, i)

    def total(self, i: int) -> float:
        return self.book.total(self.m.base, i)

    def accrue(self, i: int) -> None:
        """Session i > s0: holdings earn the TR return (implicit in units x TR); idle cash
        earns the DTB3 factor; distributions and interest go to the ledger, dated i."""
        if i <= self.s0:
            return
        day = self.m.dates[i]
        before = self.book.cash
        self.book.cash *= self.m.base.cash[i]
        self.run.ledger.interest(day, before * (self.m.base.cash[i] - 1.0))
        for fund in sorted(self.run.ledger.lots):
            frac = self.m.base.div_frac[fund][i]
            if frac > 0 and self.run.ledger.lots[fund]:
                self.run.ledger.distribute(fund, day, frac, self.m.base.tr[fund][i])
        self.reconcile(i, "distribution")

    def trade(self, i: int, weights: Mapping[str, float]) -> ro.TradeResult:
        for a in weights:
            self.book.units.setdefault(a, 0.0)
            self.book.basis.setdefault(a, 0.0)
        held = self.values(i)
        wealth = math.fsum(held.values()) + self.book.cash
        res = ro.rebalance(self.book, self.m.base, i, weights, self.cost)
        if res.notional == 0.0:
            return res
        day = self.m.dates[i]
        for a in sorted(held):
            target = weights.get(a, 0.0) * res.value_after  # exactly rebalance()'s target
            delta = target - held[a]
            level = self.m.base.tr[a][i]
            if delta > 0:
                self.run.ledger.buy(a, day, delta, level, self.cost)
            elif delta < 0:
                self.run.ledger.sell(a, day, -delta, level, self.cost,
                                     close_all=weights.get(a, 0.0) == 0.0)
        after = self.total(i)
        if abs(after + res.cost - wealth) > LEDGER_TOLERANCE * max(1.0, wealth):
            raise SystemExit(f"{self.run.name}: holdings + cash + cost {after + res.cost} != "
                             f"pre-trade wealth {wealth} on {day}")
        self.run.trades += 1
        self.run.notional += res.notional
        self.run.costs += res.cost
        self.reconcile(i, "trade")
        return res

    def reconcile(self, i: int, when: str) -> None:
        """The lot ledger must equal the gated fund values (item 14), else stop."""
        scale = LEDGER_TOLERANCE * max(1.0, self.total(i))
        for a, u in self.book.units.items():
            gap = abs(self.run.ledger.units(a) - u) * self.m.base.tr[a][i]
            if gap > scale:
                raise SystemExit(f"{self.run.name}: lot ledger for {a} differs from the book by "
                                 f"{gap} after the {when} on {self.m.dates[i]}")

    def mark(self, i: int) -> None:
        if any(u > 0 for u in self.book.units.values()):
            self.run.sessions_invested += 1
        if i > self.s0:
            self.run.levels.append(self.total(i))

    def finish(self, e: int) -> BookRun:
        self.reconcile(e, "final close")
        level = {a: self.m.base.tr[a][e] for a in self.book.units}
        lots_value = math.fsum(lot["value"] for lot in self.run.ledger.open_lots(level))
        if abs(lots_value + self.book.cash - self.run.levels[-1]) > LEDGER_TOLERANCE * max(
                1.0, self.run.levels[-1]):
            raise SystemExit(f"{self.run.name}: open lots + cash do not equal the final value")
        self.run.final_cash = self.book.cash
        self.run.final_levels = level
        return self.run


def _weights(values: Mapping[str, float], total: float) -> tuple[dict[str, float], float]:
    w = {a: v / total for a, v in sorted(values.items()) if v > 0}
    return w, 1.0 - math.fsum(w.values())


def simulate_sr(market: SectorMarket, params: Params = FROZEN
                ) -> tuple[BookRun, list[dict[str, Any]]]:
    """Items 4-11 for SR: the gated run and its monthly records."""
    dates = market.dates
    sched = scheduled_evaluations(dates, params)
    table = eligibility_table(market, sched)  # stops before any portfolio value is computed
    s0, e = ro.performance_bounds(dates, params.overlay)
    eng = Engine(market, "SR", s0, params.overlay.cost)
    months: list[dict[str, Any]] = []
    pending: dict[int, dict[str, Any]] = {}

    def decide(s: Scheduled, eligible: Sequence[str]) -> None:
        scores = {t: momentum_score(market.base.tr[t], s) for t in eligible}
        hurdle = cash_hurdle(market.base.cash, s)
        slots, membership = rank_slots(scores, hurdle)
        if s.signal < s0:  # before the s0 close the book is 1.0 in cash (item 11)
            values: dict[str, float] = {}
            total = 1.0
        else:
            values, total = eng.values(s.signal), eng.total(s.signal)
        rule, deviations = trade_rule(membership, values, total)
        w, cash_w = _weights(values, total)
        row = {
            "signal_month": _month_str(s.month),
            "signal_date": dates[s.signal].isoformat(),
            "execution_date": dates[s.execute].isoformat(),
            "lookback_anchor_date": dates[s.anchor].isoformat(),
            "lookback_end_date": dates[s.last].isoformat(),
            "eligible": list(eligible),
            "not_eligible": [t for t in market.sectors if t not in eligible],
            "scores": scores,
            "hurdle": hurdle,
            "ranked_slots": slots,
            "membership": membership,
            "held_at_signal": sorted(a for a, v in values.items() if v > 0),
            "weights_at_signal": w,
            "cash_weight_at_signal": cash_w,
            "drift_deviations": deviations,
            "rule": rule,
            "trade": rule in ("9(a)", "9(b)"),
        }
        pending[s.execute] = row
        months.append(row)

    def execute(i: int) -> None:
        row = pending.pop(i)
        values, total = eng.values(i), eng.total(i)
        row["value_before"] = total
        row["weights_before"], row["cash_weight_before"] = _weights(values, total)
        notional = cost = 0.0
        if row["trade"]:
            target = {t: SLOT_WEIGHT for t in row["membership"]}
            res = eng.trade(i, target)
            notional, cost = res.notional, res.cost
            if res.notional > 0:
                eng.run.executions.append({"date": dates[i].isoformat(),
                                           "signal_date": row["signal_date"],
                                           "rule": row["rule"], "target": target,
                                           "notional": res.notional, "cost": res.cost})
        after = eng.total(i)
        row["value_after"] = after
        row["weights_after"], row["cash_weight_after"] = _weights(eng.values(i), after)
        row["notional"] = notional
        row["turnover"] = notional / total
        row["cost"] = cost

    by_signal = {s.signal: (s, table[k]) for k, s in enumerate(sched)}
    for s, eligible in by_signal.values():
        if s.signal < s0:
            decide(s, eligible)
    for i in range(s0, e + 1):
        eng.accrue(i)
        if i in pending:
            execute(i)
        if i in by_signal and i >= s0:
            decide(*by_signal[i])
        eng.mark(i)
    if pending:
        raise SystemExit("a scheduled execution was not reached")
    return eng.finish(e), months


def simulate_buy_and_hold(market: SectorMarket, asset: str, params: Params = FROZEN
                          ) -> BookRun:
    """Item 11: buy 100 % at the s0 close with 10 bp and never trade again. Levels must equal
    the docs/23 ``run_design`` curve; the gates use that curve."""
    s0, e = ro.performance_bounds(market.dates, params.overlay)
    eng = Engine(market, f"BH-{asset}", s0, params.overlay.cost)
    for i in range(s0, e + 1):
        eng.accrue(i)
        if i == s0:
            res = eng.trade(i, {asset: 1.0})
            eng.run.executions.append({"date": market.dates[i].isoformat(),
                                       "target": {asset: 1.0}, "notional": res.notional,
                                       "cost": res.cost})
        eng.mark(i)
    run = eng.finish(e)
    docs23 = ro.run_design(market.base, f"BH-{asset}", s0, e, params.overlay).levels
    if len(docs23) != len(run.levels) or any(
            abs(a - b) > BH_LEVEL_TOLERANCE * max(1.0, abs(b))
            for a, b in zip(run.levels, docs23, strict=True)):
        raise SystemExit(f"BH-{asset}: ledger replay differs from the docs/23 curve")
    run.levels = list(docs23)
    return run


# ============================================================================ tax stresses (14)
#
# Float to Decimal: every float from the gated run (lot basis, proceeds, terminal value,
# distribution, interest, final value) enters the W-10 code as ``Decimal(x)``, the exact binary
# value of the float, with no rounding at conversion. W-10 then works in Decimal (default
# context, 28 significant digits). Results come back as ``float(Decimal)`` for the JSON.


def _dec(x: float) -> Decimal:
    return Decimal(x)


def tax_ledger(run: BookRun, qualified: bool) -> ce.TaxLedger:
    led = run.ledger
    return ce.TaxLedger(
        realised=tuple(ce.RealisedLot(date.fromisoformat(s["acquired"]),
                                      date.fromisoformat(s["date"]),
                                      _dec(s["basis"]), _dec(s["proceeds"]))
                       for s in led.sales),
        open_lots=tuple(ce.OpenLot(date.fromisoformat(o["acquired"]), _dec(o["basis"]),
                                   _dec(o["value"]))
                        for o in led.open_lots(run.final_levels)),
        distributions=tuple(ce.Distribution(date.fromisoformat(d["date"]), _dec(d["amount"]),
                                            qualified) for d in led.distributions),
        cash_interest=tuple(ce.CashInterest(date.fromisoformat(c["date"]), _dec(c["amount"]))
                            for c in led.cash_interest),
    )


def _realised_by_character(ledger: ce.TaxLedger, terminal: date) -> dict[str, float]:
    st = lt = Decimal(0)
    for lot in ledger.realised:
        gain = lot.proceeds - lot.cost_basis
        if ce.is_long_term(lot.acquired, lot.disposed):
            lt += gain
        else:
            st += gain
    for o in ledger.open_lots:  # terminal liquidation, exactly as simulate_taxes() does it
        gain = o.terminal_value - o.terminal_value * ce.LIQUIDATION_COST_RATE - o.cost_basis
        if ce.is_long_term(o.acquired, terminal):
            lt += gain
        else:
            st += gain
    return {"short_term": float(st), "long_term": float(lt)}


def investor_flows(start: date, terminal: date, wealth: Decimal, sim: ce.TaxSimulation
                   ) -> tuple[list[tuple[date, Decimal]], Decimal]:
    """W-10 sign convention: -1.0 at the s0 date; each earlier year's tax on its 31 December
    (negative); at the terminal date the final value less liquidation cost less the terminal
    year's tax (positive), which is deducted once only."""
    after = wealth - sim.liquidation_cost - sim.tax_paid_on(terminal)
    flows: list[tuple[date, Decimal]] = [(start, Decimal(-1))]
    flows += [(day, -tax) for day, tax in sim.payments() if day != terminal]
    flows.append((terminal, after))
    return flows, after


def tax_row(run: BookRun, schedule: ce.TaxSchedule, qualified: bool, start: date,
            terminal: date) -> dict[str, Any]:
    ledger = tax_ledger(run, qualified)
    sim = ce.simulate_taxes(ledger, schedule, terminal)
    wealth = _dec(run.levels[-1])
    if abs(float(sim.liquidation_value) + run.final_cash - run.levels[-1]) > (
            LEDGER_TOLERANCE * max(1.0, run.levels[-1])):
        raise SystemExit(f"{run.name}: open lots + cash do not reconcile to the final value")
    flows, after = investor_flows(start, terminal, wealth, sim)
    mwr = ce.money_weighted_return(flows)
    last = sim.years[-1] if sim.years else None
    return {
        "schedule": schedule.name,
        "distributions_qualified": qualified,
        "pre_tax_ending_value": run.levels[-1],
        "terminal_proceeds_after_liquidation_cost_and_terminal_tax": float(after),
        "annual_tax_payments": [{"year": y.year, "paid_on": y.paid_on.isoformat(),
                                 "tax": float(y.tax)} for y in sim.years],
        "years": [{"year": y.year, "short_term_taxable": float(y.short_term_taxable),
                   "long_term_taxable": float(y.long_term_taxable),
                   "qualified_distributions": float(y.qualified_distributions),
                   "ordinary_distributions": float(y.ordinary_distributions),
                   "cash_interest": float(y.cash_interest), "tax": float(y.tax),
                   "short_term_carryforward": float(y.short_term_carryforward),
                   "long_term_carryforward": float(y.long_term_carryforward)}
                  for y in sim.years],
        "total_tax_paid": float(sim.total_tax),
        "trading_costs": run.costs,
        "liquidation_cost": float(sim.liquidation_cost),
        "total_trading_and_liquidation_costs": run.costs + float(sim.liquidation_cost),
        "realised_gains": _realised_by_character(ledger, terminal),
        "unused_loss_carryforward": {
            "short_term": float(last.short_term_carryforward) if last else 0.0,
            "long_term": float(last.long_term_carryforward) if last else 0.0,
        },
        "investor_flows": [[d.isoformat(), float(a)] for d, a in flows],
        "money_weighted_return": {
            "status": mwr.status.value, "rate": mwr.rate,
            "unavailable_reason": None if mwr.rate is not None else mwr.reason,
            "roots": list(mwr.roots), "sign_changes": mwr.sign_changes,
            "convention": "W-10: Actual/365, root bracket -99 % .. +1,000 %, unique root",
        },
    }


def tax_report(runs: Mapping[str, BookRun], start: date, terminal: date) -> dict[str, Any]:
    rows: dict[str, dict[str, Any]] = {}
    for row_name, schedule, qualified in TAX_ROWS:
        row = {name: tax_row(run, schedule, qualified, start, terminal)
               for name, run in runs.items()}
        q = row["BH-QQQ"]["money_weighted_return"]["rate"]
        for name, item in row.items():
            r = item["money_weighted_return"]["rate"]
            if r is None or q is None:
                who = name if r is None else "BH-QQQ"
                item["mwr_gap_to_BH-QQQ"] = None
                item["mwr_gap_unavailable_reason"] = f"{who} money-weighted return unavailable"
            else:
                item["mwr_gap_to_BH-QQQ"] = r - q
        rows[row_name] = row
    return {"disclosure": TAX_DISCLOSURE, "terminal_date": terminal.isoformat(),
            "liquidation_cost_rate": float(ce.LIQUIDATION_COST_RATE), "rows": rows}


# ============================================================================ study (12, 15)


def gate_distances(g: Mapping[str, Any]) -> dict[str, Any]:
    """Signed distance of each gate from its threshold, positive on the passing side."""

    def diff(a: float | None, b: float | None) -> float | None:
        return None if a is None or b is None else a - b

    subs = {name: diff(w["design_sharpe"], w["threshold"])
            for name, w in g["sub_windows"]["windows"].items()}
    defined = [v for v in subs.values() if v is not None]
    return {
        "sharpe": diff(g["sharpe"]["value"], g["sharpe"]["threshold"]),
        "max_drawdown": diff(g["max_drawdown"]["threshold"], g["max_drawdown"]["value"]),
        "cagr": diff(g["cagr"]["value"], g["cagr"]["threshold"]),
        "sub_windows": {"windows": subs,
                        "minimum": min(defined) if len(defined) == len(subs) else None},
    }


def _curve_json(run: BookRun, ev: ro.Evaluated, s0: int, e: int) -> dict[str, Any]:
    return {
        "full": asdict(ev.full),
        "sub_windows": {k: asdict(v) for k, v in ev.sub.items()},
        "final_level": run.levels[-1],
        "trades": run.trades,
        "notional_traded": run.notional,
        "costs_paid": run.costs,
        "sessions_invested": run.sessions_invested,
        "sessions": e - s0 + 1,
        "executions": run.executions,
    }


def eligibility_record(months: Sequence[Mapping[str, Any]], params: Params
                       ) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for t, expected in params.expected_first_eligibility:
        actual = next((m["signal_month"] for m in months if t in m["eligible"]), None)
        out[t] = {"expected_first_signal": _month_str(expected), "actual_first_signal": actual,
                  "matches_expectation": actual == _month_str(expected)}
    return out


def study(market: SectorMarket, params: Params = FROZEN) -> dict[str, Any]:
    dates = market.dates
    s0, e = ro.performance_bounds(dates, params.overlay)
    sr, months = simulate_sr(market, params)
    bh = {a: simulate_buy_and_hold(market, a, params) for a in (QQQ, SPY)}
    runs = {"SR": sr, "BH-QQQ": bh[QQQ], "BH-SPY": bh[SPY]}
    ev = {name: ro.evaluate(market.base, s0, run.levels, params.overlay)
          for name, run in runs.items()}
    gate = ro.gates(ev["SR"], ev["BH-QQQ"], params.overlay)
    gate["signed_distance_from_threshold"] = gate_distances(gate)
    out: dict[str, Any] = {
        "performance": {"start": dates[s0].isoformat(), "end": dates[e].isoformat(),
                        "sessions": e - s0 + 1,
                        "years": (dates[e] - dates[s0]).days / ro.DAYS_PER_YEAR},
        "first_eligibility": eligibility_record(months, params),
        "months": months,
        "curves": {name: _curve_json(run, ev[name], s0, e) for name, run in runs.items()},
        "gates_vs_BH-QQQ": gate,
        "BH-SPY_note": "diagnostic only; earns nothing; no gate is computed against it",
        "lot_ledgers": {name: run.ledger.as_json(run.final_levels)
                        for name, run in runs.items()},
        "tax_stresses": tax_report(runs, dates[s0], dates[e]),
        "multiplicity": {"designs_tested": 1, "design": "SR", "passed": gate["pass"],
                         "all_attempts_retained": True,
                         "note": "exploratory historical screen, not a significance claim"},
    }
    out["summary"] = render_summary(out)
    return out


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.2f} %"


def _num(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.3f}"


def render_summary(out: Mapping[str, Any]) -> str:
    perf, g = out["performance"], out["gates_vs_BH-QQQ"]
    lines = [f"Sector-rotation screen SR (docs/25), performance {perf['start']} to "
             f"{perf['end']}; one design, one attempt, retained whatever the result."]
    for name, row in out["curves"].items():
        f = row["full"]
        lines.append(f"{name}: Sharpe {_num(f['sharpe'])}, max drawdown "
                     f"{_pct(f['max_drawdown'])}, CAGR {_pct(f['cagr'])}, trades {row['trades']}.")
    lines.append(f"Gates vs BH-QQQ: Sharpe {g['sharpe']['pass']}, drawdown "
                 f"{g['max_drawdown']['pass']}, CAGR {g['cagr']['pass']}, sub-windows "
                 f"{g['sub_windows']['pass']}; PASS {g['pass']}.")
    for t, rec in out["first_eligibility"].items():
        lines.append(f"{t} first eligible at the {rec['actual_first_signal']} signal "
                     f"(expected {rec['expected_first_signal']}).")
    for row_name, row in out["tax_stresses"]["rows"].items():
        parts = []
        for name, item in row.items():
            m = item["money_weighted_return"]
            parts.append(f"{name} {_pct(m['rate'])}" if m["rate"] is not None
                         else f"{name} unavailable ({m['unavailable_reason']})")
        lines.append(f"After-tax MWR {row_name}: " + ", ".join(parts) + ".")
    lines.append(TAX_DISCLOSURE)
    lines.append(ro.CASH_DISCLOSURE)
    return "\n".join(lines)


def parameters_json(params: Params = FROZEN) -> dict[str, Any]:
    o = params.overlay
    return {
        "cap_date": CAP_DATE.isoformat(),
        "universe": list(SECTORS), "late_funds": list(LATE),
        "grid": {k: (v.isoformat() if isinstance(v, date) else v)
                 for k, v in asdict(params.grid).items()},
        "warmup_start": _month_str(o.warmup_start),
        "performance_start": _month_str(o.performance_start),
        "performance_end": _month_str(o.performance_end),
        "sub_windows": [[n, _month_str(a), _month_str(b)] for n, a, b in o.sub_windows],
        "lookback_months": LOOKBACK_MONTHS, "skip_months": SKIP_MONTHS, "slots": SLOTS,
        "slot_weight": SLOT_WEIGHT, "drift_band": DRIFT_BAND, "drift_float_tolerance": DRIFT_EPS,
        "cost_per_side": o.cost, "annualisation": o.annualisation,
        "sharpe_margin": o.sharpe_margin, "drawdown_ratio": o.drawdown_ratio,
        "cagr_margin": o.cagr_margin, "sub_window_sharpe_margin": o.sub_window_sharpe_margin,
        "cagr_days_per_year": ro.DAYS_PER_YEAR,
        "event_fund": params.event_fund,
        "event_window": [d.isoformat() for d in params.event_window],
        "event_tolerance": EVENT_TOLERANCE,
        "expected_first_eligibility": {t: _month_str(m)
                                       for t, m in params.expected_first_eligibility},
        "liquidation_cost_rate": float(ce.LIQUIDATION_COST_RATE),
    }


# ============================================================================ run mode


def run(data: Path, sectors: Path, out: Path, params: Params = FROZEN, *,
        expected_inputs: Mapping[str, str | None] = PINNED_INPUT_SHA256,
        expected_blobs: Mapping[str, str | None] = PINNED_CODE_BLOBS) -> dict[str, Any]:
    """The single registered run. Pins first, then every data check, then the strategy. Any
    stop is written to ``out`` as a retained STOPPED record and re-raised (non-zero exit)."""
    generated = datetime.now(tz=UTC).isoformat(timespec="seconds")
    checks: dict[str, Any] = {}
    stage = "pinning"
    try:
        blobs = verify_code_blobs(expected_blobs)
        inputs = verify_inputs(input_paths(data, sectors), expected_inputs)
        stage = "data checks"
        market = load_and_check(data, sectors, params, checks)
        stage = "strategy"
        body = study(market, params)
    except SystemExit as stop:
        _write(out, {"generated_utc": generated, "mode": "run", "registration": REGISTRATION,
                     "status": "STOPPED", "stage": stage, "stop": str(stop.code),
                     "data_checks": checks if stage != "pinning" else {}})
        raise
    result = {
        "generated_utc": generated,
        "mode": "run",
        "registration": REGISTRATION,
        "status": "COMPLETED",
        "inputs": {"files": inputs, "code_blobs": blobs, "executed_blobs": code_blob_record(),
                   "parameters": parameters_json(params),
                   "cash_disclosure": ro.CASH_DISCLOSURE},
        "data_checks": checks,
        **body,
    }
    _write(out, result)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, required=True,
                        help="dir with QQQ.json, SPY.json, DTB3.csv")
    parser.add_argument("--sectors", type=Path, required=True,
                        help="dir with the eleven sector files XL*.json")
    parser.add_argument("--out", type=Path, required=True, help="output JSON path")
    parser.add_argument("--admit", action="store_true",
                        help="data admission only (docs/25 section 4 step 5)")
    parser.add_argument("--manifest", type=Path,
                        help="admission: file of '<sha256>  <file name>' lines")
    args = parser.parse_args(argv)
    if args.admit != (args.manifest is not None):
        parser.error("--admit and --manifest go together, and only in admission mode")
    if args.admit:
        record = admit(args.data, args.sectors, args.manifest, args.out)
        print(f"admission {record['status']}: {args.out}")
        return 0
    result = run(args.data, args.sectors, args.out)
    print(result["summary"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
