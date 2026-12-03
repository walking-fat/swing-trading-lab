"""Real SQL signal research with no plan, fill, position or broker checkpoint prerequisite."""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from test_champion_workflow import _candidate_response, _raw, _sessions

from swing_trading_assistant.ingestion.daily_bars import normalize_massive_daily_bars
from swing_trading_assistant.opportunities import OpportunityError, PostgresOpportunityRepository
from swing_trading_assistant.paper_universe import (
    EligibleDynamicCandidate,
    build_paper_research_universe,
    paper_research_universe_snapshot,
)
from swing_trading_assistant.persistence.champion import (
    PostgresChampionRepository,
    _evaluation_snapshot,
    _hash_json,
    _id,
    _json,
)
from swing_trading_assistant.providers import MassiveDailyBarsResponse
from swing_trading_assistant.strategy.champion_v1 import Evaluation, Regime, evaluate
from swing_trading_assistant.strategy.release import BASELINE_RELEASE

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)


@pytest.mark.parametrize("signal_status", ["ACCEPTED", "CAPACITY_SKIPPED"])
@pytest.mark.parametrize("unavailable_coverage", [False, True])
@pytest.mark.parametrize("member_count", [74, 100])
def test_signal_opportunity_is_real_sql_and_independent_of_account_execution(
    signal_status, unavailable_coverage, member_count, monkeypatch,
):
    # Synthetic sessions lie after the W-34 switch; this test covers the 100-name policy.
    import swing_trading_assistant.paper_universe as paper_universe
    import swing_trading_assistant.portfolio_policy as portfolio_policy

    monkeypatch.setattr(paper_universe, "WIDE_UNIVERSE_EFFECTIVE_SESSION", date(2099, 1, 1))
    monkeypatch.setattr(portfolio_policy, "SIZING_V4_EFFECTIVE_SESSION", date(2099, 1, 1))
    monkeypatch.setattr(portfolio_policy, "SIZING_V5_EFFECTIVE_SESSION", date(2099, 1, 1))
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection, connection.begin() as outer:
        connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        days = tuple(replace(
            day, session_date=day.session_date + timedelta(days=7300),
            open_at=day.open_at + timedelta(days=7300),
            close_at=day.close_at + timedelta(days=7300),
        ) for day in _sessions())
        history = days[:252]
        now = history[-1].close_at + timedelta(minutes=30)
        symbols = ("OXYZ", *(f"OR{i:03}" for i in range(member_count - 1)))
        core = symbols[:54]
        dynamic = tuple(EligibleDynamicCandidate(
            nomination_id=uuid.uuid4(), assessment_id=uuid.uuid4(), symbol=symbol,
            liquidity_rank=index,
        ) for index, symbol in enumerate(symbols[54:], start=1))
        universe = build_paper_research_universe(
            signal_session=history[-1].session_date, base_universe_version="opportunities-test",
            core_symbols=core, core_buckets=tuple((symbol, "core_test") for symbol in core),
            dynamic_candidates=dynamic,
        )
        selection = paper_research_universe_snapshot(
            signal_session=universe.signal_session,
            base_universe_version=universe.base_universe_version,
            core_symbols=core, selected=dynamic,
        )
        if unavailable_coverage:
            selection.update({
                "policy_version": "paper-research-dynamic-100-v2",
                "selection_processing_complete": True, "nomination_coverage_complete": False,
                "unavailable_nominations": [{
                    "nomination_id": str(uuid.uuid4()), "symbol": "MISSING",
                    "reason": "PROFILE_UNAVAILABLE", "http_status": 404,
                    "observed_at": now.isoformat(), "provider": "massive",
                    "endpoint": "/v3/reference/tickers/MISSING",
                    "assessment_version": "profile-history-v1",
                }],
            })
            universe = replace(universe, policy_version=selection["policy_version"],
                               decision_hash=_hash_json(selection))
        connection.execute(text("""
            INSERT INTO paper_universe_releases
            (id,policy_version,signal_session,base_universe_version,target_size,core_count,
             dynamic_count,decision_hash,selection_snapshot,paper_authority,live_authority,
             complete,created_at) VALUES
            (:id,:policy,:signal,:base,100,54,:dynamic_count,:hash,CAST(:snapshot AS jsonb),
             true,false,:complete,:now)
        """), {"id": uuid.uuid4(), "policy": universe.policy_version,
                "signal": universe.signal_session, "base": universe.base_universe_version,
                "hash": universe.decision_hash, "snapshot": _json(selection), "now": now,
                "complete": not unavailable_coverage, "dynamic_count": len(dynamic)})
        response = _candidate_response("OXYZ", history)
        bars = normalize_massive_daily_bars(response, expected_sessions=history, ingested_at=now)
        evaluation = evaluate([bar.bar for bar in bars], Regime.GREEN)
        assert evaluation.candidate is not None
        features = {**evaluation.decision_snapshot, "universe": {
            "version": f"{universe.policy_version}:{universe.decision_hash[:12]}",
            "bucket": "core_test",
        }, "priority": {
            "symbol": "OXYZ", "excess_return_vs_qqq_20": "0.1", "confirmation_count": 2,
            "stop_distance_fraction": "0.04", "median_dollar_volume_20": "100000000",
        }}
        evaluation = replace(evaluation, decision_snapshot=features)
        stored = PostgresChampionRepository(factory).persist_outcome(
            symbol="OXYZ", sessions=days, bars=bars, provider_response=response,
            evaluation=evaluation, regime=Regime.GREEN, evaluation_status=signal_status,
            plan=None, recorded_at=now,
        )
        strategy = _id(f"strategy:{BASELINE_RELEASE.strategy_id}:{BASELINE_RELEASE.version}")
        # Every remaining frozen member has an explicit rejected evaluation.
        # No provider, repository, recommendation or broker SQL is mocked.
        for symbol in symbols[1:]:
            instrument = uuid.uuid4()
            connection.execute(text("INSERT INTO instruments"
                                    "(id,symbol,asset_type,exchange,created_at) "
                                    "VALUES (:id,:symbol,'us_equity','NASDAQ',:now)"),
                               {"id": instrument, "symbol": symbol, "now": now})
            rejected = Evaluation(None, ("NO_SETUP",), {
                "universe": {**features["universe"],
                             "bucket": "core_test" if symbol in core else "dynamic_candidate"},
                "symbol": symbol,
            })
            snapshot = _evaluation_snapshot(rejected, bars, Regime.GREEN, "REJECTED")
            connection.execute(text("""
                INSERT INTO strategy_evaluations
                (id,instrument_id,strategy_version_id,signal_session,input_hash,decision_hash,
                 status,rejection_reasons,decision_snapshot,created_at) VALUES
                (:id,:instrument,:strategy,:signal,:input,:decision,'REJECTED',
                 '["NO_SETUP"]'::jsonb,CAST(:snapshot AS jsonb),:now)
            """), {"id": uuid.uuid4(), "instrument": instrument, "strategy": strategy,
                    "signal": universe.signal_session,
                    "input": _hash_json({
                        "bar_content_hashes": snapshot["bar_content_hashes"],
                        "effective_regime": "GREEN", "strategy_id": BASELINE_RELEASE.strategy_id,
                        "strategy_version": BASELINE_RELEASE.version,
                    }), "decision": _hash_json(snapshot), "snapshot": _json(snapshot), "now": now})
        repository = PostgresOpportunityRepository(factory)
        with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
            result = repository._latest(session, now)
            assert result is not None and result.status == "AVAILABLE"
            assert result.evaluated_symbols == member_count and len(result.items) == 1
            item = result.items[0]
            assert item.symbol == "OXYZ" and item.evaluation_id == stored.evaluation_id
            assert result.reasons == (
                ("NOMINATION_COVERAGE_INCOMPLETE",) if unavailable_coverage else ()
            )
            assert item.signal_status == signal_status and item.entry_status == "UPCOMING"
            assert item.real_account_action == "NOT_ASSESSED" and not item.execution_authority
            assert item.entry_windows and not item.latest_price_verified
            assert stored.trade_plan_id is None
            assert "actual average entry" in item.exit_guidance
            # Missing later daily evidence does not renew the old signal. A complete
            # next-session low breaking the pullback low invalidates it permanently,
            # even if the second session rebounds. This is still independent of fills.
            later_time = days[252].close_at + timedelta(minutes=30)
            missing = repository._latest(session, later_time)
            assert missing is not None and missing.items[0].entry_status == "UNVERIFIED"
            candidate = evaluation.candidate
            assert candidate is not None
            for day, close in ((days[252], candidate.maximum_entry + Decimal("1")),
                               (days[253], candidate.maximum_entry + Decimal("10"))):
                ingested_at = day.close_at + timedelta(minutes=30)
                low = candidate.pullback_low - Decimal("1") if day == days[252] else close - 1
                raw = _raw(day, close, close + 1, low, close)
                later_response = MassiveDailyBarsResponse(
                    "OXYZ", "OK", (raw,), {"status": "OK", "results": [raw]}
                )
                later_bars = normalize_massive_daily_bars(
                    later_response, expected_sessions=(day,), ingested_at=ingested_at,
                )
                assert PostgresChampionRepository(factory).persist_sensor_data(
                    symbol="OXYZ", sessions=(day,), bars=later_bars,
                    provider_response=later_response, recorded_at=ingested_at,
                )
                invalidated = repository._latest(session, ingested_at)
                assert invalidated is not None and invalidated.items == ()
            earlier = repository._latest(session, now)
            assert earlier is not None and len(earlier.items) == 1
            # A new durable universe with no evaluations must NOT fall back to this good cohort.
            next_selection = {**selection, "signal_session": days[252].session_date.isoformat()}
            connection.execute(text("""
                INSERT INTO paper_universe_releases
                (id,policy_version,signal_session,base_universe_version,target_size,core_count,
                 dynamic_count,decision_hash,selection_snapshot,paper_authority,live_authority,
                 complete,created_at) VALUES
                (:id,:policy,:signal,:base,100,54,:dynamic_count,:hash,CAST(:snapshot AS jsonb),
                 true,false,:complete,:now)
            """), {"id": uuid.uuid4(), "policy": universe.policy_version,
                    "signal": days[252].session_date, "base": universe.base_universe_version,
                    "hash": _hash_json(next_selection), "snapshot": _json(next_selection),
                    "now": now, "complete": not unavailable_coverage,
                    "dynamic_count": len(dynamic)})
            with pytest.raises(OpportunityError):
                repository._latest(session, days[252].close_at + timedelta(minutes=30))
        outer.rollback()
    engine.dispose()
