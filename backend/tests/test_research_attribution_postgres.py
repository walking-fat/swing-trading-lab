"""Temporal SQL contract on isolated local PostgreSQL temporary tables only."""

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from test_research_attribution import NOW

from swing_trading_assistant.research_attribution import collect_research_attribution


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="isolated PostgreSQL required"
)
def test_attribution_filters_late_observations_future_lifecycle_and_other_versions():
    url = make_url(os.environ["DATABASE_URL"])
    assert url.host in {"integration-postgres", "localhost", "127.0.0.1"}
    engine = create_engine(url)
    # TEMP tables shadow real tables; rollback discards the entire fixture.
    with engine.connect() as connection, connection.begin() as transaction:
        statements = [
            "CREATE TEMP TABLE strategy_versions (id text,strategy_id text,version text,"
            "parameter_hash text,code_hash text)",
            "CREATE TEMP TABLE instruments (id text,symbol text)",
            "CREATE TEMP TABLE signals (id text,instrument_id text,strategy_version_id text,"
            "signal_session date,created_at timestamptz)",
            "CREATE TEMP TABLE trade_plans (id text,signal_id text,portfolio text,"
            "initial_stop numeric,published_at timestamptz)",
            "CREATE TEMP TABLE order_intents (id text,trade_plan_id text,purpose text,"
            "created_at timestamptz)",
            "CREATE TEMP TABLE paper_fill_observations (id text,order_intent_id text,"
            "broker text,quantity numeric,price numeric,executed_at timestamptz,"
            "observed_at timestamptz,content_hash text)",
            "CREATE TEMP TABLE paper_exit_events (id text,trade_plan_id text,event_version int,"
            "phase text,occurred_at timestamptz,exit_hash text)",
            "CREATE TEMP TABLE paper_exit_commands (id text,trade_plan_id text,kind text,"
            "command_hash text,created_at timestamptz,exit_event_id text)",
            "INSERT INTO strategy_versions VALUES ('v','test','v3','hash','code'),"
            "('old','test','v2','oldhash','oldcode')",
            "INSERT INTO instruments VALUES ('i','TEST')",
            "INSERT INTO signals VALUES ('s','i','v','2026-09-23',:as_of-interval '2 days'),"
            "('old','i','old','2026-09-23',:as_of-interval '2 days')",
            "INSERT INTO trade_plans VALUES ('p','s','CHAMPION_PAPER',90,"
            ":as_of-interval '2 days'),('old','old','CHAMPION_PAPER',90,:as_of-interval '2 days')",
            "INSERT INTO order_intents VALUES ('in','p','ENTRY',:as_of-interval '2 days'),"
            "('out','p','EXIT_SUBMIT_MARKET_SELL',:as_of-interval '1 day')",
            "INSERT INTO paper_fill_observations VALUES ('entry','in','ALPACA_PAPER',2,100,"
            ":as_of-interval '1 day',:as_of-interval '1 day','entryhash'),"
            "('exit','out','ALPACA_PAPER',2,105,:as_of-interval '1 hour',"
            ":as_of+interval '1 hour','exithash')",
            "INSERT INTO paper_exit_events VALUES ('e','p',1,'CLOSED',"
            ":as_of+interval '1 hour','eventhash')",
            "INSERT INTO paper_exit_commands VALUES ('c','p','TIME_EXIT','commandhash',"
            ":as_of-interval '1 hour','e')",
        ]
        for statement in statements:
            connection.execute(text(statement), {"as_of": NOW})
        with Session(bind=connection) as session:
            facts = collect_research_attribution(
                session, as_of=NOW, strategy_id="test", strategy_version="v3"
            )
            assert len(facts["trades"]) == 1
            trade = facts["trades"][0]
            assert [fill["id"] for fill in trade["fills"]] == ["entry"]
            assert trade["exit_events"] == trade["exit_commands"] == []
            assert trade["performance"] is None
            from datetime import timedelta

            later = collect_research_attribution(
                session, as_of=NOW + timedelta(hours=2), strategy_id="test", strategy_version="v3"
            )
            assert later["portfolio_attribution"]["gross_realized_pnl"] == "10.00000000"
            assert later["trades"][0]["exit_intent_kinds"] == ["TIME_EXIT"]
            assert later["trades"][0]["confirmed_exit_reason"] is None
        transaction.rollback()
    engine.dispose()
