"""Real PostgreSQL checks for immutable conditional Shadow observations."""

from __future__ import annotations

import os
import uuid
from dataclasses import fields, replace
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import MetaData, Table, create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from test_shadow_postgres_integration import _interval, _seed_plan
from test_shadow_qualification import _execution_fixture

from swing_trading_assistant.planning import build_paper_trade_plan
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowCohort,
    ShadowIntervalSettlementFacts,
    ShadowPlanState,
    ShadowRawCycleFacts,
    shadow_plan_id,
)
from swing_trading_assistant.strategy.shadow_qualification import _verify_lifecycles
from swing_trading_assistant.strategy.shadow_repository import (
    PostgresShadowChallengerRepository,
    _conditional_close_evidence,
    _load_plan,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires PostgreSQL",
)


def _fixture():
    parameters = replace(BASELINE_RELEASE.parameters, exit_policy="conditional-hold-v1")
    release = replace(
        BASELINE_RELEASE, parameters=parameters, parameter_hash=parameters.parameter_hash
    )

    def build(**kwargs):
        return build_paper_trade_plan(**kwargs, release=release)

    with patch("test_shadow_qualification.build_paper_trade_plan", build):
        plan, observation = _execution_fixture()
    program = replace(
        plan.program,
        challenger_parameters=parameters.as_json_value(),
        challenger_parameter_hash=parameters.parameter_hash,
    )
    plan = replace(
        plan,
        program=program,
        cohort=ShadowCohort.CHALLENGER,
        parameter_hash=parameters.parameter_hash,
        id=shadow_plan_id(
            program_id=program.id,
            cohort=ShadowCohort.CHALLENGER,
            decision_hash=plan.paper_plan.decision_hash,
        ),
    )
    return plan, observation


def _insert(connection, name, **values):
    table = Table(name, MetaData(), autoload_with=connection)
    connection.execute(table.insert().values(**values))


def _bar(connection, instrument, session, close_at, price, known_at, *, revision=False):
    digest = uuid.uuid4().hex * 2
    raw_id = uuid.uuid4()
    _insert(
        connection,
        "raw_provider_payloads",
        id=raw_id,
        provider="massive",
        endpoint="test",
        content_hash=digest,
        retrieved_at=known_at,
        payload={},
    )
    values = dict(
        id=uuid.uuid4(),
        instrument_id=instrument,
        session_date=session,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=1000,
        provider="massive",
        adjustment_basis="split_adjusted",
        provider_timestamp=close_at,
        raw_content_hash=digest,
        raw_payload_id=raw_id,
    )
    values["observed_at" if revision else "ingested_at"] = known_at
    _insert(connection, "daily_bar_revisions" if revision else "daily_bars", **values)
    return digest


@pytest.mark.parametrize("gap", [False, True])
def test_conditional_shadow_capture_settlement_restart_and_point_in_time_evidence(gap):
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection, connection.begin() as transaction:
        plan, observation = _fixture()
        evaluation = _seed_plan(connection, plan)
        factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        repo = PostgresShadowChallengerRepository(factory)
        assert repo.append_evaluation(
            evaluation, created_at=plan.program.frozen_at + timedelta(seconds=1)
        )
        assert repo.append_plan(plan, created_at=plan.program.frozen_at + timedelta(seconds=2))
        with factory() as session:
            loaded = _load_plan(session, plan.id)
        assert loaded.paper_plan == plan.paper_plan
        assert loaded.paper_plan.exit_lifecycle.exit_policy == "conditional-hold-v1"
        stored = connection.execute(
            text("SELECT plan_snapshot FROM paper_shadow_challenger_plans WHERE id=:id"),
            {"id": plan.id},
        ).scalar_one()
        assert stored["exit_lifecycle"]["exit_policy"] == "conditional-hold-v1"
        with pytest.raises(DBAPIError), connection.begin_nested():
            connection.execute(
                text(
                    "UPDATE paper_shadow_challenger_plans "
                    "SET plan_snapshot='{}'::jsonb WHERE id=:id"
                ),
                {"id": plan.id},
            )

        cutoff = observation.evidence_cutoff_at
        closes, hashes = [], []
        # Eight calendar sessions: one extra older session, six exact predecessors,
        # and current day. Missing one predecessor must never use the extra old bar.
        for offset in range(-7, 1):
            close_at = (cutoff + timedelta(days=offset)).replace(hour=20, minute=0, second=0)
            session_date = close_at.date()
            connection.execute(
                text("""
                INSERT INTO market_sessions
                    (session_date,open_at,close_at,source,calendar_version,ingested_at)
                VALUES (:day,:open,:close,'test','test',:known)
                ON CONFLICT (session_date) DO NOTHING
            """),
                dict(
                    day=session_date,
                    open=close_at - timedelta(hours=6, minutes=30),
                    close=close_at,
                    known=cutoff - timedelta(days=20),
                ),
            )
            if gap and offset == -3:
                continue
            price = Decimal(107 + offset) if offset < 0 else Decimal(900)
            digest = _bar(
                connection,
                evaluation.instrument_id,
                session_date,
                close_at,
                price,
                cutoff - timedelta(minutes=2),
            )
            if offset in range(-6, 0):
                closes.append(price)
                hashes.append(digest)
        prior_close = (cutoff - timedelta(days=1)).replace(hour=20, minute=0, second=0)
        # A known revision wins; a later-arriving revision must not enter delayed settlement.
        revision_hash = _bar(
            connection,
            evaluation.instrument_id,
            prior_close.date(),
            prior_close,
            Decimal(107),
            cutoff - timedelta(minutes=1),
            revision=True,
        )
        _bar(
            connection,
            evaluation.instrument_id,
            prior_close.date(),
            prior_close,
            Decimal(999),
            cutoff + timedelta(minutes=10),
            revision=True,
        )
        if not gap:
            closes[-1], hashes[-1] = Decimal(107), revision_hash
        with factory() as session:
            evidence = _conditional_close_evidence(
                session, plan_id=plan.id, market_session=cutoff.date(), evidence_cutoff_at=cutoff
            )
        assert evidence["completed_closes_expected_at"] == prior_close
        if gap:
            assert "completed_closes" not in evidence
        else:
            assert evidence["completed_closes"] == tuple(closes)
            assert evidence["completed_close_source_hashes"] == tuple(hashes)

        base = ShadowRawCycleFacts(
            **{
                **{
                    f.name: getattr(observation, f.name)
                    for f in fields(ShadowRawCycleFacts)
                    if f.name not in {"event_snapshot_current", "mandatory_event_exit_due"}
                },
                "event_snapshot_current": True,
                "mandatory_event_exit_due": False,
                "event_snapshot_source_at": cutoff - timedelta(seconds=1),
                "event_snapshot_hash": "7" * 64,
            }
        )
        assert repo.append_cycle_facts(plan_id=plan.id, facts=base).state is ShadowPlanState.WAITING
        decision_at = cutoff + timedelta(seconds=30)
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
        assert (
            repo.append_cycle_facts(plan_id=plan.id, facts=decision).state
            is ShadowPlanState.ENTRY_PENDING
        )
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
        assert repo.append_cycle_facts(plan_id=plan.id, facts=fill).state is ShadowPlanState.OPEN
        settle_cutoff = fill_at + timedelta(minutes=1)
        capture = replace(
            decision,
            evidence_cutoff_at=settle_cutoff,
            received_at=settle_cutoff + timedelta(seconds=1),
            activation=replace(
                decision.activation,
                observed_at=settle_cutoff,
                quote_at=settle_cutoff,
                last_trade_at=settle_cutoff,
            ),
        )
        raw = repo.capture_realtime_cycle(plan_id=plan.id, facts=capture)
        restarted = PostgresShadowChallengerRepository(factory)
        settled_at = settle_cutoff + timedelta(minutes=16)
        result = restarted.finalize_cycle(
            raw_cycle_id=raw.id,
            settlement=ShadowIntervalSettlementFacts(
                settled_at=settled_at, **_interval(fill_at, settle_cutoff, delayed=True)
            ),
        )
        assert result.state is ShadowPlanState.CLOSED
        context = connection.execute(
            text("""
            SELECT settlement_context FROM paper_shadow_challenger_observations
            WHERE shadow_plan_id=:id ORDER BY sequence DESC LIMIT 1
        """),
            {"id": plan.id},
        ).scalar_one()
        assert context["completed_closes_expected_at"] == str(prior_close)
        assert tuple(Decimal(v) for v in context["completed_closes"]) == (
            () if gap else tuple(closes)
        )
        with factory() as session:
            _verify_lifecycles(session, program=plan.program, plans=(loaded,), cutoff=settled_at)
        transaction.rollback()
    engine.dispose()
