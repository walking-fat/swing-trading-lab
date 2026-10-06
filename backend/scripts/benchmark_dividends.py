"""Benchmark dividends: capped backfill, scorecard refresh and validation (W-01a).

Fetches the cash distributions of SPY, QQQ, IEF, AGG and BIL from one explicitly
chosen source, rebuilds each symbol's total-return level from the stored
``daily_bars`` closes and those distributions, and checks it against Yahoo's
``adjclose`` on every stored session (max relative discrepancy <= 0.1 %), plus the
docs/22 Yahoo-internal check (<= 1 %) and a missing-dividend-year check. Only when
every symbol passes are the fetches stored, in one transaction; any source or
cross-check failure exits non-zero, prints the report and stores nothing.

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
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.ingestion.dividends import (
    BENCHMARK_SYMBOLS,
    DIVIDEND_HISTORY_CAP,
    MASSIVE,
    SCORECARD_FORWARD_START,
    SOURCES,
    DividendCapError,
    DividendFetch,
    DividendSourceError,
    FetchPurpose,
    ValidationReport,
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
    store_fetch,
)
from swing_trading_assistant.total_return import TotalReturnError

AUTO = "auto"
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
    fetches: list[DividendFetch] = []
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
        yahoo = YahooChartClient()
        today = at.date()
        for symbol in args.symbols:
            closes = repository.stored_closes(symbol, start, end)
            if len(closes) < 2:
                report["symbols"][symbol] = {"passed": False, "error": "fewer than 2 stored closes"}
                failed = True
                continue
            if source is not None:
                fetch = fetch_dividends(source, symbol, start, end, purpose, today=today)
                fetches.append(fetch)
                dividends = fetch.amounts()
            else:
                dividends = repository.stored_dividends(symbol, args.source, start, end)
                covered = repository.coverage(symbol, args.source, start)
                if covered is None or covered < max(closes):
                    report["symbols"][symbol] = {
                        "passed": False, "error": f"stored coverage ends {covered}"}
                    failed = True
                    continue
            first = min(closes)
            chart = chart_within(yahoo.chart(symbol, first, end), first, end)
            outcome: ValidationReport = validate_total_return(
                symbol, args.source, closes, dividends, chart)
            report["symbols"][symbol] = outcome.as_data()
            failed = failed or not outcome.passed
        if not failed and fetches:
            with factory.begin() as session:
                stored = {fetch.symbol: store_fetch(session, fetch, purpose) for fetch in fetches}
            report["stored"] = {s: {"inserted": o.inserted, "unchanged": o.unchanged}
                                for s, o in stored.items()}
    except (DividendCapError, DividendSourceError, DividendConflictError,
            TotalReturnError) as error:
        report["error"] = f"{type(error).__name__}: {error}"
        failed = True
    finally:
        if massive_client is not None:
            massive_client.close()
        engine.dispose()
    report["passed"] = not failed
    if failed and fetches:
        report["stored"] = "nothing stored (a check failed)"
    print(json.dumps(report, indent=1, default=str))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
