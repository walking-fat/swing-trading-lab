"""W-47 Part B switch-release fixes on PostgreSQL (design note 20.8.2 and 20.4).

Real planner cycles where the finding was about the cycle's order (fix 1, fix 3), both
maturation passes with the real refresh (fix 2). Real dates as in w47b_support; every
fixture rolls back or uses a throwaway database.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text
from w47b_runner import Crash, cycle, universe_arguments
from w47b_support import (
    CUT,
    SIGNAL,
    database,
    freeze,
    postgres,
    seed_baseline,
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
from swing_trading_assistant.strategy.release import BASELINE_RELEASE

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
@pytest.mark.parametrize("stage", ["discovery", "release"])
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
                  crash_before="release")
        marker, demonstrated = _marker_and_provenance(factory)
        assert (marker.mode, marker.deployed_revision, demonstrated) == (mode, A, True)

        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, B)
        with pytest.raises(Crash, match=f"after {stage} committed"):
            cycle(factory, now=CUT + RETRY, crash_after=stage)
        table = "universe_discovery_runs" if stage == "discovery" else "universe_release_bindings"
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
