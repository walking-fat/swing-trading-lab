"""Real repository execution contracts, isolated by an outer rollback."""

from __future__ import annotations

import os
import uuid
from dataclasses import asdict, fields, replace
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import MetaData, Table, create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from test_shadow_qualification import _execution_fixture

from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowCohort,
    ShadowEvaluation,
    ShadowIntervalSettlementFacts,
    ShadowPlanState,
    ShadowRawCycleFacts,
    ShadowValuationMark,
    shadow_evaluation_id,
    shadow_interval_evidence_hash,
    shadow_plan_id,
)
from swing_trading_assistant.strategy.shadow_qualification import (
    ShadowEvidenceError,
    _verify_lifecycles,
    replay_plan_lifecycle,
)
from swing_trading_assistant.strategy.shadow_repository import PostgresShadowChallengerRepository

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)


def _seed_plan(connection, plan):
    """Seed validated planning prerequisites; execute all cycles through the repository."""
    metadata = MetaData()

    def insert(name, values):
        table = Table(name, metadata, autoload_with=connection)
        connection.execute(table.insert().values(**values))

    program = plan.program
    created = program.frozen_at
    report_id = uuid.uuid4()
    identity = {
        "model": "test-model",
        "reasoning_effort": "medium",
        "prompt_version": report_id.hex[:20],
        "source_set_hash": "1" * 64,
        "response_id": str(report_id),
        "input_tokens": 1,
        "output_tokens": 1,
        "created_at": created,
    }
    insert(
        "advisor_reports",
        {
            **identity,
            "id": report_id,
            "signal_session": created.date(),
            "as_of": created,
            "strategy_id": program.strategy_id,
            "strategy_version": program.base_strategy_version,
            "report_hash": report_id.hex * 2,
            "report": {},
        },
    )
    insert(
        "strategy_hypotheses",
        {
            **identity,
            "id": program.hypothesis_id,
            "source_report_id": report_id,
            "schema_version": "1.0",
            "family": "trend_pullback_v1",
            "base_strategy_id": program.strategy_id,
            "base_strategy_version": program.base_strategy_version,
            "base_parameter_hash": program.base_parameter_hash,
            "hypothesis_hash": program.hypothesis_id.hex * 2,
            "hypothesis": {"parameters": program.challenger_parameters},
            "complete": True,
            "executable": False,
        },
    )
    insert(
        "strategy_trials",
        {
            "id": program.source_trial_id,
            "hypothesis_id": program.hypothesis_id,
            "evaluator_version": "trend-pullback-daily-replay-v4",
            "data_cutoff": created.date(),
            "source_set_hash": "2" * 64,
            "trial_hash": program.historical_evidence_hash,
            "status": "INCOMPLETE",
            "reason_codes": [],
            "metrics": {},
            "promotable": False,
            "complete": True,
            "created_at": created,
        },
    )
    insert(
        "paper_shadow_challenger_programs",
        {
            **asdict(program),
            "program_hash": program.program_hash,
            "state": "FROZEN",
            "paper_authority": False,
            "live_authority": False,
            "created_at": created,
        },
    )
    instrument_id = connection.execute(
        text("SELECT id FROM instruments WHERE symbol=:symbol"),
        {"symbol": plan.paper_plan.symbol},
    ).scalar_one_or_none()
    if instrument_id is None:
        instrument_id = uuid.uuid4()
        insert(
            "instruments",
            {
                "id": instrument_id,
                "symbol": plan.paper_plan.symbol,
                "asset_type": "EQUITY",
                "exchange": "NYSE",
                "created_at": created,
            },
        )
    return ShadowEvaluation(
        id=plan.source_evaluation_id,
        program_id=program.id,
        cohort=plan.cohort,
        instrument_id=instrument_id,
        symbol=plan.paper_plan.symbol,
        signal_session=plan.signal_session,
        parameter_hash=plan.parameter_hash,
        input_hash="4" * 64,
        decision_hash=plan.source_evaluation_hash,
        status="ACCEPTED",
        decision_snapshot={},
        source_bar_hashes=tuple(f"{index:064x}" for index in range(252)),
        universe_release_hash=plan.universe_release_hash,
        market_calendar_hash=plan.market_calendar_hash,
    )


def _interval(start, end, *, delayed=False):
    provider, feed, coverage = (
        ("MASSIVE_MINUTE_BARS", "CONSOLIDATED", "CONSOLIDATED_MINUTE")
        if delayed
        else ("ALPACA_MARKET_DATA", "iex", "IEX")
    )
    values = {
        "interval_started_at": start,
        "interval_ended_at": end,
        "interval_low_trade": Decimal("93") if delayed else Decimal("99.02"),
        "interval_min_ask": Decimal("99.03"),
        "interval_min_ask_at": start + timedelta(seconds=1),
        "interval_provider": provider,
        "interval_feed": feed,
        "interval_market_coverage": coverage,
        "interval_page_hashes": ("5" * 64,),
        "interval_event_hashes": ("6" * 64,),
        "interval_event_count": 2,
    }
    values["interval_evidence_hash"] = shadow_interval_evidence_hash(
        provider=provider,
        feed=feed,
        market_coverage=coverage,
        requested_start=start,
        requested_end=end,
        page_hashes=values["interval_page_hashes"],
        event_hashes=values["interval_event_hashes"],
        event_count=2,
        low_trade=values["interval_low_trade"],
        min_ask=values["interval_min_ask"],
        min_ask_at=values["interval_min_ask_at"],
    )
    return values


def test_repository_entry_fill_restart_settlement_and_strict_replay(monkeypatch) -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    with engine.connect() as connection, connection.begin() as transaction:
        plan, observation = _execution_fixture()
        evaluation = _seed_plan(connection, plan)
        factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        repository = PostgresShadowChallengerRepository(factory)
        assert repository.append_evaluation(
            evaluation, created_at=plan.program.frozen_at + timedelta(seconds=1)
        )
        assert repository.append_plan(
            plan, created_at=plan.program.frozen_at + timedelta(seconds=2)
        )
        base = ShadowRawCycleFacts(
            **{
                **{
                    field.name: getattr(observation, field.name)
                    for field in fields(ShadowRawCycleFacts)
                    if field.name not in {"event_snapshot_current", "mandatory_event_exit_due"}
                },
                "event_snapshot_current": True,
                "mandatory_event_exit_due": False,
                "event_snapshot_source_at": observation.evidence_cutoff_at - timedelta(seconds=1),
                "event_snapshot_hash": "7" * 64,
            }
        )
        # WAITING: below the trigger; this is also the legacy empty raw-interval shape.
        waiting = repository.append_cycle_facts(plan_id=plan.id, facts=base)
        assert waiting.state is ShadowPlanState.WAITING
        decision_at = base.evidence_cutoff_at + timedelta(seconds=30)
        decision = replace(
            base,
            evidence_cutoff_at=decision_at,
            received_at=decision_at + timedelta(seconds=1),
            activation=replace(
                base.activation,
                observed_at=decision_at,
                quote_at=decision_at,
                last_trade_at=decision_at,
                last_trade=Decimal("99.02"),
                bid=Decimal("99.01"),
                ask=Decimal("99.03"),
            ),
        )
        pending = repository.append_cycle_facts(plan_id=plan.id, facts=decision)
        assert pending.state is ShadowPlanState.ENTRY_PENDING
        fill_at = decision_at + timedelta(seconds=30)
        fill = replace(
            decision,
            evidence_cutoff_at=fill_at,
            received_at=fill_at + timedelta(seconds=1),
            activation=replace(
                decision.activation, observed_at=fill_at, quote_at=fill_at, last_trade_at=fill_at
            ),
            interval_complete=True,
            **_interval(decision_at, fill_at),
        )
        opened = repository.append_cycle_facts(plan_id=plan.id, facts=fill)
        assert opened.state is ShadowPlanState.OPEN
        assert opened.entry_at is not None and opened.entry_at > pending.entry_decided_at
        cutoff = fill_at + timedelta(minutes=1)
        capture = replace(
            decision,
            evidence_cutoff_at=cutoff,
            received_at=cutoff + timedelta(seconds=1),
            activation=replace(
                decision.activation, observed_at=cutoff, quote_at=cutoff, last_trade_at=cutoff
            ),
        )
        raw = repository.capture_realtime_cycle(plan_id=plan.id, facts=capture)
        # A new repository/session reads durable frozen facts, not process-local state.
        restarted = PostgresShadowChallengerRepository(factory)
        settlement_at = cutoff + timedelta(minutes=16)
        durable = restarted.pending_settlements(now=settlement_at)
        assert tuple(item.id for item in durable) == (raw.id,)
        with pytest.raises(ValueError, match="cutoff changed"):
            restarted.finalize_cycle(
                raw_cycle_id=raw.id,
                settlement=ShadowIntervalSettlementFacts(
                    settled_at=settlement_at,
                    **_interval(fill_at, cutoff + timedelta(minutes=1), delayed=True),
                ),
            )
        settled = restarted.finalize_cycle(
            raw_cycle_id=raw.id,
            settlement=ShadowIntervalSettlementFacts(
                settled_at=settlement_at,
                **_interval(fill_at, cutoff, delayed=True),
            ),
        )
        assert settled.state is ShadowPlanState.CLOSED
        assert restarted.pending_settlements(now=settlement_at) == ()
        with factory() as session:
            _verify_lifecycles(session, program=plan.program, plans=(plan,), cutoff=settlement_at)
        outcome = (
            connection.execute(
                text("SELECT * FROM paper_shadow_challenger_outcomes WHERE shadow_plan_id=:id"),
                {"id": plan.id},
            )
            .mappings()
            .one()
        )
        for column in (
            "entry_price",
            "exit_price",
            "realized_r",
            "gross_return",
            "maximum_drawdown_r",
        ):
            assert outcome[column] == getattr(settled, column)
            assert (
                connection.execute(
                    text(
                        "SELECT numeric_scale FROM information_schema.columns "
                        "WHERE table_name='paper_shadow_challenger_outcomes' "
                        "AND column_name=:column"
                    ),
                    {"column": column},
                ).scalar_one()
                is None
            )
        assert (
            connection.execute(
                text(
                    "SELECT count(*) FROM paper_shadow_challenger_outcomes WHERE shadow_plan_id=:id"
                ),
                {"id": plan.id},
            ).scalar_one()
            == 1
        )

        def rows(table):
            return [
                dict(row)
                for row in connection.execute(
                    text(f"SELECT * FROM {table} WHERE shadow_plan_id=:id ORDER BY sequence"),
                    {"id": plan.id},
                ).mappings()
            ]

        raw_rows = rows("paper_shadow_challenger_raw_cycles")
        observations = rows("paper_shadow_challenger_observations")
        events = rows("paper_shadow_challenger_lifecycle_events")
        claims = [
            dict(row)
            for row in connection.execute(
                text("SELECT * FROM paper_shadow_challenger_entry_claims WHERE chosen_plan_id=:id"),
                {"id": plan.id},
            ).mappings()
        ]
        assert raw_rows[0]["entry_interval_snapshot"] == {}
        assert raw_rows[2]["entry_interval_snapshot"]["interval_complete"] is True
        assert raw_rows[3]["entry_interval_snapshot"] == {}
        with pytest.raises(DBAPIError), connection.begin_nested():
            connection.execute(
                text(
                    "UPDATE paper_shadow_challenger_raw_cycles "
                    "SET entry_interval_snapshot='{}'::jsonb WHERE id=:id"
                ),
                {"id": raw_rows[2]["id"]},
            )
        assert (
            replay_plan_lifecycle(
                plan=plan,
                raw_cycles=raw_rows,
                observations=observations,
                events=events,
                claims=claims,
            )
            == settled
        )
        tampered = [dict(row) for row in raw_rows]
        tampered[2]["entry_interval_snapshot"] = {
            **tampered[2]["entry_interval_snapshot"],
            "interval_min_ask": "0.01",
        }
        with pytest.raises(ShadowEvidenceError, match="hash does not reproduce"):
            replay_plan_lifecycle(
                plan=plan,
                raw_cycles=tampered,
                observations=observations,
                events=events,
                claims=claims,
            )
        # A second, finally canceled cohort plan contributes a legitimate
        # asynchronous point while the first plan is OPEN. Exercise actual DB
        # discovery -> immutable mark -> portfolio rebuild, not a permissive fake.
        other_evaluation = replace(
            evaluation,
            id=shadow_evaluation_id(
                program_id=plan.program.id, cohort=ShadowCohort.CHALLENGER,
                instrument_id=evaluation.instrument_id, signal_session=evaluation.signal_session,
            ),
            cohort=ShadowCohort.CHALLENGER,
            parameter_hash=plan.program.challenger_parameter_hash,
        )
        other_plan = replace(
            plan,
            id=shadow_plan_id(
                program_id=plan.program.id, cohort=ShadowCohort.CHALLENGER,
                decision_hash=plan.paper_plan.decision_hash,
            ),
            cohort=ShadowCohort.CHALLENGER,
            parameter_hash=plan.program.challenger_parameter_hash,
            source_evaluation_id=other_evaluation.id,
        )
        assert repository.append_evaluation(
            other_evaluation, created_at=plan.program.frozen_at + timedelta(seconds=1)
        )
        assert repository.append_plan(
            other_plan, created_at=plan.program.frozen_at + timedelta(seconds=2)
        )
        middle = fill_at + timedelta(seconds=30)
        companion = replace(
            base, evidence_cutoff_at=middle, received_at=middle + timedelta(seconds=1),
            activation=replace(
                base.activation, observed_at=middle, quote_at=middle, last_trade_at=middle,
            ),
        )
        assert repository.append_cycle_facts(
            plan_id=other_plan.id, facts=companion
        ).state is ShadowPlanState.WAITING
        assert repository.append_cycle_facts(
            plan_id=other_plan.id,
            facts=replace(
                companion, evidence_cutoff_at=cutoff,
                received_at=cutoff + timedelta(seconds=1),
                activation=replace(
                    companion.activation, observed_at=cutoff, quote_at=cutoff,
                    last_trade_at=cutoff, last_trade=Decimal("101"),
                    bid=Decimal("100.99"), ask=Decimal("101.01"),
                ),
            ),
        ).state is ShadowPlanState.CANCELED
        assert repository.equity_curves(program_id=plan.program.id, cutoff=settlement_at)[0] == ()
        # Authority selection is tested separately; all valuation discovery SQL,
        # lifecycle inputs, mark writes and equity reads below are real.
        monkeypatch.setattr(repository, "active_program", lambda: plan.program)
        requests = repository.pending_valuation_requests(now=settlement_at)
        assert len(requests) == 1 and requests[0].point_at == middle
        mark = ShadowValuationMark(
            **asdict(requests[0]), price=Decimal("120"), trade_at=middle - timedelta(seconds=1),
            requested_start=middle - timedelta(seconds=60), requested_end=middle,
            provider="ALPACA_MARKET_DATA", feed="iex", page_hashes=("9" * 64,),
            source_hash="8" * 64, queried_at=settlement_at,
        )
        assert repository.append_valuation_mark(mark)
        assert not repository.append_valuation_mark(mark)
        assert repository.pending_valuation_requests(now=settlement_at) == ()
        curves = repository.equity_curves(program_id=plan.program.id, cutoff=settlement_at)
        assert curves[0] and curves[1]
        at_middle = next(point for point in curves[0] if point.observed_at == middle)
        assert at_middle.equity == plan.program.initial_equity + (
            Decimal(opened.remaining_quantity) * (mark.price - opened.entry_price)
        )
        assert repository.equity_curves(
            program_id=plan.program.id, cutoff=settlement_at - timedelta(microseconds=1)
        )[0] == ()  # The later-fetched mark cannot rewrite an earlier assessment.
        with pytest.raises(DBAPIError), connection.begin_nested():
            connection.execute(text(
                "UPDATE paper_shadow_challenger_valuation_marks "
                "SET mark_snapshot='{}'::jsonb WHERE program_id=:id"
            ), {"id": plan.program.id})
        transaction.rollback()
    engine.dispose()
