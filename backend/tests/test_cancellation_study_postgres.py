"""Isolated persistence evidence: append-only research never enters broker journals."""

import os
from dataclasses import asdict, replace
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from test_cancellation_study import _observe, _plan
from test_shadow_challenger import NOW

from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.persistence import PostgresChampionRepository
from swing_trading_assistant.strategy.cancellation_study_repository import (
    PostgresCancellationStudyRepository,
    _hash,
    _json,
)
from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowCohort,
    ShadowLifecycle,
    ShadowPlanState,
    ShadowRawCycleFacts,
)


@pytest.fixture
def calendar_factory(factory):
    with factory.kw["bind"].connect() as connection:
        transaction = connection.begin()
        scoped = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        with scoped.begin() as session:
            for offset in (0, 1, 2, 5, 7):
                day = NOW + timedelta(days=offset)
                session.execute(
                    text(
                        "INSERT INTO market_sessions "
                        "(session_date,open_at,close_at,source,calendar_version,ingested_at) "
                        "VALUES (:day,:open,:close,'alpaca','alpaca-v2',:ingested) "
                        "ON CONFLICT DO NOTHING"
                    ),
                    {
                        "day": day.date(),
                        "open": day.replace(hour=13, minute=30),
                        "close": day.replace(hour=20),
                        "ingested": NOW - timedelta(days=1),
                    },
                )
        PostgresChampionRepository(scoped).persist_calendar_coverage(
            sessions=tuple(
                MarketSession(
                    (NOW + timedelta(days=i)).date(),
                    (NOW + timedelta(days=i)).replace(hour=13, minute=30),
                    (NOW + timedelta(days=i)).replace(hour=20),
                )
                for i in (0, 1, 2, 5)
            ),
            requested_start=NOW.date() - timedelta(days=2),
            requested_end=NOW.date() + timedelta(days=5),
            recorded_at=NOW - timedelta(days=1),
        )
        try:
            yield scoped
        finally:
            transaction.rollback()


def test_closed_and_postclose_wait_are_noops_then_next_session_collects(calendar_factory):
    from test_shadow_runtime import _Intervals, _Quotes, _Repository, _snapshot, _worker

    from swing_trading_assistant.strategy.cancellation_study_runtime import (
        QualifiedAndStudyObserver,
    )
    from swing_trading_assistant.strategy.shadow_runtime import ShadowPlanCycleContext

    base, alternative = _seed(calendar_factory)
    repository = PostgresCancellationStudyRepository(calendar_factory)
    for at in (NOW.replace(hour=20, minute=10), NOW.replace(hour=23), NOW + timedelta(days=3)):
        assert not repository.select_cycle(
            now=at, reserved_plan_ids=(), reserved_symbols=(), max_plans=0
        )
    with calendar_factory() as session:
        assert (
            session.execute(
                text("SELECT count(*) FROM cancellation_study_gaps WHERE plan_id IN (:a,:b)"),
                {"a": base.id, "b": alternative.id},
            ).scalar_one()
            == 0
        )
    at = NOW + timedelta(days=1) - timedelta(minutes=5)

    class Contexts:
        def context_for_plan(self, **_):
            return ShadowPlanCycleContext(
                market_session=at.date(),
                regular_window_started_at=at.replace(hour=13, minute=30),
                regular_window_ended_at=at.replace(hour=20, minute=0),
                data_eligible=True,
                event_eligible=True,
                research_eligible=True,
                cash_eligible=True,
                exposure_eligible=True,
                event_snapshot_current=True,
                mandatory_event_exit_due=False,
            )

    observer = QualifiedAndStudyObserver(
        qualified=_Repository(()),
        study=repository,
        contexts=Contexts(),
        quotes=_Quotes(_snapshot(observed_at=at)),
        intervals=_Intervals(None),
        clock=lambda: at + timedelta(milliseconds=1),
    )
    observer.run(now=at, worker=_worker())
    with calendar_factory() as session:
        assert (
            session.execute(
                text("SELECT count(*) FROM cancellation_study_raw_cycles WHERE plan_id IN (:a,:b)"),
                {"a": base.id, "b": alternative.id},
            ).scalar_one()
            == 2
        )
        assert (
            session.execute(
                text("SELECT count(*) FROM cancellation_study_gaps WHERE plan_id IN (:a,:b)"),
                {"a": base.id, "b": alternative.id},
            ).scalar_one()
            == 0
        )


def test_position_same_minute_and_pending_settlement_never_fabricate_gaps(calendar_factory):
    from test_shadow_runtime import _Intervals, _Quotes, _Repository, _snapshot, _worker

    from swing_trading_assistant.strategy.cancellation_study_runtime import (
        QualifiedAndStudyObserver,
    )

    base, alternative = _seed(calendar_factory)
    repository = PostgresCancellationStudyRepository(calendar_factory)
    with calendar_factory.begin() as session:
        for plan in (base, alternative):
            repository._event(
                session,
                plan.id,
                ShadowLifecycle(
                    state=ShadowPlanState.OPEN,
                    entry_at=NOW - timedelta(minutes=1),
                    last_evidence_cutoff_at=NOW,
                ),
                NOW,
                None,
                None,
                {},
            )
    assert not repository.select_cycle(
        now=NOW + timedelta(seconds=30), reserved_plan_ids=(), reserved_symbols=(), max_plans=0
    )
    raw = replace(
        _raw(alternative),
        evidence_cutoff_at=NOW + timedelta(minutes=1),
        received_at=NOW + timedelta(minutes=1),
        interval_complete=False,
    )
    # Raw realtime proof is captured before its delayed minute exists.
    repository.capture_realtime_cycle(plan_id=alternative.id, facts=raw)
    for seconds in (61, 90, 16 * 60):
        due = repository.observation_due_cursors(now=NOW + timedelta(seconds=seconds))
        assert alternative.id not in {cursor.plan.id for cursor in due}

    class NoContext:
        def context_for_plan(self, **_):
            return None

    # Even after 16 minutes, missing settlement stays pending, not a gap.
    at = NOW + timedelta(minutes=18)
    observer = QualifiedAndStudyObserver(
        qualified=_Repository(()),
        study=repository,
        contexts=NoContext(),
        quotes=_Quotes(_snapshot(observed_at=at)),
        intervals=_Intervals(None),
        clock=lambda: at,
    )
    observer.run(now=at, worker=_worker())
    assert alternative.id in {raw.plan_id for raw in repository.pending_settlements(now=at)}
    with calendar_factory() as session:
        assert (
            session.execute(
                text("SELECT count(*) FROM cancellation_study_gaps WHERE plan_id=:id"),
                {"id": alternative.id},
            ).scalar_one()
            == 0
        )
        # A different due position missing real evidence still records a gap.
        assert (
            session.execute(
                text("SELECT count(*) FROM cancellation_study_gaps WHERE plan_id=:id"),
                {"id": base.id},
            ).scalar_one()
            > 0
        )


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires isolated migrated PostgreSQL",
)


@pytest.fixture
def factory():
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        yield sessionmaker(bind=engine)
    finally:
        engine.dispose()


def _seed(factory):
    challenger = _plan()
    baseline = replace(challenger, id=uuid4(), cohort=ShadowCohort.BASE)
    with factory.begin() as session:
        session.execute(
            text(
                "INSERT INTO cancellation_study_manifests "
                "(id,manifest_hash,manifest,enabled_at) "
                "VALUES (:id,:hash,CAST(:value AS jsonb),:at)"
            ),
            {
                "id": challenger.program.id,
                "hash": challenger.program.program_hash,
                "value": _json(asdict(challenger.program)),
                "at": challenger.program.frozen_at,
            },
        )
        for plan in (baseline, challenger):
            session.execute(
                text(
                    "INSERT INTO cancellation_study_plans "
                    "(id,study_id,production_plan_id,instrument_id,cohort,signal_session,"
                    "selection_rank,plan_hash,plan,enrolled_at) VALUES "
                    "(:id,:study,:production,:instrument,:cohort,:day,1,:hash,"
                    "CAST(:value AS jsonb),:at)"
                ),
                {
                    "id": plan.id,
                    "study": plan.program.id,
                    "production": uuid4(),
                    "instrument": uuid4(),
                    "cohort": plan.cohort.value,
                    "day": plan.signal_session,
                    "hash": _hash(asdict(plan)),
                    "value": _json(asdict(plan)),
                    "at": plan.program.frozen_at,
                },
            )
    return baseline, challenger


def _raw(plan, last="97", sequence=1):
    observation = _observe(
        plan, last=last, sequence=sequence, previous=None if sequence == 1 else "a" * 64
    )
    values = {
        key: getattr(observation, key)
        for key in ShadowRawCycleFacts.__dataclass_fields__
        if hasattr(observation, key)
    }
    return ShadowRawCycleFacts(
        **values, event_snapshot_current=True, mandatory_event_exit_due=False
    )


def test_missing_weekday_between_calendar_rows_is_not_proof_of_closure(calendar_factory):
    base, alternative = _seed(calendar_factory)
    repository = PostgresCancellationStudyRepository(calendar_factory)
    # Tuesday is missing between persisted Monday/Wednesday, outside the complete
    # range receipt. Calendar uncertainty remains due/unknown, not a no-op.
    due = repository.observation_due_cursors(now=NOW + timedelta(days=6))
    assert {base.id, alternative.id}.issubset({cursor.plan.id for cursor in due})


def test_independent_after_baseline_cancel_restart_idempotent(factory):
    base, challenger = _seed(factory)
    repository = PostgresCancellationStudyRepository(factory)
    canceled = repository.append_cycle_facts(plan_id=base.id, facts=_raw(base))
    assert canceled.state is ShadowPlanState.CANCELED
    waiting = repository.append_cycle_facts(plan_id=challenger.id, facts=_raw(challenger))
    assert waiting.state is ShadowPlanState.WAITING
    repository = PostgresCancellationStudyRepository(factory)
    assert repository.append_cycle_facts(plan_id=challenger.id, facts=_raw(challenger)) == waiting
    ids = {cursor.plan.id for cursor in repository.pending_plan_cursors(now=NOW)}
    assert challenger.id in ids and base.id not in ids
    with pytest.raises(ValueError, match="Conflicting raw"):
        repository.append_cycle_facts(plan_id=challenger.id, facts=_raw(challenger, last="96"))
    with factory() as session:
        assert (
            session.execute(
                text("SELECT count(*) FROM cancellation_study_events WHERE plan_id=:id"),
                {"id": challenger.id},
            ).scalar_one()
            == 1
        )
        assert session.execute(text("SELECT count(*) FROM broker_orders")).scalar_one() == 0


def test_capacity_gaps_durable_and_not_fabricated_observations(factory):
    base, challenger = _seed(factory)
    repository = PostgresCancellationStudyRepository(factory)
    at = NOW + timedelta(minutes=3)
    assert (
        repository.select_cycle(now=at, reserved_plan_ids=(), reserved_symbols=(), max_plans=0)
        == ()
    )
    with pytest.raises(ValueError, match="budget changed"):
        repository.select_cycle(now=at, reserved_plan_ids=(), reserved_symbols=(), max_plans=48)
    with factory() as session:
        assert (
            session.execute(
                text(
                    "SELECT count(*) FROM cancellation_study_gaps "
                    "WHERE plan_id IN (:a,:b) AND observed_at=:at"
                ),
                {"a": base.id, "b": challenger.id, "at": at},
            ).scalar_one()
            == 2
        )
        assert (
            session.execute(
                text("SELECT count(*) FROM cancellation_study_events WHERE plan_id IN (:a,:b)"),
                {"a": base.id, "b": challenger.id},
            ).scalar_one()
            == 0
        )


def test_evidence_append_only_and_expiry_unknown(factory):
    base, challenger = _seed(factory)
    repository = PostgresCancellationStudyRepository(factory)
    repository.expire_waiting_plans(now=base.paper_plan.expires_at + timedelta(seconds=1))
    with factory() as session:
        state = session.execute(
            text("SELECT lifecycle->>'state' FROM cancellation_study_events WHERE plan_id=:id"),
            {"id": challenger.id},
        ).scalar_one()
        assert state == "INCOMPLETE"
    with pytest.raises(DBAPIError), factory.begin() as session:
        session.execute(text("DELETE FROM cancellation_study_plans WHERE id=:id"), {"id": base.id})
    with pytest.raises(DBAPIError), factory.begin() as session:
        session.execute(text("TRUNCATE cancellation_study_gaps"))


def test_manifest_rejects_unverified_calendar(factory):
    plan = _plan()
    with pytest.raises(ValueError, match="15 expected"):
        PostgresCancellationStudyRepository(factory).freeze_manifest(plan.program)


def test_gap_then_eligible_quote_does_not_invent_entry(factory):
    _, challenger = _seed(factory)
    repository = PostgresCancellationStudyRepository(factory)
    repository.record_gap(plan_ids=(challenger.id,), now=NOW, reason="CAPTURE_CAPACITY")
    lifecycle = repository.append_cycle_facts(
        plan_id=challenger.id, facts=_raw(challenger, last="100")
    )
    assert lifecycle.state is ShadowPlanState.INCOMPLETE
    assert lifecycle.entry_at is None and lifecycle.entry_decided_at is None
    assert lifecycle.entry_price is None and lifecycle.quantity == 0
    assert challenger.id in {cursor.plan.id for cursor in repository.pending_plan_cursors(now=NOW)}


def test_two_phase_capture_retains_original_context_and_prevents_second_pending(factory):
    from swing_trading_assistant.strategy.shadow_challenger import ShadowLifecycle

    _, challenger = _seed(factory)
    repository = PostgresCancellationStudyRepository(factory)
    with factory.begin() as session:
        repository._event(
            session, challenger.id, ShadowLifecycle(state=ShadowPlanState.OPEN), NOW, None, None, {}
        )
    raw = _raw(challenger)
    pending = repository.capture_realtime_cycle(plan_id=challenger.id, facts=raw)
    assert pending.facts == raw
    assert pending in repository.pending_settlements(now=NOW + timedelta(minutes=1))
    assert repository.capture_realtime_cycle(plan_id=challenger.id, facts=raw) == pending
    with pytest.raises(ValueError, match="remains unsettled"):
        repository.capture_realtime_cycle(plan_id=challenger.id, facts=_raw(challenger, sequence=2))


def test_incomplete_collection_keeps_ordered_chain_without_new_entry(factory):
    _, challenger = _seed(factory)
    repository = PostgresCancellationStudyRepository(factory)
    first = repository.append_cycle_facts(
        plan_id=challenger.id, facts=replace(_raw(challenger, last="100"), worker_healthy=False)
    )
    assert first.state is ShadowPlanState.INCOMPLETE
    second = repository.append_cycle_facts(
        plan_id=challenger.id, facts=_raw(challenger, last="100", sequence=2)
    )
    assert second.state is ShadowPlanState.INCOMPLETE
    assert second.last_sequence == first.last_sequence + 1
    assert second.last_observation_hash != first.last_observation_hash
    assert second.source_observation_hashes[-1] == second.last_observation_hash
    assert len(second.source_observation_hashes) == 1
    assert (
        repository.append_cycle_facts(
            plan_id=challenger.id, facts=_raw(challenger, last="100", sequence=2)
        )
        == second
    )
    assert second.entry_at is None and second.entry_decided_at is None


def test_unknown_prior_entry_path_does_not_release_branch_capacity(factory):
    _, challenger = _seed(factory)
    repository = PostgresCancellationStudyRepository(factory)
    repository.append_cycle_facts(
        plan_id=challenger.id, facts=replace(_raw(challenger, last="100"), worker_healthy=False)
    )
    next_plan = replace(challenger, id=uuid4(), selection_rank=2)
    with factory.begin() as session:
        session.execute(
            text(
                "INSERT INTO cancellation_study_plans "
                "(id,study_id,production_plan_id,instrument_id,cohort,signal_session,"
                "selection_rank,plan_hash,plan,enrolled_at) VALUES "
                "(:id,:study,:production,:instrument,:cohort,:day,2,:hash,"
                "CAST(:value AS jsonb),:at)"
            ),
            {
                "id": next_plan.id,
                "study": next_plan.program.id,
                "production": uuid4(),
                "instrument": uuid4(),
                "cohort": next_plan.cohort.value,
                "day": next_plan.signal_session,
                "hash": _hash(asdict(next_plan)),
                "value": _json(asdict(next_plan)),
                "at": next_plan.program.frozen_at,
            },
        )
    result = repository.append_cycle_facts(plan_id=next_plan.id, facts=_raw(next_plan, last="100"))
    assert result.state is ShadowPlanState.WAITING
    assert "STUDY_BRANCH_CAPACITY_UNCERTAIN" in result.reason_codes
    assert result.entry_decided_at is None


def test_ps_071_future_calendar_persists_only_upcoming_attributable_sessions(factory):
    with factory.kw["bind"].connect() as connection:
        transaction = connection.begin()
        scoped = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        try:
            sessions = tuple(
                MarketSession(
                    (NOW + timedelta(days=offset)).date(),
                    (NOW + timedelta(days=offset)).replace(hour=13, minute=30),
                    (NOW + timedelta(days=offset)).replace(hour=20),
                )
                for offset in range(-2, 45)
            )
            recorded_at = NOW.replace(hour=21)
            PostgresChampionRepository(scoped).persist_future_calendar(
                sessions=sessions, recorded_at=recorded_at
            )
            with scoped() as session:
                rows = session.execute(
                    text(
                        "SELECT count(*) FILTER (WHERE open_at > :at), "
                        "count(*) FILTER (WHERE session_date BETWEEN :start AND :today) "
                        "FROM market_sessions WHERE ingested_at = :at"
                    ),
                    {
                        "at": recorded_at,
                        "start": (NOW - timedelta(days=2)).date(),
                        "today": NOW.date(),
                    },
                ).one()
            assert rows[0] == 44
            assert rows[1] == 0
            with pytest.raises(ValueError):
                PostgresChampionRepository(scoped).persist_future_calendar(
                    sessions=(replace(sessions[-1], source="other"),), recorded_at=recorded_at
                )
        finally:
            transaction.rollback()
