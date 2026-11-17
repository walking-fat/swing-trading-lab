"""Traded-symbol bar gap report: real-schema column check, then the gap rule on TEMP tables."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from typing import Any

import pytest

from scripts import traded_symbol_bars

NOW = datetime(2026, 11, 17, 3, 0, tzinfo=UTC)


def test_main_exit_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(traded_symbol_bars.Settings, "from_env", staticmethod(lambda: None))
    outputs: list[dict[str, Any]] = [{"complete": True}, {"complete": False}]
    monkeypatch.setattr(traded_symbol_bars, "report", lambda *_a, **_k: outputs.pop(0))
    assert traded_symbol_bars.main(["report"]) == 0
    assert traded_symbol_bars.main(["report"]) == 1
    runs = [
        {"status": "COMPLETE", "failures": []},
        {"status": "SKIPPED_MARKET_HOURS", "failures": []},
        {"status": "COMPLETE", "failures": ["traded:MDT"]},
    ]
    monkeypatch.setattr(traded_symbol_bars, "run_once", lambda *_a, **_k: runs.pop(0))
    assert [traded_symbol_bars.main(["run"]) for _ in range(3)] == [0, 2, 1]


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="isolated PostgreSQL required"
)
def test_report_sql_finds_held_gaps_on_postgres() -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    url = make_url(os.environ["DATABASE_URL"])
    assert url.host in {"integration-postgres", "localhost", "127.0.0.1"}
    engine = create_engine(url)
    sql = text(traded_symbol_bars.REPORT_SQL)
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            assert connection.execute(sql, {"now": NOW}).all() == []
            transaction.rollback()
        with engine.connect() as connection, connection.begin() as transaction:
            for statement in (
                "CREATE TEMP TABLE market_sessions (session_date date, close_at timestamptz)",
                "CREATE TEMP TABLE instruments (id text, symbol text)",
                "CREATE TEMP TABLE signals (id text, instrument_id text)",
                "CREATE TEMP TABLE trade_plans (id text, signal_id text, portfolio text)",
                "CREATE TEMP TABLE order_intents (id text, trade_plan_id text, purpose text)",
                "CREATE TEMP TABLE paper_fill_observations (id text, order_intent_id text,"
                " broker text, quantity numeric, executed_at timestamptz)",
                "CREATE TEMP TABLE daily_bars (instrument_id text, session_date date,"
                " provider text, quality_status text, is_complete boolean)",
                "INSERT INTO market_sessions VALUES"
                " ('2026-11-12','2026-11-12 21:00+00'),('2026-11-13','2026-11-13 21:00+00'),"
                " ('2026-11-16','2026-11-16 21:00+00'),('2026-11-17','2026-11-17 21:00+00')",
                "INSERT INTO instruments VALUES ('io','OPEN'),('ic','CLOSED')",
                "INSERT INTO signals VALUES ('so','io'),('sc','ic')",
                "INSERT INTO trade_plans VALUES ('po','so','CHAMPION_PAPER'),"
                "('pc','sc','CHAMPION_PAPER')",
                "INSERT INTO order_intents VALUES ('eo','po','ENTRY'),('ec','pc','ENTRY'),"
                "('xc','pc','EXIT_SUBMIT_MARKET_SELL')",
                "INSERT INTO paper_fill_observations VALUES"
                " ('f1','eo','ALPACA_PAPER',2,'2026-11-12 15:00+00'),"
                " ('f2','ec','ALPACA_PAPER',5,'2026-11-12 15:00+00'),"
                " ('f3','xc','ALPACA_PAPER',5,'2026-11-13 15:00+00')",
                # OPEN misses 11-16 (11-17 is not complete at NOW); CLOSED is whole.
                "INSERT INTO daily_bars VALUES"
                " ('io','2026-11-12','massive','VALID',true),"
                " ('io','2026-11-13','massive','VALID',true),"
                " ('io','2026-11-16','massive','SUSPECT',true),"
                " ('ic','2026-11-12','massive','VALID',true),"
                " ('ic','2026-11-13','massive','VALID',true)",
            ):
                connection.execute(text(statement))
            rows = connection.execute(sql, {"now": NOW}).mappings().all()
            assert [(r["symbol"], r["target"], r["latest_bar"], r["missing"]) for r in rows] == [
                ("CLOSED", date(2026, 11, 13), date(2026, 11, 13), None),
                ("OPEN", date(2026, 11, 16), date(2026, 11, 13), [date(2026, 11, 16)]),
            ]
            transaction.rollback()
    finally:
        engine.dispose()
