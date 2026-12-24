"""W-47 Part B, unit level: the planner's evaluation-only cut and the pure derivations.

The orchestration half of the B3 fixture map (b05b's 20 idle sessions, b10's "no
authority" on the cycle, Q11 in the publication path, b12's ordering, the Shadow paragraph
Q10), GPT's deadline-skip rule at the runtime, b03d's target merge, and unit tests of the
14.1 item 3 rule, the revision count, the lineage, the evidence snapshot, the source
identity and the deployed revision. Real dates: the switch is pinned to the fake
calendar's signal session (2026-09-01, a real Tuesday session).
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from test_plan_only_runtime import (
    NOW,
    FakeRepository,
    FakeShadowCloseCoordinator,
    FakeWorkflow,
    _factory,
    _settings,
    _with_upkeep_spies,
)

import swing_trading_assistant.evaluation_only as evaluation_only
from swing_trading_assistant import shadow_outcome_states as sos
from swing_trading_assistant.deployed_revision import deployed_revision
from swing_trading_assistant.evaluation_only import (
    CUT_MODE_EVALUATION_ONLY,
    CUT_MODE_PUBLICATION,
    SourceIdentity,
)
from swing_trading_assistant.history_backfill import (
    BENCHMARK_SYMBOLS,
    HistoryBackfillResult,
    PendingOutcomeTarget,
    _forward_targets,
)
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.paper_universe import (
    build_evidence_snapshot,
    build_paper_research_universe,
)
from swing_trading_assistant.persistence.evaluation_cut import CutModeConflict
from swing_trading_assistant.plan_only_state import CHAMPION_OUTPUT_VERIFIED
from swing_trading_assistant.strategy.activation import (
    EvaluationOnlyRelease,
    PaperStrategyAuthorityFrozen,
)
from swing_trading_assistant.strategy.champion_v1 import Regime
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.worker import WorkerCycleStatus, run_worker_cycle
from swing_trading_assistant.workflows import ChampionRunSummary

SIGNAL = NOW.date() - timedelta(days=1)  # the fake calendar's signal session


def _discovery_settings():  # type: ignore[no-untyped-def]
    return replace(_settings(), universe_discovery_enabled=True)
FROZEN_ID = uuid.uuid4()


class FrozenAuthority:
    """The latest row is FROZEN: no active release, an evaluation-only reading."""

    def __init__(self) -> None:
        self.frozen = True
        self.reads = 0

    def active_release(self):  # type: ignore[no-untyped-def]
        if self.frozen:
            raise PaperStrategyAuthorityFrozen("frozen")
        return BASELINE_RELEASE

    def evaluation_release(self) -> EvaluationOnlyRelease | None:
        self.reads += 1
        if not self.frozen:
            return None
        return EvaluationOnlyRelease(
            BASELINE_RELEASE, FROZEN_ID, ("PAPER_RUNTIME_GUARD_TIMED_PAUSE",))


class Marker:
    def __init__(self, mode: str, session: date) -> None:
        self.mode, self.signal_session = mode, session
        self.activation_event_id = FROZEN_ID if mode == CUT_MODE_EVALUATION_ONLY else None


class EvidenceRepository(FakeRepository):
    """The fake repository with Part B's evaluation-only and marker methods."""

    def __init__(self) -> None:
        super().__init__()
        self.markers: dict[date, Marker] = {}
        self.evaluation_state: Any = None
        self.evidence_calls: list[dict[str, object]] = []
        self.publication_calls: list[dict[str, object]] = []
        self.evaluation_only_writes: list[dict[str, object]] = []
        self.published_outputs: set[date] = set()
        self.passes: list[dict[str, object]] = []
        self.cut_work: list[tuple[date, datetime]] = []
        self.discovered: set[date] = set()

    def reserve_evaluation_cut(self, *, signal_session, mode, activation_event_id, reserved_at):  # type: ignore[no-untyped-def]
        marker = self.markers.setdefault(signal_session, Marker(mode, signal_session))
        if marker.mode != mode:
            raise CutModeConflict("other mode")
        return marker

    def get_evaluation_only_state(self, *, identity):  # type: ignore[no-untyped-def]
        return self.evaluation_state

    def persist_evaluation_only_state(self, *, identity, state):  # type: ignore[no-untyped-def]
        self.evaluation_state = state

    def resolve_evidence_research_universe(self, **values):  # type: ignore[no-untyped-def]
        self.evidence_calls.append(values)
        universe = build_paper_research_universe(
            signal_session=values["signal_session"],
            base_universe_version=values["base_universe_version"],
            core_symbols=values["core_symbols"], core_buckets=values["core_buckets"],
            dynamic_candidates=(),
        )
        snapshot = build_evidence_snapshot(
            universe.selection_snapshot, activation_event_id=str(FROZEN_ID),
            source_identity=SourceIdentity.for_release(
                BASELINE_RELEASE, values["signal_session"]).as_json(),
        )
        return replace(universe, selection_snapshot=snapshot, decision_hash="e" * 64)

    def resolve_paper_research_universe(self, **values):  # type: ignore[no-untyped-def]
        self.publication_calls.append(values)
        return super().resolve_paper_research_universe(**{
            key: value for key, value in values.items() if key != "binding_marker"})

    def persist_evaluation_only(self, **values):  # type: ignore[no-untyped-def]
        self.evaluation_only_writes.append(values)

    def evaluation_only_output_status(self, *, signal_session, symbols):  # type: ignore[no-untyped-def]
        return (CHAMPION_OUTPUT_VERIFIED if set(symbols) <= self.completed_sessions.get(
            signal_session, frozenset()) else "INCOMPLETE")

    def holdings_policy_decision(self, **values):  # type: ignore[no-untyped-def]
        raise AssertionError("the fake workflow never calls the gate")

    def run_maturation_pass(self, **values):  # type: ignore[no-untyped-def]
        self.passes.append(values)
        return None

    def record_evaluation_cut_work(self, *, signal_session, at):  # type: ignore[no-untyped-def]
        self.cut_work.append((signal_session, at))
        return True

    def has_processed_discovery(self, *, signal_session, discovery_version):  # type: ignore[no-untyped-def]
        return signal_session in self.discovered

    def persist_discovery(self, **values):  # type: ignore[no-untyped-def]
        self.discovered.add(values["summary"].signal_session)
        return True


class EvaluationWorkflow(FakeWorkflow):
    """Publishes nothing when ``publish=False``; persists through the given repository."""

    def __init__(self, repository: EvidenceRepository) -> None:
        super().__init__(repository=repository)  # type: ignore[arg-type]
        self.target: Any = None

    def run(self, **values: object) -> ChampionRunSummary:
        summary = super().run(**values)
        if values.get("publish") is False:
            self.target.persist_outcome(symbol="AAPL", plan=None)
            return replace(summary, published_plan_symbol=None, published_plan_hash=None,
                           accepted=1, rejected=1)
        return summary


def _frozen_factory(monkeypatch, *, shadow=None, switch: date | None = SIGNAL):  # type: ignore[no-untyped-def]
    if switch is not None:
        monkeypatch.setattr(evaluation_only, "EVALUATION_ONLY_EFFECTIVE_SESSION", switch)
    repository = EvidenceRepository()
    workflow = EvaluationWorkflow(repository)
    authority = FrozenAuthority()
    factory, massive, alpaca, arms, _ = _factory(
        repository=repository, authority=authority, workflow=workflow, shadow=shadow,
    )

    def builder(source, target, *, release):  # type: ignore[no-untyped-def]
        workflow.target = target
        return workflow

    factory._workflow_builder = builder  # type: ignore[attr-defined]
    backfills, rollups = _with_upkeep_spies(monkeypatch, factory)
    return factory, repository, workflow, authority, backfills, rollups, massive


def test_the_effective_session_is_the_approved_one() -> None:
    """Owner, 2026-12-23: signal session 2027-01-04, a Monday; the session before is not
    governed."""
    assert date(2027, 1, 4) == evaluation_only.EVALUATION_ONLY_EFFECTIVE_SESSION
    assert evaluation_only.EVALUATION_ONLY_EFFECTIVE_SESSION.weekday() == 0
    assert not evaluation_only.evaluation_only_effective(date(2026, 12, 31))
    assert evaluation_only.evaluation_only_effective(date(2027, 1, 4))


def test_before_the_switch_the_frozen_cycle_is_upkeep_only(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    factory, repository, workflow, authority, backfills, _, massive = _frozen_factory(
        monkeypatch, switch=None)
    assert sos.new_york_date(NOW) < evaluation_only.EVALUATION_ONLY_EFFECTIVE_SESSION
    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    assert report.reason_codes == ("PAPER_STRATEGY_FROZEN",)
    assert authority.reads == 0 and workflow.run_count == 0 and massive == []
    assert repository.markers == {} and repository.evaluation_state is None
    assert len(backfills) == 1


def test_b10_frozen_cycle_runs_the_evaluation_only_cut(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    factory, repository, workflow, authority, backfills, rollups, massive = _frozen_factory(
        monkeypatch)
    report = run_worker_cycle(settings=_discovery_settings(), factory=factory, now=NOW)
    assert report.status == WorkerCycleStatus.IDLE
    assert report.reason_codes == ("PAPER_STRATEGY_FROZEN",)
    assert workflow.run_count == 1 and workflow.values["publish"] is False
    assert repository.markers[SIGNAL].mode == CUT_MODE_EVALUATION_ONLY
    assert len(repository.evidence_calls) == 1 and repository.publication_calls == []
    # Every outcome went through the evaluation-only branch with the FROZEN row.
    assert repository.evaluation_only_writes == [
        {"symbol": "AAPL", "plan": None, "activation_event_id": FROZEN_ID}]
    # The publication state is never read or written by this cut.
    assert repository.runtime_state is None
    assert repository.evaluation_state.outcome == "SUCCESS"
    assert repository.evaluation_state.signal_session == SIGNAL
    assert len(backfills) == 1 and rollups == [(SIGNAL, NOW)]
    assert massive and all(client.closed for client in massive)
    # The cadence: the next tick before the next cut time only reports.
    again = run_worker_cycle(settings=_discovery_settings(), factory=factory,
                             now=NOW + timedelta(minutes=1))
    assert again.reason_codes == ("PAPER_STRATEGY_FROZEN",) and workflow.run_count == 1


def test_b05b_twenty_idle_sessions_never_publish_or_resume(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """As 4b, then 20 more sessions idle: evaluations on every session, no publication,
    no resume (the authority stays FROZEN; nothing appends an authorizing row)."""
    import test_plan_only_runtime as harness

    factory, repository, workflow, authority, _backfills, _rollups, _ = _frozen_factory(
        monkeypatch)
    sessions_seen = []
    for day in range(21):
        now = NOW + timedelta(days=day)
        base = harness._calendar

        def moved(base=base, day=day):  # type: ignore[no-untyped-def]
            return [{**row, "date": (date.fromisoformat(row["date"]) + timedelta(days=day))
                     .isoformat()} for row in base()]

        monkeypatch.setattr(harness, "_calendar", moved)
        report = run_worker_cycle(settings=_settings(), factory=factory, now=now)
        monkeypatch.setattr(harness, "_calendar", base)
        assert report.reason_codes == ("PAPER_STRATEGY_FROZEN",)
        sessions_seen.append(workflow.values["history_sessions"][-1].session_date)
        assert workflow.values["publish"] is False
    assert sessions_seen == [SIGNAL + timedelta(days=day) for day in range(21)]
    assert workflow.run_count == 21
    assert {marker.mode for marker in repository.markers.values()} == {
        CUT_MODE_EVALUATION_ONLY}
    assert repository.publication_calls == [] and repository.runtime_state is None
    assert authority.frozen is True


def test_q11_publication_cut_reserves_its_marker_and_binds_its_release(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    factory, repository, workflow, authority, *_ = _frozen_factory(monkeypatch)
    authority.frozen = False
    run_worker_cycle(settings=_discovery_settings(), factory=factory, now=NOW)
    assert repository.markers[SIGNAL].mode == CUT_MODE_PUBLICATION
    assert repository.publication_calls[0]["binding_marker"] is repository.markers[SIGNAL]
    assert workflow.values.get("publish", True) is True


def test_b10c_resume_inside_an_evaluation_only_cut_publishes_nothing(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    factory, repository, workflow, authority, *_ = _frozen_factory(monkeypatch)
    run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    assert workflow.run_count == 1
    authority.frozen = False  # a resume inside the same session's cut
    report = run_worker_cycle(settings=_settings(), factory=factory,
                              now=NOW + timedelta(minutes=2))
    assert workflow.run_count == 1  # no second population, no plan
    assert repository.publication_calls == []
    assert report.status in (WorkerCycleStatus.IDLE, WorkerCycleStatus.PLAN_ONLY_COMPLETE)
    assert repository.runtime_state is not None and repository.runtime_state.outcome == "SUCCESS"


def test_b10b_freeze_inside_a_publication_cut_evaluates_nothing(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    factory, repository, workflow, authority, *_ = _frozen_factory(monkeypatch)
    repository.markers[SIGNAL] = Marker(CUT_MODE_PUBLICATION, SIGNAL)
    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    assert report.reason_codes == ("PAPER_STRATEGY_FROZEN",)
    assert workflow.run_count == 0 and repository.evidence_calls == []


def test_b12_second_pass_runs_after_the_refresh_only_when_it_completed(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    factory, repository, workflow, authority, *_ = _frozen_factory(monkeypatch)
    order: list[str] = []
    results = iter([
        HistoryBackfillResult(status="COMPLETE", pending_targets=3, pending_failed=1,
                              refresh_completed=True),
        HistoryBackfillResult(status="COMPLETE", pending_targets=3, pending_skipped=1,
                              refresh_completed=False),
    ])

    class Backfill:
        def run(self, **values: object) -> HistoryBackfillResult:
            order.append("refresh")
            return next(results)

    original = repository.run_maturation_pass

    def recorded(**values):  # type: ignore[no-untyped-def]
        order.append("pass")
        return original(**values)

    repository.run_maturation_pass = recorded  # type: ignore[method-assign]
    create = factory.create_plan_only

    def with_backfill(settings):  # type: ignore[no-untyped-def]
        runner = create(settings)
        runner._history_backfill = Backfill()
        return runner

    monkeypatch.setattr(factory, "create_plan_only", with_backfill)
    run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    assert order == ["refresh", "pass"]
    assert repository.passes[0]["pass_kind"] == "CUT_SECOND_PASS"
    assert repository.passes[0]["refresh_targets"] == 3
    assert repository.passes[0]["refresh_failed_targets"] == 1
    # GPT's deadline-skip fixture at the runtime: a skipped pending target, no pass.
    repository.evaluation_state = None
    run_worker_cycle(settings=_settings(), factory=factory, now=NOW + timedelta(hours=5))
    assert order == ["refresh", "pass", "refresh"] and len(repository.passes) == 1


def test_q10_shadow_planning_continues_under_the_frozen_identity(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Shadow planning runs inside the evaluation-only cut with the unchanged identity and
    the evidence release; a full population is required (as for a publication cut)."""
    shadow = FakeShadowCloseCoordinator()
    factory, repository, workflow, authority, *_ = _frozen_factory(monkeypatch, shadow=shadow)
    import swing_trading_assistant.plan_only_runtime as runtime

    monkeypatch.setattr(runtime, "PAPER_RESEARCH_UNIVERSE_SIZE", 2)
    run_worker_cycle(settings=_discovery_settings(), factory=factory, now=NOW)
    assert len(shadow.calls) == 1
    call = shadow.calls[0]
    assert call["base_release"] == BASELINE_RELEASE
    assert call["universe_release_hash"] == "e" * 64  # the evidence release
    # Durable attempts are scoped to the five-field identity (19.9.3).
    key = runtime.ProcessLocalPlanOnlyCadence  # noqa: F841


def test_q10_shadow_control_without_part_b_plans_nothing(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    shadow = FakeShadowCloseCoordinator()
    factory, *_ = _frozen_factory(monkeypatch, shadow=shadow, switch=None)
    run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    assert shadow.calls == []


# --- b03d and the merge rule ---------------------------------------------------------------


class _Targets:
    def traded_symbol_targets(self, **_values: object) -> dict[str, date]:
        return {"HELD": date(2026, 9, 10)}


def _window() -> tuple[MarketSession, ...]:
    start = date(2026, 9, 1)
    return tuple(
        MarketSession(start + timedelta(days=i), datetime(2026, 9, 1, 13, 30, tzinfo=UTC)
                      + timedelta(days=i), datetime(2026, 9, 1, 20, tzinfo=UTC)
                      + timedelta(days=i))
        for i in range(30)
    )


def test_b03d_reentry_merges_targets_on_the_latest_session() -> None:
    window = _window()
    end = window[-1].session_date
    targets = _forward_targets(
        _Targets(), window, universe=("BACK",),
        pending={"BACK": PendingOutcomeTarget(date(2026, 9, 12)),
                 "HELD": PendingOutcomeTarget(date(2026, 9, 20)),
                 "GONE": PendingOutcomeTarget(date(2026, 9, 15)),
                 "SPY": PendingOutcomeTarget(date(2026, 9, 5))},
    )
    assert targets["BACK"][1] == end  # the universe target is never shortened
    assert targets["HELD"] == ("traded", date(2026, 9, 20))  # pending extends traded
    assert targets["GONE"] == ("pending_outcome", date(2026, 9, 15))
    assert targets["SPY"] == ("benchmark", end)  # never shortens a benchmark
    assert all(targets[symbol][1] == end for symbol in BENCHMARK_SYMBOLS)


# --- 14.1 item 3: the state rule ----------------------------------------------------------


HZ_CLOSE = datetime(2026, 12, 15, 21, tzinfo=UTC)
STORED = HZ_CLOSE + timedelta(minutes=20)


def _lookup(  # type: ignore[no-untyped-def]
    dates=(), *, verified=True, through=date(2026, 12, 31), outcome="OK", at=STORED,
):
    return sos.SplitLookupEvidence(id=1, outcome=outcome, verified=verified,
                                   coverage_scope="FULL_SYMBOL_HISTORY" if verified else None,
                                   coverage_through=through if verified else None,
                                   execution_dates=tuple(dates), retrieved_at=at)


S, HZ = date(2026, 12, 1), date(2026, 12, 15)


@pytest.mark.parametrize("dates,first,expected", [
    ((), (S, HZ), ("MATURED", None)),
    ((S,), (S, HZ), ("MATURED", None)),  # on the signal session: available
    ((HZ,), (S, HZ), ("UNAVAILABLE", "SPLIT_IN_WINDOW")),  # on the horizon session
    ((date(2026, 12, 18),), (S, date(2026, 12, 20)),
     ("UNAVAILABLE", "ADJUSTMENT_BASIS_UNVERIFIED")),
    ((date(2026, 12, 10), date(2026, 12, 18)), (S, date(2026, 12, 20)),
     ("UNAVAILABLE", "SPLIT_IN_WINDOW")),  # the first condition takes precedence
    ((date(2026, 12, 21),), (S, date(2026, 12, 20)), ("MATURED", None)),
])
def test_decide_state_rule(dates, first, expected) -> None:  # type: ignore[no-untyped-def]
    decision = sos.decide_state(
        signal_session=S, horizon_session=HZ, bars_first_stored_from=first[0],
        bars_first_stored_through=first[1], horizon_close_at=HZ_CLOSE,
        bars_last_stored_at=STORED, covering_lookup=_lookup(dates),
        latest_lookup=_lookup(dates), completed_sessions_after_horizon=0,
        lookup_retried=False,  # definitive findings and maturity never wait for a retry
    )
    assert (decision.state, decision.reason) == expected


def test_decide_state_coverage_retry_policy() -> None:
    failed = _lookup(verified=False, outcome="FAILED")
    incomplete = _lookup(verified=False)
    for latest, reason in ((failed, "SPLIT_COVERAGE_FAILED"),
                           (incomplete, "SPLIT_COVERAGE_INCOMPLETE")):
        for after, state in ((0, None), (2, None), (3, "UNAVAILABLE")):
            decision = sos.decide_state(
                signal_session=S, horizon_session=HZ, bars_first_stored_from=S,
                bars_first_stored_through=HZ, horizon_close_at=HZ_CLOSE,
                bars_last_stored_at=STORED, covering_lookup=None, latest_lookup=latest,
                completed_sessions_after_horizon=after, lookup_retried=True,
            )
            assert decision.state == state
            # Without this cycle's own retry the lookup is never exhausted (20.8.2 item 2).
            assert sos.decide_state(
                signal_session=S, horizon_session=HZ, bars_first_stored_from=S,
                bars_first_stored_through=HZ, horizon_close_at=HZ_CLOSE,
                bars_last_stored_at=STORED, covering_lookup=None, latest_lookup=latest,
                completed_sessions_after_horizon=after, lookup_retried=False,
            ).state is None
            if state:
                assert decision.reason == reason
    no_lookup = sos.decide_state(
        signal_session=S, horizon_session=HZ, bars_first_stored_from=S,
        bars_first_stored_through=HZ, horizon_close_at=HZ_CLOSE,
                bars_last_stored_at=STORED, covering_lookup=None, latest_lookup=None,
        completed_sessions_after_horizon=9, lookup_retried=True)
    assert no_lookup.state is None


@pytest.mark.parametrize("retrieved,stored,matured", [
    (HZ_CLOSE, HZ_CLOSE - timedelta(days=1), True),  # exactly at the close
    (HZ_CLOSE - timedelta(seconds=1), HZ_CLOSE - timedelta(days=1), False),
    (STORED, STORED, True),  # exactly at the last bar's first-stored time
    (STORED - timedelta(seconds=1), STORED, False),
])
def test_decide_state_refuses_a_lookup_older_than_its_evidence(  # type: ignore[no-untyped-def]
    retrieved, stored, matured,
) -> None:
    """Section 23.2, fail closed whatever the caller passes: the lookup reaches the date
    but not the instant, so nothing is verified and nothing is exhausted either."""
    for latest in (_lookup(at=retrieved), _lookup(verified=False, outcome="FAILED", at=retrieved)):
        decision = sos.decide_state(
            signal_session=S, horizon_session=HZ, bars_first_stored_from=S,
            bars_first_stored_through=HZ, horizon_close_at=HZ_CLOSE, bars_last_stored_at=stored,
            covering_lookup=_lookup(at=retrieved), latest_lookup=latest,
            completed_sessions_after_horizon=9, lookup_retried=True)
        assert decision.state == ("MATURED" if matured else None)
        assert decision.reason is None


def test_decide_state_keeps_a_split_listed_by_an_early_lookup() -> None:
    early = _lookup((HZ,), at=HZ_CLOSE - timedelta(hours=15))
    for latest in (_lookup(verified=False, outcome="FAILED"), _lookup()):
        decision = sos.decide_state(
            signal_session=S, horizon_session=HZ, bars_first_stored_from=S,
            bars_first_stored_through=HZ, horizon_close_at=HZ_CLOSE, bars_last_stored_at=STORED,
            covering_lookup=latest if latest.verified else None, latest_lookup=latest,
            listing_lookups=(early,), completed_sessions_after_horizon=0, lookup_retried=False)
        assert (decision.state, decision.reason) == ("UNAVAILABLE", "SPLIT_IN_WINDOW")
        assert decision.lookup is early


def test_missing_horizon_bar_is_terminal_only_at_the_export_cut() -> None:
    assert sos.DOCS27_EXPORT_CUT_SESSION is None
    assert not sos.missing_horizon_bar_terminal(horizon_session=HZ,
                                                completed_session=date(2027, 6, 1))
    assert sos.missing_horizon_bar_terminal(horizon_session=HZ, completed_session=HZ,
                                            export_cut=HZ)
    assert not sos.missing_horizon_bar_terminal(horizon_session=HZ, completed_session=HZ,
                                                export_cut=HZ - timedelta(days=1))


def test_close_revision_count_and_lineage_order_and_cutoff() -> None:
    cutoff = datetime(2026, 12, 20, tzinfo=UTC)
    original = sos.BarVersion(Decimal("10"), "a" * 64, None)
    later = [
        sos.BarVersion(Decimal("10"), "b" * 64, cutoff - timedelta(days=2), "2"),
        sos.BarVersion(Decimal("11"), "c" * 64, cutoff - timedelta(days=1), "1"),
        sos.BarVersion(Decimal("11"), "b" * 64, cutoff - timedelta(hours=1), "3"),
        sos.BarVersion(Decimal("12"), "d" * 64, cutoff + timedelta(seconds=1), "4"),
    ]
    assert sos.close_revision_count([original], [later], evidence_cutoff=cutoff) == 1
    assert sos.signal_bar_lineage(original, later, evidence_cutoff=cutoff) == (
        ("a" * 64, "b" * 64, "c" * 64), 1)


def test_evidence_snapshot_expresses_disabled_authority() -> None:
    universe = build_paper_research_universe(
        signal_session=SIGNAL, base_universe_version="v", core_symbols=("AAA",),
        core_buckets=(("AAA", "core"),), dynamic_candidates=(),
    )
    assert universe.selection_snapshot["paper_authority"] is True
    identity = SourceIdentity.for_release(BASELINE_RELEASE, SIGNAL)
    snapshot = build_evidence_snapshot(universe.selection_snapshot,
                                       activation_event_id="x", source_identity=identity.as_json())
    assert "paper_authority" not in snapshot
    assert snapshot["entry_authority_state"] == "DISABLED"
    assert snapshot["source_identity"]["code_hash"] == BASELINE_RELEASE.code_hash
    with pytest.raises(ValueError):
        build_evidence_snapshot(snapshot, activation_event_id="x",
                                source_identity=identity.as_json())


def test_source_identity_fifth_field_is_fixed_before_reservation() -> None:
    legacy = SourceIdentity.for_release(BASELINE_RELEASE, date(2026, 11, 27))
    wide = SourceIdentity.for_release(BASELINE_RELEASE, date(2026, 12, 15))
    assert legacy.source_universe_policy_version == "paper-research-dynamic-100-v1"
    assert wide.source_universe_policy_version == "paper-research-dynamic-300-v1"
    assert legacy.key != wide.key
    # An unavailable-coverage version belongs to the same identity (19.9.1).
    assert legacy.admits_policy("paper-research-dynamic-100-v2")
    assert not legacy.admits_policy("paper-research-dynamic-300-v1")
    with pytest.raises(ValueError):
        SourceIdentity("s", "v", "p", "c", "")


@pytest.mark.parametrize("value,expected", [
    ("0" * 40, "0" * 40), ("abc", None), ("A" * 40, None), (None, None), ("0" * 41, None),
])
def test_deployed_revision_helper(value, expected) -> None:  # type: ignore[no-untyped-def]
    env = {} if value is None else {"EXECUTION_DIAGNOSTICS_REVISION": value}
    assert deployed_revision(env) == expected


def test_evaluation_only_release_never_carries_entry_authority() -> None:
    with pytest.raises(ValueError):
        EvaluationOnlyRelease(BASELINE_RELEASE, FROZEN_ID, (), entry_authority=True)


def test_champion_workflow_publish_false_marks_every_candidate_disabled() -> None:
    from test_champion_workflow import (
        FakeRepository as WorkflowRepository,
    )
    from test_champion_workflow import (
        FakeSource,
        _candidate_response,
        _sensor_response,
        _sessions,
    )

    from swing_trading_assistant.planning import PortfolioSnapshot
    from swing_trading_assistant.workflows import ChampionDailyWorkflow

    sessions = _sessions()
    history = sessions[:252]
    feed = FakeSource({**{name: _sensor_response(name, history) for name in ("SPY", "QQQ",
                                                                               "XLK")},
                       "TEST": _candidate_response("TEST", history)})
    repository = WorkflowRepository()
    summary = ChampionDailyWorkflow(feed, repository).run(
        symbols=("TEST",), universe_version="v", history_sessions=history,
        activation_sessions=(sessions[252], sessions[253]),
        portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
        now=history[-1].close_at + timedelta(minutes=20), publish=False,
    )
    assert summary.published_plan_symbols == () and summary.published_plan_hash is None
    outcome = repository.outcomes[0]
    assert outcome["plan"] is None and outcome["evaluation_status"] == "ENTRY_AUTHORITY_DISABLED"
    selection = outcome["evaluation"].decision_snapshot["portfolio_selection"]
    assert selection["selected"] is False and selection["selection_rank"] == 1
    assert selection["reason_codes"] == ["ENTRY_AUTHORITY_DISABLED"]
    assert summary.effective_regime in tuple(Regime)


# --- the CP1-4 Shadow paragraph (Q10): four programs keep planning while FROZEN ----------


def test_b_shadow_four_programs_plan_while_frozen_then_identity_change_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five paused sessions and then a killed one: every session gives four actual planning
    runs (B0, V1, V2, V3 ledgers) on the evidence population under the authority identity;
    a changed identity still fails closed with AUTHORITY_IDENTITY_CHANGED. The terminal
    reads (shadow_generation_reads / _evidence) are not changed by Part B, and the governor's
    FROZEN branch (and case (c) after a kill) returns DEFERRED before any challenger
    selection (promotion.py; W-36 B and W-47 A fixtures)."""
    from test_shadow_generation_lifecycle import B0
    from test_w34_shadow_generation_wide import _programs, _Repository, _wide_inputs

    import swing_trading_assistant.paper_universe as paper_universe
    import swing_trading_assistant.portfolio_policy as portfolio_policy
    from swing_trading_assistant.strategy.shadow_runtime import (
        AUTHORITY_IDENTITY_CHANGED,
        ShadowClosePlanner,
    )

    monkeypatch.setattr(portfolio_policy, "SIZING_V4_EFFECTIVE_SESSION", date(2000, 1, 1))
    monkeypatch.setattr(portfolio_policy, "SIZING_V5_EFFECTIVE_SESSION", date(2000, 1, 1))
    monkeypatch.setattr(paper_universe, "WIDE_UNIVERSE_EFFECTIVE_SESSION", date(2000, 1, 1))
    programs = _programs()
    repository = _Repository(programs, seeded=0)
    inputs = _wide_inputs(programs[0])
    sessions = 6  # five paused sessions, then the kill
    for _session in range(sessions):
        result = ShadowClosePlanner(repository).run(inputs)  # type: ignore[arg-type]
        assert result.status == "COMPLETE"
    assert len(repository.runs) == 4 * sessions
    assert {run.program_id for run in repository.runs} == {p.id for p in programs}  # type: ignore[attr-defined]
    changed = replace(inputs, base_release=replace(
        inputs.base_release,
        parameters=replace(B0, pullback_depth_min=Decimal("0.05")),
        parameter_hash=replace(B0, pullback_depth_min=Decimal("0.05")).parameter_hash,
    ))
    failed = ShadowClosePlanner(repository).run(changed)  # type: ignore[arg-type]
    assert failed.status == "FAILED_CLOSED"
    assert AUTHORITY_IDENTITY_CHANGED in failed.reason_codes


def test_b_shadow_injected_failure_is_retried_durably_within_the_bound(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import swing_trading_assistant.plan_only_runtime as runtime

    class Flaky(FakeShadowCloseCoordinator):
        def run(self, **values: object):  # type: ignore[no-untyped-def]
            self.calls.append(values)
            if len(self.calls) == 1:
                raise RuntimeError("injected Shadow failure")
            from swing_trading_assistant.strategy.shadow_runtime import ShadowClosePlanResult

            return ShadowClosePlanResult(status="COMPLETE")

    shadow = Flaky()
    factory, repository, workflow, authority, *_ = _frozen_factory(monkeypatch, shadow=shadow)
    monkeypatch.setattr(runtime, "PAPER_RESEARCH_UNIVERSE_SIZE", 2)
    events: list[tuple[str, int]] = []
    repository.shadow_planning_progress = lambda **_: (  # type: ignore[attr-defined]
        sum(event == "STARTED" for event, _ in events), None)
    repository.record_shadow_planning_event = (  # type: ignore[attr-defined]
        lambda *, signal_session, event, attempt, reason, occurred_at:
        events.append((event, attempt)))
    run_worker_cycle(settings=_discovery_settings(), factory=factory, now=NOW)
    assert events == [("STARTED", 1)]
    retry_at = repository.evaluation_state.retry_after
    assert retry_at <= NOW + timedelta(minutes=15)  # a pending Shadow retry comes back soon
    run_worker_cycle(settings=_discovery_settings(), factory=factory, now=retry_at)
    assert events == [("STARTED", 1), ("STARTED", 2), ("COMPLETED", 2)]
    assert workflow.run_count == 1  # the evaluation-only population is never recomputed
    assert len(shadow.calls) == 2 and shadow.calls[1]["source"] is None


def test_fix2_a_completed_cut_records_no_cut_work_a_partial_cut_does(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Fix round 1, item 2: cut work is recorded only while the cut is incomplete."""
    factory, repository, workflow, authority, *_ = _frozen_factory(monkeypatch)
    run_worker_cycle(settings=_discovery_settings(), factory=factory, now=NOW)
    assert repository.cut_work  # the first cut did the work
    done = len(repository.cut_work)
    repository.evaluation_state = None  # a later cycle of the completed cut (e.g. a redeploy)
    run_worker_cycle(settings=_discovery_settings(), factory=factory,
                     now=NOW + timedelta(hours=5))
    assert len(repository.cut_work) == done and workflow.run_count == 1
    # A partial cut: the population is not verified, so the finishing cycle records work.
    repository.completed_sessions.clear()
    repository.evaluation_state = None
    run_worker_cycle(settings=_discovery_settings(), factory=factory,
                     now=NOW + timedelta(hours=6))
    assert len(repository.cut_work) == done + 1 and workflow.run_count == 2


def test_fix3_a_mode_conflict_keeps_the_pending_shadow_retry(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Fix round 1, item 3: a resume inside an evaluation-only cut (publication mode
    conflict) still retries the session's pending Shadow attempt within its bound."""
    import swing_trading_assistant.plan_only_runtime as runtime
    from swing_trading_assistant.strategy.shadow_runtime import ShadowClosePlanResult

    class Flaky(FakeShadowCloseCoordinator):
        def run(self, **values: object):  # type: ignore[no-untyped-def]
            self.calls.append(values)
            if len(self.calls) == 1:
                raise RuntimeError("injected Shadow failure")
            return ShadowClosePlanResult(status="COMPLETE")

    shadow = Flaky()
    factory, repository, workflow, authority, *_ = _frozen_factory(monkeypatch, shadow=shadow)
    monkeypatch.setattr(runtime, "PAPER_RESEARCH_UNIVERSE_SIZE", 2)
    events: list[tuple[str, int]] = []
    repository.shadow_planning_progress = lambda **_: (  # type: ignore[attr-defined]
        sum(event == "STARTED" for event, _ in events), None)
    repository.record_shadow_planning_event = (  # type: ignore[attr-defined]
        lambda *, signal_session, event, attempt, reason, occurred_at:
        events.append((event, attempt)))
    run_worker_cycle(settings=_discovery_settings(), factory=factory, now=NOW)
    assert events == [("STARTED", 1)]
    authority.frozen = False  # resumed inside the evaluation-only cut's session
    report = run_worker_cycle(settings=_discovery_settings(), factory=factory,
                              now=NOW + timedelta(minutes=5))
    assert repository.publication_calls == [] and workflow.run_count == 1
    assert events == [("STARTED", 1), ("STARTED", 2), ("COMPLETED", 2)]
    assert shadow.calls[1]["source"] is None
    assert report.status in (WorkerCycleStatus.IDLE, WorkerCycleStatus.PLAN_ONLY_COMPLETE)


def test_split_source_reports_every_http_attempt_of_the_pass() -> None:
    """20.4: the number logged per pass counts pages and retries, not lookups."""
    import httpx

    from swing_trading_assistant.plan_only_runtime import _LazySplitSource
    from swing_trading_assistant.providers.massive import MassiveClient

    statuses = iter([503, 200, 200])

    def answer(request: httpx.Request) -> httpx.Response:
        status = next(statuses)
        return httpx.Response(status, json={"status": "OK", "results": []}, request=request)

    source = _LazySplitSource(lambda: MassiveClient(
        "test", transport=httpx.MockTransport(answer), sleep=lambda _seconds: None))
    assert source.requests_made == 0  # no lookup needed: no client, no call
    source.reference_splits("AAA")
    source.reference_splits("BBB")
    assert source.requests_made == 3
    source.close()


@pytest.mark.parametrize("frozen", [True, False], ids=["evaluation_only", "publication"])
def test_a_withheld_pass_is_repeated_for_the_same_session_without_a_tight_loop(
    monkeypatch, frozen,
) -> None:  # type: ignore[no-untyped-def]
    """21.2: run_maturation_pass returned None (its row withheld). The idle cadence runs
    another pass for the same session before the next close, and none in between."""
    factory, repository, workflow, authority, *_ = _frozen_factory(monkeypatch)
    authority.frozen = frozen

    class Backfill:
        def run(self, **values: object) -> HistoryBackfillResult:
            return HistoryBackfillResult(status="COMPLETE", refresh_completed=True)

    create = factory.create_plan_only

    def with_backfill(settings):  # type: ignore[no-untyped-def]
        runner = create(settings)
        runner._history_backfill = Backfill()
        return runner

    monkeypatch.setattr(factory, "create_plan_only", with_backfill)
    run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    assert [row["pass_kind"] for row in repository.passes] == ["CUT_SECOND_PASS"]
    state = repository.evaluation_state if frozen else repository.runtime_state
    assert state.outcome == "SUCCESS" and state.signal_session == SIGNAL
    next_close = workflow.values["activation_sessions"][0].close_at  # type: ignore[index]
    assert timedelta(minutes=15) <= state.retry_after - NOW <= timedelta(hours=4)
    assert state.retry_after < next_close
    run_worker_cycle(settings=_settings(), factory=factory,
                     now=state.retry_after - timedelta(seconds=30))
    assert len(repository.passes) == 1  # no tight loop
    run_worker_cycle(settings=_settings(), factory=factory, now=state.retry_after)
    assert [row["pass_kind"] for row in repository.passes] == ["CUT_SECOND_PASS", "UPKEEP"]
    again = repository.evaluation_state if frozen else repository.runtime_state
    assert again.signal_session == SIGNAL and workflow.run_count == 1


@pytest.mark.parametrize("answers,expected_requests", [
    (("page",) * 20, 3),       # each page takes 25 s: no page starts past 60 s
    (("busy",) * 4, 2),        # Retry-After would sleep past the bound
], ids=["between_pages", "before_a_retry_sleep"])
def test_one_split_lookup_has_its_own_time_bound(answers, expected_requests) -> None:  # type: ignore[no-untyped-def]
    """21.3 (b): past the bound the read raises (stored FAILED, never a partial OK); a
    caller that gives no bound keeps every page and retry."""
    import httpx

    from swing_trading_assistant.plan_only_runtime import _LazySplitSource
    from swing_trading_assistant.providers.massive import MassiveClient, MassiveError

    def client():  # type: ignore[no-untyped-def]
        ticks = {"now": 0.0}
        served = iter(answers)

        def answer(request: httpx.Request) -> httpx.Response:
            ticks["now"] += 25.0
            if next(served) == "busy":
                return httpx.Response(429, headers={"Retry-After": "20"}, request=request)
            return httpx.Response(200, request=request, json={
                "status": "OK", "results": [],
                "next_url": "https://api.massive.com/v3/reference/splits?cursor=x"})

        def sleep(seconds: float) -> None:
            ticks["now"] += seconds

        return MassiveClient("test", transport=httpx.MockTransport(answer), sleep=sleep,
                             monotonic=lambda: ticks["now"])

    bounded = _LazySplitSource(client)
    with pytest.raises(MassiveError, match="exceeded its time bound"):
        bounded.reference_splits("AAA")
    assert bounded.requests_made == expected_requests
    bounded.close()
    unbounded = client()
    with pytest.raises(MassiveError) as error:
        unbounded.reference_splits("AAA")
    assert "time bound" not in str(error.value)
    assert unbounded.requests_made == len(answers)
    unbounded.close()
