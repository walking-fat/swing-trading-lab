from __future__ import annotations

import hashlib
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from w47b_support import publication_binding

from swing_trading_assistant.advisor import (
    STRATEGY_SHADOW_OUTCOME_SUMMARY_SQL,
    AdvisorInput,
    PostgresAdvisorRepository,
    _build_strategy_trial_evidence,
    _scoped_shadow_outcome_summary,
    _weekly_fallback_report,
)
from swing_trading_assistant.brokers import AlpacaPaperFill, PaperOrderSide
from swing_trading_assistant.execution_starvation import (
    PostgresExecutionDiagnosticFailureSink,
    PostgresExecutionStarvationAssessor,
)
from swing_trading_assistant.ingestion import MarketSession, NormalizedDailyBar
from swing_trading_assistant.notification_policy import NotificationPolicy
from swing_trading_assistant.notifier import PostgresNotificationRepository
from swing_trading_assistant.paper_universe import (
    LEGACY_PAPER_UNIVERSE_POLICY,
    WIDE_PAPER_UNIVERSE_POLICY,
    EligibleDynamicCandidate,
    build_paper_research_universe,
    paper_research_universe_snapshot,
)
from swing_trading_assistant.persistence.champion import PostgresChampionRepository
from swing_trading_assistant.persistence.paper_execution import PostgresPaperExecutionRepository
from swing_trading_assistant.persistence.paper_exit import PostgresPaperExitJournal
from swing_trading_assistant.providers import (
    MassiveDailyBarsResponse,
    MassiveFullMarketSnapshotResponse,
    MassiveTickerProfileUnavailableEvidence,
    MassiveTickerReferenceResponse,
)
from swing_trading_assistant.recommendations import (
    canonical_positions_hash,
    parse_recommendation_snapshot,
    recommendation_snapshot_is_current,
)
from swing_trading_assistant.review import PostgresStrategyReviewRepository
from swing_trading_assistant.strategy import promotion as strategy_promotion
from swing_trading_assistant.strategy.activation import PostgresPaperStrategyAuthority
from swing_trading_assistant.strategy.backtest import (
    EVALUATOR_VERSION as REPLAY_EVALUATOR_VERSION,
)
from swing_trading_assistant.strategy.backtest import evaluate_challenger
from swing_trading_assistant.strategy.champion_v1 import (
    DEFAULT_PARAMETERS,
    DailyBar,
    Evaluation,
    Regime,
)
from swing_trading_assistant.strategy.champion_v1.identity import (
    CODE_HASH,
    PARAMETER_HASH,
    STRATEGY_ID,
    STRATEGY_VERSION,
)
from swing_trading_assistant.strategy.governance import PostgresHypothesisRepository
from swing_trading_assistant.strategy.promotion import PostgresPaperStrategyGovernor
from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowEquityPoint,
    ShadowNomination,
    ShadowPromotionContext,
    assess_shadow_promotion,
)
from swing_trading_assistant.strategy.shadow_qualification import evidence_hash
from swing_trading_assistant.strategy.shadow_repository import (
    PostgresShadowChallengerRepository,
)
from swing_trading_assistant.strategy.trials import (
    EVALUATOR_VERSION,
    PostgresTrialRepository,
    _govern_replay_verdict,
)
from swing_trading_assistant.universe_discovery import (
    DISCOVERY_VERSION,
    nominate_from_full_market_snapshot,
)
from swing_trading_assistant.universe_enrichment import (
    ASSESSMENT_VERSION,
    assess_nomination_profile_and_history,
)


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_shadow_generation_is_base_locked_and_retries_only_after_terminal() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    now = datetime(2047, 1, 5, 20, tzinfo=UTC)
    base_hash = hashlib.sha256(f"base:{uuid.uuid4()}".encode()).hexdigest()
    source_created_at = datetime(2030, 1, 5, 20, tzinfo=UTC)
    unique = base_hash[:12]
    challenger = replace(DEFAULT_PARAMETERS, confirmation_minimum=3)
    source_ids: list[tuple[uuid.UUID, uuid.UUID, str]] = []
    with engine.begin() as connection:
        for ordinal in range(2):
            report_id = uuid.uuid4()
            hypothesis_id = uuid.uuid4()
            trial_id = uuid.uuid4()
            trial_hash = hashlib.sha256(f"trial:{trial_id}".encode()).hexdigest()
            connection.execute(
                text(
                    """
                    INSERT INTO advisor_reports
                      (id, signal_session, as_of, strategy_id, strategy_version,
                       model, reasoning_effort, prompt_version, source_set_hash,
                       report_hash, response_id, report, input_tokens, output_tokens,
                       created_at)
                    VALUES
                      (:id, :signal_session, :as_of, 'generation_lock_test', '1.0.0',
                       'test-model', 'medium', :prompt_version, :source_set_hash,
                       :report_hash, :response_id, '{}'::jsonb, 1, 1, :created_at)
                    """
                ),
                {
                    "id": report_id,
                    "signal_session": source_created_at.date(),
                    "as_of": source_created_at,
                    "prompt_version": f"gen-{unique}-{ordinal}",
                    "source_set_hash": hashlib.sha256(f"source:{report_id}".encode()).hexdigest(),
                    "report_hash": hashlib.sha256(f"report:{report_id}".encode()).hexdigest(),
                    "response_id": f"report-{report_id}",
                    "created_at": source_created_at,
                },
            )
            connection.execute(
                text(
                    """
                    INSERT INTO strategy_hypotheses
                      (id, source_report_id, schema_version, family,
                       base_strategy_id, base_strategy_version, base_parameter_hash,
                       model, reasoning_effort, prompt_version, source_set_hash,
                       hypothesis_hash, response_id, hypothesis, input_tokens,
                       output_tokens, complete, executable, created_at)
                    VALUES
                      (:id, :source_report_id, '1.0', 'trend_pullback_v1',
                       'generation_lock_test', '1.0.0', :base_hash, 'test-model',
                       'medium', :prompt_version, :source_set_hash, :hypothesis_hash,
                       :response_id, CAST(:hypothesis AS jsonb), 1, 1, true, false,
                       :created_at)
                    """
                ),
                {
                    "id": hypothesis_id,
                    "source_report_id": report_id,
                    "base_hash": base_hash,
                    "prompt_version": f"gen-hyp-{unique}-{ordinal}",
                    "source_set_hash": hashlib.sha256(
                        f"hypothesis-source:{hypothesis_id}".encode()
                    ).hexdigest(),
                    "hypothesis_hash": hashlib.sha256(
                        f"hypothesis:{hypothesis_id}".encode()
                    ).hexdigest(),
                    "response_id": f"hypothesis-{hypothesis_id}",
                    "hypothesis": json.dumps(
                        {"parameters": challenger.as_json_value()}
                    ),
                    "created_at": source_created_at,
                },
            )
            connection.execute(
                text(
                    """
                    INSERT INTO strategy_trials
                      (id, hypothesis_id, evaluator_version, data_cutoff,
                       source_set_hash, trial_hash, status, reason_codes, metrics,
                       promotable, complete, created_at)
                    VALUES
                      (:id, :hypothesis_id, 'trend-pullback-daily-replay-v4',
                       :data_cutoff, :source_set_hash, :trial_hash, 'INCOMPLETE',
                       '["EXECUTION_DIAGNOSTIC_REPLAY_NON_PROMOTABLE"]'::jsonb,
                       '{}'::jsonb, false, true, :created_at)
                    """
                ),
                {
                    "id": trial_id,
                    "hypothesis_id": hypothesis_id,
                    "data_cutoff": source_created_at.date(),
                    "source_set_hash": hashlib.sha256(
                        f"trial-source:{trial_id}".encode()
                    ).hexdigest(),
                    "trial_hash": trial_hash,
                    "created_at": source_created_at,
                },
            )
            source_ids.append((hypothesis_id, trial_id, trial_hash))

    def nomination(source: tuple[uuid.UUID, uuid.UUID, str]) -> ShadowNomination:
        hypothesis_id, trial_id, trial_hash = source
        only_gap = ("EXECUTION_DIAGNOSTIC_REPLAY_NON_PROMOTABLE",)
        return ShadowNomination(
            hypothesis_id=hypothesis_id,
            source_trial_id=trial_id,
            strategy_id="generation_lock_test",
            active_strategy_version="1.0.0",
            active_parameter_hash=base_hash,
            challenger_parameters=challenger.as_json_value(),
            source_evaluator_version="trend-pullback-daily-replay-v4",
            source_status="INCOMPLETE",
            source_complete=True,
            source_promotable=False,
            source_reason_codes=only_gap,
            source_metrics={
                "base_parameter_hash": base_hash,
                "challenger_parameter_hash": challenger.parameter_hash,
                "decision": {
                    "status": "INCOMPLETE",
                    "promotable": False,
                    "reason_codes": list(only_gap),
                },
                "governance": {"evidence_mode": "EXECUTION_DIAGNOSTIC_REPLAY"},
            },
            risk_envelope_hash="1" * 64,
            universe_release_hash="2" * 64,
            market_calendar_hash="3" * 64,
            planning_policy_hash="4" * 64,
            historical_evidence_hash=trial_hash,
            initial_checkpoint_hash="5" * 64,
            initial_equity=Decimal("100000"),
            initial_cash=Decimal("100000"),
            initial_buying_power=Decimal("100000"),
            next_market_session=date(2047, 1, 6),
            holdout_planning_ends_on=date(2047, 1, 26),
            frozen_at=now,
        )

    repository = PostgresShadowChallengerRepository(sessionmaker(bind=engine))
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(repository.nominate_program, map(nomination, source_ids)))
    created = tuple(result for result in results if result is not None)
    assert len(created) == 1
    loser_index = 0 if results[0] is None else 1
    with engine.begin() as connection:
        assert connection.execute(
            text(
                """
                SELECT count(*) FROM paper_shadow_challenger_programs
                WHERE strategy_id='generation_lock_test'
                  AND base_strategy_version='1.0.0'
                  AND base_parameter_hash=:base_hash
                """
            ),
            {"base_hash": base_hash},
        ).scalar_one() == 1
    program = created[0]
    for day, session_count in ((1, 1), (10, 10), (30, 15)):
        cutoff = now + timedelta(days=day)
        dates = tuple(
            program.holdout_started_on + timedelta(days=index)
            for index in range(session_count)
        )
        flat_curve = (
            ShadowEquityPoint(
                observed_at=program.frozen_at,
                equity=program.initial_equity,
                source_hash=program.initial_checkpoint_hash,
            ),
            ShadowEquityPoint(
                observed_at=cutoff,
                equity=program.initial_equity,
                source_hash=hashlib.sha256(f"flat:{program.id}:{day}".encode()).hexdigest(),
            ),
        )
        assessment = assess_shadow_promotion(
            program=program,
            outcomes=(),
            context=ShadowPromotionContext(
                holdout_sessions=session_count,
                expected_base_plan_ids=(),
                expected_challenger_plan_ids=(),
                expected_outcome_plan_ids=(),
                terminal_plan_ids=(),
                incomplete_plan_ids=(),
                complete_session_dates=dates,
                expected_session_dates=dates,
                universe_release_hashes=(program.universe_release_hash,),
                market_calendar_hash=program.market_calendar_hash,
                planning_policy_hash=program.planning_policy_hash,
                risk_envelope_hash=program.risk_envelope_hash,
                current_risk_envelope_hash=program.risk_envelope_hash,
                checkpoint_status="UNAVAILABLE",
                checkpoint_observed_at=now,
                real_paper_open_positions=1,
                real_paper_nonterminal_entries=1,
                circuit_breaker_open=True,
                base_equity_curve=flat_curve,
                challenger_equity_curve=flat_curve,
            ),
            now=cutoff,
        )
        assert assessment.status == ("REJECTED" if session_count == 15 else "INCOMPLETE")
        assert assessment.complete is (session_count == 15)
        assert not assessment.promotable
        assert repository.persist_assessment(assessment)
        if session_count < 15:
            assert repository.nominate_program(nomination(source_ids[loser_index])) is None
        else:
            assert "SHADOW_CHALLENGER_TRADES_INSUFFICIENT" in assessment.reason_codes
            assert "SHADOW_CHALLENGER_AVERAGE_R_UNAVAILABLE" in assessment.reason_codes
    assert repository.nominate_program(nomination(source_ids[loser_index])) is not None
    engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_current_champion_release_binds_parameters_and_paper_activation() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection,
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    repository = PostgresChampionRepository(factory)
    recorded_at = datetime(2046, 1, 1, tzinfo=UTC)
    sessions = tuple(
        MarketSession(
            session_date=date(2045, 1, 1) + timedelta(days=index),
            open_at=datetime(2045, 1, 1, 14, 30, tzinfo=UTC) + timedelta(days=index),
            close_at=datetime(2045, 1, 1, 21, 0, tzinfo=UTC) + timedelta(days=index),
            source="release-test",
            calendar_version="release-v1",
        )
        for index in range(252)
    )
    bars = tuple(
        NormalizedDailyBar(
            bar=DailyBar(
                session=session.session_date,
                open=Decimal("99"),
                high=Decimal("101"),
                low=Decimal("98"),
                close=Decimal("100"),
                volume=Decimal("1000000"),
            ),
            provider_timestamp=session.close_at,
            ingested_at=recorded_at,
            raw_content_hash=hashlib.sha256(f"release:{session.session_date}".encode()).hexdigest(),
        )
        for session in sessions
    )
    provider_response = MassiveDailyBarsResponse(
        symbol="RELEASE1",
        status="OK",
        results=(),
        raw_payload={"status": "OK", "results": []},
    )
    try:
        first = repository.persist_outcome(
            symbol="RELEASE1",
            sessions=sessions,
            bars=bars,
            provider_response=provider_response,
            evaluation=Evaluation(None, ("NO_SETUP",), {}),
            regime=Regime.GREEN,
            evaluation_status="REJECTED",
            plan=None,
            recorded_at=recorded_at,
        )
        second = repository.persist_outcome(
            symbol="RELEASE1",
            sessions=sessions,
            bars=bars,
            provider_response=provider_response,
            evaluation=Evaluation(None, ("NO_SETUP",), {}),
            regime=Regime.GREEN,
            evaluation_status="REJECTED",
            plan=None,
            recorded_at=recorded_at,
        )
        assert first.created_evaluation
        assert not second.created_evaluation
        row = connection.execute(
            text(
                """
                SELECT version.version, version.parameter_hash,
                       parameters.parameters, activation.action,
                       activation.paper_authority, activation.live_authority
                FROM strategy_versions version
                JOIN strategy_parameter_sets parameters
                  ON parameters.strategy_version_id = version.id
                JOIN paper_strategy_activation_events activation
                  ON activation.strategy_version_id = version.id
                WHERE version.strategy_id = :strategy_id
                  AND version.version = :strategy_version
                """
            ),
            {
                "strategy_id": STRATEGY_ID,
                "strategy_version": STRATEGY_VERSION,
            },
        ).one()
        assert row.version == "1.3.0"
        assert row.parameter_hash == PARAMETER_HASH
        assert row.parameters == DEFAULT_PARAMETERS.as_json_value()
        assert row.action == "BASELINE"
        assert row.paper_authority
        assert not row.live_authority
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_shadow_raw_cycle_hash_survives_postgres_jsonb_roundtrip_and_detects_tamper() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    raw_value = {
        "schema_version": "prospective-shadow-challenger-v1",
        "shadow_plan_id": str(uuid.uuid4()),
        "program_hash": "1" * 64,
        "cohort": "BASE",
        "parameter_hash": "2" * 64,
        "plan_decision_hash": "3" * 64,
        "sequence": 1,
        "previous_raw_cycle_hash": None,
        "lifecycle_state_at_capture": "OPEN",
        "lifecycle_event_hash_at_capture": "4" * 64,
        "facts": {
            "evidence_cutoff_at": "2047-01-05T20:00:00+00:00",
            "checkpoint_hash": "5" * 64,
            "health": {"worker": True, "broker": True, "reconciliation": True},
            "interval_complete": False,
        },
    }
    expected = evidence_hash(raw_value)
    with engine.connect() as connection:
        hydrated = connection.execute(
            text("SELECT CAST(:value AS jsonb) AS value"),
            {"value": json.dumps(raw_value)},
        ).scalar_one()
    engine.dispose()

    assert evidence_hash(hydrated) == expected
    hydrated["facts"]["checkpoint_hash"] = "6" * 64
    assert evidence_hash(hydrated) != expected


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_execution_starvation_assesses_promoted_authority_once_per_drought_episode() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection,
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    first_date = date(2110, 1, 4)
    session_dates: list[date] = []
    candidate = first_date
    while len(session_dates) < 11:
        if candidate.weekday() < 5:
            session_dates.append(candidate)
        candidate += timedelta(days=1)
    market_rows = [
        {
            "session_date": session_date,
            "open_at": datetime.combine(session_date, datetime.min.time(), tzinfo=UTC)
            + timedelta(hours=14, minutes=45),
            "close_at": datetime.combine(session_date, datetime.min.time(), tzinfo=UTC)
            + timedelta(hours=14, minutes=50),
            "ingested_at": datetime(2110, 1, 1, tzinfo=UTC),
        }
        for session_date in session_dates
    ]

    def seed_promoted_version(*, label: str, occurred_at: datetime) -> uuid.UUID:
        strategy_version_id = uuid.uuid4()
        instrument_id = uuid.uuid4()
        signal_id = uuid.uuid4()
        plan_id = uuid.uuid4()
        parameter_hash = hashlib.sha256(f"parameter:{label}".encode()).hexdigest()
        plan_hash = hashlib.sha256(f"plan:{label}".encode()).hexdigest()
        connection.execute(
            text(
                """
                INSERT INTO strategy_versions
                  (id, strategy_id, version, parameter_hash, code_hash, status,
                   activated_at)
                VALUES (:id, :strategy_id, :version, :parameter_hash,
                        :code_hash, 'ACTIVE', :activated_at)
                """
            ),
            {
                "id": strategy_version_id,
                "strategy_id": STRATEGY_ID,
                "version": f"paper-{label}",
                "parameter_hash": parameter_hash,
                "code_hash": CODE_HASH,
                "activated_at": occurred_at,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_parameter_sets
                  (id, strategy_version_id, source_hypothesis_id,
                   schema_version, family, parameter_hash, parameters, created_at)
                VALUES (:id, :strategy_version_id, NULL,
                        'trend-pullback-parameters-v1', 'trend_pullback_v1',
                        :parameter_hash, CAST(:parameters AS jsonb), :created_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "strategy_version_id": strategy_version_id,
                "parameter_hash": parameter_hash,
                "parameters": json.dumps(DEFAULT_PARAMETERS.as_json_value()),
                "created_at": occurred_at,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO paper_strategy_activation_events
                  (id, strategy_version_id, prior_strategy_version_id, trial_id,
                   action, reason_codes, idempotency_key, paper_authority,
                   live_authority, occurred_at)
                VALUES (:id, :strategy_version_id, NULL, NULL, 'PROMOTED',
                        '["INTEGRATION_PROMOTED"]'::jsonb, :idempotency_key,
                        true, false, :occurred_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "strategy_version_id": strategy_version_id,
                "idempotency_key": f"execution-starvation:{label}",
                "occurred_at": occurred_at,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO instruments
                  (id, symbol, asset_type, exchange, currency, is_active, created_at)
                VALUES (:id, :symbol, 'EQUITY_OR_ETF', 'NASDAQ', 'USD', true,
                        :created_at)
                """
            ),
            {
                "id": instrument_id,
                "symbol": f"ES{label[-4:].upper()}",
                "created_at": occurred_at,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO signals
                  (id, instrument_id, strategy_version_id, signal_session,
                   pivot_session, decision_snapshot, created_at, setup_key,
                   decision_hash)
                VALUES (:id, :instrument_id, :strategy_version_id, :signal_session,
                        :pivot_session, '{}'::jsonb, :created_at, :setup_key,
                        :decision_hash)
                """
            ),
            {
                "id": signal_id,
                "instrument_id": instrument_id,
                "strategy_version_id": strategy_version_id,
                "signal_session": session_dates[0],
                "pivot_session": session_dates[0] - timedelta(days=1),
                "created_at": occurred_at,
                "setup_key": f"execution-starvation:{label}:{signal_id}",
                "decision_hash": hashlib.sha256(f"signal:{label}".encode()).hexdigest(),
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO trade_plans
                  (id, signal_id, portfolio, revision, state, entry_trigger,
                   maximum_entry, initial_stop, quantity, valid_from, expires_at,
                   published_at, decision_hash)
                VALUES (:id, :signal_id, 'CHAMPION_PAPER', 1,
                        'PUBLISHED_NO_SUBMISSION', 100, 101, 95, 1,
                        :valid_from, :expires_at, :published_at, :decision_hash)
                """
            ),
            {
                "id": plan_id,
                "signal_id": signal_id,
                "valid_from": market_rows[0]["open_at"],
                "expires_at": market_rows[-1]["close_at"],
                "published_at": occurred_at,
                "decision_hash": plan_hash,
            },
        )
        for index, market in enumerate(market_rows):
            bucket_hash = hashlib.sha256(f"bucket:{label}:{index}".encode()).hexdigest()
            chain_hash = hashlib.sha256(f"chain:{label}:{index}".encode()).hexdigest()
            connection.execute(
                text(
                    """
                    INSERT INTO paper_plan_execution_observation_buckets
                      (id, trade_plan_id, plan_decision_hash, strategy_id,
                       strategy_version, symbol, market_session, bucket_started_at,
                       bucket_ended_at, expected_window_started_at,
                       expected_window_ended_at, first_cycle_received_at,
                       last_cycle_received_at, first_provider_quote_at,
                       last_provider_quote_at, observation_count, valid_quote_count,
                       max_receive_gap_seconds, minimum_bid, maximum_ask,
                       minimum_last, maximum_last, outcome_counts, reason_counts,
                       gate_healthy_counts, checkpoint_hashes,
                       observation_chain_hash, bucket_hash, complete, reason_codes,
                       created_at)
                    VALUES
                      (:id, :plan_id, :plan_hash, :strategy_id,
                       :strategy_version, :symbol, :market_session, :started_at,
                       :ended_at, :started_at, :ended_at, :started_at, :ended_at,
                       :started_at, :ended_at, 10, 10, 30, 99, 101, 100, 100,
                           CAST(:outcome_counts AS jsonb), '{}'::jsonb,
                           CAST(:gate_counts AS jsonb),
                       CAST(:checkpoint_hashes AS jsonb), :chain_hash, :bucket_hash,
                       true, '[]'::jsonb, :created_at)
                    """
                ),
                {
                    "id": uuid.uuid4(),
                    "plan_id": plan_id,
                    "plan_hash": plan_hash,
                    "strategy_id": STRATEGY_ID,
                    "strategy_version": f"paper-{label}",
                    "symbol": f"ES{label[-4:].upper()}",
                    "market_session": market["session_date"],
                    "started_at": market["open_at"],
                    "ended_at": market["close_at"],
                    "checkpoint_hashes": json.dumps(["b" * 64]),
                    "outcome_counts": json.dumps({"WAIT": 10}),
                    "gate_counts": json.dumps(
                        {
                            "market_session_open": 10,
                            "data_eligible": 10,
                            "event_eligible": 10,
                            "research_eligible": 10,
                            "exposure_eligible": 10,
                            "kill_switch_disengaged": 10,
                            "worker_healthy": 10,
                            "broker_healthy": 10,
                            "reconciliation_healthy": 10,
                        }
                    ),
                    "chain_hash": chain_hash,
                    "bucket_hash": bucket_hash,
                    "created_at": occurred_at,
                },
            )
        return strategy_version_id

    try:
        connection.execute(
            text(
                """
                INSERT INTO market_sessions
                  (session_date, open_at, close_at, source, calendar_version,
                   ingested_at)
                VALUES (:session_date, :open_at, :close_at, 'alpaca-test',
                        'alpaca-v2', :ingested_at)
                """
            ),
            market_rows,
        )
        first_version_id = seed_promoted_version(
            label="11111111111111111111",
            occurred_at=datetime(2110, 1, 1, tzinfo=UTC),
        )
        day10_assessed_at = market_rows[9]["close_at"] + timedelta(minutes=15)
        # PS-065: the old fixture's 09:30–09:35 session has no daily entry
        # intersection and must never count as healthy execution coverage.
        with connection.begin_nested() as empty_window:
            connection.execute(text(
                "UPDATE market_sessions SET open_at=open_at-interval '15 minutes', "
                "close_at=close_at-interval '15 minutes' "
                "WHERE session_date BETWEEN :first AND :last"
            ), {"first": session_dates[0], "last": session_dates[-1]})
            empty_assessor = PostgresExecutionStarvationAssessor(factory)
            assert empty_assessor.assess_and_persist(as_of=day10_assessed_at) == 2
            assert set(connection.execute(text(
                "SELECT status FROM paper_execution_starvation_assessments "
                "WHERE strategy_version_id=:id"
            ), {"id": first_version_id}).scalars()) == {"NOT_ASSESSABLE"}
            empty_window.rollback()
        assessor = PostgresExecutionStarvationAssessor(factory)
        assert assessor.assess_and_persist(as_of=day10_assessed_at) == 2
        first_rows = connection.execute(
            text(
                """
                SELECT strategy_version_id, parameter_hash, status,
                       window_sessions, promotable, paper_authority, live_authority
                FROM paper_execution_starvation_assessments
                WHERE strategy_version_id = :strategy_version_id
                ORDER BY window_sessions
                """
            ),
            {"strategy_version_id": first_version_id},
        ).all()
        assert [(row.status, row.window_sessions) for row in first_rows] == [
            ("DAY5_DIAGNOSTIC", 5),
            ("DAY10_STARVATION", 10),
        ]
        assert all(row.parameter_hash and not row.promotable for row in first_rows)
        assert all(not row.paper_authority and not row.live_authority for row in first_rows)

        # A cold start after entry-window semantics change must preserve the
        # entire original immutable snapshot. Newly settled windows still use
        # the current semantics. No historical assessment is updated/deleted.
        snapshots = connection.execute(text(
            "SELECT to_jsonb(a) FROM paper_execution_starvation_assessments a "
            "WHERE strategy_version_id=:id ORDER BY window_sessions"
        ), {"id": first_version_id}).scalars().all()
        with connection.begin_nested() as changed_windows:
            connection.execute(text(
                "UPDATE market_sessions SET open_at=open_at-interval '15 minutes', "
                "close_at=close_at-interval '15 minutes' "
                "WHERE session_date BETWEEN :first AND :last"
            ), {"first": session_dates[0], "last": session_dates[-1]})
            restarted = PostgresExecutionStarvationAssessor(factory)
            assert restarted.assess_and_persist(as_of=day10_assessed_at) == 0
            assert connection.execute(text(
                "SELECT to_jsonb(a) FROM paper_execution_starvation_assessments a "
                "WHERE strategy_version_id=:id ORDER BY window_sessions"
            ), {"id": first_version_id}).scalars().all() == snapshots
            assert restarted.assess_and_persist(
                as_of=market_rows[10]["close_at"] + timedelta(minutes=15)
            ) == 2
            assert set(connection.execute(text(
                "SELECT status FROM paper_execution_starvation_assessments "
                "WHERE strategy_version_id=:id AND window_ended_on=:day"
            ), {"id": first_version_id, "day": session_dates[10]}).scalars()) == {
                "NOT_ASSESSABLE"
            }
            changed_windows.rollback()

        # A continuing 11th-session drought must not emit rolling duplicates.
        day11_assessed_at = market_rows[10]["close_at"] + timedelta(minutes=15)
        assert assessor.assess_and_persist(as_of=day11_assessed_at) == 0

        # Promotion on the same closed session must bypass the old-version cache
        # and bind the new exact immutable authority identity.
        second_version_id = seed_promoted_version(
            label="22222222222222222222",
            occurred_at=datetime(2110, 1, 2, tzinfo=UTC),
        )
        assert assessor.assess_and_persist(as_of=day10_assessed_at) == 2
        assert (
            connection.execute(
                text(
                    """
                SELECT count(*)
                FROM paper_execution_starvation_assessments
                WHERE strategy_version_id = :strategy_version_id
                  AND strategy_version = 'paper-22222222222222222222'
                """
                ),
                {"strategy_version_id": second_version_id},
            ).scalar_one()
            == 2
        )

        failure_sink = PostgresExecutionDiagnosticFailureSink(factory)
        failure_sink.record(
            failure_code="EXECUTION_EVIDENCE_RUNTIMEERROR",
            observed_at=day10_assessed_at,
        )
        failure_sink.record(
            failure_code="EXECUTION_EVIDENCE_RUNTIMEERROR",
            observed_at=day10_assessed_at + timedelta(minutes=1),
        )
        assert (
            connection.execute(
                text(
                    """
                    SELECT count(*)
                    FROM audit_events
                    WHERE action = 'EXECUTION_DIAGNOSTIC_FAILED_CLOSED'
                      AND event_data->>'failure_code' =
                          'EXECUTION_EVIDENCE_RUNTIMEERROR'
                    """
                )
            ).scalar_one()
            == 1
        )
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_ps_053_paper_strategy_promotion_assessment_and_rollback_are_transactional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection,
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    baseline_id = uuid.uuid4()
    report_id = uuid.uuid4()
    hypothesis_id = uuid.uuid4()
    trial_id = uuid.uuid4()
    baseline_activation_id = uuid.uuid4()
    now = datetime(2050, 1, 2, 16, tzinfo=UTC)
    challenger = DEFAULT_PARAMETERS.from_mapping(
        {**DEFAULT_PARAMETERS.as_json_value(), "pullback_depth_max": "0.12"}
    )
    hypothesis_value = {"parameters": challenger.as_json_value()}
    hypothesis_hash = hashlib.sha256(
        json.dumps(hypothesis_value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    source_set_hash = "f" * 64
    family_generation_id = hashlib.sha256(
        json.dumps(
            {
                "family": "trend_pullback_v1",
                "base_strategy_id": STRATEGY_ID,
                "base_strategy_version": STRATEGY_VERSION,
                "base_parameter_hash": PARAMETER_HASH,
                "data_cutoff": date(2049, 12, 31),
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
    ).hexdigest()
    frozen_holdout_id = hashlib.sha256(
        json.dumps(
            {
                "family_generation_id": family_generation_id,
                "source_set_hash": source_set_hash,
                "data_cutoff": date(2049, 12, 31),
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
    ).hexdigest()
    metrics = {
        "evaluator_version": EVALUATOR_VERSION,
        "base_parameter_hash": PARAMETER_HASH,
        "challenger_parameter_hash": challenger.parameter_hash,
        "decision": {
            "status": "QUALIFIED",
            "promotable": True,
            "reason_codes": [],
        },
        "governance": {
            "schema_version": "paper-challenger-governance-v4",
            "family": "trend_pullback_v1",
            "evidence_mode": "SIGNAL_STARVATION_REPLAY",
            "family_generation_id": family_generation_id,
            "frozen_holdout_id": frozen_holdout_id,
            "valid_trial_ordinal": 1,
            "current_champion_calibration": None,
            "challenger_paper_shadow_comparison": None,
            "paper_authority": False,
            "live_authority": False,
            # Autopilot v2 (docs/19 section 6): a replay promotes only with the
            # historical gate recorded as passed on both clean universes.
            "clean_universe_gate": {
                "schema_version": "clean-universe-gate-v1",
                "universes": {"etf": {"passed": True}, "largecap": {"passed": True}},
            },
        },
        # All-periods cohort metrics at the section 6 bar (>= 250 trades,
        # avg R >= +0.15 and >= base + 0.10, profit factor >= 1.0).
        "challenger": {"all_periods": {"trades": 260, "average_r": "0.31",
                                       "profit_factor": "1.42", "winning_trades": 90,
                                       "losing_trades": 170, "maximum_drawdown": "0.04"}},
        "base": {"all_periods": {"trades": 240, "average_r": "0.12", "profit_factor": "1.1",
                                 "winning_trades": 80, "losing_trades": 160,
                                 "maximum_drawdown": "0.05"}},
    }
    evaluation_trial_hash = hashlib.sha256(
        json.dumps(
            {"source_set_hash": source_set_hash, "metrics": metrics},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
    ).hexdigest()
    trial_hash = hashlib.sha256(
        json.dumps(
            {
                "hypothesis_hash": hypothesis_hash,
                "evaluation_trial_hash": evaluation_trial_hash,
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
    ).hexdigest()
    try:
        connection.execute(
            text(
                """
                INSERT INTO strategy_versions
                  (id, strategy_id, version, parameter_hash, code_hash, status,
                   activated_at)
                VALUES
                  (:id, :strategy_id, :version, :parameter_hash, :code_hash,
                   'ACTIVE', :activated_at)
                """
            ),
            {
                "id": baseline_id,
                "strategy_id": STRATEGY_ID,
                "version": STRATEGY_VERSION,
                "parameter_hash": PARAMETER_HASH,
                "code_hash": CODE_HASH,
                "activated_at": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_parameter_sets
                  (id, strategy_version_id, source_hypothesis_id,
                   schema_version, family, parameter_hash, parameters, created_at)
                VALUES
                  (:id, :strategy_version_id, NULL,
                   'trend-pullback-parameters-v1', 'trend_pullback_v1',
                   :parameter_hash, CAST(:parameters AS jsonb), :created_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "strategy_version_id": baseline_id,
                "parameter_hash": PARAMETER_HASH,
                "parameters": json.dumps(DEFAULT_PARAMETERS.as_json_value()),
                "created_at": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO paper_strategy_activation_events
                  (id, strategy_version_id, prior_strategy_version_id, trial_id,
                   action, reason_codes, idempotency_key, paper_authority,
                   live_authority, occurred_at)
                VALUES
                  (:id, :strategy_version_id, NULL, NULL, 'BASELINE',
                   '["INTEGRATION_BASELINE"]'::jsonb, :idempotency_key,
                   true, false, :occurred_at)
                """
            ),
            {
                "id": baseline_activation_id,
                "strategy_version_id": baseline_id,
                "idempotency_key": f"integration-baseline:{baseline_id}",
                "occurred_at": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO advisor_reports
                  (id, signal_session, as_of, strategy_id, strategy_version,
                   model, reasoning_effort, prompt_version, source_set_hash,
                   report_hash, response_id, report, input_tokens, output_tokens,
                   created_at)
                VALUES
                  (:id, '2050-01-02', :as_of, :strategy_id, :strategy_version,
                   'integration-model', 'medium', :prompt_version, :source_set_hash,
                   :report_hash, :response_id, '{}'::jsonb, 1, 1, :created_at)
                """
            ),
            {
                "id": report_id,
                "as_of": now,
                "strategy_id": STRATEGY_ID,
                "strategy_version": STRATEGY_VERSION,
                "prompt_version": "promotion-integration-v1",
                "source_set_hash": "b" * 64,
                "report_hash": "c" * 64,
                "response_id": f"promotion-report-{report_id}",
                "created_at": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_hypotheses
                  (id, source_report_id, schema_version, family,
                   base_strategy_id, base_strategy_version, base_parameter_hash,
                   model, reasoning_effort, prompt_version, source_set_hash,
                   hypothesis_hash, response_id, hypothesis, input_tokens,
                   output_tokens, complete, executable, created_at)
                VALUES
                  (:id, :source_report_id, '1.0', 'trend_pullback_v1',
                   :strategy_id, :strategy_version, :base_parameter_hash,
                   'integration-model', 'medium', :prompt_version, :source_set_hash,
                   :hypothesis_hash, :response_id, CAST(:hypothesis AS jsonb),
                   1, 1, true, false, :created_at)
                """
            ),
            {
                "id": hypothesis_id,
                "source_report_id": report_id,
                "strategy_id": STRATEGY_ID,
                "strategy_version": STRATEGY_VERSION,
                "base_parameter_hash": PARAMETER_HASH,
                "prompt_version": "promotion-hypothesis-v1",
                "source_set_hash": "d" * 64,
                "hypothesis_hash": hypothesis_hash,
                "response_id": f"promotion-hypothesis-{hypothesis_id}",
                "hypothesis": json.dumps(hypothesis_value),
                "created_at": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_trials
                  (id, hypothesis_id, evaluator_version, data_cutoff,
                   source_set_hash, trial_hash, status, reason_codes, metrics,
                   promotable, complete, created_at)
                VALUES
                  (:id, :hypothesis_id, 'trend-pullback-daily-replay-v1',
                   '2049-12-30', :source_set_hash, :trial_hash, 'QUALIFIED',
                   '[]'::jsonb, '{}'::jsonb, true, true, :created_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "hypothesis_id": hypothesis_id,
                "source_set_hash": "7" * 64,
                "trial_hash": "8" * 64,
                "created_at": now - timedelta(seconds=1),
            },
        )
        old_evaluator = PostgresPaperStrategyGovernor(factory).reconcile(
            now=now - timedelta(milliseconds=500)
        )
        assert old_evaluator.action is None
        assert old_evaluator.reason_codes == ("NO_QUALIFIED_CHALLENGER",)

        connection.execute(
            text(
                """
                INSERT INTO strategy_trials
                  (id, hypothesis_id, evaluator_version, data_cutoff,
                   source_set_hash, trial_hash, status, reason_codes, metrics,
                   promotable, complete, created_at)
                VALUES
                  (:id, :hypothesis_id, :evaluator_version, '2049-12-31',
                   :source_set_hash, :trial_hash, 'QUALIFIED', '[]'::jsonb,
                   CAST(:metrics AS jsonb), true, true, :created_at)
                """
            ),
            {
                "id": trial_id,
                "hypothesis_id": hypothesis_id,
                "evaluator_version": EVALUATOR_VERSION,
                "source_set_hash": source_set_hash,
                "trial_hash": trial_hash,
                "metrics": json.dumps(metrics),
                "created_at": now,
            },
        )
        monkeypatch.setattr(strategy_promotion, "_switch_safety_reasons", lambda session, now: ())
        # T12: promotion and rollback need drawdown evidence (a complete account read).
        portfolio_id = PostgresPaperExecutionRepository(factory).ensure_champion_portfolio(
            created_at=now - timedelta(days=1)
        )
        connection.execute(
            text(
                "INSERT INTO paper_account_observations (id, portfolio_id, broker, is_complete, "
                "cash, equity, non_marginable_buying_power, trading_blocked, account_blocked, "
                "trade_suspended_by_user, broker_observed_at, ingested_at, content_hash) "
                "VALUES (:id, :portfolio, 'ALPACA_PAPER', true, 100000, 100000, 100000, "
                "false, false, false, :at, :at, :hash)"
            ),
            {"id": uuid.uuid4(), "portfolio": portfolio_id, "at": now, "hash": "e" * 64},
        )
        governor = PostgresPaperStrategyGovernor(factory)
        newer_verdict = connection.begin_nested()
        connection.execute(
            text(
                """
                INSERT INTO strategy_trials
                  (id, hypothesis_id, evaluator_version, data_cutoff,
                   source_set_hash, trial_hash, status, reason_codes, metrics,
                   promotable, complete, created_at)
                VALUES
                  (:id, :hypothesis_id, :evaluator_version, '2050-01-01',
                   :source_set_hash, :trial_hash, 'REJECTED',
                   '["LATEST_REPLAY_REJECTED"]'::jsonb, '{}'::jsonb,
                   false, true, :created_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "hypothesis_id": hypothesis_id,
                "evaluator_version": EVALUATOR_VERSION,
                "source_set_hash": "8" * 64,
                "trial_hash": "9" * 64,
                "created_at": now + timedelta(seconds=1),
            },
        )
        superseded = governor.reconcile(now=now + timedelta(seconds=2))
        assert superseded.action is None
        assert superseded.reason_codes == ("NO_QUALIFIED_CHALLENGER",)
        newer_verdict.rollback()

        promoted = governor.reconcile(now=now + timedelta(minutes=1))
        assert promoted.action == "PROMOTED"
        assert promoted.strategy_version == f"paper-{trial_hash[:20]}"
        assert PostgresPaperStrategyAuthority(factory).active_release().parameters == challenger

        assessed = governor.reconcile(now=now + timedelta(minutes=2))
        assert assessed.assessment_status == "INSUFFICIENT"
        assert assessed.reason_codes == ("PROMOTED_RUNTIME_SAMPLE_INSUFFICIENT",)
        assessment = connection.execute(
            text(
                """
                SELECT status, paper_authority, live_authority
                FROM paper_strategy_runtime_assessments
                ORDER BY created_at DESC LIMIT 1
                """
            )
        ).one()
        assert assessment == ("INSUFFICIENT", True, False)
        review_repository = PostgresStrategyReviewRepository(factory)
        promoted_review = review_repository.latest()
        assert promoted_review is not None
        assert promoted_review["activation"]["action"] == "PROMOTED"  # type: ignore[index]
        assert promoted_review["runtime_assessment"] is not None

        promoted_version_id = connection.execute(
            text(
                """
                SELECT strategy_version_id
                FROM paper_strategy_activation_events
                WHERE action = 'PROMOTED' AND trial_id = :trial_id
                """
            ),
            {"trial_id": trial_id},
        ).scalar_one()
        connection.execute(
            text(
                """
                INSERT INTO paper_strategy_activation_events
                  (id, strategy_version_id, prior_strategy_version_id, trial_id,
                   action, reason_codes, idempotency_key, paper_authority,
                   live_authority, occurred_at)
                VALUES
                  (:id, :strategy_version_id, :prior_strategy_version_id, :trial_id,
                   'FROZEN', '["INTEGRATION_FORCED_FREEZE"]'::jsonb,
                   :idempotency_key, false, false, :occurred_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "strategy_version_id": promoted_version_id,
                "prior_strategy_version_id": baseline_id,
                "trial_id": trial_id,
                "idempotency_key": f"integration-freeze:{trial_id}",
                "occurred_at": now + timedelta(minutes=3),
            },
        )
        frozen_review = review_repository.latest()
        assert frozen_review is not None
        assert frozen_review["activation"]["action"] == "FROZEN"  # type: ignore[index]
        # A prior PROMOTED assessment must never be relabeled as evidence for
        # the newer FROZEN authority event, even though the strategy version is shared.
        assert frozen_review["runtime_assessment"] is None
        # W-27: the governor holds FROZEN for the owner instead of rolling back.
        held = governor.reconcile(now=now + timedelta(minutes=4))
        assert (held.status, held.action, held.reason_codes) == (
            "DEFERRED", "FROZEN", (strategy_promotion.FROZEN_AWAITING_OWNER_REACTIVATION,))
        # There is no re-activation tool yet: the owner's explicit ROLLED_BACK
        # journal row is appended directly, as an operator would.
        connection.execute(
            text(
                """
                INSERT INTO paper_strategy_activation_events
                  (id, strategy_version_id, prior_strategy_version_id, trial_id,
                   action, reason_codes, idempotency_key, paper_authority,
                   live_authority, occurred_at)
                VALUES
                  (:id, :strategy_version_id, :prior_strategy_version_id, :trial_id,
                   'ROLLED_BACK', '["OWNER_PAPER_STRATEGY_REACTIVATION"]'::jsonb,
                   :idempotency_key, true, false, :occurred_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "strategy_version_id": baseline_id,
                "prior_strategy_version_id": promoted_version_id,
                "trial_id": trial_id,
                "idempotency_key": f"integration-owner-reactivation:{trial_id}",
                "occurred_at": now + timedelta(minutes=4),
            },
        )
        release = PostgresPaperStrategyAuthority(factory).active_release()
        assert release.version == STRATEGY_VERSION
        assert release.parameter_hash == PARAMETER_HASH
        rollback_review = review_repository.latest()
        assert rollback_review is not None
        assert rollback_review["activation"]["action"] == "ROLLED_BACK"  # type: ignore[index]
        assert rollback_review["runtime_assessment"] is None
        live_grants = connection.execute(
            text(
                "SELECT count(*) FROM paper_strategy_activation_events WHERE live_authority = true"
            )
        ).scalar_one()
        assert live_grants == 0

        notifications = PostgresNotificationRepository(factory)
        recipient_hash = hashlib.sha256(b"owner@example.com").hexdigest()
        assert (
            notifications.enqueue_strategy_activation_events(
                recipient_hash=recipient_hash,
                not_before=now,
                now=now + timedelta(minutes=5),
            )
            == 3
        )
        assert (
            notifications.enqueue_strategy_activation_events(
                recipient_hash=recipient_hash,
                not_before=now,
                now=now + timedelta(minutes=6),
            )
            == 0
        )
        activation_emails = connection.execute(
            text(
                """
                SELECT priority, subject, body
                FROM notification_outbox
                WHERE source_type = 'PAPER_STRATEGY_ACTIVATION'
                ORDER BY created_at, id
                """
            )
        ).all()
        email_by_action = {
            action: next(row for row in activation_emails if f"Strategy {action}:" in row.subject)
            for action in ("PROMOTED", "FROZEN", "ROLLED_BACK")
        }
        assert email_by_action["PROMOTED"].priority == "P2"
        assert email_by_action["FROZEN"].priority == "P1"
        assert email_by_action["ROLLED_BACK"].priority == "P2"
        assert all("real-account authority: DISABLED" in row.body for row in activation_emails)
        assert all(len(row.body.splitlines()) <= 8 for row in activation_emails)
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
@pytest.mark.parametrize("normal_activity", [False, True])
def test_signal_starvation_has_real_day_five_diagnostic_and_day_ten_authority(
    normal_activity: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection,
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    repository = PostgresHypothesisRepository(factory)
    strategy_version_id = uuid.uuid4()
    report_id = uuid.uuid4()
    day_ten_report_id = uuid.uuid4()
    recorded_at = datetime(2099, 1, 11, tzinfo=UTC)
    symbols = tuple(f"SG{index:03d}" for index in range(100))
    instrument_ids = {symbol: uuid.uuid4() for symbol in symbols}
    signal_sessions = tuple(date(2099, 1, 1) + timedelta(days=index) for index in range(10))
    try:
        connection.execute(
            text(
                """
                INSERT INTO strategy_versions
                  (id, strategy_id, version, parameter_hash, code_hash, status,
                   activated_at)
                VALUES
                  (:id, 'signal_starvation_test', '1.0.0', :parameter_hash,
                   :code_hash, 'ACTIVE', :activated_at)
                """
            ),
            {
                "id": strategy_version_id,
                "parameter_hash": DEFAULT_PARAMETERS.parameter_hash,
                "code_hash": "a" * 64,
                "activated_at": recorded_at,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_parameter_sets
                  (id, strategy_version_id, source_hypothesis_id,
                   schema_version, family, parameter_hash, parameters, created_at)
                VALUES
                  (:id, :strategy_version_id, NULL,
                   'trend-pullback-parameters-v1', 'trend_pullback_v1',
                   :parameter_hash, CAST(:parameters AS jsonb), :created_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "strategy_version_id": strategy_version_id,
                "parameter_hash": DEFAULT_PARAMETERS.parameter_hash,
                "parameters": json.dumps(DEFAULT_PARAMETERS.as_json_value()),
                "created_at": recorded_at,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO instruments
                  (id, symbol, asset_type, exchange, currency, is_active, created_at)
                VALUES
                  (:id, :symbol, 'EQUITY_OR_ETF', 'US', 'USD', true, :created_at)
                """
            ),
            [
                {"id": instrument_ids[symbol], "symbol": symbol, "created_at": recorded_at}
                for symbol in symbols
            ],
        )
        connection.execute(
            text(
                """
                INSERT INTO universe_memberships
                  (id, instrument_id, universe, effective_from, effective_through,
                   review_status, reason, created_at)
                VALUES
                  (:id, :instrument_id, 'CORE', '2098-01-01', NULL, 'ACTIVE',
                   'signal-starvation integration fixture', :created_at)
                """
            ),
            [
                {
                    "id": uuid.uuid4(),
                    "instrument_id": instrument_ids[symbol],
                    "created_at": recorded_at,
                }
                for symbol in symbols[:50]
            ],
        )
        history_rows: list[dict[str, object]] = []
        for symbol in symbols[:50]:
            for index in range(252):
                session_date = date(2098, 1, 1) + timedelta(days=index)
                history_rows.append(
                    {
                        "id": uuid.uuid4(),
                        "instrument_id": instrument_ids[symbol],
                        "session_date": session_date,
                        "observed_at": datetime.combine(
                            session_date, datetime.min.time(), tzinfo=UTC
                        ),
                        "raw_hash": hashlib.sha256(
                            f"starvation:{symbol}:{session_date}".encode()
                        ).hexdigest(),
                    }
                )
        connection.execute(
            text(
                """
                INSERT INTO daily_bars
                  (id, instrument_id, session_date, open, high, low, close, volume,
                   provider, adjustment_basis, provider_timestamp, ingested_at,
                   raw_content_hash, quality_status, is_complete)
                VALUES
                  (:id, :instrument_id, :session_date, 99, 101, 98, 100, 1000000,
                   'starvation-test', 'split-adjusted', :observed_at, :observed_at,
                   :raw_hash, 'VALID', true)
                """
            ),
            history_rows,
        )
        connection.execute(
            text(
                """
                INSERT INTO market_sessions
                  (session_date, open_at, close_at, source, calendar_version,
                   ingested_at)
                VALUES
                  (:session_date, :open_at, :close_at, 'starvation-test',
                   'starvation-v1', :ingested_at)
                """
            ),
            [
                {
                    "session_date": session_date,
                    "open_at": datetime.combine(session_date, datetime.min.time(), tzinfo=UTC)
                    + timedelta(hours=14),
                    "close_at": datetime.combine(session_date, datetime.min.time(), tzinfo=UTC)
                    + timedelta(hours=21),
                    "ingested_at": recorded_at,
                }
                for session_date in signal_sessions
            ],
        )
        member_snapshot = {
            "core_symbols": list(symbols[:50]),
            "dynamic_members": [{"symbol": symbol} for symbol in symbols[50:]],
        }
        connection.execute(
            text(
                """
                INSERT INTO paper_universe_releases
                  (id, policy_version, signal_session, base_universe_version,
                   target_size, core_count, dynamic_count, decision_hash,
                   selection_snapshot, paper_authority, live_authority, complete,
                   created_at)
                VALUES
                  (:id, 'paper-research-dynamic-100-v1', :signal_session,
                   'starvation-test-v1', 100, 50, 50, :decision_hash,
                   CAST(:snapshot AS jsonb), true, false, true, :created_at)
                """
            ),
            [
                {
                    "id": uuid.uuid4(),
                    "signal_session": session_date,
                    "decision_hash": hashlib.sha256(f"release:{session_date}".encode()).hexdigest(),
                    "snapshot": json.dumps(member_snapshot),
                    "created_at": datetime.combine(session_date, datetime.min.time(), tzinfo=UTC)
                    + timedelta(hours=21),
                }
                for session_date in signal_sessions
            ],
        )
        evaluation_rows: list[dict[str, object]] = []
        missing_key = (signal_sessions[0], symbols[-1])
        for session_date in signal_sessions:
            for symbol in symbols:
                if (session_date, symbol) == missing_key:
                    continue
                evaluation_rows.append(
                    {
                        "id": uuid.uuid4(),
                        "instrument_id": instrument_ids[symbol],
                        "strategy_version_id": strategy_version_id,
                        "status": "CAPACITY_SKIPPED" if normal_activity else "REJECTED",
                        "signal_session": session_date,
                        "decision_hash": hashlib.sha256(
                            f"evaluation:{session_date}:{symbol}".encode()
                        ).hexdigest(),
                        "created_at": datetime.combine(
                            session_date, datetime.min.time(), tzinfo=UTC
                        ) + timedelta(hours=21),
                    }
                )
        evaluation_insert = text(
            """
            INSERT INTO strategy_evaluations
              (id, instrument_id, strategy_version_id, signal_session, input_hash,
               decision_hash, status, selected_pivot_session, rejection_reasons,
               decision_snapshot, created_at)
            VALUES
              (:id, :instrument_id, :strategy_version_id, :signal_session,
               :decision_hash, :decision_hash, :status, NULL, '[]'::jsonb,
               '{}'::jsonb, :created_at)
            """
        )
        connection.execute(evaluation_insert, evaluation_rows)
        connection.execute(
            text(
                """
                INSERT INTO advisor_reports
                  (id, signal_session, as_of, strategy_id, strategy_version,
                   model, reasoning_effort, prompt_version, source_set_hash,
                   report_hash, response_id, report, input_tokens, output_tokens,
                   created_at)
                VALUES
                  (:id, :signal_session, :as_of, 'signal_starvation_test', '1.0.0',
                   'test-model', 'medium', 'starvation-report-v1', :source_hash,
                   :report_hash, :response_id, CAST(:report AS jsonb),
                   1, 1, :created_at)
                """
            ),
            {
                "id": report_id,
                "signal_session": signal_sessions[4],
                "as_of": datetime(2099, 1, 5, 22, tzinfo=UTC),
                "source_hash": "b" * 64,
                "report_hash": "c" * 64,
                "response_id": f"starvation-report-{report_id}",
                "report": json.dumps({"sample_sufficient_for_strategy_change": False}),
                "created_at": recorded_at,
            },
        )
        assert repository.next_input(prompt_version="starvation-test-v2") is None

        missing_session, missing_symbol = missing_key
        connection.execute(
            evaluation_insert,
            {
                "id": uuid.uuid4(),
                "instrument_id": instrument_ids[missing_symbol],
                "strategy_version_id": strategy_version_id,
                "signal_session": missing_session,
                "status": "CAPACITY_SKIPPED" if normal_activity else "REJECTED",
                "decision_hash": hashlib.sha256(
                    f"evaluation:{missing_session}:{missing_symbol}".encode()
                ).hexdigest(),
                "created_at": datetime.combine(missing_session, datetime.min.time(), tzinfo=UTC)
                + timedelta(hours=21),
            },
        )
        from swing_trading_assistant.learning_health import collect_research_budget

        evidence_cutoff = datetime(2099, 1, 11, 22, tzinfo=UTC)
        extra_day = evidence_cutoff.date()
        for broken_symbol in (symbols[0], "MISSING_MEMBER"):
            mismatch = connection.begin_nested()
            malformed = {**member_snapshot, "dynamic_members": [
                *member_snapshot["dynamic_members"][:-1], {"symbol": broken_symbol}]}
            connection.execute(text("""
                INSERT INTO market_sessions
                  (session_date,open_at,close_at,source,calendar_version,ingested_at)
                VALUES (:day,:open,:close,'test','test',:at)
            """), {"day":extra_day,"open":evidence_cutoff-timedelta(hours=8),
                    "close":evidence_cutoff-timedelta(hours=1),"at":evidence_cutoff})
            connection.execute(evaluation_insert, [dict(
                id=uuid.uuid4(), instrument_id=instrument_ids[symbol],
                strategy_version_id=strategy_version_id, status="CAPACITY_SKIPPED",
                signal_session=extra_day,decision_hash=hashlib.sha256(symbol.encode()).hexdigest(),
                created_at=evidence_cutoff-timedelta(minutes=2),
            ) for symbol in symbols])
            connection.execute(text("""
                INSERT INTO paper_universe_releases
                  (id,policy_version,signal_session,base_universe_version,target_size,
                   core_count,dynamic_count,decision_hash,selection_snapshot,
                   paper_authority,live_authority,complete,created_at)
                VALUES (:id,'paper-research-dynamic-100-v1',:day,'mismatch-test',100,
                  50,50,:hash,CAST(:snapshot AS jsonb),true,false,true,:at)
            """), {"id":uuid.uuid4(), "day":extra_day,
                    "hash":hashlib.sha256(broken_symbol.encode()).hexdigest(),
                    "snapshot":json.dumps(malformed), "at":evidence_cutoff-timedelta(minutes=1)})
            with factory() as budget_session:
                budget = collect_research_budget(
                    budget_session, strategy_id="signal_starvation_test", strategy_version="1.0.0",
                    signal_session=extra_day, as_of=evidence_cutoff,
                )
            assert budget["complete_recent_sessions"] == 4
            mismatch.rollback()
        early_source = repository.next_input(prompt_version="starvation-test-v2")
        assert early_source is not None
        early_gate = early_source.evidence["deterministic_sample_gate"]
        assert isinstance(early_gate, dict)
        if normal_activity:
            import httpx

            from swing_trading_assistant.config import Settings
            from swing_trading_assistant.strategy.governance import (
                build_hypothesis_runtime,
                run_hypothesis_cycle,
            )
            from swing_trading_assistant.strategy.hypothesis import (
                HYPOTHESIS_FAMILY,
                OpenAIHypothesisClient,
            )

            assert early_gate["mode"] == "BOUNDED_RESEARCH_REPLAY"
            assert early_gate["elapsed_sample_sufficient"] is False
            assert early_gate["proposal_only"] is True
            parameters = DEFAULT_PARAMETERS.as_json_value()
            parameters["pullback_depth_max"] = "0.12"
            proposal = {
                "schema_version": "1.0", "family": HYPOTHESIS_FAMILY,
                "base_strategy_id": early_source.base_strategy_id,
                "base_strategy_version": early_source.base_strategy_version,
                "base_parameter_hash": early_source.base_parameter_hash,
                "thesis": "Test a bounded wider pullback window.",
                "evidence_references": ["deterministic_sample_gate"],
                "changes": [{"field": "pullback_depth_max", "from_value": "0.10",
                             "to_value": "0.12", "rationale": "Replay rejected setups."}],
                "parameters": parameters,
                "expected_effect": "Compare opportunity frequency without execution.",
                "falsification_criteria": ["No improvement in walk-forward average R."],
                "known_risks": ["Additional weak trends."],
            }
            calls: list[object] = []

            def response(request: httpx.Request) -> httpx.Response:
                # Durable reservation must exist before any model request.
                assert connection.execute(text("""
                    SELECT count(*) FROM audit_events
                    WHERE action = 'STRATEGY_RESEARCH_ATTEMPT_RESERVED'
                      AND event_data->>'strategy_id' = 'signal_starvation_test'
                """)).scalar_one() == 1
                if request.url.path.endswith("/input_tokens"):
                    return httpx.Response(200, json={
                        "object": "response.input_tokens", "input_tokens": 100,
                    })
                assert connection.execute(text("""
                    SELECT count(*) FROM audit_events
                    WHERE action='MODEL_GENERATION_RESERVED'
                      AND event_data->>'purpose'='hypothesis'
                """)).scalar_one() == 1
                payload = json.loads(request.content)
                assert payload["tools"] == []
                calls.append(payload)
                return httpx.Response(200, json={
                    "id": "resp_normal_activity", "model": "gpt-5.6-sol",
                    "status": "completed", "output_text": json.dumps(proposal),
                    "usage": {"input_tokens": 100, "output_tokens": 100},
                })

            settings = Settings(
                database_url=os.environ["DATABASE_URL"], openai_api_key="test-only",
                strategy_hypothesis_enabled=True,
            )
            built_repository, built_client = build_hypothesis_runtime(settings)
            try:
                assert isinstance(built_repository, PostgresHypothesisRepository)
                assert isinstance(built_client, OpenAIHypothesisClient)
                with built_repository._factory() as smoke_session:
                    assert smoke_session.execute(text("SELECT 1")).scalar_one() == 1
            finally:
                built_client.close()
            # Keep the actual default factory, durable PG budget and accounting;
            # replace only the test database binding and external HTTP transport.
            monkeypatch.setattr(
                "swing_trading_assistant.strategy.governance.build_session_factory",
                lambda _settings: factory,
            )
            repository, client = build_hypothesis_runtime(settings)
            client._client.close()
            client._client = httpx.Client(transport=httpx.MockTransport(response))
            try:
                result = run_hypothesis_cycle(
                    settings=settings, repository=repository, client=client, now=recorded_at
                )
                assert result.hypothesis_created, result
                assert result.status == "COMPLETE"
                repeated = run_hypothesis_cycle(
                    settings=settings, repository=repository, client=client, now=recorded_at
                )
                assert not repeated.hypothesis_created
                assert len(calls) == 1
                row = connection.execute(text("""
                    SELECT complete, executable, hypothesis FROM strategy_hypotheses
                    WHERE source_report_id = :id
                """), {"id": report_id}).one()
                assert row.complete is True
                assert row.executable is False
                event = connection.execute(text("""
                    SELECT event_data FROM audit_events
                    WHERE action = 'STRATEGY_HYPOTHESIS_STORED'
                      AND event_data->>'base_strategy_id' = 'signal_starvation_test'
                """)).scalar_one()
                assert event["evidence_mode"] == "BOUNDED_RESEARCH_REPLAY"
            finally:
                client.close()
            return
        assert early_gate["mode"] == "EARLY_DIAGNOSTIC_REPLAY"
        early_assessment = early_gate["early_diagnostic_assessment"]
        assert isinstance(early_assessment, dict)
        assert early_assessment["status"] == "READY"
        assert early_assessment["promotable"] is False
        assert early_assessment["window"] == {
            "closed_market_sessions": 5,
            "fully_evaluated_sessions": 5,
            "latest_session_matches_report": True,
            "candidate_evaluations": 0,
            "quarantined_evaluations": 0,
            "published_plans": 0,
        }
        retried_early_source = repository.next_input(prompt_version="starvation-test-v2")
        assert retried_early_source is not None
        assert (
            retried_early_source.evidence["deterministic_sample_gate"]["mode"]  # type: ignore[index]
            == "EARLY_DIAGNOSTIC_REPLAY"
        )
        diagnostic = (
            connection.execute(
                text(
                    """
                SELECT id, event_data FROM audit_events
                WHERE action = 'EARLY_DIAGNOSTIC_REPLAY'
                  AND entity_id = :report_id
                """
                ),
                {"report_id": report_id},
            )
            .mappings()
            .one()
        )
        assert diagnostic["event_data"]["promotable"] is False
        assert (
            PostgresNotificationRepository(factory).enqueue_strategy_diagnostics(
                recipient_hash="f" * 64,
                not_before=datetime(2099, 1, 1, tzinfo=UTC),
                now=recorded_at,
            )
            == 0
        )  # DIGEST by default (owner decision 3)
        notifications = PostgresNotificationRepository(
            factory, policy=NotificationPolicy.all_immediate()
        )
        assert (
            notifications.enqueue_strategy_diagnostics(
                recipient_hash="f" * 64,
                not_before=datetime(2099, 1, 1, tzinfo=UTC),
                now=recorded_at,
            )
            == 1
        )
        assert (
            notifications.enqueue_strategy_diagnostics(
                recipient_hash="f" * 64,
                not_before=datetime(2099, 1, 1, tzinfo=UTC),
                now=recorded_at,
            )
            == 0
        )
        diagnostic_email = (
            connection.execute(
                text(
                    """
                SELECT subject, body FROM notification_outbox
                WHERE source_type = 'PAPER_STRATEGY_DIAGNOSTIC'
                  AND source_id = :source_id
                """
                ),
                {"source_id": diagnostic["id"]},
            )
            .mappings()
            .one()
        )
        assert "Early strategy diagnostic" in diagnostic_email["subject"]
        assert "Promotion authority: DISABLED" in diagnostic_email["body"]

        connection.execute(
            text(
                """
                INSERT INTO audit_events
                  (id, actor, action, entity_type, entity_id, event_data,
                   occurred_at, idempotency_key)
                VALUES
                  (:id, 'system:openai-hypothesis',
                   'STRATEGY_HYPOTHESIS_STORED', 'strategy_hypothesis',
                   :entity_id, CAST(:event_data AS jsonb), :occurred_at,
                   :idempotency_key)
                """
            ),
            {
                "id": uuid.uuid4(),
                "entity_id": uuid.uuid4(),
                "event_data": json.dumps(
                    {
                        "evidence_mode": "EARLY_DIAGNOSTIC_REPLAY",
                        "base_strategy_id": "signal_starvation_test",
                        "base_strategy_version": "1.0.0",
                        "base_parameter_hash": DEFAULT_PARAMETERS.parameter_hash,
                    }
                ),
                "occurred_at": datetime(2099, 1, 5, 22, tzinfo=UTC),
                "idempotency_key": f"early-terminal:{report_id}",
            },
        )
        for index in range(5, 9):
            rolling_report_id = uuid.uuid4()
            connection.execute(
                text(
                    """
                    INSERT INTO advisor_reports
                      (id, signal_session, as_of, strategy_id, strategy_version,
                       model, reasoning_effort, prompt_version, source_set_hash,
                       report_hash, response_id, report, input_tokens,
                       output_tokens, created_at)
                    VALUES
                      (:id, :signal_session, :as_of, 'signal_starvation_test',
                       '1.0.0', 'test-model', 'medium', 'starvation-report-v1',
                       :source_hash, :report_hash, :response_id,
                       CAST(:report AS jsonb), 1, 1, :created_at)
                    """
                ),
                {
                    "id": rolling_report_id,
                    "signal_session": signal_sessions[index],
                    "as_of": datetime.combine(
                        signal_sessions[index], datetime.min.time(), tzinfo=UTC
                    )
                    + timedelta(hours=22),
                    "source_hash": hashlib.sha256(f"rolling-source:{index}".encode()).hexdigest(),
                    "report_hash": hashlib.sha256(f"rolling-report:{index}".encode()).hexdigest(),
                    "response_id": f"starvation-report-{rolling_report_id}",
                    "report": json.dumps({"sample_sufficient_for_strategy_change": False}),
                    "created_at": recorded_at + timedelta(microseconds=index),
                },
            )
            assert repository.next_input(prompt_version="starvation-test-v2") is None

        connection.execute(
            text(
                """
                INSERT INTO advisor_reports
                  (id, signal_session, as_of, strategy_id, strategy_version,
                   model, reasoning_effort, prompt_version, source_set_hash,
                   report_hash, response_id, report, input_tokens, output_tokens,
                   created_at)
                VALUES
                  (:id, :signal_session, :as_of, 'signal_starvation_test', '1.0.0',
                   'test-model', 'medium', 'starvation-report-v1', :source_hash,
                   :report_hash, :response_id, CAST(:report AS jsonb),
                   1, 1, :created_at)
                """
            ),
            {
                "id": day_ten_report_id,
                "signal_session": signal_sessions[-1],
                "as_of": recorded_at,
                "source_hash": "d" * 64,
                "report_hash": "e" * 64,
                "response_id": f"starvation-report-{day_ten_report_id}",
                "report": json.dumps({"sample_sufficient_for_strategy_change": False}),
                "created_at": recorded_at,
            },
        )
        source = repository.next_input(prompt_version="starvation-test-v2")
        assert source is not None
        gate = source.evidence["deterministic_sample_gate"]
        assert isinstance(gate, dict)
        assert gate["mode"] == "SIGNAL_STARVATION_REPLAY"
        assessment = gate["starvation_assessment"]
        assert isinstance(assessment, dict)
        assert assessment["signal_starvation"]["status"] == "STARVED"  # type: ignore[index]
        assert assessment["execution_starvation"]["status"] == "NOT_ASSESSABLE"  # type: ignore[index]
        # A newer usable selection cannot inherit the old release's full-discovery
        # credit. The same 100 evaluated members do not fill an unavailable nomination.
        coverage_savepoint = connection.begin_nested()
        degraded_snapshot = {
            **member_snapshot,
            "policy_version": "paper-research-dynamic-100-v2",
            "selection_processing_complete": True,
            "nomination_coverage_complete": False,
            "unavailable_nominations": [{
                "nomination_id": str(uuid.uuid4()), "symbol": "MISSING",
                "reason": "PROFILE_UNAVAILABLE", "http_status": 404,
                "observed_at": recorded_at.isoformat(), "provider": "massive",
                "endpoint": "/v3/reference/tickers/MISSING",
                "assessment_version": "profile-history-v1",
            }],
        }
        connection.execute(text("""
            INSERT INTO paper_universe_releases
              (id, policy_version, signal_session, base_universe_version,
               target_size, core_count, dynamic_count, decision_hash,
               selection_snapshot, paper_authority, live_authority, complete,
               operational_usable, created_at)
            VALUES
              (:id, 'paper-research-dynamic-100-v2', :signal_session,
               'starvation-test-v1', 100, 50, 50, :decision_hash,
               CAST(:snapshot AS jsonb), true, false, false, true, :created_at)
        """), {
            "id": uuid.uuid4(), "signal_session": signal_sessions[-1],
            "decision_hash": hashlib.sha256(json.dumps(degraded_snapshot).encode()).hexdigest(),
            "snapshot": json.dumps(degraded_snapshot),
            "created_at": recorded_at - timedelta(microseconds=1),
        })
        assert repository.next_input(prompt_version="starvation-test-v2") is None
        coverage_savepoint.rollback()
        # Removing only the test savepoint restores the original immutable evidence.
        assert repository.next_input(prompt_version="starvation-test-v2") is not None
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
@pytest.mark.parametrize("wide", [False, True])
def test_strategy_trial_repository_replays_idempotently_and_append_only(wide: bool) -> None:
    # W-34: the same governor trial replays a legacy 100-name release and a
    # wide release whose pool is short (210 dynamic names, complete-release rule).
    policy = WIDE_PAPER_UNIVERSE_POLICY if wide else LEGACY_PAPER_UNIVERSE_POLICY
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection,
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    repository = PostgresTrialRepository(factory)
    now = datetime(2045, 1, 1, tzinfo=UTC)
    strategy_version_id = uuid.uuid4()
    report_id = uuid.uuid4()
    hypothesis_id = uuid.uuid4()
    challenger = DEFAULT_PARAMETERS.from_mapping(
        {**DEFAULT_PARAMETERS.as_json_value(), "pullback_depth_max": "0.12"}
    )
    try:
        connection.execute(
            text(
                """
                UPDATE universe_memberships SET review_status = 'INACTIVE'
                WHERE universe = 'CORE' AND review_status = 'ACTIVE'
                  AND effective_through IS NULL
                """
            )
        )
        core_symbols = (
            "QQQ",
            "XLK",
            "TRIAL1",
            *(f"CORE{index:03d}" for index in range(51)),
        )
        dynamic_candidates = tuple(
            EligibleDynamicCandidate(
                nomination_id=uuid.uuid4(),
                assessment_id=uuid.uuid4(),
                symbol=f"DYN{index:03d}",
                liquidity_rank=index,
            )
            for index in range(1, 211 if wide else 47)
        )
        release = build_paper_research_universe(
            policy=policy,
            signal_session=date(2045, 9, 10),
            base_universe_version="trial-core-v1",
            core_symbols=core_symbols,
            core_buckets=tuple(
                (
                    symbol,
                    "technology_etf"
                    if symbol == "XLK"
                    else "broad_growth_etf"
                    if symbol == "QQQ"
                    else "core_test",
                )
                for symbol in core_symbols
            ),
            dynamic_candidates=dynamic_candidates,
        )
        instrument_ids: dict[str, uuid.UUID] = {}
        bar_hashes: dict[str, list[str]] = {}
        for symbol in ("SPY", *release.symbols):
            instrument_id = connection.execute(
                text("SELECT id FROM instruments WHERE symbol = :symbol"),
                {"symbol": symbol},
            ).scalar_one_or_none()
            if instrument_id is None:
                instrument_id = uuid.uuid4()
                connection.execute(
                    text(
                        """
                        INSERT INTO instruments
                          (id, symbol, asset_type, exchange, currency, is_active,
                           created_at)
                        VALUES
                          (:id, :symbol, 'EQUITY_OR_ETF', 'US', 'USD', true,
                           :created_at)
                        """
                    ),
                    {"id": instrument_id, "symbol": symbol, "created_at": now},
                )
            instrument_ids[symbol] = instrument_id
            rows = []
            bar_hashes[symbol] = []
            for index in range(252):
                session_date = date(2045, 1, 2) + timedelta(days=index)
                close = Decimal("100") + Decimal(index) / Decimal("10")
                raw_hash = hashlib.sha256(f"{symbol}:{session_date}".encode()).hexdigest()
                bar_hashes[symbol].append(raw_hash)
                rows.append(
                    {
                        "id": uuid.uuid4(),
                        "instrument_id": instrument_id,
                        "session_date": session_date,
                        "open": close - Decimal("0.2"),
                        "high": close + Decimal("0.6"),
                        "low": close - Decimal("0.6"),
                        "close": close,
                        "provider_timestamp": datetime.combine(
                            session_date, datetime.min.time(), tzinfo=UTC
                        ),
                        "ingested_at": now,
                        "raw_content_hash": raw_hash,
                    }
                )
            connection.execute(
                text(
                    """
                    INSERT INTO daily_bars
                      (id, instrument_id, session_date, open, high, low, close,
                       volume, provider, adjustment_basis, provider_timestamp,
                       ingested_at, raw_content_hash, quality_status, is_complete)
                    VALUES
                      (:id, :instrument_id, :session_date, :open, :high, :low,
                       :close, 1000000, 'trial-test', 'split-adjusted',
                       :provider_timestamp, :ingested_at, :raw_content_hash,
                       'VALID', true)
                    """
                ),
                rows,
            )
        corrected_symbol = "TRIAL1"
        corrected_session = date(2045, 1, 2) + timedelta(days=251)
        corrected_hash = hashlib.sha256(
            f"corrected:{corrected_symbol}:{corrected_session}".encode()
        ).hexdigest()
        corrected_payload_id = uuid.uuid4()
        connection.execute(
            text(
                """
                INSERT INTO raw_provider_payloads
                  (id, provider, endpoint, content_hash, retrieved_at, payload)
                VALUES
                  (:id, 'trial-test', '/corrected-bar', :content_hash,
                   :retrieved_at, '{}'::jsonb)
                """
            ),
            {
                "id": corrected_payload_id,
                "content_hash": corrected_hash,
                "retrieved_at": now + timedelta(minutes=1),
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO daily_bar_revisions
                  (id, instrument_id, session_date, provider, adjustment_basis,
                   open, high, low, close, volume, provider_timestamp,
                   raw_content_hash, raw_payload_id, observed_at)
                VALUES
                  (:id, :instrument_id, :session_date, 'trial-test',
                   'split-adjusted', 199.8, 200.6, 199.4, 200, 2000000,
                   :provider_timestamp, :raw_content_hash, :raw_payload_id,
                   :observed_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "instrument_id": instrument_ids[corrected_symbol],
                "session_date": corrected_session,
                "provider_timestamp": datetime.combine(
                    corrected_session, datetime.min.time(), tzinfo=UTC
                ),
                "raw_content_hash": corrected_hash,
                "raw_payload_id": corrected_payload_id,
                "observed_at": now + timedelta(minutes=1),
            },
        )
        bar_hashes[corrected_symbol][-1] = corrected_hash
        connection.execute(
            text(
                """
                INSERT INTO strategy_versions
                  (id, strategy_id, version, parameter_hash, code_hash, status,
                   activated_at)
                VALUES
                  (:id, 'trial_test', '1.0.0', :parameter_hash, :code_hash,
                   'ACTIVE', :activated_at)
                """
            ),
            {
                "id": strategy_version_id,
                "parameter_hash": DEFAULT_PARAMETERS.parameter_hash,
                "code_hash": "d" * 64,
                "activated_at": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_parameter_sets
                  (id, strategy_version_id, source_hypothesis_id,
                   schema_version, family, parameter_hash, parameters,
                   created_at)
                VALUES
                  (:id, :strategy_version_id, NULL,
                   'trend-pullback-parameters-v1', 'trend_pullback_v1',
                   :parameter_hash, CAST(:parameters AS jsonb), :created_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "strategy_version_id": strategy_version_id,
                "parameter_hash": DEFAULT_PARAMETERS.parameter_hash,
                "parameters": json.dumps(DEFAULT_PARAMETERS.as_json_value()),
                "created_at": now,
            },
        )
        release_snapshot = (
            dict(release.selection_snapshot) if wide else paper_research_universe_snapshot(
                signal_session=release.signal_session,
                base_universe_version=release.base_universe_version,
                core_symbols=core_symbols,
                selected=release.dynamic_candidates,
            )
        )
        assert release.research_population_complete
        assert (release.core_count, release.dynamic_count) == ((54, 210) if wide else (54, 46))
        connection.execute(
            text(
                """
                INSERT INTO paper_universe_releases
                  (id, policy_version, signal_session, base_universe_version,
                   target_size, core_count, dynamic_count, decision_hash,
                   selection_snapshot, paper_authority, live_authority,
                   complete, created_at)
                VALUES
                  (:id, :policy_version, :signal_session, :base_universe_version,
                   :target_size, :core_count, :dynamic_count, :decision_hash,
                   CAST(:snapshot AS jsonb), true, false, true, :created_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "target_size": release.target_size,
                "core_count": release.core_count,
                "dynamic_count": release.dynamic_count,
                "policy_version": release.policy_version,
                "signal_session": release.signal_session,
                "base_universe_version": release.base_universe_version,
                "decision_hash": release.decision_hash,
                "snapshot": json.dumps(release_snapshot),
                "created_at": now,
            },
        )
        universe_version = f"{release.policy_version}:{release.decision_hash[:12]}"
        buckets = dict(release.buckets)
        evaluation_rows = []
        for symbol in release.symbols:
            lineage = bar_hashes[symbol]
            snapshot = {
                "schema_version": "1.0",
                "strategy_id": "trial_test",
                "strategy_version": "1.0.0",
                "parameter_hash": DEFAULT_PARAMETERS.parameter_hash,
                "code_hash": "d" * 64,
                "status": "REJECTED",
                "effective_regime": "GREEN",
                "research_gate": "NOT_REQUIRED_RESEARCH_DISABLED",
                "bar_content_hashes": lineage,
                "features": {
                    "universe": {
                        "version": universe_version,
                        "bucket": buckets[symbol],
                    }
                },
                "candidate": None,
                "rejection_reasons": ["NO_QUALIFYING_PIVOT"],
            }
            input_hash = hashlib.sha256(
                json.dumps(
                    {
                        "bar_content_hashes": lineage,
                        "effective_regime": "GREEN",
                        "strategy_id": "trial_test",
                        "strategy_version": "1.0.0",
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            decision_hash = hashlib.sha256(
                json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            evaluation_rows.append(
                {
                    "id": uuid.uuid4(),
                    "instrument_id": instrument_ids[symbol],
                    "strategy_version_id": strategy_version_id,
                    "signal_session": release.signal_session,
                    "input_hash": input_hash,
                    "decision_hash": decision_hash,
                    "snapshot": json.dumps(snapshot),
                    # Bound correction was observed one minute after now.
                    "created_at": now + timedelta(minutes=2),
                }
            )
        connection.execute(
            text(
                """
                INSERT INTO strategy_evaluations
                  (id, instrument_id, strategy_version_id, signal_session,
                   input_hash, decision_hash, status, selected_pivot_session,
                   rejection_reasons, decision_snapshot, created_at)
                VALUES
                  (:id, :instrument_id, :strategy_version_id, :signal_session,
                   :input_hash, :decision_hash, 'REJECTED', NULL,
                   '["NO_QUALIFYING_PIVOT"]'::jsonb,
                   CAST(:snapshot AS jsonb), :created_at)
                """
            ),
            evaluation_rows,
        )
        connection.execute(
            text(
                """
                INSERT INTO paper_strategy_activation_events
                  (id, strategy_version_id, prior_strategy_version_id, trial_id,
                   action, reason_codes, idempotency_key, paper_authority,
                   live_authority, occurred_at)
                VALUES
                  (:id, :strategy_version_id, NULL, NULL, 'BASELINE', '[]'::jsonb,
                   :idempotency_key, true, false, :occurred_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "strategy_version_id": strategy_version_id,
                "idempotency_key": f"trial-baseline:{strategy_version_id}",
                "occurred_at": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO advisor_reports
                  (id, signal_session, as_of, strategy_id, strategy_version,
                   model, reasoning_effort, prompt_version, source_set_hash,
                   report_hash, response_id, report, input_tokens, output_tokens,
                   created_at)
                VALUES
                  (:id, '2045-09-10', :as_of, 'trial_test', '1.0.0',
                   'test-model', 'medium', 'trial-source-v1', :source_set_hash,
                   :report_hash, :response_id, '{}'::jsonb, 1, 1, :created_at)
                """
            ),
            {
                "id": report_id,
                "as_of": now,
                "source_set_hash": "e" * 64,
                "report_hash": "f" * 64,
                "response_id": f"response-{report_id}",
                "created_at": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_hypotheses
                  (id, source_report_id, schema_version, family,
                   base_strategy_id, base_strategy_version,
                   base_parameter_hash, model, reasoning_effort,
                   prompt_version, source_set_hash, hypothesis_hash,
                   response_id, hypothesis, input_tokens, output_tokens,
                   complete, executable, created_at)
                VALUES
                  (:id, :source_report_id, '1.0', 'trend_pullback_v1',
                   'trial_test', '1.0.0', :base_parameter_hash, 'test-model',
                   'medium', 'trial-hypothesis-v1', :source_set_hash,
                   :hypothesis_hash, :response_id, CAST(:hypothesis AS jsonb),
                   1, 1, true, false, :created_at)
                """
            ),
            {
                "id": hypothesis_id,
                "source_report_id": report_id,
                "base_parameter_hash": DEFAULT_PARAMETERS.parameter_hash,
                "source_set_hash": "1" * 64,
                "hypothesis_hash": "2" * 64,
                "response_id": f"hypothesis-{hypothesis_id}",
                "hypothesis": json.dumps({"parameters": challenger.as_json_value()}),
                "created_at": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO audit_events
                  (id, actor, action, entity_type, entity_id, event_data,
                   occurred_at, idempotency_key)
                VALUES
                  (:id, 'system:openai-hypothesis',
                   'STRATEGY_HYPOTHESIS_STORED', 'strategy_hypothesis',
                   :entity_id, CAST(:event_data AS jsonb), :occurred_at,
                   :idempotency_key)
                """
            ),
            {
                "id": uuid.uuid4(),
                "entity_id": hypothesis_id,
                "event_data": json.dumps(
                    {
                        "evidence_mode": "BOUNDED_RESEARCH_REPLAY",
                        "deterministic_gate_hash": "4" * 64,
                        "executable": False,
                    }
                ),
                "occurred_at": now,
                "idempotency_key": f"trial-hypothesis-audit:{hypothesis_id}",
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_trials
                  (id, hypothesis_id, evaluator_version, data_cutoff,
                   source_set_hash, trial_hash, status, reason_codes, metrics,
                   promotable, complete, created_at)
                VALUES
                  (:id, :hypothesis_id, :evaluator_version, '2045-01-01',
                   :source_set_hash, :trial_hash, 'QUALIFIED', '[]'::jsonb,
                   '{}'::jsonb, true, true, :created_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "hypothesis_id": hypothesis_id,
                "evaluator_version": REPLAY_EVALUATOR_VERSION,
                "source_set_hash": "5" * 64,
                "trial_hash": "6" * 64,
                "created_at": now - timedelta(days=1),
            },
        )

        # 2026-11-26 incident shape: a later complete core-only release (zero
        # dynamic members) is not research replay evidence. Trials skip it and
        # keep replaying the latest full-population release, not fail closed.
        core_only = build_paper_research_universe(
            policy=policy,
            signal_session=date(2045, 9, 11),
            base_universe_version="trial-core-v1",
            core_symbols=core_symbols,
            core_buckets=tuple((symbol, dict(release.buckets)[symbol])
                               for symbol in core_symbols),
            dynamic_candidates=(),
        )
        core_only_snapshot = (
            dict(core_only.selection_snapshot) if wide else paper_research_universe_snapshot(
                signal_session=core_only.signal_session,
                base_universe_version=core_only.base_universe_version,
                core_symbols=core_symbols,
                selected=(),
            )
        )
        assert not core_only.research_population_complete
        connection.execute(
            text(
                """
                INSERT INTO paper_universe_releases
                  (id, policy_version, signal_session, base_universe_version,
                   target_size, core_count, dynamic_count, decision_hash,
                   selection_snapshot, paper_authority, live_authority,
                   complete, created_at)
                VALUES
                  (:id, :policy_version, :signal_session, :base_universe_version,
                   :target_size, 54, 0, :decision_hash, CAST(:snapshot AS jsonb),
                   true, false, true, :created_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "target_size": core_only.target_size,
                "policy_version": core_only.policy_version,
                "signal_session": core_only.signal_session,
                "base_universe_version": core_only.base_universe_version,
                "decision_hash": core_only.decision_hash,
                "snapshot": json.dumps(core_only_snapshot),
                "created_at": now,
            },
        )
        source = repository.next_input(evaluator_version=EVALUATOR_VERSION)
        assert source is not None
        assert set(source.bars_by_symbol) == {"SPY", *release.symbols}
        assert source.symbol_buckets == dict(release.buckets)
        assert {"QQQ", "XLK"}.issubset(source.symbol_buckets)
        assert source.bars_by_symbol[corrected_symbol][-1].close == Decimal("200")
        assert source.evidence_mode == "BOUNDED_RESEARCH_REPLAY"
        recovery_savepoint = connection.begin_nested()
        for attempt in range(3):
            repository.record_evaluation_failure(
                source=source, reason_code="STRATEGY_TRIAL_VALUEERROR", occurred_at=now
            )
            candidate = repository.next_input(evaluator_version=EVALUATOR_VERSION)
            assert (candidate is not None) == (attempt < 2)
        assert repository.wait_reasons == (
            "TRIAL_EVALUATION_BUDGET_EXHAUSTED",
            "WAIT_FOR_NEW_REPLAY_SOURCE_OR_EVALUATOR_VERSION",
        )
        from swing_trading_assistant.config import Settings
        from swing_trading_assistant.strategy.trials import run_trial_cycle
        waiting = run_trial_cycle(settings=Settings.from_env({"STRATEGY_TRIAL_ENABLED":"true"}),
                                  repository=repository, now=now)
        assert waiting.reason_codes == repository.wait_reasons
        # Roll back only synthetic failures, restoring the immutable source for replay.
        recovery_savepoint.rollback()
        assert repository.next_input(evaluator_version=EVALUATOR_VERSION) is not None
        trial = evaluate_challenger(
            bars_by_symbol=source.bars_by_symbol,
            symbol_buckets=source.symbol_buckets,
            base_parameters=source.base_parameters,
            challenger_parameters=source.challenger_parameters,
            source_set_hash=source.source_set_hash,
            base_parameter_hash=source.base_parameter_hash,
        )
        governed_trial = _govern_replay_verdict(source, trial)
        assert "BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE" in governed_trial.reason_codes
        assert repository.persist(source=source, trial=governed_trial, created_at=now)
        assert not repository.persist(source=source, trial=governed_trial, created_at=now)
        duplicate_hypothesis_id = uuid.uuid4()
        connection.execute(
            text(
                """
                INSERT INTO strategy_hypotheses
                  (id, source_report_id, schema_version, family,
                   base_strategy_id, base_strategy_version,
                   base_parameter_hash, model, reasoning_effort,
                   prompt_version, source_set_hash, hypothesis_hash,
                   response_id, hypothesis, input_tokens, output_tokens,
                   complete, executable, created_at)
                VALUES
                  (:id, :source_report_id, '1.0', 'trend_pullback_v1',
                   'trial_test', '1.0.0', :base_parameter_hash, 'test-model',
                   'medium', 'trial-hypothesis-duplicate-v1', :source_set_hash,
                   :hypothesis_hash, :response_id, CAST(:hypothesis AS jsonb),
                   1, 1, true, false, :created_at)
                """
            ),
            {
                "id": duplicate_hypothesis_id,
                "source_report_id": report_id,
                "base_parameter_hash": DEFAULT_PARAMETERS.parameter_hash,
                "source_set_hash": "3" * 64,
                "hypothesis_hash": "4" * 64,
                "response_id": f"hypothesis-{duplicate_hypothesis_id}",
                "hypothesis": json.dumps({"parameters": challenger.as_json_value()}),
                "created_at": now + timedelta(minutes=1),
            },
        )
        # The deterministic verdict belongs to the exact parameter identity at
        # this base/evaluator/cutoff, so duplicate prose cannot enqueue replay.
        assert repository.next_input(evaluator_version=EVALUATOR_VERSION) is None
        next_session = date(2045, 1, 2) + timedelta(days=252)
        connection.execute(
            text(
                """
                INSERT INTO daily_bars
                  (id, instrument_id, session_date, open, high, low, close,
                   volume, provider, adjustment_basis, provider_timestamp,
                   ingested_at, raw_content_hash, quality_status, is_complete)
                VALUES
                  (:id, :instrument_id, :session_date, 124.8, 125.6, 124.4, 125,
                   1000000, 'trial-test', 'split-adjusted', :provider_timestamp,
                   :ingested_at, :raw_content_hash, 'VALID', true)
                """
            ),
            [
                {
                    "id": uuid.uuid4(),
                    "instrument_id": instrument_id,
                    "session_date": next_session,
                    "provider_timestamp": datetime.combine(
                        next_session, datetime.min.time(), tzinfo=UTC
                    ),
                    "ingested_at": now + timedelta(days=1),
                    "raw_content_hash": hashlib.sha256(
                        f"{symbol}:{next_session}".encode()
                    ).hexdigest(),
                }
                for symbol, instrument_id in instrument_ids.items()
            ],
        )
        # A stray newer bar must not silently mutate a frozen replay universe;
        # the next trial waits for a complete release plus same-session
        # immutable evaluations for all 100 members.
        assert repository.next_input(evaluator_version=EVALUATOR_VERSION) is None
        stored = connection.execute(
            text(
                """
                SELECT status, promotable, complete,
                       jsonb_array_length(reason_codes)
                FROM strategy_trials WHERE hypothesis_id = :hypothesis_id
                ORDER BY data_cutoff DESC LIMIT 1
                """
            ),
            {"hypothesis_id": hypothesis_id},
        ).one()
        assert stored[0] == "INCOMPLETE"
        assert stored[1:3] == (False, True)
        assert stored[3] > 0

        with pytest.raises(DBAPIError):
            connection.execute(
                text(
                    "UPDATE strategy_trials SET promotable = true "
                    "WHERE hypothesis_id = :hypothesis_id"
                ),
                {"hypothesis_id": hypothesis_id},
            )
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_ps_037_empty_exit_recovery_query_is_typed_for_postgresql() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    factory = sessionmaker(engine, class_=Session, expire_on_commit=False)
    try:
        recovered = PostgresPaperExitJournal(factory).list_recoverable_exits()
    finally:
        engine.dispose()

    assert isinstance(recovered, tuple)


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_ps_038_ps_043_daily_bar_revisions_are_append_only_and_replayable() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection,
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    repository = PostgresChampionRepository(factory)
    session_date = date(2040, 1, 3)
    provider_timestamp = datetime(2040, 1, 3, 5, tzinfo=UTC)
    recorded_at = datetime(2040, 1, 4, 1, tzinfo=UTC)
    market_session = MarketSession(
        session_date=session_date,
        open_at=datetime(2040, 1, 3, 14, 30, tzinfo=UTC),
        close_at=datetime(2040, 1, 3, 21, tzinfo=UTC),
    )

    def normalized(volume: str, raw_hash: str) -> NormalizedDailyBar:
        return NormalizedDailyBar(
            bar=DailyBar(
                session=session_date,
                open=Decimal("100"),
                high=Decimal("102"),
                low=Decimal("99"),
                close=Decimal("101"),
                volume=Decimal(volume),
            ),
            provider_timestamp=provider_timestamp,
            ingested_at=recorded_at,
            raw_content_hash=raw_hash,
        )

    try:
        assert repository.persist_sensor_data(
            symbol="PS038",
            sessions=(market_session,),
            bars=(normalized("1000.123456", "a" * 64),),
            provider_response=MassiveDailyBarsResponse(
                symbol="PS038",
                status="OK",
                results=(),
                raw_payload={"version": 1},
            ),
            recorded_at=recorded_at,
        )
        # PostgreSQL's declared NUMERIC scale may round a provider fact. An
        # identical raw hash must compare against the canonical stored scale,
        # not quarantine a healthy replay forever.
        assert repository.persist_sensor_data(
            symbol="PS038",
            sessions=(market_session,),
            bars=(normalized("1000.123456", "a" * 64),),
            provider_response=MassiveDailyBarsResponse(
                symbol="PS038",
                status="OK",
                results=(),
                raw_payload={"version": 1},
            ),
            recorded_at=recorded_at,
        )
        assert repository.persist_sensor_data(
            symbol="PS038",
            sessions=(market_session,),
            bars=(normalized("1001", "b" * 64),),
            provider_response=MassiveDailyBarsResponse(
                symbol="PS038",
                status="OK",
                results=(),
                raw_payload={"version": 2},
            ),
            recorded_at=recorded_at,
        )
        base_volume = connection.execute(
            text(
                """
                SELECT bar.volume
                FROM daily_bars AS bar
                JOIN instruments AS instrument ON instrument.id = bar.instrument_id
                WHERE instrument.symbol = 'PS038' AND bar.session_date = :session_date
                """
            ),
            {"session_date": session_date},
        ).scalar_one()
        revisions = connection.execute(
            text(
                """
                SELECT revision.volume, revision.raw_content_hash
                FROM daily_bar_revisions AS revision
                JOIN instruments AS instrument
                  ON instrument.id = revision.instrument_id
                WHERE instrument.symbol = 'PS038'
                  AND revision.session_date = :session_date
                """
            ),
            {"session_date": session_date},
        ).one()
        assert base_volume == Decimal("1000.1235")
        assert revisions == (Decimal("1001"), "b" * 64)

        with pytest.raises(DBAPIError):
            connection.execute(
                text(
                    """
                    UPDATE daily_bar_revisions SET volume = 1002
                    WHERE instrument_id = (
                      SELECT id FROM instruments WHERE symbol = 'PS038'
                    )
                    """
                )
            )
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_ps_051_universe_discovery_is_idempotent_immutable_and_non_executable() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection,
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    repository = PostgresChampionRepository(factory)
    signal_session = date(2044, 1, 4)
    recorded_at = datetime(2044, 1, 5, 1, tzinfo=UTC)
    updated = int(datetime(2044, 1, 4, 20, tzinfo=UTC).timestamp() * 1_000_000_000)
    rows = tuple(
        {
            "ticker": f"U{index:04d}",
            "updated": updated,
            "day": {"c": 100, "v": 1_000_000 + index},
        }
        for index in range(1000)
    )
    response = MassiveFullMarketSnapshotResponse(
        status="OK",
        results=rows,
        raw_payload={"status": "OK", "count": len(rows), "tickers": list(rows)},
    )
    summary = nominate_from_full_market_snapshot(
        response,
        signal_session=signal_session,
        core_symbols=(),
    )
    try:
        assert summary.executable is False
        # A run with no nominations can never be persisted as complete.
        empty = replace(summary, signal_session=signal_session - timedelta(days=1),
                        nominations=(), eligible_before_limit=0)
        with pytest.raises(ValueError, match="without nominations"):
            repository.persist_discovery(
                summary=empty, provider_response=response, recorded_at=recorded_at,
            )
        assert not repository.has_processed_discovery(
            signal_session=empty.signal_session, discovery_version=DISCOVERY_VERSION,
        )
        assert repository.persist_discovery(
            summary=summary,
            provider_response=response,
            recorded_at=recorded_at,
        )
        assert repository.persist_discovery(
            summary=summary,
            provider_response=response,
            recorded_at=recorded_at,
        )
        assert repository.has_processed_discovery(
            signal_session=signal_session,
            discovery_version=DISCOVERY_VERSION,
        )
        run_count, nomination_count, executable_audit = connection.execute(
            text(
                """
                SELECT
                  (SELECT count(*) FROM universe_discovery_runs
                   WHERE signal_session = :signal_session),
                  (SELECT count(*) FROM universe_nominations AS nomination
                   JOIN universe_discovery_runs AS run
                     ON run.id = nomination.discovery_run_id
                   WHERE run.signal_session = :signal_session),
                  (SELECT event_data->>'executable' FROM audit_events
                   WHERE action = 'UNIVERSE_DISCOVERY_COMPLETED'
                     AND event_data->>'source_count' = '1000'
                   ORDER BY occurred_at DESC LIMIT 1)
                """
            ),
            {"signal_session": signal_session},
        ).one()
        assert (run_count, nomination_count, executable_audit) == (1, 100, "false")

        with pytest.raises(DBAPIError):
            connection.execute(
                text(
                    """
                    UPDATE universe_nominations SET status = 'MUTATED'
                    WHERE discovery_run_id = (
                      SELECT id FROM universe_discovery_runs
                      WHERE signal_session = :signal_session
                    )
                    """
                ),
                {"signal_session": signal_session},
            )
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_ps_052_universe_enrichment_is_idempotent_immutable_and_non_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Synthetic 2045 sessions lie after the W-34 switch; this test covers the 100-name policy.
    import swing_trading_assistant.paper_universe as paper_universe
    import swing_trading_assistant.portfolio_policy as portfolio_policy

    monkeypatch.setattr(paper_universe, "WIDE_UNIVERSE_EFFECTIVE_SESSION", date(2099, 1, 1))
    monkeypatch.setattr(portfolio_policy, "SIZING_V4_EFFECTIVE_SESSION", date(2099, 1, 1))
    monkeypatch.setattr(portfolio_policy, "SIZING_V5_EFFECTIVE_SESSION", date(2099, 1, 1))
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection,
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    repository = PostgresChampionRepository(factory)
    first = date(2045, 1, 2)
    sessions = tuple(
        MarketSession(
            session_date=first + timedelta(days=index),
            open_at=datetime.combine(
                first + timedelta(days=index), datetime.min.time(), tzinfo=UTC
            ).replace(hour=14, minute=30),
            close_at=datetime.combine(
                first + timedelta(days=index), datetime.min.time(), tzinfo=UTC
            ).replace(hour=21),
        )
        for index in range(252)
    )
    signal_session = sessions[-1].session_date
    recorded_at = sessions[-1].close_at + timedelta(hours=1)
    updated = int(
        datetime.combine(signal_session, datetime.min.time(), tzinfo=UTC)
        .replace(hour=20)
        .timestamp()
        * 1_000_000_000
    )
    discovery_rows = tuple(
        {
            "ticker": f"E{index:04d}",
            "updated": updated,
            "day": {"c": 100, "v": 1_000_000 + index},
        }
        for index in range(1000)
    )
    discovery_response = MassiveFullMarketSnapshotResponse(
        status="OK",
        results=discovery_rows,
        raw_payload={
            "status": "OK",
            "count": len(discovery_rows),
            "tickers": list(discovery_rows),
        },
    )
    summary = nominate_from_full_market_snapshot(
        discovery_response,
        signal_session=signal_session,
        core_symbols=(),
    )
    try:
        assert repository.persist_discovery(
            summary=summary,
            provider_response=discovery_response,
            recorded_at=recorded_at,
        )
        pending = repository.pending_universe_enrichments(
            signal_session=signal_session,
            discovery_version=DISCOVERY_VERSION,
            assessment_version=ASSESSMENT_VERSION,
            limit=1,
        )
        assert len(pending) == 1
        work = pending[0]
        profile_result = {
            "ticker": work.symbol,
            "type": "CS",
            "active": True,
            "market": "stocks",
            "locale": "us",
            "currency_name": "USD",
        }
        profile = MassiveTickerReferenceResponse(
            symbol=work.symbol,
            status="OK",
            result=profile_result,
            raw_payload={"status": "OK", "results": profile_result},
        )
        bar_rows = tuple(
            {
                "t": int(
                    datetime.combine(
                        market_session.session_date,
                        datetime.min.time(),
                        tzinfo=UTC,
                    )
                    .replace(hour=20)
                    .timestamp()
                    * 1000
                ),
                "o": 100,
                "h": 102,
                "l": 99,
                "c": 101,
                "v": 600_000,
            }
            for market_session in sessions
        )
        bars = MassiveDailyBarsResponse(
            symbol=work.symbol,
            status="OK",
            results=bar_rows,
            raw_payload={"status": "OK", "results": list(bar_rows)},
        )
        assessment = assess_nomination_profile_and_history(
            work,
            profile_response=profile,
            bars_response=bars,
            history_sessions=sessions,
            recorded_at=recorded_at,
        )
        assert repository.persist_universe_assessment(
            assessment=assessment,
            profile_response=profile,
            bars_response=bars,
            history_sessions=sessions,
            recorded_at=recorded_at,
        )
        assert repository.persist_universe_assessment(
            assessment=assessment,
            profile_response=profile,
            bars_response=bars,
            history_sessions=sessions,
            recorded_at=recorded_at,
        )
        assert (
            repository.count_pending_universe_enrichments(
                signal_session=signal_session,
                discovery_version=DISCOVERY_VERSION,
                assessment_version=ASSESSMENT_VERSION,
            )
            == 99
        )
        row = connection.execute(
            text(
                """
                SELECT eligible, status, complete, executable
                FROM universe_nomination_assessments
                WHERE nomination_id = :nomination_id
                """
            ),
            {"nomination_id": work.nomination_id},
        ).one()
        assert row == (True, "ELIGIBLE_FOR_MANIFEST_REVIEW", True, False)

        release_arguments = {
            "signal_session": signal_session,
            "discovery_version": DISCOVERY_VERSION,
            "assessment_version": ASSESSMENT_VERSION,
            "base_universe_version": "core-test-v1",
            "core_symbols": ("AAPL",),
            "core_buckets": (("AAPL", "core_technology"),),
            "recorded_at": recorded_at,
            **publication_binding(repository, signal_session, recorded_at),
        }
        with pytest.raises(ValueError, match="pending"):
            repository.resolve_paper_research_universe(**release_arguments)
        from swing_trading_assistant.universe_enrichment import unavailable_nomination_profile
        remaining = repository.pending_universe_enrichments(
            signal_session=signal_session, discovery_version=DISCOVERY_VERSION,
            assessment_version=ASSESSMENT_VERSION, limit=100,
        )
        for missing in remaining:
            disposition = unavailable_nomination_profile(
                missing, evidence=MassiveTickerProfileUnavailableEvidence(
                    missing.symbol, signal_session, recorded_at,
                ),
            )
            assert repository.persist_universe_unavailability(
                disposition=disposition, recorded_at=recorded_at,
            )
            assert repository.persist_universe_unavailability(
                disposition=disposition, recorded_at=recorded_at + timedelta(minutes=1),
            )
        restarted = PostgresChampionRepository(factory)
        assert restarted.count_pending_universe_enrichments(
            signal_session=signal_session, discovery_version=DISCOVERY_VERSION,
            assessment_version=ASSESSMENT_VERSION,
        ) == 0
        assert connection.execute(text("""
            SELECT count(*) FROM universe_nomination_unavailability
            WHERE signal_session = :day AND processing_complete = true
              AND evidence_complete = false AND eligible = false AND executable = false
        """), {"day": signal_session}).scalar_one() == 99
        assert connection.execute(text("""
            SELECT count(*) FROM universe_nomination_assessments a
            JOIN universe_nominations n ON n.id = a.nomination_id
            JOIN universe_discovery_runs d ON d.id = n.discovery_run_id
            WHERE d.signal_session = :day
        """), {"day": signal_session}).scalar_one() == 1

        paper_universe = repository.resolve_paper_research_universe(
            signal_session=signal_session,
            discovery_version=DISCOVERY_VERSION,
            assessment_version=ASSESSMENT_VERSION,
            base_universe_version="core-test-v1",
            core_symbols=("AAPL",),
            core_buckets=(("AAPL", "core_technology"),),
            recorded_at=recorded_at,
            **publication_binding(repository, signal_session, recorded_at),
        )
        replayed_universe = repository.resolve_paper_research_universe(
            signal_session=signal_session,
            discovery_version=DISCOVERY_VERSION,
            assessment_version=ASSESSMENT_VERSION,
            base_universe_version="core-test-v1",
            core_symbols=("AAPL",),
            core_buckets=(("AAPL", "core_technology"),),
            recorded_at=recorded_at,
            **publication_binding(repository, signal_session, recorded_at),
        )
        assert paper_universe == replayed_universe
        assert paper_universe.symbols == ("AAPL", work.symbol)
        assert paper_universe.core_count == 1
        assert paper_universe.dynamic_count == 1
        release_row = connection.execute(
            text(
                """
                SELECT target_size, core_count, dynamic_count,
                       paper_authority, live_authority, complete
                FROM paper_universe_releases
                WHERE signal_session = :signal_session
                """
            ),
            {"signal_session": signal_session},
        ).one()
        assert release_row == (100, 1, 1, True, False, False)
        assert paper_universe.nomination_coverage_complete is False
        assert len(paper_universe.unavailable_nominations) == 99
        assert not set(paper_universe.symbols).intersection(item.symbol for item in remaining)

        conflict = unavailable_nomination_profile(work, evidence=
            MassiveTickerProfileUnavailableEvidence(work.symbol, signal_session, recorded_at))
        with pytest.raises(ValueError, match="assessed"):
            repository.persist_universe_unavailability(
                disposition=conflict, recorded_at=recorded_at,
            )

        next_day = signal_session + timedelta(days=1)
        next_rows = tuple({**item, "updated": item["updated"] + 86_400_000_000_000}
                          for item in discovery_rows)
        next_response = MassiveFullMarketSnapshotResponse(
            "OK", next_rows, {"status": "OK", "count": len(next_rows), "tickers": list(next_rows)},
        )
        next_summary = nominate_from_full_market_snapshot(
            next_response, signal_session=next_day, core_symbols=(),
        )
        assert repository.persist_discovery(
            summary=next_summary, provider_response=next_response,
            recorded_at=recorded_at + timedelta(days=1),
        )
        assert repository.count_pending_universe_enrichments(
            signal_session=next_day, discovery_version=DISCOVERY_VERSION,
            assessment_version=ASSESSMENT_VERSION,
        ) == 100

        with pytest.raises(DBAPIError):
            connection.execute(
                text(
                    """
                    UPDATE universe_nomination_assessments SET executable = true
                    WHERE nomination_id = :nomination_id
                    """
                ),
                {"nomination_id": work.nomination_id},
            )
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_shadow_candidate_outcomes_mature_once_at_exact_horizons() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection,
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    repository = PostgresChampionRepository(factory)
    instrument_id = uuid.uuid4()
    strategy_version_id = uuid.uuid4()
    evaluation_id = uuid.uuid4()
    sessions = tuple(date(2041, 1, day) for day in range(2, 13))
    try:
        connection.execute(
            text(
                """
                INSERT INTO instruments
                  (id, symbol, asset_type, exchange, currency, is_active, created_at)
                VALUES (:id, 'SHADOW1', 'EQUITY', 'NASDAQ', 'USD', true, :created_at)
                """
            ),
            {"id": instrument_id, "created_at": datetime(2041, 1, 1, tzinfo=UTC)},
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_versions
                  (id, strategy_id, version, parameter_hash, code_hash, status,
                   activated_at)
                VALUES (:id, 'shadow_test', '1.0.0', :parameter_hash, :code_hash,
                        'ACTIVE', :activated_at)
                """
            ),
            {
                "id": strategy_version_id,
                "parameter_hash": "a" * 64,
                "code_hash": "b" * 64,
                "activated_at": datetime(2041, 1, 1, tzinfo=UTC),
            },
        )
        for index, session_date in enumerate(sessions):
            connection.execute(
                text(
                    """
                    INSERT INTO market_sessions
                      (session_date, open_at, close_at, source, calendar_version,
                       ingested_at)
                    VALUES (:session_date, :open_at, :close_at, 'test', 'v1',
                            :ingested_at)
                    """
                ),
                {
                    "session_date": session_date,
                    "open_at": datetime(2041, 1, session_date.day, 14, tzinfo=UTC),
                    "close_at": datetime(2041, 1, session_date.day, 21, tzinfo=UTC),
                    "ingested_at": datetime(2041, 1, 13, tzinfo=UTC),
                },
            )
            close = Decimal("100") + Decimal(index)
            connection.execute(
                text(
                    """
                    INSERT INTO daily_bars
                      (id, instrument_id, session_date, open, high, low, close,
                       volume, provider, adjustment_basis, provider_timestamp,
                       ingested_at, raw_content_hash, quality_status, is_complete)
                    VALUES (:id, :instrument_id, :session_date, :open, :high,
                            :low, :close, 1000000, 'massive',
                            'split-adjusted-dividend-unadjusted', :provider_timestamp,
                            :ingested_at, :raw_content_hash, 'VALID', true)
                    """
                ),
                {
                    "id": uuid.uuid4(),
                    "instrument_id": instrument_id,
                    "session_date": session_date,
                    "open": close,
                    "high": close + Decimal("2"),
                    "low": close - Decimal("2"),
                    "close": close,
                    "provider_timestamp": datetime(2041, 1, session_date.day, 21, tzinfo=UTC),
                    "ingested_at": datetime(2041, 1, 13, tzinfo=UTC),
                    "raw_content_hash": f"{index + 1:064x}",
                },
            )
        connection.execute(
            text(
                """
                INSERT INTO strategy_evaluations
                  (id, instrument_id, strategy_version_id, signal_session,
                   input_hash, decision_hash, status, selected_pivot_session,
                   rejection_reasons, decision_snapshot, created_at)
                VALUES (:id, :instrument_id, :strategy_version_id, :signal_session,
                        :input_hash, :decision_hash, 'REJECTED', NULL,
                        '[]'::jsonb, '{}'::jsonb, :created_at)
                """
            ),
            {
                "id": evaluation_id,
                "instrument_id": instrument_id,
                "strategy_version_id": strategy_version_id,
                "signal_session": sessions[0],
                "input_hash": "c" * 64,
                "decision_hash": "d" * 64,
                "created_at": datetime(2041, 1, 2, 22, tzinfo=UTC),
            },
        )

        assert (
            repository.persist_matured_shadow_outcomes(
                recorded_at=datetime(2041, 1, 13, tzinfo=UTC)
            )
            >= 4
        )
        assert (
            repository.persist_matured_shadow_outcomes(
                recorded_at=datetime(2041, 1, 13, tzinfo=UTC)
            )
            == 0
        )
        outcomes = connection.execute(
            text(
                """
                SELECT horizon_sessions, close_return,
                       jsonb_array_length(source_bar_hashes)
                FROM shadow_candidate_outcomes
                WHERE evaluation_id = :evaluation_id
                ORDER BY horizon_sessions
                """
            ),
            {"evaluation_id": evaluation_id},
        ).all()
        assert [row[0] for row in outcomes] == [1, 3, 5, 10]
        assert [row[2] for row in outcomes] == [2, 4, 6, 11]
        assert outcomes[-1][1] == Decimal("0.100000000000")
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_advisor_current_champion_does_not_borrow_old_version_shadow_evidence() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    instrument_id = uuid.uuid4()
    current_strategy_id = uuid.uuid4()
    old_strategy_id = uuid.uuid4()
    current_evaluation_id = uuid.uuid4()
    old_evaluation_id = uuid.uuid4()
    signal_session = date(2042, 6, 30)
    created_at = datetime(2042, 6, 30, 22, tzinfo=UTC)
    try:
        connection.execute(
            text(
                """
                INSERT INTO instruments
                  (id, symbol, asset_type, exchange, currency, is_active, created_at)
                VALUES (:id, 'SHADOWSCOPE1', 'EQUITY', 'NASDAQ', 'USD', true,
                        :created_at)
                """
            ),
            {"id": instrument_id, "created_at": created_at},
        )
        for strategy_version_id, version, status in (
            (current_strategy_id, "1.0.0", "ACTIVE"),
            (old_strategy_id, "0.9.0", "RETIRED"),
        ):
            connection.execute(
                text(
                    """
                    INSERT INTO strategy_versions
                      (id, strategy_id, version, parameter_hash, code_hash, status,
                       activated_at)
                    VALUES (:id, 'advisor_shadow_scope_test', :version,
                            :parameter_hash, :code_hash, :status, :activated_at)
                    """
                ),
                {
                    "id": strategy_version_id,
                    "version": version,
                    "parameter_hash": uuid.uuid4().hex * 2,
                    "code_hash": uuid.uuid4().hex * 2,
                    "status": status,
                    "activated_at": created_at,
                },
            )
        for evaluation_id, strategy_version_id, session in (
            (current_evaluation_id, current_strategy_id, signal_session),
            (old_evaluation_id, old_strategy_id, signal_session - timedelta(days=20)),
        ):
            connection.execute(
                text(
                    """
                    INSERT INTO strategy_evaluations
                      (id, instrument_id, strategy_version_id, signal_session,
                       input_hash, decision_hash, status, selected_pivot_session,
                       rejection_reasons, decision_snapshot, created_at)
                    VALUES (:id, :instrument_id, :strategy_version_id,
                            :signal_session, :input_hash, :decision_hash,
                            'ACCEPTED', :signal_session, '[]'::jsonb, '{}'::jsonb,
                            :created_at)
                    """
                ),
                {
                    "id": evaluation_id,
                    "instrument_id": instrument_id,
                    "strategy_version_id": strategy_version_id,
                    "signal_session": session,
                    "input_hash": uuid.uuid4().hex * 2,
                    "decision_hash": uuid.uuid4().hex * 2,
                    "created_at": created_at,
                },
            )
        connection.execute(
            text(
                """
                INSERT INTO shadow_candidate_outcomes
                  (id, evaluation_id, horizon_sessions, basis, signal_session,
                   observed_through_session, signal_close, horizon_close,
                   maximum_high, minimum_low, close_return,
                   max_favorable_excursion, max_adverse_excursion,
                   source_bar_hashes, outcome_hash, created_at)
                VALUES (:id, :evaluation_id, 10, 'SIGNAL_CLOSE_MARK_TO_MARKET',
                        :signal_session, :observed_through_session, 100, 125, 130,
                        90, 0.25, 0.30, -0.10, CAST(:source_hashes AS jsonb),
                        :outcome_hash, :created_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "evaluation_id": old_evaluation_id,
                "signal_session": signal_session - timedelta(days=20),
                "observed_through_session": signal_session - timedelta(days=10),
                "source_hashes": json.dumps([f"{index:064x}" for index in range(11)]),
                "outcome_hash": uuid.uuid4().hex * 2,
                "created_at": created_at,
            },
        )

        current_rows = (
            connection.execute(
                text(STRATEGY_SHADOW_OUTCOME_SUMMARY_SQL),
                {
                    "strategy_id": "advisor_shadow_scope_test",
                    "strategy_version": "1.0.0",
                },
            )
            .mappings()
            .all()
        )
        assert current_rows == []
        old_rows = (
            connection.execute(
                text(STRATEGY_SHADOW_OUTCOME_SUMMARY_SQL),
                {
                    "strategy_id": "advisor_shadow_scope_test",
                    "strategy_version": "0.9.0",
                },
            )
            .mappings()
            .all()
        )
        assert len(old_rows) == 1
        assert old_rows[0]["observations"] == 1
        assert old_rows[0]["average_close_return"] == Decimal("0.250000000000")
        shadow_summary = _scoped_shadow_outcome_summary(
            strategy_id="advisor_shadow_scope_test",
            strategy_version="1.0.0",
            signal_session=signal_session,
            current_rows=(),
            lifetime_rows=current_rows,
        )
        source = AdvisorInput(
            signal_session=signal_session,
            as_of=created_at,
            strategy_id="advisor_shadow_scope_test",
            strategy_version="1.0.0",
            source_set_hash="f" * 64,
            facts={
                "paper_performance": {
                    "complete_closed_trades": 0,
                    "average_gross_return": None,
                },
                "shadow_outcome_summary": shadow_summary,
            },
        )
        calibration = _build_strategy_trial_evidence(source)
        assert calibration["shadow_accepted_observations"] == 0
        assert calibration["shadow_average_close_return"] is None
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_advisor_facts_separate_current_session_from_lifetime_and_include_lifecycle() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection,
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    repository = PostgresAdvisorRepository(factory)
    instrument_id = uuid.uuid4()
    strategy_version_id = uuid.uuid4()
    evaluation_id = uuid.uuid4()
    signal_id = uuid.uuid4()
    plan_id = uuid.uuid4()
    executed_plan_id = uuid.uuid4()
    entry_intent_id = uuid.uuid4()
    exit_intent_id = uuid.uuid4()
    prior_signal_id = uuid.uuid4()
    prior_plan_id = uuid.uuid4()
    prior_exit_event_id = uuid.uuid4()
    signal_session = date(2043, 1, 2)
    created_at = datetime(2043, 1, 2, 22, tzinfo=UTC)
    try:
        connection.execute(
            text(
                """
                INSERT INTO instruments
                  (id, symbol, asset_type, exchange, currency, is_active, created_at)
                VALUES (:id, 'SCOPE1', 'EQUITY', 'NASDAQ', 'USD', true, :created_at)
                """
            ),
            {"id": instrument_id, "created_at": created_at},
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_versions
                  (id, strategy_id, version, parameter_hash, code_hash, status,
                   activated_at)
                VALUES (:id, 'advisor_scope_test', '1.0.0', :parameter_hash,
                        :code_hash, 'ACTIVE', :activated_at)
                """
            ),
            {
                "id": strategy_version_id,
                "parameter_hash": "1" * 64,
                "code_hash": "2" * 64,
                "activated_at": created_at,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_evaluations
                  (id, instrument_id, strategy_version_id, signal_session,
                   input_hash, decision_hash, status, selected_pivot_session,
                   rejection_reasons, decision_snapshot, created_at)
                VALUES (:id, :instrument_id, :strategy_version_id, :signal_session,
                        :input_hash, :decision_hash, 'ACCEPTED', :signal_session,
                        '[]'::jsonb, :snapshot, :created_at)
                """
            ),
            {
                "id": evaluation_id,
                "instrument_id": instrument_id,
                "strategy_version_id": strategy_version_id,
                "signal_session": signal_session,
                "input_hash": "3" * 64,
                "decision_hash": "4" * 64,
                "snapshot": (
                    '{"effective_regime":"GREEN","candidate":{},'
                    '"features":{"sma50":"101.25","sma200":"99.50",'
                    '"universe":{"bucket":"core_technology"}}}'
                ),
                "created_at": created_at,
            },
        )
        filler_symbols = [f"SC{index:03d}" for index in range(1, 100)]
        filler_instruments = [
            {
                "id": uuid.uuid4(),
                "symbol": symbol,
                "created_at": created_at,
            }
            for symbol in filler_symbols
        ]
        connection.execute(
            text(
                """
                INSERT INTO instruments
                  (id, symbol, asset_type, exchange, currency, is_active, created_at)
                VALUES (:id, :symbol, 'EQUITY', 'NASDAQ', 'USD', true, :created_at)
                """
            ),
            filler_instruments,
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_evaluations
                  (id, instrument_id, strategy_version_id, signal_session,
                   input_hash, decision_hash, status, selected_pivot_session,
                   rejection_reasons, decision_snapshot, created_at)
                VALUES (:id, :instrument_id, :strategy_version_id, :signal_session,
                        :decision_hash, :decision_hash, 'REJECTED', NULL,
                        '["NO_SETUP"]'::jsonb,
                        CAST(:decision_snapshot AS jsonb),
                        :created_at)
                """
            ),
            [
                {
                    "id": uuid.uuid4(),
                    "instrument_id": item["id"],
                    "strategy_version_id": strategy_version_id,
                    "signal_session": signal_session,
                    "decision_hash": hashlib.sha256(
                        f"advisor-scope:{item['symbol']}".encode()
                    ).hexdigest(),
                    "decision_snapshot": json.dumps(
                        {
                            "effective_regime": "GREEN",
                            "candidate": None,
                            "features": {},
                        }
                    ),
                    "created_at": created_at,
                }
                for item in filler_instruments
            ],
        )
        connection.execute(
            text(
                """
                INSERT INTO paper_universe_releases
                  (id, policy_version, signal_session, base_universe_version,
                   target_size, core_count, dynamic_count, decision_hash,
                   selection_snapshot, paper_authority, live_authority,
                   complete, created_at)
                VALUES
                  (:id, 'paper-research-dynamic-100-v1', :signal_session,
                   'advisor-scope-v1', 100, 100, 0, :decision_hash,
                   CAST(:snapshot AS jsonb), true, false, true, :created_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "signal_session": signal_session,
                "decision_hash": hashlib.sha256(b"advisor-scope-release").hexdigest(),
                "snapshot": json.dumps(
                    {
                        "core_symbols": ["SCOPE1", *filler_symbols],
                        "dynamic_members": [],
                    }
                ),
                "created_at": created_at,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO signals
                  (id, instrument_id, strategy_version_id, signal_session,
                   pivot_session, decision_snapshot, created_at, setup_key,
                   decision_hash)
                VALUES (:id, :instrument_id, :strategy_version_id, :signal_session,
                        :signal_session, '{}'::jsonb, :created_at, :setup_key,
                        :decision_hash)
                """
            ),
            {
                "id": signal_id,
                "instrument_id": instrument_id,
                "strategy_version_id": strategy_version_id,
                "signal_session": signal_session,
                "created_at": created_at,
                "setup_key": f"scope-test:{signal_id}",
                "decision_hash": "5" * 64,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO trade_plans
                  (id, signal_id, portfolio, revision, state, entry_trigger,
                   maximum_entry, initial_stop, quantity, valid_from, expires_at,
                   published_at, decision_hash)
                VALUES (:id, :signal_id, 'CHAMPION_PAPER', 1, 'CANCELED', 101,
                        102, 99, 5, :valid_from, :expires_at, :published_at,
                        :decision_hash)
                """
            ),
            {
                "id": plan_id,
                "signal_id": signal_id,
                "valid_from": datetime(2043, 1, 3, 15, tzinfo=UTC),
                "expires_at": datetime(2043, 1, 4, 20, tzinfo=UTC),
                "published_at": created_at,
                "decision_hash": "6" * 64,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO audit_events
                  (id, actor, action, entity_type, entity_id, event_data,
                   occurred_at, idempotency_key)
                VALUES (:id, 'system:test', 'PAPER_TRADE_PLAN_CANCELED_TEST',
                        'trade_plan', :plan_id,
                        '{"reason_codes":["TEST_RETIREMENT"]}'::jsonb,
                        :occurred_at, :idempotency_key)
                """
            ),
            {
                "id": uuid.uuid4(),
                "plan_id": plan_id,
                "occurred_at": created_at,
                "idempotency_key": f"advisor-scope-test:{plan_id}",
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO trade_plans
                  (id, signal_id, portfolio, revision, state, entry_trigger,
                   maximum_entry, initial_stop, quantity, valid_from, expires_at,
                   published_at, decision_hash)
                VALUES (:id, :signal_id, 'CHAMPION_PAPER', 2, 'CLOSED', 99,
                        100, 95, 2, :valid_from, :expires_at, :published_at,
                        :decision_hash)
                """
            ),
            {
                "id": executed_plan_id,
                "signal_id": signal_id,
                "valid_from": datetime(2043, 1, 3, 15, tzinfo=UTC),
                "expires_at": datetime(2043, 1, 4, 20, tzinfo=UTC),
                "published_at": created_at,
                "decision_hash": "7" * 64,
            },
        )
        for intent_id, purpose, client_suffix in (
            (entry_intent_id, "ENTRY", "entry"),
            (exit_intent_id, "EXIT_SUBMIT_MARKET_SELL", "exit"),
        ):
            connection.execute(
                text(
                    """
                    INSERT INTO order_intents
                      (id, trade_plan_id, purpose, state, idempotency_key,
                       request_snapshot, created_at, updated_at, request_hash,
                       client_order_id)
                    VALUES (:id, :plan_id, :purpose, 'FILLED', :key,
                            '{}'::jsonb, :created_at, :created_at, :request_hash,
                            :client_order_id)
                    """
                ),
                {
                    "id": intent_id,
                    "plan_id": executed_plan_id,
                    "purpose": purpose,
                    "key": f"advisor-performance:{client_suffix}:{executed_plan_id}",
                    "created_at": created_at,
                    "request_hash": ("8" if purpose == "ENTRY" else "9") * 64,
                    "client_order_id": f"advisor-{client_suffix}-{str(intent_id)[:20]}",
                },
            )
        for observation_id, intent_id, broker_order_id, side, order_type in (
            (
                uuid.uuid4(),
                entry_intent_id,
                "advisor-entry-order",
                "BUY",
                "limit",
            ),
            (
                uuid.uuid4(),
                exit_intent_id,
                "advisor-exit-order",
                "SELL",
                "market",
            ),
        ):
            connection.execute(
                text(
                    """
                    INSERT INTO paper_order_observations
                      (id, order_intent_id, broker, broker_order_id, status,
                       side, order_type, requested_quantity,
                       cumulative_filled_quantity, limit_price, stop_price,
                       broker_updated_at, observed_at, observation_quality,
                       content_hash, raw_snapshot)
                    VALUES (:id, :intent_id, 'ALPACA_PAPER', :broker_order_id,
                            'FILLED', :side, :order_type, 2, 2, NULL, NULL,
                            :observed_at, :observed_at, 'CURRENT', :content_hash,
                            '{}'::jsonb)
                    """
                ),
                {
                    "id": observation_id,
                    "intent_id": intent_id,
                    "broker_order_id": broker_order_id,
                    "side": side,
                    "order_type": order_type,
                    "observed_at": created_at,
                    "content_hash": str(observation_id).replace("-", "") * 2,
                },
            )
        exit_journal = PostgresPaperExitJournal(factory)
        for broker_order_id, broker_fill_id, side, price, executed_at in (
            (
                "advisor-entry-order",
                "advisor-entry-fill",
                PaperOrderSide.BUY,
                Decimal("100"),
                datetime(2043, 1, 3, 16, tzinfo=UTC),
            ),
            (
                "advisor-exit-order",
                "advisor-exit-fill",
                PaperOrderSide.SELL,
                Decimal("106"),
                datetime(2043, 1, 3, 19, tzinfo=UTC),
            ),
        ):
            exit_journal.record_broker_fill(
                broker_fill=AlpacaPaperFill(
                    activity_id=broker_fill_id,
                    broker_order_id=broker_order_id,
                    symbol="SCOPE1",
                    side=side,
                    quantity=Decimal("2"),
                    price=price,
                    cumulative_quantity=Decimal("2"),
                    leaves_quantity=Decimal("0"),
                    transaction_at=executed_at,
                    order_status="filled",
                ),
                observed_at=executed_at,
            )
        first_close_hash = "a" * 64
        for version, exit_hash, transition_hash, previous_hash, occurred_at in (
            (
                1,
                first_close_hash,
                "b" * 64,
                None,
                datetime(2043, 1, 3, 20, tzinfo=UTC),
            ),
            (
                2,
                "c" * 64,
                "d" * 64,
                first_close_hash,
                datetime(2043, 1, 3, 20, 1, tzinfo=UTC),
            ),
        ):
            connection.execute(
                text(
                    """
                    INSERT INTO paper_exit_events
                      (id, trade_plan_id, plan_decision_hash, event_version,
                       phase, previous_exit_hash, exit_hash, transition_hash,
                       exit_snapshot, command_hashes, action_hashes,
                       discrepancy_codes, idempotency_key, occurred_at)
                    VALUES (:id, :plan_id, :decision_hash, :version, 'CLOSED',
                            :previous_hash, :exit_hash, :transition_hash,
                            '{}'::jsonb, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb,
                            :key, :occurred_at)
                    """
                ),
                {
                    "id": uuid.uuid4(),
                    "plan_id": executed_plan_id,
                    "decision_hash": "7" * 64,
                    "version": version,
                    "previous_hash": previous_hash,
                    "exit_hash": exit_hash,
                    "transition_hash": transition_hash,
                    "key": f"advisor-performance-close:{executed_plan_id}:{version}",
                    "occurred_at": occurred_at,
                },
            )

        portfolio_id = connection.execute(
            text(
                """
                INSERT INTO portfolios
                  (id, portfolio_key, environment, broker, execution_mode,
                   policy_version, created_at)
                VALUES (:id, 'CHAMPION_PAPER', 'PAPER', 'ALPACA_PAPER',
                        'JOURNAL_FIRST', 'champion-paper-3slot-v1', :created_at)
                ON CONFLICT (portfolio_key) DO UPDATE
                SET portfolio_key = EXCLUDED.portfolio_key
                RETURNING id
                """
            ),
            {"id": uuid.uuid4(), "created_at": created_at},
        ).scalar_one()
        connection.execute(
            text(
                """
                INSERT INTO signals
                  (id, instrument_id, strategy_version_id, signal_session,
                   pivot_session, decision_snapshot, created_at, setup_key,
                   decision_hash)
                VALUES (:id, :instrument_id, :strategy_version_id, :signal_session,
                        :pivot_session, '{}'::jsonb, :created_at, :setup_key,
                        :decision_hash)
                """
            ),
            {
                "id": prior_signal_id,
                "instrument_id": instrument_id,
                "strategy_version_id": strategy_version_id,
                "signal_session": signal_session - timedelta(days=1),
                "pivot_session": signal_session - timedelta(days=2),
                "created_at": created_at - timedelta(days=1),
                "setup_key": f"advisor-prior-position:{prior_signal_id}",
                "decision_hash": "e" * 64,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO trade_plans
                  (id, signal_id, portfolio, revision, state, entry_trigger,
                   maximum_entry, initial_stop, quantity, valid_from, expires_at,
                   published_at, decision_hash)
                VALUES (:id, :signal_id, 'CHAMPION_PAPER', 1, 'ACTIVE', 88,
                        89, 84, 3, :valid_from, :expires_at, :published_at,
                        :decision_hash)
                """
            ),
            {
                "id": prior_plan_id,
                "signal_id": prior_signal_id,
                "valid_from": created_at - timedelta(days=1),
                "expires_at": created_at + timedelta(days=3),
                "published_at": created_at - timedelta(days=1),
                "decision_hash": "f" * 64,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO paper_exit_events
                  (id, trade_plan_id, plan_decision_hash, event_version, phase,
                   previous_exit_hash, exit_hash, transition_hash, exit_snapshot,
                   command_hashes, action_hashes, discrepancy_codes,
                   idempotency_key, occurred_at)
                VALUES (:id, :plan_id, :decision_hash, 1, 'RUNNER', NULL,
                        :exit_hash, :transition_hash, '{}'::jsonb, '[]'::jsonb,
                        '[]'::jsonb, '[]'::jsonb, :key, :occurred_at)
                """
            ),
            {
                "id": prior_exit_event_id,
                "plan_id": prior_plan_id,
                "decision_hash": "f" * 64,
                "exit_hash": "1" * 64,
                "transition_hash": "2" * 64,
                "key": f"advisor-prior-position-exit:{prior_plan_id}",
                "occurred_at": created_at,
            },
        )
        account_observation_id = uuid.uuid4()
        position_snapshot_id = uuid.uuid4()
        checkpoint_at = connection.execute(text("SELECT CURRENT_TIMESTAMP")).scalar_one()
        connection.execute(
            text(
                """
                INSERT INTO paper_account_observations
                  (id, portfolio_id, broker, is_complete, cash, equity,
                   non_marginable_buying_power, trading_blocked, account_blocked,
                   trade_suspended_by_user, broker_observed_at, ingested_at,
                   content_hash)
                VALUES (:id, :portfolio_id, 'ALPACA_PAPER', true, 100000, 100267,
                        90000, false, false, false, :observed_at, :observed_at,
                        :content_hash)
                """
            ),
            {
                "id": account_observation_id,
                "portfolio_id": portfolio_id,
                "observed_at": checkpoint_at,
                "content_hash": "3" * 64,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO paper_position_snapshots
                  (id, portfolio_id, broker, is_complete, broker_observed_at,
                   ingested_at, content_hash, raw_snapshot)
                VALUES (:id, :portfolio_id, 'ALPACA_PAPER', true, :observed_at,
                        :observed_at, :content_hash, '{}'::jsonb)
                """
            ),
            {
                "id": position_snapshot_id,
                "portfolio_id": portfolio_id,
                "observed_at": checkpoint_at,
                "content_hash": "4" * 64,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO paper_position_snapshot_items
                  (id, snapshot_id, instrument_id, quantity, average_entry,
                   available_quantity)
                VALUES (:id, :snapshot_id, :instrument_id, 3, 89, 3)
                """
            ),
            {
                "id": uuid.uuid4(),
                "snapshot_id": position_snapshot_id,
                "instrument_id": instrument_id,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO paper_broker_checkpoints
                  (id, portfolio_id, account_observation_id, position_snapshot_id,
                   broker, account_status, currency, required_notional, status,
                   expected_positions, actual_positions, discrepancy_codes,
                   open_order_client_ids, open_orders_complete,
                   recent_order_client_ids, recent_orders_complete,
                   known_terminal_recent_order_client_ids,
                   known_terminal_recent_orders_complete,
                   known_terminal_recent_orders_snapshot_hash,
                   known_terminal_recent_orders_observed_after,
                   known_terminal_recent_orders_observed_through,
                   recent_order_semantic_snapshot,
                   recent_order_semantic_snapshot_hash,
                   known_open_order_semantic_snapshot,
                   known_open_orders_complete, known_open_orders_snapshot_hash,
                   portfolio_commitment_snapshot_hash, checkpoint_hash,
                   idempotency_key, broker_observed_at, recorded_at)
                VALUES (:id, :portfolio_id, :account_id, :snapshot_id,
                        'ALPACA_PAPER', 'ACTIVE', 'USD', 0, 'CLEAR',
                        CAST(:positions AS jsonb), CAST(:positions AS jsonb),
                        '[]'::jsonb,
                        '[]'::jsonb, true, '[]'::jsonb, true, '[]'::jsonb, true,
                        :known_hash, :observed_after, :observed_at, '[]'::jsonb,
                        :semantic_hash, '[]'::jsonb, true, :open_hash,
                        :commitment_hash, :checkpoint_hash, :key, :observed_at,
                        :observed_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "portfolio_id": portfolio_id,
                "account_id": account_observation_id,
                "snapshot_id": position_snapshot_id,
                "positions": json.dumps({str(instrument_id): "3"}),
                "known_hash": "5" * 64,
                "observed_after": checkpoint_at - timedelta(days=1),
                "observed_at": checkpoint_at,
                "semantic_hash": "6" * 64,
                "open_hash": "7" * 64,
                "commitment_hash": "8" * 64,
                "checkpoint_hash": "9" * 64,
                "key": f"advisor-prior-position-checkpoint:{prior_plan_id}",
            },
        )

        source = repository.next_input(
            model="advisor-scope-test-model",
            prompt_version="advisor-scope-test-v1",
        )
        assert source is not None
        activity = source.facts["paper_activity"]
        assert isinstance(activity, dict)
        assert activity["current_signal_session"]["evaluations"] == 100
        assert activity["current_signal_session"]["plans"] == 2
        assert activity["current_signal_session"]["fills"] == 2
        assert activity["current_signal_session"]["closed_plan_lifecycles"] == 1
        assert activity["current_signal_session"]["closed_trades"] == 1
        assert activity["lifetime_snapshot"]["evaluations"] >= 100
        candidates = source.facts["notable_candidate_evaluations"]
        assert isinstance(candidates, list)
        assert candidates[0]["decision_diagnostics"] == {
            "sma50": "101.25",
            "sma200": "99.50",
            "universe": {"bucket": "core_technology"},
        }
        plans = source.facts["published_plans"]
        assert isinstance(plans, list)
        # Two plans share a symbol; symbol ordering does not identify the retired plan.
        retired = next(item for item in plans if str(item["plan_id"]) == str(plan_id))
        assert retired["lifecycle_reason_codes"] == ["TEST_RETIREMENT"]
        assert source.facts["detail_set_scope"]["published_plans"]["complete"] is True
        performance = source.facts["paper_performance"]
        assert isinstance(performance, dict)
        assert performance["closed_plan_lifecycles"] == 1
        assert performance["complete_closed_trades"] == 1
        assert performance["gross_realized_pnl"] == "12.00000000"
        assert performance["average_gross_return"] == "0.060000000000"
        assert performance["average_realized_r_multiple"] == "1.200000000000"
        assert performance["incomplete_executed_trade_count"] == 0
        assert activity["sample_sufficient_for_strategy_change"] is False
        owner_snapshot = source.facts["owner_recommendation_artifact"]
        assert isinstance(owner_snapshot, dict)
        assert owner_snapshot["open_paper_positions"] == 1
        assert owner_snapshot["evidence_status"] == "VERIFIED", owner_snapshot
        assert owner_snapshot["checkpoint_actual_positions_hash"] == (
            canonical_positions_hash({str(instrument_id): "3"})
        )
        assert owner_snapshot["items"][0]["symbol"] == "SCOPE1"
        assert owner_snapshot["items"][0]["action"] == "HOLD"
        assert owner_snapshot["items"][0]["plan_id"] == str(prior_plan_id)
        assert owner_snapshot["items"][0]["exit_event_id"] == str(prior_exit_event_id)
        parsed_owner_snapshot = parse_recommendation_snapshot(owner_snapshot)
        with factory() as validation_session:
            assert recommendation_snapshot_is_current(
                validation_session,
                parsed_owner_snapshot,
                now=checkpoint_at,
            )
        assert source.facts["learning_activity"]["paid_call_count"] is None
        # A retry before the report is stored rebuilds on the frozen snapshot
        # time, so the counted prompt cannot drift between cycles (2026-11-16).
        retried = repository.next_input(
            model="advisor-scope-test-model",
            prompt_version="advisor-scope-test-v1",
        )
        assert retried is not None
        assert retried.facts == source.facts
        assert retried.source_set_hash == source.source_set_hash
        frozen = connection.execute(text(
            "SELECT event_data->>'snapshot_at' FROM audit_events "
            "WHERE action='ADVISOR_INPUT_SNAPSHOT_FROZEN' "
            "AND event_data->>'strategy_id'='advisor_scope_test'")).scalars().all()
        assert len(frozen) == 1
        assert source.facts["paper_activity"]["scope_definition"]["lifetime_snapshot_at"] == (
            datetime.fromisoformat(frozen[0]).astimezone(UTC).isoformat()
            .replace("+00:00", "Z"))
        saved =_weekly_fallback_report(source, "COUNT_UNAVAILABLE")
        assert repository.persist(source=source, report=saved, reasoning_effort="medium",
                                  prompt_version="cutover-before", created_at=created_at)
        assert repository.next_input(
            model="different-model", prompt_version="cutover-after"
        ) is None
        assert not repository.persist(
            source=source, report=replace(saved, model="different-model"),
            reasoning_effort="low", prompt_version="cutover-after", created_at=created_at,
        )
        row = repository.latest()
        assert row is not None
        assert row["report"]["learning_activity"] == source.facts["learning_activity"]
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated local PostgreSQL integration service",
)
def test_notification_outbox_is_durable_idempotent_and_audited() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection,
        class_=Session,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    # Exercises per-event rendering/dedupe; T3 default-policy suppression is asserted below.
    repository = PostgresNotificationRepository(
        factory, policy=NotificationPolicy.all_immediate()
    )
    report_id = uuid.uuid4()
    instrument_id = uuid.uuid4()
    strategy_version_id = uuid.uuid4()
    signal_id = uuid.uuid4()
    plan_id = uuid.uuid4()
    intent_id = uuid.uuid4()
    intent_event_id = uuid.uuid4()
    exit_event_id = uuid.uuid4()
    recommendation_instrument_id = uuid.uuid4()
    recommendation_strategy_id = uuid.uuid4()
    recommendation_signal_id = uuid.uuid4()
    recommendation_plan_id = uuid.uuid4()
    recommendation_account_id = uuid.uuid4()
    recommendation_snapshot_id = uuid.uuid4()
    recommendation_checkpoint_id = uuid.uuid4()
    observed_at = datetime(2042, 1, 3, tzinfo=UTC)
    try:
        portfolio_id = connection.execute(
            text(
                """
                INSERT INTO portfolios
                  (id, portfolio_key, environment, broker, execution_mode,
                   policy_version, created_at)
                VALUES (:id, 'CHAMPION_PAPER', 'PAPER', 'ALPACA_PAPER',
                        'JOURNAL_FIRST', 'notification-test-v1', :created_at)
                ON CONFLICT (portfolio_key) DO UPDATE
                SET portfolio_key = EXCLUDED.portfolio_key
                RETURNING id
                """
            ),
            {"id": uuid.uuid4(), "created_at": observed_at},
        ).scalar_one()
        connection.execute(
            text(
                """
                INSERT INTO instruments
                  (id, symbol, asset_type, exchange, currency, is_active, created_at)
                VALUES (:id, 'NOTIFYBUY', 'EQUITY', 'NASDAQ', 'USD', true,
                        :created_at)
                """
            ),
            {"id": recommendation_instrument_id, "created_at": observed_at},
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_versions
                  (id, strategy_id, version, parameter_hash, code_hash, status,
                   activated_at)
                VALUES (:id, 'notification_recommendation', '1.0.0',
                        :parameter_hash, :code_hash, 'ACTIVE', :activated_at)
                """
            ),
            {
                "id": recommendation_strategy_id,
                "parameter_hash": "a" * 64,
                "code_hash": "b" * 64,
                "activated_at": observed_at,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO signals
                  (id, instrument_id, strategy_version_id, signal_session,
                   pivot_session, decision_snapshot, created_at, setup_key,
                   decision_hash)
                VALUES (:id, :instrument_id, :strategy_id, '2042-01-02',
                        '2042-01-01', '{}'::jsonb, :created_at, :setup_key,
                        :decision_hash)
                """
            ),
            {
                "id": recommendation_signal_id,
                "instrument_id": recommendation_instrument_id,
                "strategy_id": recommendation_strategy_id,
                "created_at": observed_at,
                "setup_key": f"notification-recommendation:{recommendation_signal_id}",
                "decision_hash": "c" * 64,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO trade_plans
                  (id, signal_id, portfolio, revision, state, entry_trigger,
                   maximum_entry, initial_stop, quantity, valid_from, expires_at,
                   published_at, decision_hash)
                VALUES (:id, :signal_id, 'CHAMPION_PAPER', 1,
                        'PUBLISHED_NO_SUBMISSION', 100, 102, 95, 10,
                        :valid_from, :expires_at, :published_at, :decision_hash)
                """
            ),
            {
                "id": recommendation_plan_id,
                "signal_id": recommendation_signal_id,
                "valid_from": observed_at,
                "expires_at": observed_at + timedelta(days=2),
                "published_at": observed_at,
                "decision_hash": "d" * 64,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO paper_account_observations
                  (id, portfolio_id, broker, is_complete, cash, equity,
                   non_marginable_buying_power, trading_blocked, account_blocked,
                   trade_suspended_by_user, broker_observed_at, ingested_at,
                   content_hash)
                VALUES (:id, :portfolio_id, 'ALPACA_PAPER', true, 100000, 100000,
                        100000, false, false, false, :observed_at, :observed_at,
                        :content_hash)
                """
            ),
            {
                "id": recommendation_account_id,
                "portfolio_id": portfolio_id,
                "observed_at": observed_at,
                "content_hash": "e" * 64,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO paper_position_snapshots
                  (id, portfolio_id, broker, is_complete, broker_observed_at,
                   ingested_at, content_hash, raw_snapshot)
                VALUES (:id, :portfolio_id, 'ALPACA_PAPER', true, :observed_at,
                        :observed_at, :content_hash, '{}'::jsonb)
                """
            ),
            {
                "id": recommendation_snapshot_id,
                "portfolio_id": portfolio_id,
                "observed_at": observed_at,
                "content_hash": "f" * 64,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO paper_broker_checkpoints
                  (id, portfolio_id, account_observation_id, position_snapshot_id,
                   broker, account_status, currency, required_notional, status,
                   expected_positions, actual_positions, discrepancy_codes,
                   open_order_client_ids, open_orders_complete,
                   recent_order_client_ids, recent_orders_complete,
                   known_terminal_recent_order_client_ids,
                   known_terminal_recent_orders_complete,
                   known_terminal_recent_orders_snapshot_hash,
                   known_terminal_recent_orders_observed_after,
                   known_terminal_recent_orders_observed_through,
                   recent_order_semantic_snapshot,
                   recent_order_semantic_snapshot_hash,
                   known_open_order_semantic_snapshot,
                   known_open_orders_complete, known_open_orders_snapshot_hash,
                   portfolio_commitment_snapshot_hash, checkpoint_hash,
                   idempotency_key, broker_observed_at, recorded_at)
                VALUES (:id, :portfolio_id, :account_id, :snapshot_id,
                        'ALPACA_PAPER', 'ACTIVE', 'USD', 0, 'CLEAR', '{}'::jsonb,
                        '{}'::jsonb, '[]'::jsonb, '[]'::jsonb, true,
                        '[]'::jsonb, true, '[]'::jsonb, true, :known_hash,
                        :observed_after, :observed_at, '[]'::jsonb, :semantic_hash,
                        '[]'::jsonb, true, :open_hash, :commitment_hash,
                        :checkpoint_hash, :key, :observed_at, :observed_at)
                """
            ),
            {
                "id": recommendation_checkpoint_id,
                "portfolio_id": portfolio_id,
                "account_id": recommendation_account_id,
                "snapshot_id": recommendation_snapshot_id,
                "known_hash": "1" * 64,
                "observed_after": observed_at - timedelta(days=1),
                "observed_at": observed_at,
                "semantic_hash": "2" * 64,
                "open_hash": "3" * 64,
                "commitment_hash": "4" * 64,
                "checkpoint_hash": "5" * 64,
                "key": f"notification-recommendation:{recommendation_checkpoint_id}",
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO advisor_reports
                  (id, signal_session, as_of, strategy_id, strategy_version,
                   model, reasoning_effort, prompt_version, source_set_hash,
                   report_hash, response_id, report, input_tokens, output_tokens,
                   created_at)
                VALUES
                  (:id, '2042-01-02', :as_of, 'champion-v1', '1.1.0',
                   'test-model', 'medium', 'notification-test-v1', :source_hash,
                   :report_hash, :response_id, CAST(:report AS jsonb), 10, 20,
                   :created_at)
                """
            ),
            {
                "id": report_id,
                "as_of": observed_at,
                "source_hash": "e" * 64,
                "report_hash": "f" * 64,
                "response_id": f"response-{report_id}",
                "report": json.dumps(
                    {
                        "executive_summary": "BUY NOTIFYBUY from the old AI summary.",
                        "paper_activity_summary": "no fills",
                        "candidate_notes": [],
                        "strategy_observations": [],
                        "risk_observations": [],
                        "data_quality_observations": [],
                        "next_review_actions": [],
                        "sample_sufficient_for_strategy_change": False,
                        "notification_facts": {
                            "schema_version": "daily-notification-facts-v1",
                            "signal_session": "2042-01-02",
                            "strategy_id": "champion-v1",
                            "strategy_version": "1.1.0",
                            "evaluations": 1,
                            "candidate_status_counts": {
                                "ACCEPTED": 1,
                                "CAPACITY_SKIPPED": 0,
                                "QUARANTINED": 0,
                                "REJECTED": 0,
                            },
                            "plans": 1,
                            "entries": 0,
                            "fills": 0,
                            "closed_trades": 0,
                            "open_paper_positions": 0,
                            "sample_sufficient_for_strategy_change": False,
                        },
                        "owner_recommendations": {
                            "schema_version": "owner-recommendations-v1",
                            "generated_at": observed_at.isoformat(),
                            "valid_until": (observed_at + timedelta(minutes=10)).isoformat(),
                            "checkpoint_id": str(recommendation_checkpoint_id),
                            "checkpoint_observed_at": observed_at.isoformat(),
                            "checkpoint_actual_positions_hash": (canonical_positions_hash({})),
                            "evidence_status": "VERIFIED",
                            "evidence_reasons": [],
                            "open_paper_positions": 0,
                            "nonterminal_current_session_plans": 1,
                            "capacity_skipped_setups": 0,
                            "ranking_rule": (
                                "SELL_THEN_BUY_THEN_HOLD_THEN_WATCH;STRATEGY_PRIORITY;SYMBOL"
                            ),
                            "real_account_execution": "MANUAL_ONLY",
                            "real_account_sizing": "REFERENCE_ONLY",
                            "items": [
                                {
                                    "rank": 1,
                                    "action": "BUY",
                                    "evidence_status": "VERIFIED",
                                    "evidence_reasons": [],
                                    "symbol": "NOTIFYBUY",
                                    "rationale": "Old conditional Paper setup.",
                                    "paper_quantity_reference": "10",
                                    "average_entry": None,
                                    "entry_trigger": "100",
                                    "maximum_entry": "102",
                                    "initial_stop": "95",
                                    "valid_from": observed_at.isoformat(),
                                    "expires_at": (observed_at + timedelta(days=2)).isoformat(),
                                    "plan_id": str(recommendation_plan_id),
                                    "exit_event_id": None,
                                }
                            ],
                        },
                    }
                ),
                "created_at": observed_at,
            },
        )
        assert (
            repository.enqueue_advisor_reports(
                recipient_hash="a" * 64,
                not_before=observed_at,
                now=observed_at,
            )
            == 1
        )
        assert (
            repository.enqueue_advisor_reports(
                recipient_hash="a" * 64,
                not_before=observed_at,
                now=observed_at,
            )
            == 0
        )
        connection.execute(
            text("UPDATE trade_plans SET state = 'CANCELED' WHERE id = :id"),
            {"id": recommendation_plan_id},
        )
        pending = repository.claim(now=observed_at)
        assert pending is not None
        assert pending.attempt == 1
        stored_subject, stored_body = connection.execute(
            text(
                """
                SELECT subject, body FROM notification_outbox
                WHERE id = :notification_id
                """
            ),
            {"notification_id": pending.id},
        ).one()
        assert (stored_subject, stored_body) == (pending.subject, pending.body)
        assert "RECOMMENDATIONS UNAVAILABLE" in pending.body
        assert "Signal-cohort evaluations: 1 total; accepted=1" in pending.body
        assert "quarantined=0" in pending.body
        assert "BUY" not in pending.body
        assert "NOTIFYBUY" not in pending.body
        repository.mark_sent(notification=pending, now=observed_at)
        assert repository.claim(now=observed_at) is None
        state, attempts, delivered_at = connection.execute(
            text(
                """
                SELECT state, attempt_count, delivered_at
                FROM notification_outbox WHERE source_id = :source_id
                """
            ),
            {"source_id": report_id},
        ).one()
        assert (state, attempts) == ("SENT", 1)
        assert delivered_at == observed_at
        phases = (
            connection.execute(
                text(
                    """
                SELECT phase FROM notification_delivery_events
                WHERE notification_id = :notification_id ORDER BY phase
                """
                ),
                {"notification_id": pending.id},
            )
            .scalars()
            .all()
        )
        assert phases == ["STARTED", "SUCCEEDED"]

        connection.execute(
            text(
                """
                INSERT INTO instruments
                  (id, symbol, asset_type, exchange, currency, is_active, created_at)
                VALUES (:id, 'NOTIFY1', 'EQUITY', 'NASDAQ', 'USD', true, :created_at)
                """
            ),
            {"id": instrument_id, "created_at": observed_at},
        )
        connection.execute(
            text(
                """
                INSERT INTO strategy_versions
                  (id, strategy_id, version, parameter_hash, code_hash, status,
                   activated_at)
                VALUES (:id, 'notification_test', '1.0.0', :parameter_hash,
                        :code_hash, 'ACTIVE', :activated_at)
                """
            ),
            {
                "id": strategy_version_id,
                "parameter_hash": "1" * 64,
                "code_hash": "2" * 64,
                "activated_at": observed_at,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO signals
                  (id, instrument_id, strategy_version_id, signal_session,
                   pivot_session, decision_snapshot, created_at, setup_key,
                   decision_hash)
                VALUES (:id, :instrument_id, :strategy_version_id, '2042-01-02',
                        '2042-01-01', '{}'::jsonb, :created_at, :setup_key,
                        :decision_hash)
                """
            ),
            {
                "id": signal_id,
                "instrument_id": instrument_id,
                "strategy_version_id": strategy_version_id,
                "created_at": observed_at,
                "setup_key": f"notification-test:{signal_id}",
                "decision_hash": "3" * 64,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO trade_plans
                  (id, signal_id, portfolio, revision, state, entry_trigger,
                   maximum_entry, initial_stop, quantity, valid_from, expires_at,
                   published_at, decision_hash)
                VALUES (:id, :signal_id, 'CHAMPION_PAPER', 1, 'ACTIVE', 101,
                        102, 98, 5, :valid_from, :expires_at, :published_at,
                        :decision_hash)
                """
            ),
            {
                "id": plan_id,
                "signal_id": signal_id,
                "valid_from": observed_at,
                "expires_at": datetime(2042, 1, 5, tzinfo=UTC),
                "published_at": observed_at,
                "decision_hash": "4" * 64,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO order_intents
                  (id, trade_plan_id, purpose, state, idempotency_key,
                   request_snapshot, created_at, updated_at, request_hash,
                   client_order_id)
                VALUES (:id, :plan_id, 'ENTRY', 'FILLED', :idempotency_key,
                        '{}'::jsonb, :created_at, :created_at, :request_hash,
                        :client_order_id)
                """
            ),
            {
                "id": intent_id,
                "plan_id": plan_id,
                "idempotency_key": f"notification-intent:{intent_id}",
                "created_at": observed_at,
                "request_hash": "5" * 64,
                "client_order_id": f"notify-{str(intent_id)[:16]}",
            },
        )
        lifecycle_at = datetime(2042, 1, 3, 0, 1, tzinfo=UTC)
        connection.execute(
            text(
                """
                INSERT INTO order_intent_events
                  (id, order_intent_id, event_version, state, reason_code,
                   event_hash, event_data, idempotency_key, occurred_at)
                VALUES (:id, :intent_id, 1, 'FILLED',
                        'BROKER_TERMINAL_ORDER_OBSERVED', :event_hash,
                        '{}'::jsonb, :idempotency_key, :occurred_at)
                """
            ),
            {
                "id": intent_event_id,
                "intent_id": intent_id,
                "event_hash": "6" * 64,
                "idempotency_key": f"notification-intent-event:{intent_event_id}",
                "occurred_at": lifecycle_at,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO paper_exit_events
                  (id, trade_plan_id, plan_decision_hash, event_version, phase,
                   previous_exit_hash, exit_hash, transition_hash, exit_snapshot,
                   command_hashes, action_hashes, discrepancy_codes,
                   idempotency_key, occurred_at)
                VALUES (:id, :plan_id, :decision_hash, 1, 'INITIAL_PROTECTION',
                        NULL, :exit_hash, :transition_hash, '{}'::jsonb,
                        '[]'::jsonb, '[]'::jsonb, '[]'::jsonb,
                        :idempotency_key, :occurred_at)
                """
            ),
            {
                "id": exit_event_id,
                "plan_id": plan_id,
                "decision_hash": "4" * 64,
                "exit_hash": "7" * 64,
                "transition_hash": "8" * 64,
                "idempotency_key": f"notification-exit-event:{exit_event_id}",
                "occurred_at": lifecycle_at,
            },
        )
        # Owner decision 3: a routine FILLED intent and INITIAL_PROTECTION phase are
        # digest-only by default and never reach the outbox.
        assert (
            PostgresNotificationRepository(factory).enqueue_paper_lifecycle_events(
                recipient_hash="a" * 64,
                not_before=observed_at,
                now=lifecycle_at,
            )
            == 0
        )
        assert (
            repository.enqueue_paper_lifecycle_events(
                recipient_hash="a" * 64,
                not_before=observed_at,
                now=lifecycle_at,
            )
            == 2
        )
        assert (
            repository.enqueue_paper_lifecycle_events(
                recipient_hash="a" * 64,
                not_before=observed_at,
                now=lifecycle_at,
            )
            == 0
        )
        lifecycle_rows = connection.execute(
            text(
                """
                SELECT source_type, priority, subject
                FROM notification_outbox
                WHERE source_id IN (:intent_event_id, :exit_event_id)
                ORDER BY source_type
                """
            ),
            {
                "intent_event_id": intent_event_id,
                "exit_event_id": exit_event_id,
            },
        ).all()
        assert lifecycle_rows == [
            (
                "PAPER_EXIT_EVENT",
                "P2",
                "[Swing Paper] Paper exit initial_protection — NOTIFY1",
            ),
            ("PAPER_INTENT_EVENT", "P2", "[Swing Paper] Paper filled — NOTIFY1"),
        ]
        with pytest.raises(DBAPIError):
            connection.execute(
                text(
                    """
                    UPDATE notification_delivery_events SET outcome_code = 'changed'
                    WHERE notification_id = :notification_id
                    """
                ),
                {"notification_id": pending.id},
            )
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()
