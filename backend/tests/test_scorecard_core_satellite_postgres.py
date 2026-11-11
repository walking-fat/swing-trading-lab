"""W-23 sleeve fills/marks reader: real-schema column check, then the scope contract on
isolated PostgreSQL temporary tables (rolled back)."""

import os
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from swing_trading_assistant.scorecard_core_satellite import (
    SLEEVE_FILLS_SQL,
    SLEEVE_MARKS_SQL,
    collect_sleeve_rows,
)

AS_OF = datetime(2026, 11, 2, 16, tzinfo=UTC)
START, END = date(2026, 9, 9), date(2026, 10, 30)


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="isolated PostgreSQL required"
)
def test_sleeve_reader_scope_on_postgres() -> None:
    url = make_url(os.environ["DATABASE_URL"])
    assert url.host in {"integration-postgres", "localhost", "127.0.0.1"}
    engine = create_engine(url)
    params = {"start_date": START, "end_date": END, "as_of": AS_OF}
    with engine.connect() as connection, connection.begin() as transaction:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        # 1. Against the migrated schema: every referenced column exists (empty result).
        for sql in (SLEEVE_FILLS_SQL, SLEEVE_MARKS_SQL):
            assert connection.execute(text(sql), params).mappings().all() == []
        transaction.rollback()
    with engine.connect() as connection, connection.begin() as transaction:
        # 2. TEMP tables shadow the real ones; rollback discards the fixture.
        statements = [
            "CREATE TEMP TABLE instruments (id text, symbol text)",
            "CREATE TEMP TABLE signals (id text, instrument_id text)",
            "CREATE TEMP TABLE trade_plans (id text, signal_id text, portfolio text,"
            " maximum_entry numeric)",
            "CREATE TEMP TABLE order_intents (id text, trade_plan_id text, purpose text)",
            "CREATE TEMP TABLE paper_fill_observations (id text, order_intent_id text,"
            " broker text, quantity numeric, price numeric, executed_at timestamptz,"
            " observed_at timestamptz)",
            "CREATE TEMP TABLE daily_bars (instrument_id text, session_date date,"
            " close numeric, quality_status text, is_complete boolean, ingested_at timestamptz)",
            "INSERT INTO instruments VALUES ('ia','AAA'),('ib','BBB'),('iq','QQQ')",
            "INSERT INTO signals VALUES ('sa','ia'),('sb','ib'),('sx','iq')",
            "INSERT INTO trade_plans VALUES ('pa','sa','CHAMPION_PAPER',50.5),"
            "('pb','sb','CHAMPION_PAPER',30.2),('px','sx','OTHER_PORTFOLIO',500)",
            "INSERT INTO order_intents VALUES ('ea','pa','ENTRY'),"
            "('xa','pa','EXIT_SUBMIT_MARKET_SELL'),('eb','pb','ENTRY'),('ex','px','ENTRY'),"
            "('oa','pa','SOME_OTHER_PURPOSE')",
            # f1: entry; f2: exit at 21:30 New York = session 09-15 although UTC says 09-16;
            # f3: observed after as_of; f4: other portfolio; f5: other broker;
            # f6: other purpose; f7: before the window.
            "INSERT INTO paper_fill_observations VALUES "
            "('f1','ea','ALPACA_PAPER',200,50.1,'2026-09-11 14:00+00','2026-09-11 14:01+00'),"
            "('f2','xa','ALPACA_PAPER',200,52,'2026-09-16 01:30+00','2026-09-16 01:31+00'),"
            "('f3','eb','ALPACA_PAPER',300,30,'2026-10-01 15:00+00','2026-11-03 00:00+00'),"
            "('f4','ex','ALPACA_PAPER',10,500,'2026-10-01 15:00+00','2026-10-01 15:01+00'),"
            "('f5','ea','OTHER_BROKER',5,50,'2026-09-11 15:00+00','2026-09-11 15:01+00'),"
            "('f6','oa','ALPACA_PAPER',5,50,'2026-09-11 16:00+00','2026-09-11 16:01+00'),"
            "('f7','ea','ALPACA_PAPER',5,50,'2026-09-08 15:00+00','2026-09-08 15:01+00')",
            "INSERT INTO daily_bars VALUES "
            "('ia','2026-09-11',50.2,'VALID',true,'2026-09-11 22:00+00'),"
            "('ia','2026-09-14',51.0,'VALID',true,'2026-09-14 22:00+00'),"
            "('ia','2026-09-14',51.1,'VALID',true,'2026-09-15 22:00+00'),"
            "('ia','2026-09-15',52.0,'SUSPECT',true,'2026-09-15 22:00+00'),"
            "('ia','2026-09-16',52.5,'VALID',false,'2026-09-16 22:00+00'),"
            "('ia','2026-11-05',53.0,'VALID',true,'2026-11-05 22:00+00'),"
            "('ib','2026-10-01',30.1,'VALID',true,'2026-10-01 22:00+00'),"
            "('iq','2026-10-01',600,'VALID',true,'2026-10-01 22:00+00')",
        ]
        for statement in statements:
            connection.execute(text(statement))

        def run(sql: str, bind: object) -> list[dict[str, object]]:
            return [dict(row) for row in connection.execute(text(sql), bind).mappings()]

        rows = collect_sleeve_rows(run, start=START, end=END, as_of=AS_OF)
        assert rows.error is None
        assert [(r["plan_id"], r["symbol"], r["purpose"], r["fill_session"])
                for r in rows.fills] == [
            ("pa", "AAA", "ENTRY", date(2026, 9, 11)),
            ("pa", "AAA", "EXIT_SUBMIT_MARKET_SELL", date(2026, 9, 15)),
        ]
        assert rows.fills[0]["maximum_entry"] == Decimal("50.5")
        assert (rows.fills[0]["quantity"], rows.fills[0]["price"]) == (Decimal(200),
                                                                       Decimal("50.1"))
        # Only the traded symbol's valid, complete bars in range; later ingest last.
        assert [(r["symbol"], r["session_date"], r["close"]) for r in rows.marks] == [
            ("AAA", date(2026, 9, 11), Decimal("50.2")),
            ("AAA", date(2026, 9, 14), Decimal("51.0")),
            ("AAA", date(2026, 9, 14), Decimal("51.1")),
        ]
        transaction.rollback()
    engine.dispose()
