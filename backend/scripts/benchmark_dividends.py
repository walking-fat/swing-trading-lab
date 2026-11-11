"""Benchmark dividends: capped backfill, scorecard refresh and validation (W-01a).

Fetches the cash distributions of SPY, QQQ, IEF, AGG and BIL from one explicitly
chosen source, rebuilds each symbol's total-return level from the stored
``daily_bars`` closes and those distributions, and checks it against Yahoo's
``adjclose`` on every stored session (max relative discrepancy <= 0.1 %), plus the
docs/22 Yahoo-internal check (<= 1 %) and a missing-dividend-year check. Each
symbol that passes is stored in its own transaction (``stored``); a symbol whose
source read or cross-check fails is not stored (``not_stored``) and does not block
the others. Any failure makes ``passed`` false and the exit code 1.

``refresh`` tolerates Yahoo lagging the source: a source-only ex-date within
``REFERENCE_LAG_DAYS`` of the last session that fits the symbol's cadence, amount
and yield history (stored events of the same source) is reported as
``unconfirmed_recent`` and left out of the comparison with Yahoo's adjclose, which
lacks it too. Nothing about it is remembered: once Yahoo lists the event, the next
refresh compares it like any other.

    # history, ex-dates <= 2026-09-25 (hard cap in the loader)
    python -m scripts.benchmark_dividends backfill --source massive --start 2021-09-29
    # live scorecard window: 2026-08-31 .. --through (<= today), benchmarks only;
    # ``--through auto`` = the last completed NYSE session (host timer)
    python -m scripts.benchmark_dividends refresh --source massive --through auto
    # read-only: stored dividends + stored closes vs Yahoo adjclose
    python -m scripts.benchmark_dividends validate --source massive --start 2021-09-29

``backfill`` and ``validate`` refuse an ``--end`` after the 2026-09-25 research
cap (exit 2); only ``refresh`` reaches past it, for the live scorecard.
``--source`` is required (``massive`` uses ``MASSIVE_API_KEY``; ``yahoo`` needs no
key). The database URL comes from ``--database-url`` or ``DATABASE_URL``. The
validation always reads Yahoo (free, keyless); if Yahoo is unreachable the run
fails instead of skipping the check.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.ingestion.dividends import (
    BENCHMARK_SYMBOLS,
    DIVIDEND_HISTORY_CAP,
    MASSIVE,
    REFERENCE_LAG_DAYS,
    SCORECARD_FORWARD_START,
    SOURCES,
    DividendCapError,
    DividendFetch,
    DividendSource,
    DividendSourceError,
    FetchPurpose,
    ValidationReport,
    YahooChart,
    YahooChartClient,
    chart_within,
    fetch_dividends,
    source_for,
    validate_total_return,
)
from swing_trading_assistant.owner_advice import is_trading_day
from swing_trading_assistant.persistence.benchmark_dividends import (
    DividendConflictError,
    PostgresBenchmarkDividendRepository,
    StoreOutcome,
)
from swing_trading_assistant.total_return import TotalReturnError

AUTO = "auto"
# Stored events (same source) before the refresh window, for the cadence and amount
# checks of recent events that Yahoo does not list yet.
HISTORY_DAYS = 400
NEW_YORK = ZoneInfo("America/New_York")
SESSION_CLOSE = time(16, 0)


def last_completed_session(now: datetime) -> date:
    """The newest NYSE session whose regular close (16:00 New York) has passed."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    local = now.astimezone(NEW_YORK)
    day = local.date() if local.time() >= SESSION_CLOSE else local.date() - timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def _through(value: str) -> date | str:
    return AUTO if value == AUTO else date.fromisoformat(value)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("backfill", "refresh", "validate"):
        command = sub.add_parser(name)
        command.add_argument("--source", choices=SOURCES, required=True)
        command.add_argument("--symbols", nargs="*", default=list(BENCHMARK_SYMBOLS),
                             choices=BENCHMARK_SYMBOLS)
        if name == "refresh":
            command.add_argument("--through", type=_through, required=True,
                                 help="ISO date, or 'auto' for the last completed session")
        else:
            command.add_argument("--start", type=date.fromisoformat, required=True)
            command.add_argument("--end", type=date.fromisoformat, default=DIVIDEND_HISTORY_CAP)
    return parser


def _parse(argv: Sequence[str] | None, now: datetime) -> argparse.Namespace:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "refresh":
        if args.through == AUTO:
            args.through = last_completed_session(now)
    elif args.end > DIVIDEND_HISTORY_CAP:
        parser.error(f"{args.command} --end {args.end} is after the research cap "
                     f"{DIVIDEND_HISTORY_CAP}; only refresh (live scorecard) reaches past it")
    return args


def _window(args: argparse.Namespace) -> tuple[date, date, FetchPurpose]:
    if args.command == "refresh":
        return SCORECARD_FORWARD_START, args.through, FetchPurpose.SCORECARD_FORWARD
    return args.start, args.end, FetchPurpose.BACKFILL


def run(argv: Sequence[str] | None = None, *, now: datetime | None = None) -> int:
    at = (now or datetime.now(UTC)).astimezone(UTC)
    args = _parse(argv, at)
    if not args.database_url:
        print("DATABASE_URL (or --database-url) is required", file=sys.stderr)
        return 2
    start, end, purpose = _window(args)
    engine = create_engine(args.database_url)
    factory = sessionmaker(engine, class_=Session, expire_on_commit=False)
    repository = PostgresBenchmarkDividendRepository(factory)
    massive_client = None
    report: dict[str, Any] = {"command": args.command, "source": args.source,
                              "start": start.isoformat(), "end": end.isoformat(),
                              "purpose": purpose.value, "symbols": {}}
    failed = False
    try:
        if args.source == MASSIVE and args.command != "validate":
            from swing_trading_assistant.providers.massive import MassiveClient

            key = os.environ.get("MASSIVE_API_KEY")
            if not key:
                print("MASSIVE_API_KEY is required for --source massive", file=sys.stderr)
                return 2
            massive_client = MassiveClient(key)
        source = (source_for(args.source, massive_client=massive_client)
                  if args.command != "validate" else None)
        failed = not check_symbols(report, args.symbols, args.source, start, end, purpose,
                                   repository=repository, source=source,
                                   yahoo=YahooChartClient(), today=at.date())
    except DividendSourceError as error:
        report["error"] = f"{type(error).__name__}: {error}"
        failed = True
    finally:
        if massive_client is not None:
            massive_client.close()
        engine.dispose()
    report["passed"] = not failed
    print(json.dumps(report, indent=1, default=str))
    return 1 if failed else 0


class Repository(Protocol):
    def stored_closes(self, symbol: str, start: date, end: date) -> dict[date, float]: ...

    def stored_dividends(self, symbol: str, source: str, start: date,
                         end: date) -> dict[date, float]: ...

    def coverage(self, symbol: str, source: str, start: date) -> date | None: ...

    def store(self, fetch: DividendFetch, purpose: FetchPurpose) -> StoreOutcome: ...


class Chart(Protocol):
    def chart(self, symbol: str, start: date, end: date) -> YahooChart: ...


def _check_symbol(symbol: str, source_name: str, start: date, end: date,
                  purpose: FetchPurpose, *, repository: Repository,
                  source: DividendSource | None, yahoo: Chart,
                  today: date) -> tuple[dict[str, Any], DividendFetch | None]:
    closes = repository.stored_closes(symbol, start, end)
    if len(closes) < 2:
        return {"passed": False, "error": "fewer than 2 stored closes"}, None
    fetch = None
    history: dict[date, float] = {}
    lag_days = 0
    if source is not None:
        fetch = fetch_dividends(source, symbol, start, end, purpose, today=today)
        dividends = fetch.amounts()
        if purpose is FetchPurpose.SCORECARD_FORWARD:
            lag_days = REFERENCE_LAG_DAYS
            history = repository.stored_dividends(
                symbol, source_name, end - timedelta(days=HISTORY_DAYS), end)
    else:
        dividends = repository.stored_dividends(symbol, source_name, start, end)
        covered = repository.coverage(symbol, source_name, start)
        if covered is None or covered < max(closes):
            return {"passed": False, "error": f"stored coverage ends {covered}"}, None
    first = min(closes)
    chart = chart_within(yahoo.chart(symbol, first, end), first, end)
    outcome: ValidationReport = validate_total_return(
        symbol, source_name, closes, dividends, chart,
        reference_lag_days=lag_days, history=history)
    return outcome.as_data(), fetch


def check_symbols(report: dict[str, Any], symbols: Sequence[str], source_name: str,
                  start: date, end: date, purpose: FetchPurpose, *,
                  repository: Repository, source: DividendSource | None, yahoo: Chart,
                  today: date) -> bool:
    """Validate each symbol; store each fetched symbol that passed, in its own
    transaction, so one failing symbol never blocks the others. Fills
    ``report['symbols']`` (and, with a source, ``stored`` and ``not_stored``) and
    returns whether every symbol passed and was stored."""
    all_passed = True
    stored: dict[str, dict[str, int]] = {}
    not_stored: list[str] = []
    for symbol in symbols:
        try:
            data, fetch = _check_symbol(symbol, source_name, start, end, purpose,
                                        repository=repository, source=source, yahoo=yahoo,
                                        today=today)
        except (DividendCapError, DividendSourceError, TotalReturnError) as error:
            data, fetch = {"passed": False, "error": f"{type(error).__name__}: {error}"}, None
        if source is not None and data["passed"] and fetch is not None:
            try:
                outcome = repository.store(fetch, purpose)
                stored[symbol] = {"inserted": outcome.inserted, "unchanged": outcome.unchanged}
            except DividendConflictError as error:
                data = {**data, "passed": False,
                        "error": f"{type(error).__name__}: {error}"}
        if source is not None and symbol not in stored:
            not_stored.append(symbol)
        report["symbols"][symbol] = data
        all_passed = all_passed and bool(data["passed"])
    if source is not None:
        report["stored"] = stored
        report["not_stored"] = not_stored
    return all_passed


if __name__ == "__main__":
    sys.exit(run())
