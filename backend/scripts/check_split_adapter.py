"""W-47 Part B, F5: read-only check of the dated split-reference adapter before release.

GPT's F5 text (design note 12.3): "Before B is released, verify the dated split-reference
adapter and the evidence of adjustment vintage using an authorized known historical split case
or retained provider evidence. Verify execution dates, complete pagination, empty-list handling
and failure handling." The release checklist runs this once on the Paper host
(``ssh swing-paper ...``) and records its JSON report; only a reviewed change that records the
report may set ``persistence.split_reference.F5_EMPTY_CONTRACT_ESTABLISHED``.

    python -m scripts.check_split_adapter --case NVDA:2024-06-10 --case AAPL:2020-08-31 \\
        --empty-symbol <a symbol with no split on record> [--vintage-symbol NVDA]

* Provider reads only (``MassiveClient.reference_splits``, the production adapter); with
  ``DATABASE_URL`` set, a read-only ``daily_bars`` read for ``--vintage-symbol`` around its
  split shows each stored bar's first-stored date (``ingested_at``) beside its close, so the
  14.1 item 4 reading of ``ingested_at`` as the adjustment vintage can be judged.
* Nothing is written anywhere. ``MASSIVE_API_KEY`` and ``DATABASE_URL`` are never printed.

Checks reported (each PASS or FAIL with its facts):
1. execution dates: every ``--case`` symbol's expected execution date is listed;
2. pagination: the read followed ``next_url`` to its end (``complete``) and every page is OK;
3. empty-list handling: the ``--empty-symbol`` answer's raw shape, and whether every page
   carries a ``results`` list (the shape F5 would establish as the valid empty answer);
4. failure handling: an invalid request raises (``MassiveError`` or ``ValueError``), never an
   empty "no split" answer.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from swing_trading_assistant.providers.massive import MassiveClient


def page_facts(pages: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Shape facts of one lookup's raw pages (no values beyond keys and counts)."""
    return {
        "page_count": len(pages),
        "statuses": sorted({str(page.get("status")) for page in pages}),
        "every_page_has_results_list": bool(pages) and all(
            isinstance(page.get("results"), list) for page in pages
        ),
        "pages_without_results_key": sum("results" not in page for page in pages),
        "last_page_has_next_url": bool(pages) and bool(pages[-1].get("next_url")),
    }


def check_case(
    reader: Callable[[str], Any], symbol: str, expected: date,
) -> dict[str, Any]:
    try:
        response = reader(symbol)
    except Exception as error:  # reported, never treated as "no split"
        return {"symbol": symbol, "result": "FAIL", "error": type(error).__name__}
    dates = sorted({str(item.get("execution_date")) for item in response.results})
    facts = page_facts(response.raw_pages)
    passed = (
        expected.isoformat() in dates
        and response.complete is True
        and not facts["last_page_has_next_url"]
        and facts["statuses"] == ["OK"]
    )
    return {
        "symbol": symbol, "expected_execution_date": expected.isoformat(),
        "execution_dates": dates, "complete": response.complete, **facts,
        "result": "PASS" if passed else "FAIL",
    }


def check_empty(reader: Callable[[str], Any], symbol: str) -> dict[str, Any]:
    try:
        response = reader(symbol)
    except Exception as error:
        return {"symbol": symbol, "result": "FAIL", "error": type(error).__name__}
    facts = page_facts(response.raw_pages)
    return {
        "symbol": symbol, "record_count": len(response.results), **facts,
        "raw_keys": sorted({key for page in response.raw_pages for key in page}),
        "result": (
            "PASS" if not response.results and facts["every_page_has_results_list"]
            else "REVIEW"
        ),
    }


def check_failure(reader: Callable[[str], Any], symbol: str = "INVALID SYMBOL!") -> dict[str, Any]:
    try:
        response = reader(symbol)
    except Exception as error:
        return {"request": "invalid symbol", "raised": type(error).__name__, "result": "PASS"}
    return {"request": "invalid symbol", "raised": None,
            "record_count": len(response.results), "result": "FAIL"}


def vintage_rows(database_url: str, symbol: str, around: date) -> list[dict[str, Any]]:
    """Read-only: stored bars within 10 days of ``around`` with their first-stored date."""
    from sqlalchemy import create_engine, text

    engine = create_engine(database_url, connect_args={
        "options": "-c default_transaction_read_only=on"})
    try:
        with engine.connect() as connection:
            rows = connection.execute(text("""
                SELECT bar.session_date, bar.close, bar.ingested_at,
                       (SELECT count(*) FROM daily_bar_revisions revision
                        WHERE revision.instrument_id = bar.instrument_id
                          AND revision.session_date = bar.session_date) AS revisions
                FROM daily_bars bar JOIN instruments instrument
                  ON instrument.id = bar.instrument_id
                WHERE instrument.symbol = :symbol AND bar.provider = 'massive'
                  AND bar.adjustment_basis = 'split-adjusted-dividend-unadjusted'
                  AND bar.session_date BETWEEN :start AND :end
                ORDER BY bar.session_date
            """), {"symbol": symbol, "start": around - timedelta(days=10),
                   "end": around + timedelta(days=10)}).mappings().all()
            connection.rollback()
    finally:
        engine.dispose()
    return [{"session_date": row["session_date"].isoformat(), "close": str(row["close"]),
             "first_stored": row["ingested_at"].isoformat(), "revisions": row["revisions"]}
            for row in rows]


def _case(value: str) -> tuple[str, date]:
    symbol, _, day = value.partition(":")
    return symbol.strip().upper(), date.fromisoformat(day)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--case", action="append", type=_case, required=True,
                        help="SYMBOL:YYYY-MM-DD of a known historical split")
    parser.add_argument("--empty-symbol", required=True)
    parser.add_argument("--vintage-symbol", default=None)
    args = parser.parse_args(argv)
    key = os.environ.get("MASSIVE_API_KEY")
    if not key:
        raise SystemExit("F5 check: MASSIVE_API_KEY is not set")
    client = MassiveClient(key)
    try:
        report: dict[str, Any] = {
            "check": "w47b-f5-split-adapter-v1",
            "cases": [check_case(client.reference_splits, symbol, day)
                      for symbol, day in args.case],
            "empty": check_empty(client.reference_splits, args.empty_symbol),
            "failure": check_failure(client.reference_splits),
        }
    finally:
        client.close()
    database_url = os.environ.get("DATABASE_URL")
    if args.vintage_symbol and database_url:
        around = dict(args.case).get(args.vintage_symbol.upper())
        if around is not None:
            report["vintage"] = {
                "symbol": args.vintage_symbol.upper(),
                "bars": vintage_rows(database_url, args.vintage_symbol.upper(), around),
            }
    print(json.dumps(report, indent=2, sort_keys=True))
    passed = all(case["result"] == "PASS" for case in report["cases"]) and (
        report["failure"]["result"] == "PASS"
    )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
