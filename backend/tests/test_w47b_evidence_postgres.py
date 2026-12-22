"""W-47 Part B on PostgreSQL: the evaluation-only cut, its release and its readers.

docs/reviews/2026-12-14-w47-kill-record-design.md B3 fixture map (docs/27 section 3.3),
sections 18.8 and 19.5/19.9.6. Every fixture rolls back; each pins Part B's switch to the
real signal session 2026-11-27 (w47b_support). The persistence fixtures run through the
real ``persist_evaluation_only`` path. Fixture 10's invariant (no activation row, plan,
order intent or publication release written by Part B) is asserted in every test that
runs the evaluation-only path.
"""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from w47b_runner import cycle, universe_arguments
from w47b_support import (
    CUT,
    HISTORY,
    KILL,
    SIGNAL,
    counts,
    database,
    freeze,
    postgres,
    run_evaluation_only,
    seed_baseline,
    source,
    switch_on,
    throwaway_database,
)

from swing_trading_assistant.evaluation_only import (
    CUT_MODE_EVALUATION_ONLY,
    CUT_MODE_PUBLICATION,
    ENTRY_AUTHORITY_DISABLED,
    SourceIdentity,
)
from swing_trading_assistant.paper_universe import (
    LEGACY_PAPER_UNIVERSE_POLICY,
    build_evidence_snapshot,
    build_paper_research_universe,
)
from swing_trading_assistant.paper_worker_runtime import plan_contract_authority_is_valid
from swing_trading_assistant.persistence import PostgresChampionRepository
from swing_trading_assistant.persistence import evaluation_cut as cuts
from swing_trading_assistant.persistence.champion import _id
from swing_trading_assistant.plan_only_state import (
    CHAMPION_OUTPUT_VERIFIED,
    RELEASE_BINDING_REFUSED,
)
from swing_trading_assistant.strategy.activation import PostgresPaperStrategyAuthority
from swing_trading_assistant.strategy.release import BASELINE_RELEASE

pytestmark = postgres

IDENTITY = SourceIdentity.for_release(BASELINE_RELEASE, SIGNAL)


def _evaluations(connection):  # type: ignore[no-untyped-def]
    return {
        row["symbol"]: row for row in connection.execute(text("""
            SELECT instrument.symbol, evaluation.status, evaluation.decision_snapshot
            FROM strategy_evaluations evaluation
            JOIN instruments instrument ON instrument.id = evaluation.instrument_id
            WHERE evaluation.signal_session = :session
        """), {"session": SIGNAL}).mappings()
    }


# --- fixture 10: no authority is created ------------------------------------------------


def test_b10_no_authority_created(monkeypatch: pytest.MonkeyPatch) -> None:
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        frozen = freeze(connection)
        before = counts(connection)
        summary = run_evaluation_only(
            factory, activation_event_id=frozen, symbols=("CAND", "FLAT"),
            feed=source(("CAND",), ("FLAT",)),
        )
        assert summary.published_plan_hashes == () and summary.published_plan_hash is None
        assert counts(connection) == before
        rows = _evaluations(connection)
        assert rows["CAND"]["status"] == ENTRY_AUTHORITY_DISABLED
        assert rows["FLAT"]["status"] == "REJECTED"
        selection = rows["CAND"]["decision_snapshot"]["portfolio_selection"]
        assert selection["selected"] is False
        assert selection["reason_codes"][-1] == ENTRY_AUTHORITY_DISABLED
        # No plan exists, so no plan contract can be valid.
        assert connection.execute(text("SELECT count(*) FROM signals")).scalar_one() == 1
        assert PostgresChampionRepository(factory).evaluation_only_output_status(
            signal_session=SIGNAL, symbols=("CAND", "FLAT"),
        ) == CHAMPION_OUTPUT_VERIFIED
        # The ordinary publication verifier is unchanged and does not accept these rows.
        assert PostgresChampionRepository(factory).champion_output_status(
            signal_session=SIGNAL, symbols=("CAND", "FLAT"),
        ) != CHAMPION_OUTPUT_VERIFIED


def test_b10_persist_evaluation_only_refuses_plan_and_foreign_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        frozen = freeze(connection)
        repository = PostgresChampionRepository(factory)
        with pytest.raises(ValueError, match="never publishes"):
            repository.persist_evaluation_only(
                symbol="X", sessions=HISTORY, bars=(), provider_response=None,  # type: ignore[arg-type]
                evaluation=None, regime=None, evaluation_status=ENTRY_AUTHORITY_DISABLED,  # type: ignore[arg-type]
                plan=object(), recorded_at=CUT, activation_event_id=frozen,  # type: ignore[arg-type]
            )
        # The wrapper's activation row is not the latest FROZEN row: refused, nothing written.
        before = counts(connection)
        with pytest.raises(ValueError, match="FROZEN activation does not bind"):
            run_evaluation_only(
                factory, activation_event_id=uuid.uuid4(), symbols=("CAND",),
                feed=source(("CAND",)),
            )
        # A latest row that grants authority again (a resume) refuses too.
        resumed = PostgresPaperStrategyAuthority(factory)
        from w47b_support import activation

        activation(connection, action="PROMOTED", reasons=("TEST_RESUME",),
                   paper_authority=True, at=CUT - timedelta_minutes(1))
        assert resumed.evaluation_release() is None
        with pytest.raises(ValueError, match="FROZEN activation does not bind"):
            run_evaluation_only(
                factory, activation_event_id=frozen, symbols=("CAND",), feed=source(("CAND",)),
            )
        after = counts(connection)
        assert after["trade_plans"] == before["trade_plans"]
        assert after["strategy_versions"] == before["strategy_versions"]
        assert connection.execute(text(
            "SELECT count(*) FROM strategy_evaluations")).scalar_one() == 0


def timedelta_minutes(value: int):  # type: ignore[no-untyped-def]
    from datetime import timedelta

    return timedelta(minutes=value)


def test_b10_evaluation_release_reads_the_frozen_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    with database() as (connection, factory):
        seed_baseline(connection)
        authority = PostgresPaperStrategyAuthority(factory)
        assert authority.evaluation_release() is None  # active: nothing to evaluate
        frozen = freeze(connection, reasons=KILL)
        reading = authority.evaluation_release()
        assert reading is not None
        assert reading.release == BASELINE_RELEASE
        assert reading.activation_event_id == frozen
        assert reading.entry_authority is False
        assert reading.reason_codes == KILL
        with pytest.raises(ValueError):
            replace(reading, entry_authority=True)


def test_b10_static_wrapper_is_not_authority() -> None:
    """EvaluationOnlyRelease is not accepted where a StrategyRelease grants authority."""
    import inspect

    from swing_trading_assistant.strategy import promotion
    from swing_trading_assistant.strategy.activation import EvaluationOnlyRelease

    assert not issubclass(EvaluationOnlyRelease, type(BASELINE_RELEASE))
    for function in (plan_contract_authority_is_valid,
                     promotion.PostgresPaperStrategyGovernor.reconcile):
        source_text = inspect.getsource(function)
        assert "EvaluationOnlyRelease" not in source_text
        assert "evaluation_release" not in source_text


# --- Q11: one authoritative cut per identity and session (b10b, b10c, b10d) ---------------


def test_b10b_freeze_inside_a_publication_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        repository = PostgresChampionRepository(factory)
        repository.reserve_evaluation_cut(
            signal_session=SIGNAL, mode=CUT_MODE_PUBLICATION, activation_event_id=None,
            reserved_at=CUT,
        )
        frozen = freeze(connection, at=CUT + timedelta_minutes(1))
        with pytest.raises(cuts.CutModeConflict):
            repository.reserve_evaluation_cut(
                signal_session=SIGNAL, mode=CUT_MODE_EVALUATION_ONLY,
                activation_event_id=frozen, reserved_at=CUT + timedelta_minutes(2),
            )
        modes = connection.execute(text(
            "SELECT mode FROM evaluation_cut_markers")).scalars().all()
        assert modes == [CUT_MODE_PUBLICATION]


def test_b10c_resume_inside_an_evaluation_only_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        frozen = freeze(connection)
        repository = PostgresChampionRepository(factory)
        repository.reserve_evaluation_cut(
            signal_session=SIGNAL, mode=CUT_MODE_EVALUATION_ONLY,
            activation_event_id=frozen, reserved_at=CUT,
        )
        run_evaluation_only(factory, activation_event_id=frozen, symbols=("CAND",),
                            feed=source(("CAND",)))
        with pytest.raises(cuts.CutModeConflict):
            repository.reserve_evaluation_cut(
                signal_session=SIGNAL, mode=CUT_MODE_PUBLICATION, activation_event_id=None,
                reserved_at=CUT + timedelta_minutes(5),
            )
        assert _evaluations(connection)["CAND"]["status"] == ENTRY_AUTHORITY_DISABLED
        assert counts(connection)["trade_plans"] == 0


def test_b10d_partial_cut_restart_keeps_one_population(monkeypatch: pytest.MonkeyPatch) -> None:
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        frozen = freeze(connection)
        repository = PostgresChampionRepository(factory)
        first = repository.reserve_evaluation_cut(
            signal_session=SIGNAL, mode=CUT_MODE_EVALUATION_ONLY,
            activation_event_id=frozen, reserved_at=CUT,
        )
        # A crash after one symbol: only CAND is durable.
        run_evaluation_only(factory, activation_event_id=frozen, symbols=("CAND",),
                            feed=source(("CAND",)))
        stored = _evaluations(connection)["CAND"]["decision_snapshot"]
        assert repository.evaluation_only_output_status(
            signal_session=SIGNAL, symbols=("CAND", "FLAT")) != CHAMPION_OUTPUT_VERIFIED
        again = repository.reserve_evaluation_cut(
            signal_session=SIGNAL, mode=CUT_MODE_EVALUATION_ONLY,
            activation_event_id=frozen, reserved_at=CUT + timedelta_minutes(15),
        )
        assert again == first  # the marker is never replaced (14.1 item 6)
        run_evaluation_only(factory, activation_event_id=frozen, symbols=("CAND", "FLAT"),
                            feed=source(("CAND",), ("FLAT",)),
                            now=CUT + timedelta_minutes(15))
        rows = _evaluations(connection)
        assert rows["CAND"]["decision_snapshot"] == stored  # the first cut is never overwritten
        assert set(rows) == {"CAND", "FLAT"}
        assert connection.execute(text(
            "SELECT count(*) FROM evaluation_cut_markers")).scalar_one() == 1
        assert counts(connection)["trade_plans"] == 0


# --- section 19: bindings, identity and coexistence (b13*) --------------------------------


def _evidence_universe(symbols: tuple[str, ...] = ("CAND", "FLAT")):  # type: ignore[no-untyped-def]
    return build_paper_research_universe(
        signal_session=SIGNAL, base_universe_version="core-test-v1", core_symbols=symbols,
        core_buckets=tuple((symbol, "core_technology") for symbol in symbols),
        dynamic_candidates=(), policy=LEGACY_PAPER_UNIVERSE_POLICY,
    )


def _write_evidence(factory, marker, *, symbols=("CAND", "FLAT"), policy_version=None):  # type: ignore[no-untyped-def]
    import hashlib
    import json

    universe = _evidence_universe(symbols)
    snapshot = build_evidence_snapshot(
        universe.selection_snapshot, activation_event_id=str(marker.activation_event_id),
        source_identity=marker.identity.as_json(),
    )
    digest = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with factory.begin() as session:
        cuts.publication_lock(session, SIGNAL)
        return cuts.write_evidence_release(
            session, marker=marker, policy_version=policy_version or universe.policy_version,
            base_universe_version="core-test-v1", target_size=universe.target_size,
            core_count=universe.core_count, dynamic_count=universe.dynamic_count,
            decision_hash=digest, selection_snapshot=snapshot,
            complete=universe.nomination_coverage_complete, recorded_at=CUT,
        ), digest


def _insert_publication_release(connection, *, symbols=("CAND", "FLAT")):  # type: ignore[no-untyped-def]
    import hashlib
    import json

    universe = _evidence_universe(symbols)
    snapshot = dict(universe.selection_snapshot)
    digest = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    release_id = uuid.uuid4()
    connection.execute(text("""
        INSERT INTO paper_universe_releases
          (id, policy_version, signal_session, base_universe_version, target_size,
           core_count, dynamic_count, decision_hash, selection_snapshot, paper_authority,
           live_authority, complete, operational_usable, created_at)
        VALUES (:id, :policy, :session, 'core-test-v1', 100, :core, 0, :hash,
                CAST(:snapshot AS jsonb), true, false, true, true, :at)
    """), {"id": release_id, "policy": universe.policy_version, "session": SIGNAL,
           "core": len(symbols), "hash": digest, "snapshot": json.dumps(snapshot), "at": CUT})
    return release_id, digest


def _publication_marker(factory, identity):  # type: ignore[no-untyped-def]
    with factory.begin() as session:
        return cuts.reserve_marker(
            session, identity=identity, signal_session=SIGNAL, mode=CUT_MODE_PUBLICATION,
            deployed_revision=None, activation_event_id=None, reserved_at=CUT,
        )


def _evidence_marker(factory, identity, frozen):  # type: ignore[no-untyped-def]
    with factory.begin() as session:
        return cuts.reserve_marker(
            session, identity=identity, signal_session=SIGNAL, mode=CUT_MODE_EVALUATION_ONLY,
            deployed_revision=None, activation_event_id=frozen, reserved_at=CUT,
        )


OTHER = replace(IDENTITY, code_hash="f" * 64)


def _resolve(factory, identity):  # type: ignore[no-untyped-def]
    with factory() as session:
        return cuts.resolve_bound_release(session, identity, SIGNAL)


def test_b13a_two_identities_coexist(monkeypatch: pytest.MonkeyPatch) -> None:
    with database() as (connection, factory):
        seed_baseline(connection)
        frozen = freeze(connection)
        release_id, digest = _insert_publication_release(connection)
        marker_x = _publication_marker(factory, OTHER)
        with factory.begin() as session:
            assert cuts.bind_release(
                session, marker=marker_x, release_table="paper_universe_releases",
                release_id=release_id, policy_version="paper-research-dynamic-100-v1",
                decision_hash=digest, bound_at=CUT,
            )
        marker_y = _evidence_marker(factory, IDENTITY, frozen)
        evidence_id, evidence_hash = _write_evidence(factory, marker_y)
        x = _resolve(factory, OTHER)
        y = _resolve(factory, IDENTITY)
        assert x.status == cuts.RESOLVED and x.release["id"] == release_id
        assert y.status == cuts.RESOLVED and y.release["id"] == evidence_id
        assert y.release["decision_hash"] == evidence_hash


def test_b13b_no_fallback_to_another_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    with database() as (connection, factory):
        seed_baseline(connection)
        release_id, digest = _insert_publication_release(connection)
        marker_x = _publication_marker(factory, OTHER)
        with factory.begin() as session:
            cuts.bind_release(
                session, marker=marker_x, release_table="paper_universe_releases",
                release_id=release_id, policy_version="paper-research-dynamic-100-v1",
                decision_hash=digest, bound_at=CUT,
            )
        resolution = _resolve(factory, IDENTITY)
        assert resolution.status == cuts.NO_RELEASE and resolution.release is None


def test_b13c_same_identity_conflict_in_either_table(monkeypatch: pytest.MonkeyPatch) -> None:
    with database() as (connection, factory):
        seed_baseline(connection)
        frozen = freeze(connection)
        marker = _evidence_marker(factory, IDENTITY, frozen)
        _write_evidence(factory, marker)
        # A second evidence row of the same identity and session (another policy version).
        connection.execute(text("""
            INSERT INTO paper_research_universe_evidence
            SELECT gen_random_uuid(), 'paper-research-dynamic-100-v2', signal_session,
                   base_universe_version, target_size, core_count, dynamic_count,
                   decision_hash,
                   selection_snapshot || '{"selection_processing_complete": true,
                     "nomination_coverage_complete": false,
                     "unavailable_nominations": [{"symbol": "ZZZ"}]}'::jsonb,
                   false, operational_usable, entry_authority_state, activation_event_id,
                   strategy_id, strategy_version, parameter_hash, code_hash,
                   source_universe_policy_version, created_at
            FROM paper_research_universe_evidence
        """))
        assert _resolve(factory, IDENTITY).status == cuts.CONFLICT
    with database() as (connection, factory):
        seed_baseline(connection)
        frozen = freeze(connection)
        release_id, digest = _insert_publication_release(connection)
        marker = _publication_marker(factory, IDENTITY)
        with factory.begin() as session:
            cuts.bind_release(
                session, marker=marker, release_table="paper_universe_releases",
                release_id=release_id, policy_version="paper-research-dynamic-100-v1",
                decision_hash=digest, bound_at=CUT,
            )
        # One row in each table for the same identity and session.
        import hashlib
        import json

        universe = _evidence_universe()
        snapshot = build_evidence_snapshot(
            universe.selection_snapshot, activation_event_id=str(frozen),
            source_identity=IDENTITY.as_json())
        connection.execute(text("""
            INSERT INTO paper_research_universe_evidence
              (id, policy_version, signal_session, base_universe_version, target_size,
               core_count, dynamic_count, decision_hash, selection_snapshot, complete,
               operational_usable, entry_authority_state, activation_event_id, strategy_id,
               strategy_version, parameter_hash, code_hash, source_universe_policy_version,
               created_at)
            VALUES (gen_random_uuid(), :policy, :session, 'core-test-v1', 100, 2, 0, :hash,
                    CAST(:snapshot AS jsonb), true, true, 'DISABLED', :frozen, :strategy_id,
                    :version, :parameter_hash, :code_hash, :source_policy, :at)
        """), {"policy": universe.policy_version, "session": SIGNAL,
               "hash": hashlib.sha256(json.dumps(snapshot, sort_keys=True,
                                                 separators=(",", ":")).encode()).hexdigest(),
               "snapshot": json.dumps(snapshot), "frozen": frozen,
               "strategy_id": IDENTITY.strategy_id, "version": IDENTITY.version,
               "parameter_hash": IDENTITY.parameter_hash, "code_hash": IDENTITY.code_hash,
               "source_policy": IDENTITY.source_universe_policy_version, "at": CUT})
        assert _resolve(factory, IDENTITY).status == cuts.CONFLICT


def timedelta_days(value: int):  # type: ignore[no-untyped-def]
    from datetime import timedelta

    return timedelta(days=value)


def test_b13d_unbound_publication_release_satisfies_no_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with database() as (connection, factory):
        seed_baseline(connection)
        _insert_publication_release(connection)
        _publication_marker(factory, IDENTITY)
        resolution = _resolve(factory, IDENTITY)
        assert resolution.status == cuts.NO_RELEASE
        assert resolution.reason == "RELEASE_BINDING_MISSING"


def test_b13f_null_identity_field_cannot_be_stored() -> None:
    with database() as (connection, _factory):
        seed_baseline(connection)
        for column in ("strategy_id", "strategy_version", "parameter_hash", "code_hash",
                       "source_universe_policy_version"):
            savepoint = connection.begin_nested()
            values = {
                "strategy_id": IDENTITY.strategy_id, "strategy_version": IDENTITY.version,
                "parameter_hash": IDENTITY.parameter_hash, "code_hash": IDENTITY.code_hash,
                "source_universe_policy_version": IDENTITY.source_universe_policy_version,
            }
            values[column] = None
            with pytest.raises(IntegrityError):
                connection.execute(text("""
                    INSERT INTO evaluation_cut_markers
                      (id, strategy_id, strategy_version, parameter_hash, code_hash,
                       source_universe_policy_version, signal_session, mode, reserved_at)
                    VALUES (gen_random_uuid(), :strategy_id, :strategy_version,
                            :parameter_hash, :code_hash, :source_universe_policy_version,
                            :session, 'PUBLICATION', :at)
                """), {**values, "session": SIGNAL, "at": CUT})
            savepoint.rollback()
        savepoint = connection.begin_nested()
        with pytest.raises(IntegrityError):
            connection.execute(text("""
                INSERT INTO paper_research_universe_evidence
                  (id, policy_version, signal_session, base_universe_version, target_size,
                   core_count, dynamic_count, decision_hash, selection_snapshot, complete,
                   operational_usable, entry_authority_state, activation_event_id,
                   strategy_id, strategy_version, parameter_hash, code_hash,
                   source_universe_policy_version, created_at)
                VALUES (gen_random_uuid(), 'paper-research-dynamic-100-v1', :session, 'v',
                        100, 1, 0, :hash, '{"entry_authority_state": "DISABLED"}'::jsonb,
                        true, true, 'DISABLED', NULL, :sid, :ver, :ph, :ch, :pol, :at)
            """), {"session": SIGNAL, "hash": "a" * 64, "sid": IDENTITY.strategy_id,
                   "ver": IDENTITY.version, "ph": IDENTITY.parameter_hash,
                   "ch": IDENTITY.code_hash, "pol": IDENTITY.source_universe_policy_version,
                   "at": CUT})
        savepoint.rollback()


def test_b13g_binding_table_unique_on_marker_and_release(monkeypatch: pytest.MonkeyPatch) -> None:
    with database() as (connection, factory):
        seed_baseline(connection)
        release_id, digest = _insert_publication_release(connection)
        marker_x = _publication_marker(factory, IDENTITY)
        marker_y = _publication_marker(factory, OTHER)
        with factory.begin() as session:
            assert cuts.bind_release(
                session, marker=marker_x, release_table="paper_universe_releases",
                release_id=release_id, policy_version="paper-research-dynamic-100-v1",
                decision_hash=digest, bound_at=CUT,
            )
        # A second marker naming the already bound release binds nothing.
        with factory.begin() as session:
            assert not cuts.bind_release(
                session, marker=marker_y, release_table="paper_universe_releases",
                release_id=release_id, policy_version="paper-research-dynamic-100-v1",
                decision_hash=digest, bound_at=CUT,
            )
        assert _resolve(factory, OTHER).status == cuts.NO_RELEASE
        # The two unique constraints, directly.
        for values in (
            {"marker": marker_x.id, "release": uuid.uuid4()},  # one binding per marker
            {"marker": marker_y.id, "release": release_id},  # one marker per release
        ):
            savepoint = connection.begin_nested()
            with pytest.raises(IntegrityError):
                connection.execute(text("""
                    INSERT INTO universe_release_bindings
                      (id, marker_id, release_table, release_id, signal_session,
                       policy_version, decision_hash, bound_at)
                    VALUES (gen_random_uuid(), :marker, 'paper_universe_releases', :release,
                            :session, 'paper-research-dynamic-100-v1', :hash, :at)
                """), {**values, "session": SIGNAL, "hash": digest, "at": CUT})
            savepoint.rollback()
        # Append-only.
        savepoint = connection.begin_nested()
        with pytest.raises(DBAPIError):
            connection.execute(text("DELETE FROM universe_release_bindings"))
        savepoint.rollback()


def test_b13i_unavailable_nomination_keeps_one_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unavailable-coverage release (100-v2) stays attributable to the same identity."""
    with database() as (connection, factory):
        seed_baseline(connection)
        frozen = freeze(connection)
        marker = _evidence_marker(factory, IDENTITY, frozen)
        assert IDENTITY.source_universe_policy_version == "paper-research-dynamic-100-v1"
        universe = build_paper_research_universe(
            signal_session=SIGNAL, base_universe_version="core-test-v1",
            core_symbols=("CAND",), core_buckets=(("CAND", "core_technology"),),
            dynamic_candidates=(), policy=LEGACY_PAPER_UNIVERSE_POLICY,
            unavailable_nominations=({
                "symbol": "ZZZ", "reason": "PROFILE_UNAVAILABLE", "http_status": 404,
                "nomination_id": str(uuid.uuid4()),
            },),
        )
        assert universe.policy_version == "paper-research-dynamic-100-v2"
        import hashlib
        import json

        snapshot = build_evidence_snapshot(
            universe.selection_snapshot, activation_event_id=str(frozen),
            source_identity=IDENTITY.as_json())
        digest = hashlib.sha256(
            json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with factory.begin() as session:
            cuts.write_evidence_release(
                session, marker=marker, policy_version=universe.policy_version,
                base_universe_version="core-test-v1", target_size=100, core_count=1,
                dynamic_count=0, decision_hash=digest, selection_snapshot=snapshot,
                complete=False, recorded_at=CUT,
            )
        # A retry reserves the same marker: one reservation, one identity, no second cut.
        again = _evidence_marker(factory, IDENTITY, frozen)
        assert again.id == marker.id
        resolution = _resolve(factory, IDENTITY)
        assert resolution.status == cuts.RESOLVED
        assert resolution.release["policy_version"] == "paper-research-dynamic-100-v2"
        assert connection.execute(text(
            "SELECT count(*) FROM evaluation_cut_markers")).scalar_one() == 1


def test_b13j_crash_before_commit_leaves_no_release_and_no_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with database() as (connection, factory):
        seed_baseline(connection)
        frozen = freeze(connection)
        marker = _evidence_marker(factory, IDENTITY, frozen)

        class Crash(RuntimeError):
            pass

        original = cuts.bind_release

        def crash(*args, **kwargs):  # type: ignore[no-untyped-def]
            original(*args, **kwargs)
            raise Crash

        monkeypatch.setattr(cuts, "bind_release", crash)
        with pytest.raises(Crash):
            _write_evidence(factory, marker)
        monkeypatch.setattr(cuts, "bind_release", original)
        assert connection.execute(text(
            "SELECT count(*) FROM paper_research_universe_evidence")).scalar_one() == 0
        assert connection.execute(text(
            "SELECT count(*) FROM universe_release_bindings")).scalar_one() == 0


def test_b13k_restart_after_commit_reuses_only_its_own_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with database() as (connection, factory):
        seed_baseline(connection)
        frozen = freeze(connection)
        marker = _evidence_marker(factory, IDENTITY, frozen)
        first, digest = _write_evidence(factory, marker)
        again, digest_again = _write_evidence(factory, marker)  # cold restart
        assert (again, digest_again) == (first, digest)
        assert connection.execute(text(
            "SELECT count(*) FROM universe_release_bindings")).scalar_one() == 1
        # A different release for the same marker is refused, never rebound.
        with pytest.raises(RuntimeError, match="conflicted|already bound"):
            _write_evidence(factory, marker, symbols=("CAND",))


OTHER_RELEASE = replace(BASELINE_RELEASE, version="other-identity", code_hash="f" * 64)
OTHER_IDENTITY = SourceIdentity.for_release(OTHER_RELEASE, SIGNAL)


class _Contention:
    """Makes the first publisher hold the publication lock until a second real
    transaction is waiting for it (seen in pg_locks), then lets it commit."""

    def __init__(self, factory, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        self.factory = factory
        self.held = threading.Event()
        self.first: int | None = None
        self.waited = False
        original = cuts.publication_lock

        def lock(session, signal_session):  # type: ignore[no-untyped-def]
            original(session, signal_session)
            if self.first == threading.get_ident() and not self.held.is_set():
                self.held.set()
                self._until_a_waiter()

        monkeypatch.setattr(cuts, "publication_lock", lock)

    def _until_a_waiter(self) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with self.factory() as session:
                if session.execute(text("""
                    SELECT count(*) FROM pg_locks
                    WHERE locktype = 'advisory' AND NOT granted
                      AND database = (SELECT oid FROM pg_database
                                      WHERE datname = current_database())
                """)).scalar_one():
                    self.waited = True
                    return
            time.sleep(0.02)

    def run(self, first, second):  # type: ignore[no-untyped-def]
        def leading():  # type: ignore[no-untyped-def]
            self.first = threading.get_ident()
            return first()

        def following():  # type: ignore[no-untyped-def]
            assert self.held.wait(30)
            return second()

        with ThreadPoolExecutor(max_workers=2) as pool:
            one, two = pool.submit(leading), pool.submit(following)
            results = one.result(timeout=60), two.result(timeout=60)
        assert self.waited, "the second transaction never contended for the lock"
        return results


def test_b13l_concurrent_different_identity_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two planners of independent identities, two real transactions contending for the
    session's publication lock: the second is refused before its workflow runs, publishes
    nothing, keeps a stable reason code and does not loop (20.8.2 item 3; 19.9.2)."""
    switch_on(monkeypatch)
    built: list[str] = []

    def never(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        built.append("workflow")
        raise AssertionError("the refused publisher must not reach its workflow")

    with throwaway_database() as factory:
        with factory.kw["bind"].begin() as connection:
            seed_baseline(connection)
        first, second = _Contention(factory, monkeypatch).run(
            lambda: cycle(factory, now=CUT),
            lambda: cycle(factory, now=CUT, release=OTHER_RELEASE, workflow_builder=never),
        )
        assert first.evaluated == 4 and first.degraded_reason_codes == ()
        assert second.degraded_reason_codes == (RELEASE_BINDING_REFUSED,)
        assert second.evaluated == second.published == 0 and not second.unresolved_failure
        with factory() as session:
            assert cuts.resolve_bound_release(session, IDENTITY, SIGNAL).status == cuts.RESOLVED
            refused = cuts.resolve_bound_release(session, OTHER_IDENTITY, SIGNAL)
            assert (refused.status, refused.reason) == (
                cuts.NO_RELEASE, "RELEASE_BINDING_MISSING")
            stored = {name: session.execute(text(f"SELECT count(*) FROM {name}")).scalar_one()
                      for name in ("universe_release_bindings", "paper_universe_releases",
                                   "strategy_evaluations")}
            assert stored == {"universe_release_bindings": 1, "paper_universe_releases": 1,
                              "strategy_evaluations": 4}
            assert session.execute(text("""
                SELECT count(*) FROM strategy_evaluations evaluation
                JOIN strategy_versions version ON version.id = evaluation.strategy_version_id
                WHERE version.version = 'other-identity'
            """)).scalar_one() == 0
        state = PostgresChampionRepository(
            factory, release=OTHER_RELEASE).get_plan_only_runtime_state()
        assert state is not None
        assert (state.outcome, state.signal_session) == ("SUCCESS", SIGNAL)
        # A cold restart later meets the same immutable rows and gives the same code.
        again = cycle(factory, now=CUT + timedelta_minutes(300), release=OTHER_RELEASE,
                      workflow_builder=never)
        assert again.degraded_reason_codes == (RELEASE_BINDING_REFUSED,)
        assert not again.unresolved_failure and built == []


def test_b13l_positive_same_identity_restart_reuses_its_own_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same identity contending with itself (a restart while the first transaction is
    open), and a cold restart after the commit: the one bound release is reused."""
    switch_on(monkeypatch)
    with throwaway_database() as factory:
        def publish():  # type: ignore[no-untyped-def]
            repository = PostgresChampionRepository(factory)
            marker = repository.reserve_evaluation_cut(
                signal_session=SIGNAL, mode=CUT_MODE_PUBLICATION, activation_event_id=None,
                reserved_at=CUT)
            return repository.resolve_paper_research_universe(
                **universe_arguments(recorded_at=CUT, binding_marker=marker))

        first, second = _Contention(factory, monkeypatch).run(publish, publish)
        assert first == second == publish()
        with factory() as session:
            bound = cuts.resolve_bound_release(session, IDENTITY, SIGNAL)
            assert bound.status == cuts.RESOLVED and bound.release is not None
            assert bound.release["decision_hash"] == first.decision_hash
            assert session.execute(text(
                "SELECT count(*) FROM universe_release_bindings")).scalar_one() == 1


def test_d2_a_row_stored_without_the_lock_after_the_first_check_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer that ignores the publication lock stores the very same release between the
    first binding check and this publisher's insert: nothing binds it, so it is refused."""
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        repository = PostgresChampionRepository(factory)
        own = _publication_marker(factory, IDENTITY)
        arguments = universe_arguments(recorded_at=CUT, binding_marker=own)
        preview = connection.begin_nested()
        repository.resolve_paper_research_universe(**arguments)
        row = connection.execute(text(
            "SELECT row_to_json(release)::text FROM paper_universe_releases release"
        )).scalar_one()
        preview.rollback()
        assert counts(connection)["paper_universe_releases"] == 0
        original = cuts.record_new_release_write

        def raced(session, **values):  # type: ignore[no-untyped-def]
            original(session, **values)  # the step right before the insert
            session.execute(text("""
                INSERT INTO paper_universe_releases
                SELECT * FROM json_populate_record(NULL::paper_universe_releases,
                                                   CAST(:row AS json))
            """), {"row": row})

        monkeypatch.setattr(cuts, "record_new_release_write", raced)
        with pytest.raises(cuts.ReleaseBindingRefused, match="RELEASE_BINDING_MISSING"):
            repository.resolve_paper_research_universe(**arguments)


def test_d2_publisher_refuses_a_foreign_marker_and_unbound_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        repository = PostgresChampionRepository(factory)
        own = _publication_marker(factory, IDENTITY)
        # Every identity field, the session and the mode must match; no marker is refused.
        foreign = [replace(own, identity=replace(IDENTITY, **{field: value}))
                   for field, value in (
                       ("strategy_id", "other"), ("version", "other"),
                       ("parameter_hash", "e" * 64), ("code_hash", "e" * 64),
                       ("source_universe_policy_version", "paper-research-dynamic-300-v1"))]
        foreign += [replace(own, signal_session=SIGNAL + timedelta_days(1)),
                    replace(own, mode=CUT_MODE_EVALUATION_ONLY)]
        for marker in (*foreign, None):
            with pytest.raises(cuts.ReleaseBindingRefused):
                repository.resolve_paper_research_universe(
                    **universe_arguments(recorded_at=CUT, binding_marker=marker))
        assert counts(connection)["paper_universe_releases"] == 0
        # A new insert whose binding cannot be made is refused and leaves no release.
        release_id = _id(f"paper-universe:paper-research-dynamic-100-v1:{SIGNAL.isoformat()}")
        savepoint = connection.begin_nested()
        with factory.begin() as session:
            assert cuts.bind_release(
                session, marker=_publication_marker(factory, OTHER),
                release_table="paper_universe_releases", release_id=release_id,
                policy_version="paper-research-dynamic-100-v1", decision_hash="d" * 64,
                bound_at=CUT)
        with pytest.raises(cuts.ReleaseBindingRefused, match="could not be bound"):
            repository.resolve_paper_research_universe(
                **universe_arguments(recorded_at=CUT, binding_marker=own))
        assert counts(connection)["paper_universe_releases"] == 0
        savepoint.rollback()
        # An unbound row (written before 0053) is never claimed.
        _insert_publication_release(connection)
        with pytest.raises(cuts.ReleaseBindingRefused, match="RELEASE_BINDING_MISSING"):
            repository.resolve_paper_research_universe(
                **universe_arguments(recorded_at=CUT, binding_marker=own))


def test_b13h_publication_state_survives_migration_0053() -> None:
    """A live planner_runtime_state row keeps its four-field key and fields after 0053,
    and the publication cut still reads it (19.9.7)."""
    from datetime import timedelta

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    from swing_trading_assistant.plan_only_state import PlanOnlyRuntimeState

    engine = create_engine(__import__("os").environ["DATABASE_URL"])
    config = Config("alembic.ini")
    key = None
    try:
        command.downgrade(config, "0052_checkpoint_kill3_record")
        factory = sessionmaker_for(engine)
        repository = PostgresChampionRepository(factory)
        key = repository._planner_release_key()
        state = PlanOnlyRuntimeState(
            outcome="SUCCESS", updated_at=CUT, retry_after=CUT + timedelta(hours=4),
            signal_session=SIGNAL, nomination_coverage_complete=True,
        )
        repository.persist_plan_only_runtime_state(state=state)
        repository.record_plan_only_cut_started(signal_session=SIGNAL, started_at=CUT)
        command.upgrade(config, "head")
        assert repository.get_plan_only_runtime_state() == state
        assert repository.get_plan_only_cut_times() == (SIGNAL, CUT, None)
        with engine.connect() as connection:
            assert connection.execute(text(
                "SELECT release_key FROM planner_runtime_state")).scalars().all() == [key]
    finally:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM planner_runtime_state"))
        engine.dispose()


def sessionmaker_for(engine):  # type: ignore[no-untyped-def]
    from sqlalchemy.orm import sessionmaker

    return sessionmaker(bind=engine)


def test_b13m_shadow_state_scoped_to_the_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shadow attempts, completion and close of one identity never satisfy another's."""
    switch_on(monkeypatch)
    import swing_trading_assistant.paper_universe as paper_universe
    from swing_trading_assistant.persistence import champion as champion_module

    with database() as (connection, factory):
        repository = PostgresChampionRepository(factory)
        repository.record_shadow_planning_event(
            signal_session=SIGNAL, event="STARTED", attempt=1, reason=None, occurred_at=CUT)
        repository.record_shadow_planning_event(
            signal_session=SIGNAL, event="COMPLETED", attempt=1, reason=None, occurred_at=CUT)
        assert repository.shadow_planning_progress(signal_session=SIGNAL) == (1, "COMPLETE")
        # The same four fields under another universe-policy family is another identity.
        wide = paper_universe.WIDE_PAPER_UNIVERSE_POLICY
        monkeypatch.setattr(champion_module.SourceIdentity, "for_release", classmethod(
            lambda cls, release, session: cls(
                release.strategy_id, release.version, release.parameter_hash,
                release.code_hash, wide.complete_version)))
        assert repository.shadow_planning_progress(signal_session=SIGNAL) == (0, None)
        # Before the switch the four-field scope (and its attempts) is unchanged.
        switch_on(monkeypatch, SIGNAL + timedelta_days(1))
        assert repository.shadow_planning_progress(signal_session=SIGNAL) == (0, None)
        connection.execute(text("SELECT 1"))


def test_fix2_provenance_only_for_cut_work_on_an_incomplete_cut(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Fix round 1, item 2 (14.1 item 6): re-reading a marker under another revision (any
    later cycle) leaves provenance true; cut work on the incomplete cut under another
    revision makes it false. The runtime half (when cut work is recorded) is in
    test_w47b_runtime."""
    from swing_trading_assistant.deployed_revision import REVISION_ENVIRONMENT_KEY

    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        frozen = freeze(connection)
        repository = PostgresChampionRepository(factory)
        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, "a" * 40)
        marker = repository.reserve_evaluation_cut(
            signal_session=SIGNAL, mode=CUT_MODE_EVALUATION_ONLY,
            activation_event_id=frozen, reserved_at=CUT)
        assert not repository.record_evaluation_cut_work(signal_session=SIGNAL, at=CUT)
        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, "b" * 40)
        again = repository.reserve_evaluation_cut(
            signal_session=SIGNAL, mode=CUT_MODE_EVALUATION_ONLY,
            activation_event_id=frozen, reserved_at=CUT + timedelta_minutes(30))
        assert again.deployed_revision == "a" * 40
        with factory() as session:
            assert cuts.cut_provenance_demonstrated(session, marker)
        assert repository.record_evaluation_cut_work(
            signal_session=SIGNAL, at=CUT + timedelta_minutes(31))
        with factory() as session:
            assert not cuts.cut_provenance_demonstrated(session, marker)
