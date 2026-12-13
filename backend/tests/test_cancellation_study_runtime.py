from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from test_cancellation_study import _plan as study_plan
from test_plan_only_runtime import NOW as PLANNER_NOW
from test_plan_only_runtime import _calendar
from test_shadow_runtime import (
    NOW,
    _interval_evidence,
    _Intervals,
    _plan,
    _Quotes,
    _Repository,
    _snapshot,
    _TimestampContexts,
    _worker,
)

from swing_trading_assistant.config import Settings
from swing_trading_assistant.plan_only_runtime import _calendar_windows
from swing_trading_assistant.strategy.cancellation_study_runtime import (
    QualifiedAndStudyObserver,
    _CycleSources,
)
from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowCohort,
    ShadowCycleCursor,
    ShadowLifecycle,
    ShadowPlanState,
    ShadowValuationRequest,
)


class StudyRepository(_Repository):
    def observation_due_cursors(self, *, now):
        return self.pending_plan_cursors(now=now)

    def __init__(self, plans):
        super().__init__(plans)
        self.gaps = []
        self.identities = []
        self.selection_arguments = None
        self.failures = []

    def record_runtime_failure(self, **failure):
        self.failures.append(failure)

    def select_cycle(self, *, now, reserved_plan_ids, reserved_symbols, max_plans, max_symbols):
        self.selection_arguments = (reserved_plan_ids, reserved_symbols, max_plans, max_symbols)
        cursors = self.pending_plan_cursors(now=now)
        if (
            len(cursors) + len(reserved_plan_ids) > max_plans
            or len(set(reserved_symbols) | {p.paper_plan.symbol for p in self.plans}) > max_symbols
        ):
            self.record_gap(
                plan_ids=tuple(p.id for p in self.plans), now=now, reason="CAPTURE_CAPACITY"
            )
            return ()
        return cursors

    def append_cycle_facts(self, *, plan_id, facts):
        self.identities.append(plan_id)
        self.facts.append(facts)
        return ShadowLifecycle()

    def record_gap(self, *, plan_ids, now, reason):
        self.gaps.append((plan_ids, now, reason))


def _pair():
    alternative = study_plan()
    alternative = replace(
        alternative,
        paper_plan=replace(alternative.paper_plan, symbol="XYZ"),
        portfolio_policy_evidence=replace(alternative.portfolio_policy_evidence, symbol="XYZ"),
    )
    return (replace(alternative, id=uuid4(), cohort=ShadowCohort.BASE), alternative)


def _observer(qualified, study, *, contexts=None, clock=lambda: NOW + timedelta(seconds=1)):
    quotes = _Quotes(_snapshot())
    observer = QualifiedAndStudyObserver(
        qualified=qualified,
        study=study,
        contexts=contexts or _TimestampContexts(event_deadline=NOW + timedelta(hours=1)),
        quotes=quotes,
        intervals=_Intervals(None),
        clock=clock,
    )
    return observer, quotes


def test_one_symbol_read_shared_by_qualified_and_both_study_branches():
    qualified = _Repository((_plan(),))
    study = StudyRepository(_pair())
    observer, quotes = _observer(qualified, study)
    assert observer.run(now=NOW, worker=_worker()).status == "COMPLETE"
    assert quotes.calls == 1
    assert len(qualified.facts) == 1
    assert study.identities == [plan.id for plan in study.plans]
    assert study.facts[0] == study.facts[1] == qualified.facts[0]
    assert not study.gaps


@pytest.mark.parametrize("count", [47, 48])
def test_qualified_plan_capacity_is_reserved_before_pair(count):
    qualified = _Repository(())
    plans = tuple(replace(_plan(), id=uuid4()) for _ in range(count))
    qualified.pending_plan_cursors = lambda **_: tuple(
        ShadowCycleCursor(plan=p, lifecycle=ShadowLifecycle()) for p in plans
    )

    # Missing context means no reads, but still reserves qualified capacity.
    class NoContext:
        def context_for_plan(self, **_):
            return None

    study = StudyRepository(_pair())
    observer, quotes = _observer(qualified, study, contexts=NoContext())
    observer.run(now=NOW, worker=_worker())
    assert not study.facts and quotes.calls == 0
    assert study.gaps[0][2] == "CAPTURE_CAPACITY"


def test_more_than_24_qualified_symbols_gives_study_zero_even_shared_symbol():
    qualified = _Repository(())
    plans = tuple(
        replace(
            _plan(),
            id=uuid4(),
            paper_plan=replace(_plan().paper_plan, symbol=f"S{index}"),
            portfolio_policy_evidence=replace(
                _plan().portfolio_policy_evidence, symbol=f"S{index}"
            ),
        )
        for index in range(25)
    )
    qualified.pending_plan_cursors = lambda **_: tuple(
        ShadowCycleCursor(plan=p, lifecycle=ShadowLifecycle()) for p in plans
    )

    class NoContext:
        def context_for_plan(self, **_):
            return None

    study = StudyRepository(_pair())
    observer, _ = _observer(qualified, study, contexts=NoContext())
    observer.run(now=NOW, worker=_worker())
    assert not study.facts and study.gaps[0][2] == "CAPTURE_CAPACITY"


def test_qualified_valuation_work_consumes_shared_plan_budget():
    qualified = _Repository(())
    marks = tuple(ShadowValuationRequest(uuid4(), uuid4(), "XYZ", NOW) for _ in range(47))
    qualified.pending_valuation_requests = lambda **_: marks
    study = StudyRepository(_pair())
    observer, _ = _observer(qualified, study)
    observer.run(now=NOW, worker=_worker())
    assert study.selection_arguments[2] == 1
    assert not study.facts and study.gaps[0][2] == "CAPTURE_CAPACITY"


def test_qualified_valuation_rotation_survives_cycles_and_source_cache_does_not():
    qualified = _Repository((_plan(),))
    marks = tuple(
        ShadowValuationRequest(uuid4(), uuid4(), "XYZ", NOW - timedelta(minutes=index + 1))
        for index in range(60)
    )
    qualified.pending_valuation_requests = lambda **_: marks

    class MissingMarks(_Intervals):
        def __init__(self):
            super().__init__(None)
            self.requested = []

        def valuation_marks(self, *, requests, queried_at):
            self.requested.extend(request.point_at for request in requests)
            return ()

    intervals = MissingMarks()
    quotes = _Quotes(_snapshot())
    observer = QualifiedAndStudyObserver(
        qualified=qualified,
        study=StudyRepository(()),
        contexts=_TimestampContexts(event_deadline=NOW + timedelta(hours=1)),
        quotes=quotes,
        intervals=intervals,
        clock=lambda: NOW + timedelta(seconds=1),
    )
    observer.run(now=NOW, worker=_worker())
    assert intervals.requested == [marks[0].point_at, marks[1].point_at]
    observer.run(now=NOW, worker=_worker())
    assert intervals.requested[2:] == [marks[2].point_at, marks[3].point_at]
    assert quotes.calls == 2


def test_missing_study_context_records_gap_without_changing_qualified_health():
    study = StudyRepository(_pair())

    class NoContext:
        def context_for_plan(self, **_):
            return None

    observer, _ = _observer(_Repository(()), study, contexts=NoContext())
    assert observer.run(now=NOW, worker=_worker()).status == "IDLE"
    assert not study.facts
    assert study.gaps[0][2] == "EVIDENCE_UNAVAILABLE"


def test_study_store_failure_does_not_hide_qualified_success():
    qualified = _Repository((_plan(),))
    study = StudyRepository(_pair())

    def fail(**_):
        raise RuntimeError("Unavailable research store")

    study.append_cycle_facts = fail
    observer, _ = _observer(qualified, study)
    assert observer.run(now=NOW, worker=_worker()).status == "COMPLETE"
    assert observer.last_study_status == "INCOMPLETE"
    assert study.failures[0]["stage"] == "OBSERVATION"
    assert study.gaps[0][2] == "EVIDENCE_UNAVAILABLE"


def test_unavailable_qualified_valuation_capacity_blocks_only_study():
    qualified = _Repository((_plan(),))

    def missing(**_):
        raise ValueError("Unavailable valuation coverage")

    qualified.pending_valuation_requests = missing
    study = StudyRepository(_pair())
    observer, _ = _observer(qualified, study)
    assert observer.run(now=NOW, worker=_worker()).status == "COMPLETE"
    assert not study.facts
    assert study.gaps[0][2] == "QUALIFIED_CAPACITY_UNKNOWN"
    assert observer.last_study_status == "CAPACITY_UNKNOWN"


def test_malformed_extra_quote_is_not_filtered_into_complete_response():
    class ExtraQuote:
        def activation_snapshots(self, symbols):
            return {"XYZ": _snapshot(), "UNREQUESTED": _snapshot()}

    sources = _CycleSources(
        ExtraQuote(), _Intervals(None), _TimestampContexts(event_deadline=NOW + timedelta(hours=1))
    )
    assert set(sources.activation_snapshots(("XYZ",))) == {"XYZ", "UNREQUESTED"}
    assert not sources.snapshots


def test_interval_reuse_requires_identical_lifecycle_and_request_scope():
    evidence = _interval_evidence(started_at=NOW - timedelta(seconds=30), cutoff_at=NOW)
    intervals = _Intervals(evidence)
    contexts = _TimestampContexts(event_deadline=NOW + timedelta(hours=1))
    sources = _CycleSources(_Quotes(_snapshot()), intervals, contexts)
    base, alternative = _pair()
    context = contexts.context_for_plan(plan=base, now=NOW)
    life = ShadowLifecycle(state=ShadowPlanState.ENTRY_PENDING)
    for plan in (base, alternative):
        assert (
            sources.interval_evidence(
                cursor=ShadowCycleCursor(plan, life), context=context, observed_until=NOW
            )
            is evidence
        )
    assert intervals.calls == 1
    sources.interval_evidence(
        cursor=ShadowCycleCursor(
            alternative, replace(life, last_evidence_cutoff_at=NOW - timedelta(seconds=10))
        ),
        context=context,
        observed_until=NOW,
    )
    assert intervals.calls == 2
    sources.interval_evidence(
        cursor=ShadowCycleCursor(alternative, life),
        context=context,
        observed_until=NOW + timedelta(seconds=1),
    )
    assert intervals.calls == 3
    assert evidence.snapshot.quote_at == NOW  # Original source time is not rewritten.


def test_study_is_disabled_by_default_and_explicit_environment_enables_only_study():
    assert not Settings.from_env({}).cancellation_study_enabled
    settings = Settings.from_env({"CANCELLATION_STUDY_ENABLED": "true"})
    assert settings.cancellation_study_enabled
    assert not settings.paper_order_submission_enabled and not settings.live_execution_enabled


def test_calendar_study_and_ordinary_planning_share_one_forward_request():
    class Calendar:
        def __init__(self):
            self.calls = []

        def calendar(self, start, end):
            self.calls.append((start, end))
            return _calendar()

    source = Calendar()
    captured = []
    _calendar_windows(source, PLANNER_NOW, study_calendar=captured.append)
    assert len(source.calls) == 1
    assert source.calls[0][1] == (PLANNER_NOW + timedelta(days=60)).date()
    assert len(captured) == 1
    ordinary = Calendar()
    _calendar_windows(ordinary, PLANNER_NOW)
    assert len(ordinary.calls) == 1
    assert ordinary.calls[0][1] == (PLANNER_NOW + timedelta(days=60)).date()


class _ManifestRepository:
    """Version-filtered manifest lookup plus deduplicated notices (W-45)."""

    def __init__(self, manifests):
        self.manifests = manifests
        self.lookups = []
        self.rows = {}

    def active_manifest(self, *, strategy_id, strategy_version):
        self.lookups.append((strategy_id, strategy_version))
        matching = [
            m for m in self.manifests
            if (m.strategy_id, m.strategy_version) == (strategy_id, strategy_version)
        ]
        return max(matching, key=lambda m: m.frozen_at, default=None)

    def record_runtime_failure(self, *, stage, now, signal_session, reason, once_key=None):
        self.rows.setdefault(once_key or (stage, now, signal_session, reason), (stage, reason))


def _study_planner(manifests):
    from swing_trading_assistant.strategy.cancellation_study_runtime import (
        CancellationStudyPlanner,
    )

    planner = CancellationStudyPlanner.__new__(CancellationStudyPlanner)
    planner.factory = None
    planner.repository = _ManifestRepository(manifests)
    return planner


def _live_release(version):
    from swing_trading_assistant.strategy.release import BASELINE_RELEASE

    return replace(BASELINE_RELEASE, version=version)


def test_other_version_manifest_never_absorbs_or_silences_live_enrollment():
    from swing_trading_assistant.strategy.cancellation_study_runtime import (
        NO_MANIFEST_FOR_LIVE_VERSION,
    )

    closed = study_plan().program  # Another (closed) study's manifest.
    planner = _study_planner([closed])
    live = _live_release("research-conditional-hold-v1")
    assert closed.strategy_version != live.version
    session = closed.expected_sessions[3]
    for minute in range(3):  # Every planner cycle retries; one notice per session.
        assert planner.enroll_published_session(
            signal_session=session, now=NOW + timedelta(minutes=minute), release=live
        ) == 0
    assert planner.repository.lookups[-1] == (live.strategy_id, live.version)
    assert list(planner.repository.rows.values()) == [
        (f"SKIPPED:{live.version}", NO_MANIFEST_FOR_LIVE_VERSION)
    ]
    planner.enroll_published_session(
        signal_session=closed.expected_sessions[4], now=NOW, release=live
    )
    assert len(planner.repository.rows) == 2  # A new session gets its own notice.


def test_live_version_calendar_freeze_is_not_blocked_by_another_version():
    planner = _study_planner([study_plan().program])
    live = _live_release("research-conditional-hold-v1")
    # Pre-W-45 this returned early on the newest global manifest; now the lookup
    # is version-bound and the freeze proceeds (here: it validates the calendar).
    with pytest.raises(ValueError, match="15 verified"):
        planner.calendar_received(sessions=(), now=NOW, release=live)
    assert planner.repository.lookups == [(live.strategy_id, live.version)]
    own = replace(
        study_plan().program,
        strategy_id=live.strategy_id,
        strategy_version=live.version,
    )
    planner.repository.manifests.append(own)
    planner.calendar_received(sessions=(), now=NOW, release=live)  # Already frozen: no-op.


def test_sessions_outside_the_live_window_record_their_reason_once():
    from swing_trading_assistant.strategy.cancellation_study_runtime import (
        SESSION_AFTER_WINDOW,
        SESSION_BEFORE_WINDOW,
    )

    live = _live_release("research-conditional-hold-v1")
    window = replace(
        study_plan().program, strategy_id=live.strategy_id, strategy_version=live.version
    )
    planner = _study_planner([window])
    before = window.window_start - timedelta(days=1)
    after = window.expected_sessions[-1] + timedelta(days=1)
    for _ in range(2):
        assert planner.enroll_published_session(signal_session=before, now=NOW, release=live) == 0
        assert planner.enroll_published_session(signal_session=after, now=NOW, release=live) == 0
    assert sorted(reason for _, reason in planner.repository.rows.values()) == [
        SESSION_AFTER_WINDOW,
        SESSION_BEFORE_WINDOW,
    ]
