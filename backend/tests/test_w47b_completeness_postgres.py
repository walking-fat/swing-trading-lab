"""W-47 Part B on PostgreSQL: the study completeness path and the source readers.

Fixtures b04b, b05b (the population half; the 20 idle sessions are in
test_w47b_runtime.py), b09a-b09c and b13a(i)/(ii), b13e of the B3 fixture map and 19.5 /
19.9.6. Each frozen session's population is written through the real evaluation-only path
(marker, evidence release, ``persist_evaluation_only``) and judged by
``S/research_completeness.py``, the exact path the study export calls (F3).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from w47b_support import (
    CUT,
    HISTORY,
    KILL,
    PAUSE,
    SIGNAL,
    counts,
    database,
    freeze,
    postgres,
    run_evaluation_only,
    seed_baseline,
    source,
    switch_on,
)

from scripts import docs27_analysis as da
from scripts import docs27_schema as sc
from scripts.docs27_export import (
    StudyPins,
    evaluation_rows,
    render_file,
    session_rows,
)
from swing_trading_assistant import research_completeness as rc
from swing_trading_assistant.evaluation_only import (
    CUT_MODE_EVALUATION_ONLY,
    ENTRY_AUTHORITY_DISABLED,
    SourceIdentity,
)
from swing_trading_assistant.persistence import PostgresChampionRepository
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.strategy.shadow_runtime import PostgresShadowSourceEvaluationReader

pytestmark = postgres

IDENTITY = SourceIdentity.for_release(BASELINE_RELEASE, SIGNAL)
POLICY = "paper-research-dynamic-100-v1"
CORE = ("CAND1", "CAND2", *(f"F{index:03d}" for index in range(98)))
BUCKETS = tuple((symbol, "core_technology") for symbol in CORE)


def _frozen_cut(connection, factory, *, reasons, symbols=CORE):  # type: ignore[no-untyped-def]
    """One evaluation-only cut: marker, evidence release, population (B-2 steps 2-4)."""
    frozen = freeze(connection, reasons=reasons)
    repository = PostgresChampionRepository(factory)
    marker = repository.reserve_evaluation_cut(
        signal_session=SIGNAL, mode=CUT_MODE_EVALUATION_ONLY, activation_event_id=frozen,
        reserved_at=CUT,
    )
    universe = repository.resolve_evidence_research_universe(
        signal_session=SIGNAL, discovery_version="test-discovery",
        assessment_version="test-assessment", base_universe_version="core-test-v1",
        core_symbols=symbols, core_buckets=tuple((s, "core_technology") for s in symbols),
        recorded_at=CUT, marker=marker,
    )
    candidates = tuple(symbol for symbol in symbols if symbol.startswith("CAND"))
    flats = tuple(symbol for symbol in symbols if not symbol.startswith("CAND"))
    summary = run_evaluation_only(
        factory, activation_event_id=frozen, symbols=universe.symbols,
        feed=source(candidates, flats), buckets=dict(universe.buckets),
        universe_version=f"{universe.policy_version}:{universe.decision_hash[:12]}",
    )
    return frozen, universe, summary


def _assess(factory, identity=IDENTITY, policy=POLICY):  # type: ignore[no-untyped-def]
    with factory() as session:
        return rc.assess_session(session, identity=identity, registered_policy_version=policy,
                                 signal_session=SIGNAL)


def _shadow(factory, universe, symbols=CORE):  # type: ignore[no-untyped-def]
    return PostgresShadowSourceEvaluationReader(factory).read(
        release=BASELINE_RELEASE, signal_session=SIGNAL,
        universe_version=f"{universe.policy_version}:{universe.decision_hash[:12]}",
        universe_release_hash=universe.decision_hash, symbols=symbols,
        universe_buckets=dict.fromkeys(symbols, "core_technology"),
    )


@pytest.mark.parametrize("reasons", [(PAUSE,), KILL], ids=["b04b_pause", "b05b_kill"])
def test_b04b_b05b_frozen_session_is_evaluated_and_passes_the_study_path(  # type: ignore[no-untyped-def]
    monkeypatch, reasons,
) -> None:
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        before = counts(connection)
        _frozen, universe, summary = _frozen_cut(connection, factory, reasons=reasons)
        assert summary.evaluated == 100 and summary.published_plan_hashes == ()
        statuses = dict(connection.execute(text("""
            SELECT instrument.symbol, evaluation.status FROM strategy_evaluations evaluation
            JOIN instruments instrument ON instrument.id = evaluation.instrument_id
        """)).all())
        assert {statuses["CAND1"], statuses["CAND2"]} == {ENTRY_AUTHORITY_DISABLED}
        assert set(statuses.values()) == {ENTRY_AUTHORITY_DISABLED, "REJECTED"}
        verdict = _assess(factory)
        assert verdict.study_session_complete, verdict.completeness_failures
        assert verdict.release_source == "paper_research_universe_evidence"
        assert verdict.required_member_count == 100 and verdict.cut_mode == "EVALUATION_ONLY"
        assert verdict.release_decision_hash == universe.decision_hash
        # The Shadow source reader resolves the same evidence release (Q10).
        assert set(_shadow(factory, universe)) == set(CORE)
        # Fixture 10: nothing that grants authority was written.
        after = counts(connection)
        assert after["paper_strategy_activation_events"] == before[
            "paper_strategy_activation_events"] + 1  # only the test's own FROZEN row
        assert after["trade_plans"] == after["order_intents"] == 0
        assert after["paper_universe_releases"] == 0


def test_b04b_selection_rank_is_null_exactly_where_the_active_process_gives_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    switch_on(monkeypatch)
    symbols = ("CAND1", "CAND2", "FLAT")
    feed = source(("CAND1", "CAND2"), ("FLAT",))

    def selection(publish: bool) -> dict[str, Any]:
        with database() as (connection, factory):
            seed_baseline(connection)
            frozen = None if publish else freeze(connection)
            run_evaluation_only(factory, activation_event_id=frozen, symbols=symbols,
                                feed=feed, held=frozenset({"CAND1"}), publish=publish)
            return {
                row["symbol"]: row["selection"] for row in connection.execute(text("""
                    SELECT instrument.symbol,
                           evaluation.decision_snapshot->'portfolio_selection' AS selection
                    FROM strategy_evaluations evaluation
                    JOIN instruments instrument ON instrument.id = evaluation.instrument_id
                """)).mappings()
            }

    active, frozen = selection(True), selection(False)
    for symbol in ("CAND1", "CAND2"):
        assert frozen[symbol]["selection_rank"] == active[symbol]["selection_rank"]
        assert frozen[symbol]["reason_codes"] == [*active[symbol]["reason_codes"],
                                                  ENTRY_AUTHORITY_DISABLED]
        assert frozen[symbol]["selected"] is False
    assert active["CAND1"]["selection_rank"] is None  # held: null in both
    assert active["CAND2"]["selection_rank"] is not None
    assert frozen["FLAT"] is None and active["FLAT"] is None


def test_b09a_incomplete_release_is_stored_flagged_and_refused(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        symbols = ("CAND1", "FLAT")
        _frozen, universe, _summary = _frozen_cut(connection, factory, reasons=(PAUSE,),
                                                  symbols=symbols)
        assert universe.research_population_complete is False
        stored = connection.execute(text(
            "SELECT count(*) FROM paper_research_universe_evidence")).scalar_one()
        assert stored == 1  # stored, never dropped
        verdict = _assess(factory)
        assert rc.POPULATION_INCOMPLETE in verdict.completeness_failures
        assert not verdict.study_session_complete
        assert _shadow(factory, universe, symbols) is None


def test_b09b_b13e_changed_evaluator_identity_is_excluded(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Evaluations matching on three fields but not code_hash are not the identity's."""
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        _frozen_cut(connection, factory, reasons=(PAUSE,))
        changed = replace(IDENTITY, code_hash="0" * 64)
        verdict = _assess(factory, identity=changed)
        assert verdict.completeness_failures == (rc.RELEASE_MISSING,)
        # Same release, evaluator rows under another code hash: never counted.
        with factory() as session:
            rows = rc._evaluations(session, identity=changed, signal_session=SIGNAL,
                                   symbols=list(CORE))
        assert rows == {}
        assert _assess(factory).study_session_complete


def test_b09c_conflicting_same_identity_release_is_rejected_by_every_reader(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        _frozen, universe, _ = _frozen_cut(connection, factory, reasons=(PAUSE,),
                                           symbols=("CAND1", "FLAT"))
        # A paper_universe_releases row bound to the same identity cannot exist (one marker
        # per identity and session); a second evidence row of the identity is the conflict.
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
        verdict = _assess(factory)
        assert verdict.release_dual_source_conflict is True
        assert verdict.completeness_failures == (rc.RELEASE_DUAL_SOURCE_CONFLICT,)
        assert _shadow(factory, universe, ("CAND1", "FLAT")) is None


def _registration(tmp_path: Path) -> da.Registration:
    from test_docs27_analysis import registration

    data = registration(
        strategy_id=IDENTITY.strategy_id, strategy_version=IDENTITY.version,
        parameter_hash=IDENTITY.parameter_hash, code_hash=IDENTITY.code_hash,
        universe_policy_version=POLICY, window_first_signal_session=SIGNAL.isoformat(),
    )
    path = tmp_path / "registration.json"
    import json

    path.write_text(json.dumps(data))
    return da.load_registration(path)


def _session_reasons(factory, tmp_path, *, foreign: bool):  # type: ignore[no-untyped-def]
    pins = StudyPins(identity=IDENTITY, universe_policy_version=POLICY,
                     window_first_signal_session=SIGNAL)
    calendar = [{"session_date": SIGNAL, "position": 1, "close_at": HISTORY[-1].close_at}]
    with factory() as session:
        sessions, members = session_rows(session, pins, calendar)
        evaluations = evaluation_rows(session, calendar)
    parsed = {
        name: sc.parse_rows(sc.FILES[name], render_file(name, rows).splitlines())
        for name, rows in (("sessions.jsonl", sessions), ("members.jsonl", members),
                           ("evaluations.jsonl", evaluations))
    }
    reasons, _candidates, foreign_count = da._session_reasons(
        parsed["sessions.jsonl"][0], parsed["members.jsonl"], parsed["evaluations.jsonl"],
        _registration(tmp_path),
    )
    return parsed, reasons, foreign_count


def test_b13a_i_coexisting_releases_do_not_fail_the_study_session(  # type: ignore[no-untyped-def]
    monkeypatch, tmp_path,
) -> None:
    """Releases of two identities on one session, evaluations of the registered one only:
    the study path resolves its own release and coexistence fails nothing."""
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        _frozen, universe, _ = _frozen_cut(connection, factory, reasons=(PAUSE,))
        other = replace(IDENTITY, code_hash="f" * 64)
        from test_w47b_evidence_postgres import _insert_publication_release, _publication_marker

        from swing_trading_assistant.persistence import evaluation_cut as cuts

        release_id, digest = _insert_publication_release(connection)
        with factory.begin() as session:
            assert cuts.bind_release(
                session, marker=_publication_marker(factory, other),
                release_table="paper_universe_releases", release_id=release_id,
                policy_version=POLICY, decision_hash=digest, bound_at=CUT,
            )
        verdict = _assess(factory)
        assert verdict.study_session_complete and not verdict.release_dual_source_conflict
        parsed, reasons, foreign = _session_reasons(factory, tmp_path, foreign=False)
        assert foreign == 0
        assert da.R_RELEASE_CONFLICT not in reasons and da.R_IDENTITY not in reasons
        assert parsed["sessions.jsonl"][0]["release_source"] == "paper_research_universe_evidence"
        # The Shadow reader half: each identity's reader resolves its own release only.
        assert set(_shadow(factory, universe)) == set(CORE)
        other_release = replace(BASELINE_RELEASE, code_hash="f" * 64)
        assert PostgresShadowSourceEvaluationReader(factory).read(
            release=other_release, signal_session=SIGNAL,
            universe_version=f"{universe.policy_version}:{universe.decision_hash[:12]}",
            universe_release_hash=universe.decision_hash, symbols=CORE,
            universe_buckets=dict.fromkeys(CORE, "core_technology"),
        ) is None
        assert PostgresShadowSourceEvaluationReader(factory).read(
            release=other_release, signal_session=SIGNAL,
            universe_version=f"{POLICY}:{digest[:12]}", universe_release_hash=digest,
            symbols=("CAND", "FLAT"),
            universe_buckets=dict.fromkeys(("CAND", "FLAT"), "core_technology"),
        ) is None  # its own (incomplete) publication release, never ours


def test_b13a_ii_foreign_identity_evaluation_is_identity_mismatch_in_v3(  # type: ignore[no-untyped-def]
    monkeypatch, tmp_path,
) -> None:
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        _frozen_cut(connection, factory, reasons=(PAUSE,), symbols=("CAND1", "FLAT"))
        # One stored evaluation of a member under another identity (docs27-export-v3
        # exports every identity's evaluations; 19.9.4 keeps the analysis rule).
        connection.execute(text("""
            INSERT INTO strategy_versions
              (id, strategy_id, version, parameter_hash, code_hash, status, activated_at)
            SELECT gen_random_uuid(), strategy_id, 'foreign-v1', parameter_hash, code_hash,
                   'ACTIVE', activated_at FROM strategy_versions
        """))
        connection.execute(text("""
            INSERT INTO strategy_evaluations
              (id, instrument_id, strategy_version_id, signal_session, input_hash,
               decision_hash, status, rejection_reasons, decision_snapshot, created_at)
            SELECT gen_random_uuid(), evaluation.instrument_id,
                   (SELECT id FROM strategy_versions WHERE version = 'foreign-v1'),
                   evaluation.signal_session, evaluation.input_hash,
                   md5('foreign' || evaluation.decision_hash)
                     || md5('identity' || evaluation.decision_hash),
                   evaluation.status, evaluation.rejection_reasons,
                   jsonb_set(evaluation.decision_snapshot, '{strategy_version}',
                             '"foreign-v1"'),
                   evaluation.created_at
            FROM strategy_evaluations evaluation
            JOIN instruments instrument ON instrument.id = evaluation.instrument_id
            WHERE instrument.symbol = 'FLAT'
        """))
        with factory() as session:
            pins = StudyPins(identity=IDENTITY, universe_policy_version=POLICY,
                             window_first_signal_session=SIGNAL)
            calendar = [{"session_date": SIGNAL, "position": 1,
                         "close_at": HISTORY[-1].close_at}]
            sessions, members = session_rows(session, pins, calendar)
            evaluations = evaluation_rows(session, calendar)
        rows = {"sessions.jsonl": sessions, "members.jsonl": members,
                "evaluations.jsonl": evaluations}
        parsed = {name: sc.parse_rows(sc.FILES[name], render_file(name, value).splitlines())
                  for name, value in rows.items()}
        reasons, _candidates, foreign = da._session_reasons(
            parsed["sessions.jsonl"][0], parsed["members.jsonl"],
            parsed["evaluations.jsonl"], _registration(tmp_path))
        assert foreign == 1 and da.R_IDENTITY in reasons
        # The foreign evaluation is the analysis's to reject: the completeness module's
        # verdict holds only the small population's own failure, not an identity one.
        assert tuple(parsed["sessions.jsonl"][0]["completeness_failures"]) == (
            rc.POPULATION_INCOMPLETE,)


def test_docs27_export_writes_a_valid_v3_export_from_part_b_rows(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """The export query (built to docs27-export-v3) round-trips through the contract's
    own loader; completeness comes only from S/research_completeness.py."""
    from sqlalchemy.orm import Session

    from scripts import docs27_export

    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        _frozen_cut(connection, factory, reasons=KILL, symbols=("CAND1", "FLAT"))
        pins = StudyPins(identity=IDENTITY, universe_policy_version=POLICY,
                         window_first_signal_session=SIGNAL)
        out = tmp_path / "export"
        manifest = docs27_export.export(
            Session(bind=connection), out, pins=pins, query_commit="0" * 40,
            cut_id="interim-1", cut_session=SIGNAL, terminal=False,
            planned_extraction_utc=None,
        )
        _manifest, files = sc.load_export(out, tuple(sc.FILES))
        assert manifest["data_cut"]["completion"] is None  # no qualifying pass yet
        assert manifest["export_query_blob"] == docs27_export.export_query_blob()
        row = files["sessions.jsonl"][0]
        assert row["operating_state"] == "IDLE_AFTER_KILL"
        assert row["cut_mode"] == "EVALUATION_ONLY"
        assert row["release_source"] == "paper_research_universe_evidence"
        assert row["completeness_module_blob"] == docs27_export.completeness_module_blob()
        assert {plan["plan_state"] for plan in files["plans.jsonl"]} == {"NOT_PUBLISHED"}
        assert {e["status"] for e in files["evaluations.jsonl"]} == {
            ENTRY_AUTHORITY_DISABLED, "REJECTED"}


def test_18_6_session_with_a_quarantined_member_reads_incomplete(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """18.6: a setup-qualified symbol dropped by quarantine leaves no evaluation row; the
    session is unavailable, never silently thinner (research_completeness._quarantined)."""
    switch_on(monkeypatch)
    with database() as (connection, factory):
        seed_baseline(connection)
        frozen = freeze(connection, reasons=(PAUSE,))
        repository = PostgresChampionRepository(factory)
        marker = repository.reserve_evaluation_cut(
            signal_session=SIGNAL, mode=CUT_MODE_EVALUATION_ONLY, activation_event_id=frozen,
            reserved_at=CUT,
        )
        members = ("CAND1", "FLAT", "QUAR")
        universe = repository.resolve_evidence_research_universe(
            signal_session=SIGNAL, discovery_version="d", assessment_version="a",
            base_universe_version="core-test-v1", core_symbols=members,
            core_buckets=tuple((s, "core_technology") for s in members),
            recorded_at=CUT, marker=marker,
        )
        run_evaluation_only(
            factory, activation_event_id=frozen, symbols=("CAND1", "FLAT"),
            feed=source(("CAND1",), ("FLAT",)),
            universe_version=f"{universe.policy_version}:{universe.decision_hash[:12]}",
        )
        key = (f"{IDENTITY.strategy_id}:{IDENTITY.version}:QUAR:{SIGNAL.isoformat()}")
        connection.execute(text("""
            INSERT INTO audit_events (id, actor, action, entity_type, entity_id, event_data,
                                      occurred_at, idempotency_key)
            VALUES (gen_random_uuid(), 'test', 'EVALUATION_INPUT_CONFLICT_QUARANTINED',
                    'instrument', gen_random_uuid(), CAST(:data AS jsonb), :at, :key)
        """), {"data": f'{{"evaluation_key": "{key}"}}', "at": CUT, "key": f"q:{key}"})
        verdict = _assess(factory)
        assert verdict.quarantined_member_count == 1
        assert rc.MEMBER_QUARANTINED in verdict.completeness_failures
        assert rc.EVALUATION_MISSING not in verdict.completeness_failures
        assert not verdict.study_session_complete
        parsed, reasons, _foreign = _session_reasons(factory, tmp_path, foreign=False)
        assert parsed["sessions.jsonl"][0]["quarantined_member_count"] == 1
        assert da.R_QUARANTINED in reasons
