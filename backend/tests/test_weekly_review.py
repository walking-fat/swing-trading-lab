import os
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.persistence.champion import PostgresChampionRepository
from swing_trading_assistant.weekly_review import collect_weekly_review, weekly_calendar_status


def _row(day, close_hour=20):  # type: ignore[no-untyped-def]
    return {"session_date": date(2026, 4, day),
            "open_at": datetime(2026, 4, day, 13, 30, tzinfo=UTC),
            "close_at": datetime(2026, 4, day, close_hour, tzinfo=UTC)}


def test_holiday_final_session_requires_complete_range_receipt():
    row = _row(2)
    params = dict(signal_session=date(2026, 4, 2),
                  as_of=datetime(2026, 4, 2, 21, tzinfo=UTC), sessions=[row])
    assert weekly_calendar_status(**params, receipt=None)["status"] == "UNAVAILABLE"
    receipt = {"complete": True, "source": "alpaca", "calendar_version": "alpaca-v2",
               "requested_start": "2026-03-30", "requested_end": "2026-04-05",
               "sessions": [{key: value.isoformat() for key, value in row.items()}]}
    assert weekly_calendar_status(**params, receipt=receipt)["status"] == "ELIGIBLE"
    receipt["complete"] = False
    assert weekly_calendar_status(**params, receipt=receipt)["status"] == "UNAVAILABLE"


def test_later_session_prevents_weekly_and_early_close_uses_actual_calendar():
    friday = _row(3, 17)
    assert weekly_calendar_status(signal_session=date(2026, 4, 2),
        as_of=datetime(2026, 4, 2, 21, tzinfo=UTC),
        sessions=[_row(2), friday], receipt=None) is None
    params = dict(signal_session=date(2026, 4, 3), sessions=[friday], receipt=None)
    assert weekly_calendar_status(**params, as_of=datetime(2026, 4, 3, 16, tzinfo=UTC))[
        "status"] == "UNAVAILABLE"
    assert weekly_calendar_status(**params, as_of=datetime(2026, 4, 3, 18, tzinfo=UTC))[
        "status"] == "ELIGIBLE"


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
                    reason="requires isolated PostgreSQL integration database")
def test_calendar_receipt_roundtrip_and_empty_week_unknowns():
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection:
        transaction = connection.begin()
        factory = sessionmaker(bind=connection, class_=Session,
                               join_transaction_mode="create_savepoint")
        repo = PostgresChampionRepository(factory)
        at = datetime(2026, 4, 2, 21, tzinfo=UTC)
        rows = (MarketSession(**_row(2)),)
        for _ in range(2):
            repo.persist_calendar_coverage(sessions=rows, requested_start=date(2026, 3, 1),
                                           requested_end=date(2026, 4, 10), recorded_at=at)
        assert connection.execute(text("SELECT count(*) FROM audit_events "
            "WHERE action='MARKET_CALENDAR_RANGE_CAPTURED'")).scalar_one() == 1
        with factory() as session:
            facts = collect_weekly_review(session, signal_session=date(2026, 4, 2),
                as_of=at, strategy_id="test", strategy_version="v1")
            assert facts["cadence"]["status"] == "ELIGIBLE"
            assert facts["cadence"]["calendar_coverage"] == "COMPLETE_RECEIPT"
            assert facts["missing_evaluation_sessions"] == ["2026-04-02"]
            assert facts["performance"]["costs"] is None
            assert facts["performance"]["marked_unrealized_pnl"] is None
            assert facts["signal_cohorts"] == []
            for table in ("strategy_versions", "strategy_evaluations"):
                connection.execute(text(f"CREATE TEMP TABLE {table} ON COMMIT DROP AS "
                                        f"SELECT * FROM public.{table} WITH NO DATA"))
            for version in ("v1", "v2"):
                version_id = uuid4()
                connection.execute(text("INSERT INTO strategy_versions (id,strategy_id,version) "
                    "VALUES (:id,'test',:v)"), {"id": version_id, "v": version})
                connection.execute(text("""
                    INSERT INTO strategy_evaluations
                    (id,strategy_version_id,signal_session,status,rejection_reasons,created_at)
                    VALUES (:id,:v,'2026-04-02','REJECTED','["A","B"]',:at)
                """), {"id": uuid4(), "v": version_id, "at": at})
            populated = collect_weekly_review(session, signal_session=date(2026, 4, 2),
                as_of=at, strategy_id="test", strategy_version="v1")
            assert populated["missing_evaluation_sessions"] == []
            assert {row["version"] for row in populated["signal_cohorts"]} == {"v1", "v2"}
            assert len(populated["overlapping_rejection_reasons"]) == 4
            assert populated["group_coverage"]["signal_cohort_groups"] == 2
            assert populated["group_coverage"]["signal_cohorts_truncated"] is False
            before = collect_weekly_review(session, signal_session=date(2026, 4, 2),
                as_of=datetime(2026, 4, 2, 20, tzinfo=UTC),
                strategy_id="test", strategy_version="v1")
            assert before["cadence"]["status"] == "UNAVAILABLE"
            late = collect_weekly_review(session, signal_session=date(2026, 4, 2),
                as_of=datetime(2026, 4, 6, 12, tzinfo=UTC),
                strategy_id="test", strategy_version="v1")
            assert late["cadence"]["reason"] == "WEEKLY_BACKFILL_DISABLED"
        transaction.rollback()
    engine.dispose()


@pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
                    reason="requires isolated PostgreSQL integration database")
def test_weekly_realized_performance_keeps_prior_week_entries_and_excludes_future_evidence():
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection:
        transaction = connection.begin()
        tables = ("market_sessions", "strategy_versions", "instruments", "signals", "trade_plans",
                  "order_intents", "paper_fill_observations", "paper_exit_events")
        for table in tables:
            connection.execute(text(f"CREATE TEMP TABLE {table} ON COMMIT DROP AS "
                                    f"SELECT * FROM public.{table} WITH NO DATA"))
        connection.execute(text("""
            INSERT INTO market_sessions (session_date,open_at,close_at,ingested_at)
            VALUES ('2026-04-03','2026-04-03 13:30Z','2026-04-03 20:00Z','2026-04-03 12:00Z')
        """))
        for number, version, exit_price, future_observed in (
            (1, "v1", 110, False), (2, "v2", 150, False), (3, "v1", 120, True),
        ):
            version_id, instrument_id, signal_id, plan_id = (uuid4() for _ in range(4))
            connection.execute(text("INSERT INTO strategy_versions (id,strategy_id,version) "
                "VALUES (:id,'performance-test',:v)"), {"id": version_id, "v": version})
            connection.execute(text("INSERT INTO instruments (id,symbol) VALUES (:id,:symbol)"),
                {"id": instrument_id, "symbol": f"P{number}"})
            connection.execute(text("""
                INSERT INTO signals (id,instrument_id,strategy_version_id,signal_session)
                VALUES (:id,:instrument,:version,'2026-03-26')
            """), {"id": signal_id, "instrument": instrument_id, "version": version_id})
            connection.execute(text("""
                INSERT INTO trade_plans (id,signal_id,initial_stop,portfolio)
                VALUES (:id,:signal,95,'CHAMPION_PAPER')
            """), {"id": plan_id, "signal": signal_id})
            connection.execute(text("""
                INSERT INTO paper_exit_events (id,trade_plan_id,phase,occurred_at)
                VALUES (:id,:plan,'CLOSED','2026-04-03 19:01Z')
            """), {"id": uuid4(), "plan": plan_id})
            for purpose, price, executed_at, observed_at in (
                ("ENTRY", 100, "2026-03-27 15:00Z", "2026-03-27 15:01Z"),
                ("EXIT_SUBMIT_MARKET_SELL", exit_price, "2026-04-03 19:00Z",
                 "2026-04-04 12:00Z" if future_observed else "2026-04-03 19:01Z"),
            ):
                intent = uuid4()
                connection.execute(text("INSERT INTO order_intents (id,trade_plan_id,purpose) "
                    "VALUES (:id,:plan,:purpose)"),
                    {"id": intent, "plan": plan_id, "purpose": purpose})
                connection.execute(text("""
                    INSERT INTO paper_fill_observations
                    (id,order_intent_id,broker,quantity,price,executed_at,observed_at)
                    VALUES (:id,:intent,'ALPACA_PAPER',10,:price,:executed,:observed)
                """), {"id": uuid4(), "intent": intent, "price": price,
                        "executed": executed_at, "observed": observed_at})
        with Session(bind=connection) as session:
            facts = collect_weekly_review(session, signal_session=date(2026, 4, 3),
                as_of=datetime(2026, 4, 3, 21, tzinfo=UTC),
                strategy_id="performance-test", strategy_version="v1")
            performance = facts["performance"]
            assert performance["closed_plan_lifecycles"] == 2
            assert performance["complete_closed_trades"] == 1
            assert performance["incomplete_executed_trade_count"] == 1
            assert performance["gross_realized_pnl"] == "100.00000000"
            assert performance["costs"] is None
            assert performance["net_realized_pnl"] is None
            assert performance["marked_unrealized_pnl"] is None
            assert facts["execution_date_fills"] == [
                {"version": "v1", "purpose": "EXIT_SUBMIT_MARKET_SELL", "observed_fill_count": 1},
                {"version": "v2", "purpose": "EXIT_SUBMIT_MARKET_SELL", "observed_fill_count": 1},
            ]
        transaction.rollback()
    engine.dispose()
