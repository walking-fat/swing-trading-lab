"""W-47 Part B switch-release fixes on PostgreSQL (design note 20.8.2 and 20.4).

Real planner cycles where the finding was about the cycle's order (fix 1, fix 3), both
maturation passes with the real refresh (fix 2). Real dates as in w47b_support; every
fixture rolls back or uses a throwaway database.
"""

from __future__ import annotations

import functools
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from test_champion_workflow import NEW_YORK
from w47b_runner import Crash, cycle, universe_arguments
from w47b_support import (
    CUT,
    HISTORY,
    KILL,
    PAUSE,
    SESSIONS,
    SIGNAL,
    database,
    freeze,
    postgres,
    seed_baseline,
    store_market_sessions,
    switch_on,
)

from swing_trading_assistant.deployed_revision import REVISION_ENVIRONMENT_KEY
from swing_trading_assistant.evaluation_only import (
    CUT_MODE_EVALUATION_ONLY,
    CUT_MODE_PUBLICATION,
    CUT_REVISION_CHANGED,
    SourceIdentity,
)
from swing_trading_assistant.persistence import PostgresChampionRepository
from swing_trading_assistant.persistence import evaluation_cut as cuts
from swing_trading_assistant.strategy.release import BASELINE_RELEASE, StrategyRelease

pytestmark = postgres

IDENTITY = SourceIdentity.for_release(BASELINE_RELEASE, SIGNAL)
A, B = "a" * 40, "b" * 40
RETRY = timedelta(minutes=16)  # past the failure retry interval


# --- fix 1 (A2): the differing revision is recorded before the first durable write --------


def _marker_and_provenance(factory):  # type: ignore[no-untyped-def]
    with factory() as session:
        marker = cuts.read_marker(session, IDENTITY, SIGNAL)
        assert marker is not None
        return marker, cuts.cut_provenance_demonstrated(session, marker)


def _recorded_revisions(connection) -> list[str]:  # type: ignore[no-untyped-def]
    return list(connection.execute(text(
        "SELECT event_data->>'cycle_revision' FROM audit_events WHERE action = :action"),
        {"action": CUT_REVISION_CHANGED}).scalars())


@pytest.mark.parametrize("mode", [CUT_MODE_PUBLICATION, CUT_MODE_EVALUATION_ONLY])
@pytest.mark.parametrize("stage", ["discovery", "enrichment", "release"])
def test_a2_revision_b_crash_after_a_commit_then_recovery_under_a(
    monkeypatch, stage, mode,
) -> None:  # type: ignore[no-untyped-def]
    """A reserves the cut, B writes one durable stage and dies right after its commit, A
    recovers and completes: B's evidence is in the population, so provenance reads as not
    demonstrated (20.8.2 item 1), on the publication and the evaluation-only path."""
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        if mode == CUT_MODE_EVALUATION_ONLY:
            freeze(connection)
        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, A)
        with pytest.raises(Crash):  # reserved under A; for "release", discovery done under A
            cycle(factory, now=CUT, fail_snapshot=stage == "discovery",
                  crash_before="enrichment" if stage == "enrichment" else "release")
        marker, demonstrated = _marker_and_provenance(factory)
        assert (marker.mode, marker.deployed_revision, demonstrated) == (mode, A, True)

        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, B)
        with pytest.raises(Crash, match=f"after {stage} committed"):
            cycle(factory, now=CUT + RETRY, crash_after=stage)
        table = {"discovery": "universe_discovery_runs",
                 "enrichment": "universe_nomination_assessments",
                 "release": "universe_release_bindings"}[stage]
        assert connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 1
        assert not _marker_and_provenance(factory)[1]  # already recorded at the crash

        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, A)
        result = cycle(factory, now=CUT + 2 * RETRY)
        assert result.strategy_frozen is (mode == CUT_MODE_EVALUATION_ONLY)
        assert connection.execute(text(
            "SELECT count(*) FROM strategy_evaluations")).scalar_one() == 4
        marker, demonstrated = _marker_and_provenance(factory)
        assert marker.deployed_revision == A and not demonstrated
        assert _recorded_revisions(connection) == [B]
        with factory() as session:
            assert cuts.resolve_bound_release(session, IDENTITY, SIGNAL).status == cuts.RESOLVED


@pytest.mark.parametrize("mode", [CUT_MODE_PUBLICATION, CUT_MODE_EVALUATION_ONLY])
def test_a2_a_completed_cut_and_a_release_reread_stay_exempt(monkeypatch, mode) -> None:  # type: ignore[no-untyped-def]
    """A later deployment that only rereads the verified release, or meets the completed
    population, keeps provenance demonstrated."""
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        if mode == CUT_MODE_EVALUATION_ONLY:
            freeze(connection)
        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, A)
        cycle(factory, now=CUT)
        assert connection.execute(text(
            "SELECT count(*) FROM strategy_evaluations")).scalar_one() == 4
        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, B)
        cycle(factory, now=CUT + timedelta(hours=5))  # rereads release and population
        assert _marker_and_provenance(factory)[1]
        assert _recorded_revisions(connection) == []


def test_a2_the_release_write_itself_records_and_its_reread_does_not(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        repository = PostgresChampionRepository(factory)
        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, A)
        marker = repository.reserve_evaluation_cut(
            signal_session=SIGNAL, mode=CUT_MODE_PUBLICATION, activation_event_id=None,
            reserved_at=CUT)
        values = universe_arguments(recorded_at=CUT, binding_marker=marker)
        first = repository.resolve_paper_research_universe(**values)
        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, B)
        assert repository.resolve_paper_research_universe(**values) == first
        assert _marker_and_provenance(factory)[1] and _recorded_revisions(connection) == []


def test_before_the_switch_a_publication_cycle_writes_nothing_of_part_b(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Signal session before the switch: the same cycle publishes as on main, with a change
    of revision, and no marker, binding, revision, lookup, state or pass row."""
    switch_on(monkeypatch, SIGNAL + timedelta(days=1))
    with database() as (connection, factory):
        seed_baseline(connection)
        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, A)
        with pytest.raises(Crash):
            cycle(factory, now=CUT, crash_after="release")
        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, B)
        cycle(factory, now=CUT + RETRY)
        assert connection.execute(text(
            "SELECT count(*) FROM strategy_evaluations")).scalar_one() == 4
        assert connection.execute(text(
            "SELECT count(*) FROM paper_universe_releases")).scalar_one() == 1
        for table in ("evaluation_cut_markers", "universe_release_bindings",
                      "paper_research_universe_evidence", "evaluation_only_runtime_state",
                      "split_reference_lookups", "shadow_candidate_outcome_states",
                      "shadow_maturation_passes"):
            assert connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0
        assert _recorded_revisions(connection) == []


# --- 20.4: b_shadow on PostgreSQL (12.3 Q10) ----------------------------------------------


def _authority(connection, release: StrategyRelease, at: datetime):  # type: ignore[no-untyped-def]
    """The stored authority identity (B0's parameters, this build's code hash)."""
    version_id = uuid.uuid4()
    connection.execute(text("""
        INSERT INTO strategy_versions
          (id, strategy_id, version, parameter_hash, code_hash, status, activated_at)
        VALUES (:id, :strategy, :version, :hash, :code, 'ACTIVE', :at)
    """), {"id": version_id, "strategy": release.strategy_id, "version": release.version,
           "hash": release.parameter_hash, "code": release.code_hash, "at": at})
    connection.execute(text("""
        INSERT INTO strategy_parameter_sets
          (id, strategy_version_id, source_hypothesis_id, schema_version, family,
           parameter_hash, parameters, created_at)
        VALUES (:id, :version_id, NULL, 'trend-pullback-parameters-v1', 'trend_pullback_v1',
                :hash, CAST(:parameters AS jsonb), :at)
    """), {"id": uuid.uuid4(), "version_id": version_id, "hash": release.parameter_hash,
           "parameters": json.dumps(release.parameters.as_json_value()), "at": at})

    def row(action: str, reasons: tuple[str, ...], when: datetime) -> None:
        identifier = uuid.uuid4()
        connection.execute(text("""
            INSERT INTO paper_strategy_activation_events
              (id, strategy_version_id, prior_strategy_version_id, trial_id, action,
               reason_codes, idempotency_key, paper_authority, live_authority, occurred_at)
            VALUES (:id, :version_id, NULL, NULL, :action, CAST(:reasons AS jsonb), :key,
                    :authority, false, :at)
        """), {"id": identifier, "version_id": version_id, "action": action,
               "reasons": json.dumps(list(reasons)), "key": f"test-activation:{identifier}",
               "authority": action != "FROZEN", "at": when})

    return row


def test_b_shadow_real_generation_plans_while_frozen_and_the_governor_defers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registered generation (B0, V1, V2, V3) on the real repository. The authority is
    FROZEN (a pause): one real planner cycle writes the evidence release and population and
    the real Shadow coordinator stores four planning runs from it. Later, killed, the real
    terminal read records V3 QUALIFIED while the real governor answers DEFERRED and appends
    no activation row. Control: before the switch the same frozen cycle plans nothing.

    Synthetic: the providers, and (as in test_shadow_generation_reads) the 1,070 sessions
    of trades and the significance test behind the terminal read."""
    from test_shadow_generation_manifest import registration
    from test_shadow_generation_reads import _evidence, _Family, _market

    from swing_trading_assistant.strategy import shadow_generation_reads as reads
    from swing_trading_assistant.strategy.promotion import PostgresPaperStrategyGovernor
    from swing_trading_assistant.strategy.shadow_generation import (
        GenerationCalendar,
        GenerationSession,
    )
    from swing_trading_assistant.strategy.shadow_generation_manifest import B0_PARAMETERS
    from swing_trading_assistant.strategy.shadow_repository import (
        PostgresShadowChallengerRepository,
    )
    from swing_trading_assistant.strategy.shadow_runtime import (
        PostgresShadowCloseCoordinator,
        PostgresShadowSourceEvaluationReader,
    )

    days = [SIGNAL + timedelta(days=index) for index in range(1070)]
    calendar = GenerationCalendar(tuple(
        GenerationSession(day, datetime.combine(day, time(9, 30), NEW_YORK).astimezone(UTC),
                          datetime.combine(day, time(16), NEW_YORK).astimezone(UTC))
        for day in days))
    assert calendar.sessions[0].close_at == HISTORY[-1].close_at
    release = replace(BASELINE_RELEASE, version="b-shadow-authority", parameters=B0_PARAMETERS,
                      parameter_hash=B0_PARAMETERS.parameter_hash)
    nominated = tuple(f"NOM{chr(65 + index // 26)}{chr(65 + index % 26)}" for index in range(98))

    class Market:
        def series(self, _session, *, dates, cutoff):  # type: ignore[no-untyped-def]
            return _market(dates=dates)

    with database() as (connection, factory):
        def rows(query: str):  # type: ignore[no-untyped-def]
            return [tuple(row) for row in connection.execute(text(query)).all()]

        store_market_sessions(connection, SESSIONS)
        admitted = calendar.sessions[0].open_at - timedelta(hours=10)
        activate = _authority(connection, release, admitted - timedelta(days=30))
        activate("BASELINE", ("TEST_BASELINE",), admitted - timedelta(days=30))
        repository = PostgresShadowChallengerRepository(factory, generation_market=Market())
        manifest = repository.register_generation(registration(calendar), now=admitted)
        activate("FROZEN", (PAUSE,), admitted + timedelta(hours=1))
        coordinator = PostgresShadowCloseCoordinator(
            repository=repository, factory=factory,
            sources=PostgresShadowSourceEvaluationReader(factory))
        runs = "SELECT count(*) FROM paper_shadow_challenger_session_runs"

        def frozen_cycle(minutes: int = 0):  # type: ignore[no-untyped-def]
            return cycle(factory, now=CUT + timedelta(minutes=minutes), shadow=coordinator,
                         nominated=nominated)

        switch_on(monkeypatch, SIGNAL + timedelta(days=1))
        control = connection.begin_nested()
        frozen_cycle()
        assert rows(runs) == [(0,)]  # the control: no Part B, no planning
        control.rollback()
        switch_on(monkeypatch)
        for minutes in range(0, 60, 2):  # the enrichment batches, then the one cut
            result = frozen_cycle(minutes)
            assert result.degraded_reason_codes == () and result.published == 0
            if rows("SELECT count(*) FROM paper_research_universe_evidence") == [(1,)]:
                break
        assert rows("SELECT count(*) FROM paper_universe_releases") == [(0,)]
        assert rows("""
            SELECT program.cohort_label, run.signal_session,
                   jsonb_array_length(run.expected_symbols),
                   run.universe_release_hash = (
                     SELECT decision_hash FROM paper_research_universe_evidence)
            FROM paper_shadow_challenger_session_runs run
            JOIN paper_shadow_challenger_programs program ON program.id = run.program_id
            ORDER BY program.cohort_label
        """) == [(label, SIGNAL, 100, True) for label in ("B0", "V1", "V2", "V3")]
        governor = PostgresPaperStrategyGovernor(factory, shadow_repository=repository)
        journal = "SELECT count(*) FROM paper_strategy_activation_events"
        before = rows(journal)
        paused = governor.reconcile(now=CUT + timedelta(hours=1))
        assert (paused.status, paused.action) == ("DEFERRED", "FROZEN")
        assert rows(journal) == before

        # The kill, then the sole terminal read inside the same frozen window.
        activate("FROZEN", KILL, CUT + timedelta(days=6))
        before = rows(journal)
        members = {str(program.cohort_label): program for program in manifest.programs}
        prices = {"B0": Decimal("99.5"), "V2": Decimal("102.5")}
        evidence = {
            label: _evidence(label, program=program, calendar=calendar,
                             **({"exit_price": prices[label]} if label in prices else {}))
            for label, program in members.items()}
        monkeypatch.setattr(reads, "load_program_evidence", lambda _session, *, program, **_: (
            evidence[str(program.cohort_label)]))
        monkeypatch.setattr(reads, "build_generation_read", functools.partial(
            reads.build_generation_read, family_assessor=_Family(passing=("V3",))))
        end = calendar.sessions[-1].close_at + timedelta(hours=13)
        assert reads.PostgresShadowGenerationReadRunner(factory, market=Market()).run(
            now=end) == 5
        assert rows("""
            SELECT program.cohort_label, assessment.promotable
            FROM paper_shadow_challenger_assessments assessment
            JOIN paper_shadow_challenger_programs program ON program.id = assessment.program_id
            WHERE assessment.status = 'QUALIFIED'
        """) == [("V3", True)]
        later = end + timedelta(hours=1)
        # Load-bearing: with the entry authority on, this read does qualify for promotion.
        with factory.begin() as session:
            qualified = repository.qualified_for_promotion(session=session, now=later, active={
                "strategy_id": release.strategy_id, "version": release.version,
                "parameter_hash": release.parameter_hash, "action": "BASELINE",
                "paper_authority": True, "live_authority": False})
        assert qualified is not None and qualified.program.cohort_label == "V3"
        deferred = governor.reconcile(now=later)
        assert (deferred.status, deferred.action, deferred.strategy_version) == (
            "DEFERRED", "FROZEN", release.version)
        assert rows(journal) == before
