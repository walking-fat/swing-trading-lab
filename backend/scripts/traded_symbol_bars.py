"""Daily bars for symbols Paper has traded: read-only gap report, or one backfill pass.

The planner fetches bars only for the day's universe; ``history_backfill`` keeps
every Champion Paper traded symbol current forward (open: through the last
completed session; closed: through its last fill session). This script lets the
coordinator see the gaps and, if it does not want to wait for the planner's next
post-cut probe, run that same hook once.

    # read-only: per traded symbol, the sessions between its first fill and its
    # target that have no VALID complete massive bar (exit 1 if any)
    python -m scripts.traded_symbol_bars report
    # one pass of the planner's history-backfill hook (same code, same provenance:
    # raw payload in raw_provider_payloads, provider massive, quality VALID);
    # idempotent, skips itself during US market hours (exit 2), reads only the
    # Alpaca Paper calendar, never an order endpoint
    python -m scripts.traded_symbol_bars run

Run inside the planner container (it has MASSIVE_API_KEY, the Alpaca Paper
calendar keys and DATABASE_URL), workdir /app/backend.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.history_backfill import (
    HistoryBackfillConfig,
    HistoryBackfillRunner,
    PostgresHistoryBackfillRepository,
)

# Stored calendar only (no provider call); same scope as the forward refresh.
REPORT_SQL = """
WITH completed AS (
  SELECT session_date FROM market_sessions
  WHERE close_at + interval '20 minutes' <= CAST(:now AS timestamptz)
), window_end AS (SELECT max(session_date) AS session_date FROM completed),
fills AS (
  SELECT instrument.id AS instrument_id, instrument.symbol, intent.purpose, fill.quantity,
         CAST(timezone('America/New_York', fill.executed_at) AS date) AS fill_session
  FROM paper_fill_observations fill
  JOIN order_intents intent ON intent.id = fill.order_intent_id
  JOIN trade_plans plan ON plan.id = intent.trade_plan_id
  JOIN signals signal ON signal.id = plan.signal_id
  JOIN instruments instrument ON instrument.id = signal.instrument_id
  WHERE plan.portfolio = 'CHAMPION_PAPER' AND fill.broker = 'ALPACA_PAPER'
    AND intent.purpose IN ('ENTRY', 'ENSURE_PROTECTIVE_STOP', 'EXIT_SUBMIT_MARKET_SELL',
                           'EXIT_SUBMIT_STOP_SELL', 'EXIT_REPLACE_STOP_SELL')
), traded AS (
  SELECT instrument_id, symbol, min(fill_session) AS first_fill,
         sum(CASE WHEN purpose = 'ENTRY' THEN quantity ELSE -quantity END) AS net_quantity,
         CASE WHEN sum(CASE WHEN purpose = 'ENTRY' THEN quantity ELSE -quantity END) > 0
              THEN (SELECT session_date FROM window_end)
              ELSE least(max(fill_session), (SELECT session_date FROM window_end)) END
           AS target
  FROM fills GROUP BY instrument_id, symbol
)
SELECT traded.symbol, traded.first_fill, traded.target, traded.net_quantity,
       (SELECT max(bar.session_date) FROM daily_bars bar
         WHERE bar.instrument_id = traded.instrument_id AND bar.provider = 'massive'
           AND bar.quality_status = 'VALID' AND bar.is_complete = true) AS latest_bar,
       array_agg(completed.session_date ORDER BY completed.session_date)
         FILTER (WHERE completed.session_date IS NOT NULL) AS missing
FROM traded
LEFT JOIN completed ON completed.session_date BETWEEN traded.first_fill AND traded.target
  AND NOT EXISTS (
    SELECT 1 FROM daily_bars bar
    WHERE bar.instrument_id = traded.instrument_id
      AND bar.session_date = completed.session_date AND bar.provider = 'massive'
      AND bar.quality_status = 'VALID' AND bar.is_complete = true)
GROUP BY traded.symbol, traded.instrument_id, traded.first_fill, traded.target,
         traded.net_quantity
ORDER BY traded.symbol
"""


def report(settings: Settings, *, now: datetime) -> dict[str, Any]:
    factory = build_session_factory(settings)
    try:
        with factory() as session:
            session.execute(text("SET TRANSACTION READ ONLY"))
            rows = session.execute(text(REPORT_SQL), {"now": now}).mappings().all()
    finally:
        engine = factory.kw.get("bind")
        if engine is not None:
            engine.dispose()
    symbols = [
        {
            "symbol": row["symbol"],
            "first_fill": row["first_fill"].isoformat(),
            "target": None if row["target"] is None else row["target"].isoformat(),
            "open": row["net_quantity"] > 0,
            "latest_bar": None if row["latest_bar"] is None else row["latest_bar"].isoformat(),
            "missing": [day.isoformat() for day in (row["missing"] or [])],
        }
        for row in rows
    ]
    gaps = {item["symbol"]: len(item["missing"]) for item in symbols if item["missing"]}
    return {"as_of": now.isoformat(), "symbols": symbols, "gaps": gaps,
            "complete": not gaps}


def run_once(settings: Settings, *, now: datetime) -> dict[str, Any]:
    from swing_trading_assistant.brokers.alpaca import AlpacaPaperClient
    from swing_trading_assistant.plan_only_runtime import parse_plan_only_inputs
    from swing_trading_assistant.providers import MassiveClient

    if not (settings.massive_api_key and settings.alpaca_paper_api_key
            and settings.alpaca_paper_api_secret):
        raise SystemExit("MASSIVE_API_KEY and the Alpaca Paper calendar keys are required.")
    factory = build_session_factory(settings)
    calendar = AlpacaPaperClient(
        settings.alpaca_paper_api_key, settings.alpaca_paper_api_secret,
        settings.alpaca_trading_base_url, order_submission_enabled=False,
    )
    massive_key, massive_url = settings.massive_api_key, settings.massive_base_url
    try:
        result = HistoryBackfillRunner(
            repository_factory=lambda: PostgresHistoryBackfillRepository(factory),
            config=HistoryBackfillConfig.from_env(os.environ),
        ).run(
            calendar_source=calendar, massive=None,
            massive_builder=lambda: MassiveClient(massive_key, massive_url),
            now=now, extra_symbols=parse_plan_only_inputs(os.environ).symbols,
        )
    finally:
        calendar.close()
        engine = factory.kw.get("bind")
        if engine is not None:
            engine.dispose()
    return asdict(result)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("report", "run"))
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    now = datetime.now(UTC)
    if args.command == "report":
        output = report(settings, now=now)
        print(json.dumps(output, indent=2))
        return 0 if output["complete"] else 1
    output = run_once(settings, now=now)
    print(json.dumps(output, indent=2))
    if output["status"] == "SKIPPED_MARKET_HOURS":
        return 2
    return 0 if output["status"] in {"COMPLETE", "PARTIAL"} and not output["failures"] else 1


if __name__ == "__main__":
    sys.exit(main())
