"""W-19: the planner cut starts at close + 20 minutes of each session, without drift.

Before W-19 a SUCCESS scheduled the next wake-up at ``now + 4 h``. With universe
discovery on (production) a cut is several cycles: enrichment batches (PROGRESS,
1-minute retry) and a final cycle that publishes and records SUCCESS. The 4-hour grid
was anchored on that final cycle, so the next day's cut began at the first probe
after ``close + 20 min`` and walked later by about the cut's own length every day.
These fixtures drive the real runner over a simulated market calendar with a
30-second loop tick, both with discovery (multi-cycle cut) and without it.
"""

from __future__ import annotations

import math
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from test_plan_only_runtime import (
    VALID_ENV,
    FakeMassive,
    FakeRepository,
    FakeWorkflow,
    _BaselineAuthority,
    _settings,
)

from swing_trading_assistant import plan_only_runtime as runtime
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.plan_only_runtime import (
    DefaultWorkerRuntimeFactory,
    ProcessLocalPlanOnlyCadence,
)
from swing_trading_assistant.providers import MassiveFullMarketSnapshotResponse
from swing_trading_assistant.workflows import ChampionRunSummary

NEW_YORK = ZoneInfo("America/New_York")
TICK = timedelta(seconds=30)  # worker_poll_seconds default
PROBE_DURATION = timedelta(seconds=20)  # an idle probe reads the calendar
HOLIDAYS = frozenset({date(2026, 11, 26), date(2026, 12, 25), date(2027, 1, 1)})
EARLY_CLOSES = frozenset({date(2026, 11, 27), date(2026, 12, 24)})
CUT_MINUTES = (5, 40, 12, 25, 33, 8, 19, 40, 5, 27, 15)
FAILED_CUT_DURATION = timedelta(minutes=2)  # a provider error ends the attempt early
BATCH_DURATION = timedelta(seconds=50)  # one enrichment batch (discovery on)
FINAL_CYCLE_DURATION = timedelta(minutes=1)  # Champion run + publication (discovery on)


def _sessions() -> list[dict[str, Any]]:
    rows = []
    day = date(2025, 9, 1)
    while day <= date(2027, 3, 1):
        if day.weekday() < 5 and day not in HOLIDAYS:
            close = "13:00" if day in EARLY_CLOSES else "16:00"
            rows.append({"date": day.isoformat(), "open": "09:30", "close": close})
        day += timedelta(days=1)
    return rows


SESSIONS = _sessions()


def _close_at(day: date) -> datetime:
    close = time(13) if day in EARLY_CLOSES else time(16)
    return datetime.combine(day, close, NEW_YORK).astimezone(UTC)


class _Calendar:
    def calendar(self, start: date, end: date) -> list[dict[str, Any]]:
        return [row for row in SESSIONS if start.isoformat() <= row["date"] <= end.isoformat()]

    def close(self) -> None:
        pass


class _Workflow(FakeWorkflow):
    """Records each cut's start (``now``) and signal session; may fail once per session."""

    def __init__(self, *, fail_once: frozenset[date] = frozenset()) -> None:
        super().__init__()
        self.cuts: list[tuple[date, datetime]] = []
        self.fail_once = set(fail_once)

    def run(self, **values: object) -> ChampionRunSummary:
        history = values["history_sessions"]
        assert isinstance(history, tuple)
        session = history[-1].session_date
        now = values["now"]
        assert isinstance(now, datetime)
        if session in self.fail_once:
            self.fail_once.discard(session)
            self.run_count += 1
            raise RuntimeError("provider timeout")
        self.cuts.append((session, now))
        return super().run(**values)


class _DiscoveryRepository(FakeRepository):
    """Discovery on: each new signal session is discovered, then needs enrichment batches.

    ``started`` records when the first cycle of each session's cut began (the
    cut's start); the workflow records the final cycle.
    """

    def __init__(self) -> None:
        super().__init__()
        self.now: datetime | None = None
        self.remaining: dict[date, int] = {}
        self.started: dict[date, datetime] = {}
        self.discovered: set[date] = set()

    def has_processed_discovery(self, *, signal_session: date, discovery_version: str) -> bool:
        return signal_session in self.discovered

    def persist_discovery(self, **values: Any) -> bool:
        self.discovered.add(values["summary"].signal_session)
        return True

    def _remaining(self, signal_session: date) -> int:
        if signal_session not in self.remaining:
            assert self.now is not None
            minutes = CUT_MINUTES[len(self.remaining) % len(CUT_MINUTES)]
            self.remaining[signal_session] = math.ceil(
                timedelta(minutes=minutes) / (BATCH_DURATION + TICK))
            self.started[signal_session] = self.now
        return self.remaining[signal_session]

    def count_pending_universe_enrichments(self, **values: Any) -> int:
        return self._remaining(values["signal_session"])

    def pending_universe_enrichments(self, **values: Any) -> tuple[()]:
        session = values["signal_session"]
        self.remaining[session] = max(0, self._remaining(session) - 1)
        return ()


class _CutTimesRepository(_DiscoveryRepository):
    """The 0048 columns with the repository's SQL semantics."""

    def __init__(self) -> None:
        super().__init__()
        self.cut: tuple[date, datetime, datetime | None] | None = None

    def record_plan_only_cut_started(self, *, signal_session: date, started_at: datetime) -> None:
        if self.cut is None or self.cut[0] != signal_session:
            self.cut = (signal_session, started_at, None)

    def record_plan_only_cut_finished(
        self, *, signal_session: date, finished_at: datetime,
    ) -> None:
        if self.cut is not None and self.cut[0] == signal_session and self.cut[2] is None:
            self.cut = (signal_session, self.cut[1], max(finished_at, self.cut[1]))


class _CutTimeMassive(FakeMassive):
    """A live snapshot describes the session being cut (taken after its close)."""

    def __init__(self, repository: FakeRepository) -> None:
        super().__init__()
        self._repository = repository

    def full_market_snapshot(self) -> MassiveFullMarketSnapshotResponse:
        now = getattr(self._repository, "now", None)
        snapshot = super().full_market_snapshot()
        if now is None:
            return snapshot
        updated = int(now.timestamp() * 1_000_000_000)
        rows = tuple({**row, "updated": updated} for row in snapshot.results)
        return MassiveFullMarketSnapshotResponse(
            status="OK", results=rows,
            raw_payload={"status": "OK", "count": len(rows), "tickers": list(rows)},
        )


@dataclass
class _Planner:
    repository: FakeRepository
    workflow: _Workflow
    cadence: ProcessLocalPlanOnlyCadence = field(default_factory=ProcessLocalPlanOnlyCadence)

    @property
    def discovery(self) -> bool:
        return isinstance(self.repository, _DiscoveryRepository)

    def cut_starts(self) -> list[tuple[date, datetime]]:
        if isinstance(self.repository, _DiscoveryRepository):
            published = {session for session, _ in self.workflow.cuts}
            return sorted(item for item in self.repository.started.items()
                          if item[0] in published)
        return list(self.workflow.cuts)

    def runner(self) -> Any:
        self.workflow.repository = self.repository
        factory = DefaultWorkerRuntimeFactory(
            env=VALID_ENV,
            massive_builder=lambda api_key, base_url: _CutTimeMassive(self.repository),
            alpaca_builder=lambda *args, **kwargs: _Calendar(),
            repository_builder=lambda settings, *, release: self.repository,
            workflow_builder=lambda source, repository, *, release: self.workflow,
            authority_builder=lambda settings: _BaselineAuthority(),
            cadence=self.cadence,
            shadow_coordinator_builder=None,
        )
        runner = factory.create_plan_only(
            replace(_settings(), universe_discovery_enabled=self.discovery))
        repository = self.repository
        if isinstance(repository, _DiscoveryRepository):
            # The simulated wall clock at the end of the final cycle.
            runner._clock = lambda: (repository.now or datetime.min.replace(tzinfo=UTC)) + (
                FINAL_CYCLE_DURATION)
        return runner


def _simulate(planner: _Planner, start: datetime, end: datetime) -> list[datetime]:
    """Run the loop: tick, cycle, advance by the cycle's duration plus the tick.

    Returns the start time of every cycle that read the calendar (probe or cut).
    """
    runner = planner.runner()
    now = start
    calendar_reads: list[datetime] = []
    cuts_before = len(planner.workflow.cuts)
    cuts_seen = 0
    while now < end:
        if isinstance(planner.repository, _DiscoveryRepository):
            planner.repository.now = now
        runs_before = planner.workflow.run_count
        state_before = planner.repository.runtime_state
        with suppress(RuntimeError):  # a failed cut: the runner records it
            runner.run_cycle(now=now)
        state_after = planner.repository.runtime_state
        duration = timedelta(0)
        cuts_done = len(planner.workflow.cuts) - cuts_before
        if planner.workflow.run_count != runs_before and cuts_done == cuts_seen:
            duration = FAILED_CUT_DURATION
        elif planner.workflow.run_count != runs_before:
            duration = FINAL_CYCLE_DURATION if planner.discovery else timedelta(
                minutes=CUT_MINUTES[(cuts_done - 1) % len(CUT_MINUTES)])
        elif state_after is not state_before and state_after is not None and (
                state_after.outcome == "PROGRESS"):
            duration = BATCH_DURATION
        elif state_after is not state_before:
            duration = PROBE_DURATION
        cuts_seen = cuts_done
        if planner.repository.runtime_state is not state_before:
            calendar_reads.append(now)
        now += duration + TICK
    return calendar_reads


def _expected_sessions(first: date, last: date) -> list[date]:
    return [date.fromisoformat(row["date"]) for row in SESSIONS
            if first <= date.fromisoformat(row["date"]) <= last]


def _offsets(cuts: list[tuple[date, datetime]]) -> list[timedelta]:
    return [started - (_close_at(session) + timedelta(minutes=20)) for session, started in cuts]


def _ten_sessions(discovery: bool) -> _Planner:
    planner = _Planner(_DiscoveryRepository() if discovery else FakeRepository(), _Workflow())
    # The first cut (Friday 11-13) runs late on purpose: 47 minutes after close + 20.
    _simulate(planner, datetime(2026, 11, 13, 22, 7, tzinfo=UTC),
              datetime(2026, 12, 1, 3, 0, tzinfo=UTC))
    return planner


@pytest.mark.parametrize("discovery", [True, False])
def test_ten_sessions_cut_within_one_tick_of_close_plus_20_with_zero_drift(
    discovery: bool,
) -> None:
    planner = _ten_sessions(discovery)
    cuts = planner.cut_starts()
    sessions = [session for session, _ in cuts]
    # 10 sessions after 11-13: no cut on a weekend or on Thanksgiving (11-26).
    assert sessions == _expected_sessions(date(2026, 11, 13), date(2026, 11, 30))
    assert len(sessions) == 11 and date(2026, 11, 26) not in sessions
    offsets = _offsets(cuts[1:])
    # Never before close + 20 min; within one loop tick plus one idle probe after it.
    assert all(timedelta(0) <= offset <= TICK + PROBE_DURATION for offset in offsets), offsets
    # Zero cumulative drift: 40-minute cuts and a late first cut move nothing.
    assert max(offsets) - min(offsets) <= TICK + PROBE_DURATION
    early = dict(cuts)[date(2026, 11, 27)]
    assert datetime(2026, 11, 27, 18, 20, tzinfo=UTC) <= early < datetime(
        2026, 11, 27, 18, 21, tzinfo=UTC)
    if discovery:  # the cuts really took 5-40 minutes (several cycles each)
        lengths = [finished - dict(cuts)[session] for session, finished in planner.workflow.cuts]
        assert min(lengths) >= timedelta(minutes=4) and max(lengths) >= timedelta(minutes=35)


def test_the_simulation_reproduces_the_pre_w19_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-vacuity: the old rule (``now + 4 h``) drifts in this same simulation."""
    monkeypatch.setattr(
        runtime, "_success_retry_after",
        lambda now, *, probe, signal_session, next_session: now + probe,
    )
    planner = _ten_sessions(discovery=True)
    starts = planner.cut_starts()
    finished = dict(planner.workflow.cuts)
    offsets = _offsets(starts)
    # 11-13 .. 11-24: each cut starts later than the one before by at least the
    # previous cut's own length (the grid is anchored on its final cycle) ...
    for index in range(1, 8):
        previous_length = finished[starts[index - 1][0]] - starts[index - 1][1]
        assert offsets[index] - offsets[index - 1] >= previous_length
    # ... until it passes the 4-hour probe and wraps; the early close cuts 3 h late.
    assert max(offsets) > timedelta(hours=3)
    assert dict(starts)[date(2026, 11, 27)] - datetime(2026, 11, 27, 18, 20, tzinfo=UTC) > (
        timedelta(hours=2))


def test_idle_probes_continue_but_never_delay_or_advance_the_cut() -> None:
    planner = _Planner(FakeRepository(), _Workflow())
    reads = _simulate(planner, datetime(2026, 11, 20, 21, 20, tzinfo=UTC),
                      datetime(2026, 11, 24, 0, 0, tzinfo=UTC))
    assert [session for session, _ in planner.workflow.cuts] == [
        date(2026, 11, 20), date(2026, 11, 23)]
    # Over the weekend the loop still probes (post-publication retries, health) at
    # most every 4 hours, and no probe produces a cut.
    gaps = [later - earlier for earlier, later in zip(reads, reads[1:], strict=False)]
    assert gaps and max(gaps) <= timedelta(hours=4, minutes=1)
    weekend = [read for read in reads if read.date() in {date(2026, 11, 21), date(2026, 11, 22)}]
    assert len(weekend) >= 10
    state = planner.repository.runtime_state
    assert state is not None and state.signal_session == date(2026, 11, 23)
    assert state.retry_after <= _close_at(date(2026, 11, 24)) + timedelta(minutes=20)


def test_failed_cut_retries_on_the_failure_interval_and_next_cut_is_on_time() -> None:
    planner = _Planner(FakeRepository(), _Workflow(fail_once=frozenset({date(2026, 11, 17)})))
    _simulate(planner, datetime(2026, 11, 16, 21, 20, tzinfo=UTC),
              datetime(2026, 11, 19, 0, 0, tzinfo=UTC))
    cuts = dict(planner.workflow.cuts)
    cut_time = _close_at(date(2026, 11, 17)) + timedelta(minutes=20)
    # The failed attempt started on time; the retry waited the 15-minute interval.
    assert cut_time + timedelta(minutes=15) <= cuts[date(2026, 11, 17)] <= (
        cut_time + timedelta(minutes=15) + TICK)
    next_offset = cuts[date(2026, 11, 18)] - (
        _close_at(date(2026, 11, 18)) + timedelta(minutes=20))
    assert timedelta(0) <= next_offset <= TICK + PROBE_DURATION


@pytest.mark.parametrize(("restart", "expected_start"), [
    # Down from before the cut time: the restarted process probes at once, then
    # wakes at close + 20 minutes, not 4 hours after its first probe.
    (datetime(2026, 11, 17, 20, 0, tzinfo=UTC), datetime(2026, 11, 17, 21, 20, tzinfo=UTC)),
    # Down across the cut time: the restarted process cuts on its first cycle.
    (datetime(2026, 11, 17, 22, 45, tzinfo=UTC), datetime(2026, 11, 17, 22, 45, tzinfo=UTC)),
])
def test_restart_mid_evening_resumes_from_durable_state_without_a_4_hour_wait(
    restart: datetime, expected_start: datetime,
) -> None:
    repository = FakeRepository()
    first = _Planner(repository, _Workflow())
    _simulate(first, datetime(2026, 11, 16, 21, 20, tzinfo=UTC),
              datetime(2026, 11, 16, 23, 0, tzinfo=UTC))
    durable = repository.runtime_state
    assert durable is not None and durable.signal_session == date(2026, 11, 16)
    # A new process: fresh cadence and runner; only the durable repository survives.
    second = _Planner(repository, _Workflow())
    _simulate(second, restart, datetime(2026, 11, 18, 0, 0, tzinfo=UTC))
    session, started = second.workflow.cuts[0]
    assert session == date(2026, 11, 17)
    assert expected_start <= started <= expected_start + TICK + PROBE_DURATION


def test_cut_never_starts_before_close_plus_20_minutes() -> None:
    planner = _Planner(FakeRepository(), _Workflow())
    close_cut = _close_at(date(2026, 11, 17)) + timedelta(minutes=20)
    # The first cycle runs inside the regular session: it cuts the previous session.
    _simulate(planner, datetime(2026, 11, 17, 15, 0, tzinfo=UTC),
              close_cut - timedelta(seconds=1))
    assert [session for session, _ in planner.workflow.cuts] == [date(2026, 11, 16)]
    state = planner.repository.runtime_state
    assert state is not None and state.retry_after == close_cut


def test_success_retry_after_rule_and_unknown_calendar_fallback(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Migration tests run alembic's fileConfig, which disables existing loggers.
    monkeypatch.setattr(runtime._LOGGER, "disabled", False)
    now = datetime(2026, 11, 17, 23, 0, tzinfo=UTC)
    signal = date(2026, 11, 17)
    nxt = MarketSession(date(2026, 11, 18), datetime(2026, 11, 18, 14, 30, tzinfo=UTC),
                        datetime(2026, 11, 18, 21, 0, tzinfo=UTC))
    cut = datetime(2026, 11, 18, 21, 20, tzinfo=UTC)
    probe = runtime._SUCCESS_PROBE_INTERVAL
    assert runtime._success_retry_after(now, probe=probe, signal_session=signal,
                                        next_session=nxt) == now + probe
    late = cut - timedelta(hours=1)
    assert runtime._success_retry_after(late, probe=probe, signal_session=signal,
                                        next_session=nxt) == cut
    retry = runtime._FAILURE_RETRY_INTERVAL
    assert runtime._success_retry_after(cut - timedelta(minutes=5), probe=retry,
                                        signal_session=signal, next_session=nxt) == cut
    with caplog.at_level("WARNING"):
        for unknown in (None, MarketSession(signal, nxt.open_at, nxt.close_at)):
            assert runtime._success_retry_after(
                now, probe=probe, signal_session=signal, next_session=unknown,
            ) == now + timedelta(minutes=15)
    assert caplog.text.count(runtime.NEXT_CUT_CALENDAR_UNKNOWN) == 2


def test_probes_do_not_touch_the_recorded_cut_times() -> None:
    repository = _CutTimesRepository()
    planner = _Planner(repository, _Workflow())
    _simulate(planner, datetime(2026, 11, 16, 21, 20, tzinfo=UTC),
              datetime(2026, 11, 17, 21, 0, tzinfo=UTC))
    started = repository.started[date(2026, 11, 16)]
    (final,) = [at for session, at in planner.workflow.cuts if session == date(2026, 11, 16)]
    assert repository.cut == (date(2026, 11, 16), started, final + FINAL_CYCLE_DURATION)
    assert started == datetime(2026, 11, 16, 21, 20, tzinfo=UTC)
    # Several 4-hourly probes rewrote the task state (updated_at) since; the cut
    # times did not move.
    state = repository.runtime_state
    assert state is not None and state.updated_at > final + timedelta(hours=16)
    # The next cut replaces them: started first, finished when it publishes.
    _simulate(planner, datetime(2026, 11, 17, 21, 20, tzinfo=UTC),
              datetime(2026, 11, 17, 21, 25, tzinfo=UTC))
    assert repository.cut == (date(2026, 11, 17), datetime(2026, 11, 17, 21, 20, tzinfo=UTC),
                              None)
