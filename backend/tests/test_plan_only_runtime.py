from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from swing_trading_assistant.config import ConfigurationError, Settings
from swing_trading_assistant.paper_universe import build_paper_research_universe
from swing_trading_assistant.plan_only_runtime import (
    DefaultWorkerRuntimeFactory,
    ProcessLocalPlanOnlyCadence,
    _calendar_windows,
    parse_plan_only_inputs,
)
from swing_trading_assistant.plan_only_state import PlanOnlyRuntimeState
from swing_trading_assistant.providers import (
    MassiveDailyBarsResponse,
    MassiveFullMarketSnapshotResponse,
    MassiveTickerReferenceResponse,
)
from swing_trading_assistant.strategy.champion_v1 import Regime
from swing_trading_assistant.strategy.promotion import RESEARCH_PARAMETERS, RESEARCH_VERSION
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.strategy.shadow_runtime import ShadowClosePlanResult
from swing_trading_assistant.universe_enrichment import UniverseEnrichmentWorkItem
from swing_trading_assistant.worker import (
    WorkerCycleStatus,
    run_worker_cycle,
)
from swing_trading_assistant.workflows import ChampionRunSummary

NOW = datetime(2026, 9, 2, 22, 0, tzinfo=UTC)
VALID_ENV = {
    "CORE_UNIVERSE_SYMBOLS": "aapl,MSFT",
    "CHAMPION_PAPER_EQUITY": "20000",
    "CHAMPION_PAPER_SETTLED_CASH": "15000.50",
}


def test_cadence_is_release_scoped_and_old_cycle_cannot_mark_new_release_complete() -> None:
    cadence = ProcessLocalPlanOnlyCadence()
    research = replace(BASELINE_RELEASE, version=RESEARCH_VERSION,
                       parameters=RESEARCH_PARAMETERS,
                       parameter_hash=RESEARCH_PARAMETERS.parameter_hash)
    assert cadence.deferred(NOW, release=BASELINE_RELEASE) is None
    cadence.record_success(NOW.date(), NOW, release=BASELINE_RELEASE)
    assert cadence.deferred(NOW + timedelta(seconds=1), release=BASELINE_RELEASE).already_processed
    assert cadence.deferred(NOW + timedelta(seconds=2), release=research) is None
    cadence.record_success(NOW.date(), NOW + timedelta(seconds=3), release=BASELINE_RELEASE)
    assert not cadence.already_processed(NOW.date(), release=research)
    cadence.record_success(NOW.date(), NOW + timedelta(seconds=4), release=research)
    assert cadence.already_processed(NOW.date(), release=research)


def _settings() -> Settings:
    return Settings(
        provider_connectivity_enabled=True,
        massive_api_key="configured",
        alpha_vantage_api_key="configured",
        alpaca_paper_api_key="configured",
        alpaca_paper_api_secret="configured",
    )


class _BaselineAuthority:
    def active_release(self):  # type: ignore[no-untyped-def]
        return BASELINE_RELEASE


def _calendar() -> list[dict[str, Any]]:
    first = NOW.date() - timedelta(days=252)
    rows = [
        {
            "date": (first + timedelta(days=index)).isoformat(),
            "open": "09:30",
            "close": "16:00",
        }
        for index in range(252)
    ]
    rows.extend(
        {
            "date": value.isoformat(),
            "open": "09:30",
            "close": "16:00",
        }
        for value in (NOW.date() + timedelta(days=1), NOW.date() + timedelta(days=2))
    )
    return rows


class FakeMassive:
    def __init__(self) -> None:
        self.closed = False
        self.snapshot_calls = 0

    def daily_bars_response(self, symbol: str, start: date, end: date) -> MassiveDailyBarsResponse:
        raise AssertionError("The fake workflow must own no hidden provider reads.")

    def full_market_snapshot(self) -> MassiveFullMarketSnapshotResponse:
        self.snapshot_calls += 1
        signal_session = NOW.date() - timedelta(days=1)
        updated = int(
            datetime.combine(
                signal_session,
                datetime.min.time(),
                tzinfo=UTC,
            ).replace(hour=20).timestamp()
            * 1_000_000_000
        )
        rows = tuple(
            {
                "ticker": f"D{index:04d}",
                "updated": updated,
                "day": {"c": 100, "v": 1_000_000 + index},
            }
            for index in range(1000)
        )
        return MassiveFullMarketSnapshotResponse(
            status="OK",
            results=rows,
            raw_payload={"status": "OK", "count": len(rows), "tickers": list(rows)},
        )

    def close(self) -> None:
        self.closed = True


class FakeAlpacaCalendar:
    def __init__(self) -> None:
        self.closed = False
        self.calendar_calls = 0

    def calendar(self, start: date, end: date) -> list[dict[str, Any]]:
        self.calendar_calls += 1
        return _calendar()

    def close(self) -> None:
        self.closed = True


class FakeWorkflow:
    def __init__(
        self,
        *,
        submission_attempted: bool = False,
        fail: bool = False,
        repository: FakeRepository | None = None,
    ) -> None:
        self.submission_attempted = submission_attempted
        self.fail = fail
        self.values: dict[str, object] = {}
        self.run_count = 0
        self.repository = repository

    def run(self, **values: object) -> ChampionRunSummary:
        self.run_count += 1
        self.values = values
        if self.fail:
            raise RuntimeError("provider detail that must remain sanitized")
        history = values["history_sessions"]
        activation = values["activation_sessions"]
        assert isinstance(history, tuple) and len(history) == 252
        assert isinstance(activation, tuple) and len(activation) == 2
        if self.repository is not None and not self.submission_attempted:
            self.repository.completed_sessions[history[-1].session_date] = frozenset(
                values["symbols"]
            )
        return ChampionRunSummary(
            signal_session=history[-1].session_date,
            effective_regime=Regime.GREEN,
            evaluated=2,
            accepted=1,
            rejected=1,
            capacity_skipped=0,
            quarantined=0,
            published_plan_symbol="AAPL",
            published_plan_hash="immutable-decision-hash",
            submission_attempted=self.submission_attempted,
        )


class FakeShadowCloseCoordinator:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def run(self, **values: object) -> ShadowClosePlanResult:
        self.calls.append(values)
        return ShadowClosePlanResult(status="COMPLETE")

    def run_from_published_cut(self, **values: object) -> ShadowClosePlanResult:
        # Catch-up after Champion was published by an earlier cycle: no provider cut.
        return self.run(source=None, **values)


class FakeRepository:
    def __init__(
        self,
        *,
        durable_processed: bool = False,
        processed_symbols: frozenset[str] | None = None,
    ) -> None:
        self.durable_processed = durable_processed
        self.processed_symbols = processed_symbols
        self.processed_checks: list[tuple[date, tuple[str, ...]]] = []
        self.calendar_records: list[dict[str, object]] = []
        self.runtime_state: PlanOnlyRuntimeState | None = None
        self.completed_sessions: dict[date, frozenset[str]] = {}
        self.active_symbols: frozenset[str] = frozenset()

    def get_plan_only_runtime_state(self) -> PlanOnlyRuntimeState | None:
        return self.runtime_state

    def active_champion_plan_symbols(self) -> frozenset[str]:
        return self.active_symbols

    def persist_plan_only_runtime_state(self, *, state: PlanOnlyRuntimeState) -> None:
        self.runtime_state = state

    def persist_activation_calendar(self, **values: object) -> None:
        self.calendar_records.append(values)

    def has_processed_signal_session(
        self, *, signal_session: date, symbols: tuple[str, ...]
    ) -> bool:
        self.processed_checks.append((signal_session, symbols))
        if set(symbols).issubset(self.completed_sessions.get(signal_session, frozenset())):
            return True
        if self.processed_symbols is not None:
            return set(symbols).issubset(self.processed_symbols)
        return self.durable_processed

    def has_processed_discovery(
        self, *, signal_session: date, discovery_version: str
    ) -> bool:
        return False

    def persist_discovery(self, **values: object) -> bool:
        return True

    def pending_universe_enrichments(self, **values: object) -> tuple[()]:
        return ()

    def count_pending_universe_enrichments(self, **values: object) -> int:
        return 0

    def persist_universe_assessment(self, **values: object) -> bool:
        return True

    def resolve_paper_research_universe(self, **values: object):
        return build_paper_research_universe(
            signal_session=values["signal_session"],
            base_universe_version=values["base_universe_version"],
            core_symbols=values["core_symbols"],
            core_buckets=values["core_buckets"],
            dynamic_candidates=(),
        )


def _factory(
    *,
    env: dict[str, str] | None = None,
    workflow: FakeWorkflow | None = None,
    cadence: ProcessLocalPlanOnlyCadence | None = None,
    durable_processed: bool = False,
    processed_symbols: frozenset[str] | None = None,
    shadow: FakeShadowCloseCoordinator | None = None,
    repository: FakeRepository | None = None,
    authority: Any = None,
) -> tuple[
    DefaultWorkerRuntimeFactory,
    list[FakeMassive],
    list[FakeAlpacaCalendar],
    list[bool],
    FakeWorkflow,
]:
    massive_clients: list[FakeMassive] = []
    alpaca_clients: list[FakeAlpacaCalendar] = []
    alpaca_arms: list[bool] = []
    selected_workflow = workflow or FakeWorkflow()
    selected_repository = repository or FakeRepository(
        durable_processed=durable_processed, processed_symbols=processed_symbols,
    )
    selected_workflow.repository = selected_repository

    def build_massive(api_key: str, base_url: str) -> FakeMassive:
        client = FakeMassive()
        massive_clients.append(client)
        return client

    def build_alpaca(
        key_id: str,
        secret: str,
        base_url: str,
        *,
        order_submission_enabled: bool,
    ) -> FakeAlpacaCalendar:
        alpaca_arms.append(order_submission_enabled)
        client = FakeAlpacaCalendar()
        alpaca_clients.append(client)
        return client

    factory = DefaultWorkerRuntimeFactory(
        env=VALID_ENV if env is None else env,
        massive_builder=build_massive,
        alpaca_builder=build_alpaca,
        repository_builder=lambda settings, *, release: selected_repository,
        workflow_builder=lambda source, repository, *, release: selected_workflow,
        authority_builder=lambda settings: authority or _BaselineAuthority(),
        cadence=cadence,
        shadow_coordinator_builder=(
            None if shadow is None else lambda settings: shadow
        ),
    )
    return (
        factory,
        massive_clients,
        alpaca_clients,
        alpaca_arms,
        selected_workflow,
    )


def test_plan_only_inputs_are_strict_and_normalized() -> None:
    inputs = parse_plan_only_inputs(VALID_ENV)

    assert inputs.symbols == ("AAPL", "MSFT")
    assert inputs.portfolio.equity == Decimal("20000")
    assert inputs.portfolio.settled_unreserved_cash == Decimal("15000.50")
    assert inputs.universe_version == "environment-legacy"


def test_versioned_production_universe_manifest_is_loaded() -> None:
    root = Path(__file__).resolve().parents[1]
    env = {
        "CORE_UNIVERSE_SYMBOLS": "",
        "CORE_UNIVERSE_MANIFEST": str(root / "config/core-universe-tech-v1.json"),
        "CHAMPION_PAPER_EQUITY": "20000",
        "CHAMPION_PAPER_SETTLED_CASH": "20000",
    }

    inputs = parse_plan_only_inputs(env)

    assert len(inputs.symbols) == 54
    assert len(inputs.symbols) == len(set(inputs.symbols))
    assert inputs.symbols[:3] == ("AAPL", "MSFT", "NVDA")
    assert inputs.symbols[-6:] == ("QQQ", "XLK", "SMH", "SOXX", "VGT", "IGV")
    assert inputs.universe_version == "core-tech-supply-chain-v1"


@pytest.fixture
def planner_log(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> pytest.LogCaptureFixture:
    # Migration tests run alembic's fileConfig, which disables existing loggers.
    import swing_trading_assistant.plan_only_runtime as runtime_module

    monkeypatch.setattr(runtime_module._LOGGER, "disabled", False)
    return caplog


def test_ps_084_manifest_keeps_benchmark_members_and_reports_them(
    planner_log: pytest.LogCaptureFixture,
) -> None:
    # The reviewed manifest keeps its 54-member identity (trials/Shadow evidence);
    # the workflow rejects QQQ and XLK at admission instead.
    root = Path(__file__).resolve().parents[1]
    env = {
        "CORE_UNIVERSE_SYMBOLS": "",
        "CORE_UNIVERSE_MANIFEST": str(root / "config/core-universe-tech-v1.json"),
        "CHAMPION_PAPER_EQUITY": "20000",
        "CHAMPION_PAPER_SETTLED_CASH": "20000",
    }

    with planner_log.at_level("WARNING", logger="swing_trading_assistant.plan_only_runtime"):
        inputs = parse_plan_only_inputs(env)

    assert len(inputs.symbols) == 54
    assert "benchmark/sensor symbols QQQ,XLK" in planner_log.text


def test_ps_084_legacy_core_universe_symbols_drop_benchmarks_and_sensors(
    planner_log: pytest.LogCaptureFixture,
) -> None:
    env = {**VALID_ENV, "CORE_UNIVERSE_SYMBOLS": "QQQ,XLK,SMH,SOXX,VGT,IGV"}

    with planner_log.at_level("WARNING", logger="swing_trading_assistant.plan_only_runtime"):
        inputs = parse_plan_only_inputs(env)

    assert inputs.symbols == ("SMH", "SOXX", "VGT", "IGV")
    assert inputs.universe_buckets == tuple(
        (symbol, "legacy_unclassified") for symbol in ("SMH", "SOXX", "VGT", "IGV")
    )
    assert "benchmark/sensor symbols QQQ,XLK" in planner_log.text

    with pytest.raises(ConfigurationError):
        parse_plan_only_inputs({**VALID_ENV, "CORE_UNIVERSE_SYMBOLS": "SPY,QQQ,BIL"})


def test_calendar_windows_skip_labor_day_for_next_paper_cohort() -> None:
    signal_session = date(2026, 9, 4)
    first_history_session = signal_session - timedelta(days=251)
    calendar = [
        {
            "date": (first_history_session + timedelta(days=index)).isoformat(),
            "open": "09:30",
            "close": "16:00",
        }
        for index in range(252)
    ]
    calendar.extend(
        (
            {"date": "2026-09-08", "open": "09:30", "close": "16:00"},
            {"date": "2026-09-09", "open": "09:30", "close": "16:00"},
        )
    )

    class LaborDayCalendar:
        def calendar(self, start: date, end: date) -> list[dict[str, Any]]:
            return calendar

        def close(self) -> None:
            return None

    history, activation = _calendar_windows(
        LaborDayCalendar(),
        datetime(2026, 9, 4, 20, 20, tzinfo=UTC),
    )

    assert history[-1].session_date == signal_session
    assert tuple(session.session_date for session in activation) == (
        date(2026, 9, 8),
        date(2026, 9, 9),
    )


def test_manifest_and_inline_universe_cannot_both_be_active() -> None:
    env = {
        **VALID_ENV,
        "CORE_UNIVERSE_MANIFEST": "config/core-universe-tech-v1.json",
    }

    with pytest.raises(ConfigurationError, match="either"):
        parse_plan_only_inputs(env)


@pytest.mark.parametrize(
    "changes",
    [
        {"CORE_UNIVERSE_SYMBOLS": ""},
        {"CORE_UNIVERSE_SYMBOLS": "AAPL,AAPL"},
        {"CORE_UNIVERSE_SYMBOLS": "AAPL,$BAD"},
        {"CHAMPION_PAPER_EQUITY": "NaN"},
        {"CHAMPION_PAPER_EQUITY": "0"},
        {"CHAMPION_PAPER_SETTLED_CASH": "not-a-number"},
    ],
)
def test_plan_only_inputs_fail_closed(changes: dict[str, str]) -> None:
    env = {**VALID_ENV, **changes}

    with pytest.raises(ConfigurationError):
        parse_plan_only_inputs(env)


def test_plan_only_inputs_require_every_reviewed_value() -> None:
    for missing in VALID_ENV:
        env = dict(VALID_ENV)
        del env[missing]
        with pytest.raises(ConfigurationError):
            parse_plan_only_inputs(env)


def test_default_factory_runs_one_sanitized_disarmed_plan_cycle() -> None:
    factory, massive, alpaca, arms, workflow = _factory()

    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert report.plan_only_evaluated == 2
    assert report.plan_only_published == 1
    assert report.submission_attempted is False
    assert arms == [False]
    assert massive[0].closed is True
    assert alpaca[0].closed is True
    assert alpaca[0].calendar_calls == 1
    assert workflow.values["symbols"] == ("AAPL", "MSFT")
    assert workflow.values["universe_version"] == "environment-legacy"


def test_w17_signal_loss_rollup_runs_after_planner_success_and_never_fails_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, _, _, _, workflow = _factory()
    calls: list[tuple[date, datetime]] = []

    class FailingRollup:
        def run(self, *, signal_session: date, now: datetime) -> int:
            calls.append((signal_session, now))
            raise RuntimeError("telemetry database unavailable")

    create = factory.create_plan_only

    def with_rollup(settings: Settings) -> Any:
        runner = create(settings)
        runner._signal_loss_rollup = FailingRollup()  # type: ignore[attr-defined]
        return runner

    monkeypatch.setattr(factory, "create_plan_only", with_rollup)
    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    assert report.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert report.plan_only_published == 1
    assert [now for _, now in calls] == [NOW]
    probe = NOW + timedelta(hours=5)
    off = replace(_settings(), signal_loss_rollup_enabled=False)
    assert run_worker_cycle(settings=off, factory=factory, now=probe).status in {
        WorkerCycleStatus.IDLE, WorkerCycleStatus.PLAN_ONLY_COMPLETE}
    assert len(calls) == 1  # flag off: the post-cut step does not run
    assert workflow.run_count == 1


@pytest.mark.parametrize("backfill_fails", [False, True])
def test_ps_107_history_backfill_commits_before_the_cut_is_recorded_processed(
    monkeypatch: pytest.MonkeyPatch, backfill_fails: bool,
) -> None:
    repository = FakeRepository()
    factory, _, _, _, workflow = _factory(repository=repository)
    seen: list[tuple[str | None, date | None]] = []

    class Backfill:
        def run(self, **values: object) -> None:
            assert values["now"] == NOW
            state = repository.runtime_state
            seen.append((
                None if state is None else state.outcome,
                None if state is None else state.signal_session,
            ))
            if backfill_fails:
                raise RuntimeError("provider unavailable")

    create = factory.create_plan_only

    def with_backfill(settings: Settings) -> Any:
        runner = create(settings)
        runner._history_backfill = Backfill()  # type: ignore[attr-defined]
        return runner

    monkeypatch.setattr(factory, "create_plan_only", with_backfill)
    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert report.plan_only_published == 1
    # The governor must not see this cut as processed before the backfill ran.
    assert len(seen) == 1
    assert seen[0][0] != "SUCCESS"
    # A failed backfill never drops the cut: the session is still recorded.
    assert repository.runtime_state is not None
    assert repository.runtime_state.outcome == "SUCCESS"
    assert repository.runtime_state.signal_session == workflow.values[
        "history_sessions"][-1].session_date  # type: ignore[index]
    again = run_worker_cycle(
        settings=_settings(), factory=factory, now=NOW + timedelta(seconds=30),
    )
    assert again.status == WorkerCycleStatus.IDLE
    assert workflow.run_count == 1


class _SwitchableAuthority:
    """Production 2026-11-20: the governor froze the strategy (FROZEN journal row)."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error: Exception | None = error

    def active_release(self):  # type: ignore[no-untyped-def]
        if self.error is not None:
            raise self.error
        return BASELINE_RELEASE


def _with_upkeep_spies(
    monkeypatch: pytest.MonkeyPatch, factory: DefaultWorkerRuntimeFactory,
) -> tuple[list[dict[str, object]], list[tuple[date, datetime]]]:
    backfills: list[dict[str, object]] = []
    rollups: list[tuple[date, datetime]] = []

    class Backfill:
        def run(self, **values: object) -> None:
            backfills.append(values)

    class Rollup:
        def run(self, *, signal_session: date, now: datetime) -> int:
            rollups.append((signal_session, now))
            return 0

    create = factory.create_plan_only

    def with_spies(settings: Settings) -> Any:
        runner = create(settings)
        runner._history_backfill = Backfill()  # type: ignore[attr-defined]
        runner._signal_loss_rollup = Rollup()  # type: ignore[attr-defined]
        return runner

    monkeypatch.setattr(factory, "create_plan_only", with_spies)
    return backfills, rollups


def test_frozen_strategy_is_a_healthy_idle_cycle_that_keeps_bar_upkeep_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from swing_trading_assistant.strategy.activation import PaperStrategyAuthorityFrozen

    authority = _SwitchableAuthority(
        PaperStrategyAuthorityFrozen("Paper strategy authority is frozen."))
    repository = FakeRepository()
    factory, massive, alpaca, arms, workflow = _factory(
        repository=repository, authority=authority,
    )
    backfills, rollups = _with_upkeep_spies(monkeypatch, factory)

    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert report.mode == "PLAN_ONLY"
    assert report.status == WorkerCycleStatus.IDLE
    assert report.reason_codes == ("PAPER_STRATEGY_FROZEN",)
    assert report.planner_task_status == "FROZEN"
    assert report.planner_nomination_coverage_complete is True
    assert report.plan_only_evaluated == report.plan_only_published == 0
    assert report.submission_attempted is False
    # No new plans: no Champion run, no provider bars cut, no release-keyed state.
    assert workflow.run_count == 0
    assert massive == []
    assert repository.runtime_state is None
    assert repository.calendar_records == []
    # Release-independent upkeep still ran on a disarmed, closed calendar client.
    assert arms == [False]
    assert len(alpaca) == 1 and alpaca[0].closed
    assert len(backfills) == 1
    assert backfills[0]["calendar_source"] is alpaca[0]
    assert backfills[0]["now"] == NOW
    # The configured core universe is passed on; the hook adds the latest release.
    assert backfills[0]["extra_symbols"] == ("AAPL", "MSFT")
    signal_session = _calendar_windows(FakeAlpacaCalendar(), NOW)[0][-1].session_date
    assert rollups == [(signal_session, NOW)]

    # The 30-second loop only reports until the upkeep interval has passed.
    soon = run_worker_cycle(
        settings=_settings(), factory=factory, now=NOW + timedelta(minutes=5),
    )
    assert (soon.mode, soon.status, soon.reason_codes) == (
        "PLAN_ONLY", WorkerCycleStatus.IDLE, ("PAPER_STRATEGY_FROZEN",),
    )
    assert len(alpaca) == 1 and len(backfills) == 1
    later = NOW + timedelta(minutes=16)
    assert run_worker_cycle(settings=_settings(), factory=factory, now=later).status == (
        WorkerCycleStatus.IDLE
    )
    assert len(backfills) == 2 and rollups[-1] == (signal_session, later)
    assert repository.runtime_state is None

    # A rollback restores authority: planning resumes on the next cycle.
    authority.error = None
    resumed = run_worker_cycle(
        settings=_settings(), factory=factory, now=later + timedelta(seconds=30),
    )
    assert resumed.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert workflow.run_count == 1


def test_unfreeze_clears_frozen_upkeep_and_the_normal_cut_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from swing_trading_assistant.strategy.activation import PaperStrategyAuthorityFrozen

    cadence = ProcessLocalPlanOnlyCadence()
    authority = _SwitchableAuthority(PaperStrategyAuthorityFrozen("frozen"))
    repository = FakeRepository()
    factory, _, _, _, workflow = _factory(
        repository=repository, authority=authority, cadence=cadence,
    )
    backfills, _ = _with_upkeep_spies(monkeypatch, factory)
    assert run_worker_cycle(settings=_settings(), factory=factory, now=NOW).reason_codes == (
        "PAPER_STRATEGY_FROZEN",)
    assert cadence.frozen_upkeep_deferred(NOW + timedelta(minutes=1)) is not None

    authority.error = None
    resumed = run_worker_cycle(
        settings=_settings(), factory=factory, now=NOW + timedelta(minutes=1),
    )
    # The normal cut ran and recorded its release-keyed success.
    assert resumed.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert resumed.planner_task_status == "COMPLETE"
    assert workflow.run_count == 1
    assert repository.runtime_state is not None
    assert repository.runtime_state.outcome == "SUCCESS"
    # The frozen throttle was reset: a later re-freeze runs its upkeep at once.
    authority.error = PaperStrategyAuthorityFrozen("frozen again")
    refrozen = run_worker_cycle(
        settings=_settings(), factory=factory, now=NOW + timedelta(minutes=2),
    )
    assert refrozen.reason_codes == ("PAPER_STRATEGY_FROZEN",)
    assert len(backfills) == 3  # freeze, normal cut, immediate re-freeze upkeep


def test_research_only_exit_policy_block_still_fails_closed_and_pages() -> None:
    """Only a governor freeze is a healthy idle; this block must keep paging."""
    from dataclasses import asdict

    from scripts import cloud_healthcheck
    from swing_trading_assistant.strategy.activation import PaperStrategyFrozen

    factory, massive, alpaca, _, workflow = _factory(
        authority=_SwitchableAuthority(PaperStrategyFrozen(
            "Active exit policy is research-only; planning is blocked.")),
    )

    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert (report.mode, report.status, report.reason_codes) == (
        "DISABLED", WorkerCycleStatus.FAILED_CLOSED, ("WORKER_CYCLE_FAILED",))
    assert workflow.run_count == 0 and massive == [] and alpaca == []
    emitted = {**asdict(report), "status": str(report.status)}
    assert not cloud_healthcheck._heartbeat("planner", emitted)
    assert not cloud_healthcheck._runtime_report_healthy("planner", emitted)


def test_frozen_upkeep_calendar_failure_still_fails_closed_until_it_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from swing_trading_assistant.strategy.activation import PaperStrategyAuthorityFrozen

    factory, _, alpaca, _, workflow = _factory(
        authority=_SwitchableAuthority(PaperStrategyAuthorityFrozen("frozen")),
    )
    backfills, _ = _with_upkeep_spies(monkeypatch, factory)
    monkeypatch.setattr(FakeAlpacaCalendar, "calendar", lambda self, start, end: [])

    failed = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    assert failed.status == WorkerCycleStatus.FAILED_CLOSED
    assert failed.reason_codes == ("WORKER_CYCLE_FAILED",)
    assert alpaca[0].closed and backfills == []
    latched = run_worker_cycle(
        settings=_settings(), factory=factory, now=NOW + timedelta(minutes=1),
    )
    assert (latched.mode, latched.status, latched.reason_codes) == (
        "PLAN_ONLY", WorkerCycleStatus.FAILED_CLOSED, ("PLAN_ONLY_UNRESOLVED_FAILURE",),
    )
    monkeypatch.undo()
    _with_upkeep_spies(monkeypatch, factory)
    recovered = run_worker_cycle(
        settings=_settings(), factory=factory, now=NOW + timedelta(minutes=16),
    )
    assert recovered.reason_codes == ("PAPER_STRATEGY_FROZEN",)
    assert workflow.run_count == 0


def test_other_authority_errors_still_fail_the_planner_closed() -> None:
    repository = FakeRepository()
    factory, massive, alpaca, _, workflow = _factory(
        repository=repository,
        authority=_SwitchableAuthority(
            RuntimeError("Paper strategy authority identity is inconsistent.")),
    )

    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert report.mode == "DISABLED"
    assert report.status == WorkerCycleStatus.FAILED_CLOSED
    assert report.reason_codes == ("WORKER_CYCLE_FAILED",)
    assert workflow.run_count == 0 and massive == [] and alpaca == []


def test_enabled_discovery_is_read_only_bounded_and_reported_separately() -> None:
    factory, massive, alpaca, arms, workflow = _factory()
    settings = replace(_settings(), universe_discovery_enabled=True)

    report = run_worker_cycle(settings=settings, factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert report.plan_only_evaluated == 2
    assert report.plan_only_published == 1
    assert report.discovery_source_count == 1000
    assert report.discovery_nominated == 100
    assert report.submission_attempted is False
    assert arms == [False]
    assert massive[0].snapshot_calls == 1
    assert workflow.run_count == 1
    assert alpaca[0].closed is True


def _unattested_snapshot(*, zeroed_day: bool) -> MassiveFullMarketSnapshotResponse:
    # NOW (2026-09-02) is not a calendar session, so the signal session is 09-01.
    # zeroed_day: the provider reset every day object (holiday / after the reset).
    # Otherwise every row carries a valid day for a different (later) session.
    updated = int(NOW.timestamp() * 1_000_000_000)
    day = {"c": 0, "v": 0} if zeroed_day else {"c": 100, "v": 1_000_000}
    rows = tuple(
        {"ticker": f"D{index:04d}", "updated": updated, "day": dict(day)}
        for index in range(12000)
    )
    return MassiveFullMarketSnapshotResponse(
        status="OK", results=rows,
        raw_payload={"status": "OK", "count": len(rows), "tickers": list(rows)},
    )


@pytest.mark.parametrize("zeroed_day", [True, False])
def test_catch_up_snapshot_that_cannot_describe_the_session_releases_nothing(
    monkeypatch: pytest.MonkeyPatch, zeroed_day: bool,
) -> None:
    class RecordingRepository(FakeRepository):
        def __init__(self) -> None:
            super().__init__()
            self.discoveries: list[object] = []
            self.universe_resolutions = 0

        def persist_discovery(self, **values: object) -> bool:
            self.discoveries.append(values["summary"])
            return True

        def resolve_paper_research_universe(self, **values: object):  # type: ignore[no-untyped-def]
            self.universe_resolutions += 1
            return super().resolve_paper_research_universe(**values)

    repository = RecordingRepository()
    factory, massive, _, _, workflow = _factory(repository=repository)
    settings = replace(_settings(), universe_discovery_enabled=True)
    normal_snapshot = FakeMassive.full_market_snapshot
    monkeypatch.setattr(
        FakeMassive, "full_market_snapshot",
        lambda self: _unattested_snapshot(zeroed_day=zeroed_day),
    )

    failed = run_worker_cycle(settings=settings, factory=factory, now=NOW)

    # Existing fail-closed path: no discovery run, no universe release, no plan.
    assert failed.status == WorkerCycleStatus.FAILED_CLOSED
    assert failed.reason_codes == ("WORKER_CYCLE_FAILED",)
    assert repository.discoveries == [] and repository.universe_resolutions == 0
    assert workflow.run_count == 0
    assert repository.runtime_state is not None
    assert repository.runtime_state.outcome == "FAILURE"
    assert repository.runtime_state.retry_after == NOW + timedelta(minutes=15)
    # Bounded: one snapshot per failure-retry interval, never a tight loop.
    deferred = run_worker_cycle(
        settings=settings, factory=factory, now=NOW + timedelta(minutes=1),
    )
    assert deferred.reason_codes == ("PLAN_ONLY_UNRESOLVED_FAILURE",)
    assert len(massive) == 1
    # Not wedged: once the provider describes the session, the cut completes.
    monkeypatch.setattr(FakeMassive, "full_market_snapshot", normal_snapshot)
    recovered = run_worker_cycle(
        settings=settings, factory=factory, now=NOW + timedelta(minutes=15),
    )
    assert recovered.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert len(repository.discoveries) == 1 and repository.universe_resolutions == 1
    assert workflow.run_count == 1


def test_enabled_discovery_assesses_one_bounded_non_executable_batch() -> None:
    signal_session = NOW.date() - timedelta(days=1)
    work = UniverseEnrichmentWorkItem(uuid4(), "DISC1", signal_session)

    class EnrichmentRepository(FakeRepository):
        def __init__(self) -> None:
            super().__init__()
            self.persisted = False

        def pending_universe_enrichments(
            self, **values: object
        ) -> tuple[UniverseEnrichmentWorkItem, ...]:
            return () if self.persisted else (work,)

        def count_pending_universe_enrichments(self, **values: object) -> int:
            return int(not self.persisted)

        def persist_universe_assessment(self, **values: object) -> bool:
            assessment = values["assessment"]
            assert assessment.executable is False
            self.persisted = True
            return True

    class EnrichmentMassive(FakeMassive):
        def ticker_reference_response(
            self, symbol: str, *, as_of: date
        ) -> MassiveTickerReferenceResponse:
            result = {
                "ticker": symbol,
                "type": "CS",
                "active": True,
                "market": "stocks",
                "locale": "us",
                "currency_name": "USD",
            }
            return MassiveTickerReferenceResponse(
                symbol, "OK", result, {"status": "OK", "results": result}
            )

        def daily_bars_response(
            self, symbol: str, start: date, end: date
        ) -> MassiveDailyBarsResponse:
            sessions = _calendar()[:252]
            rows = tuple(
                {
                    "t": int(
                        datetime.combine(
                            date.fromisoformat(row["date"]),
                            datetime.min.time(),
                            tzinfo=UTC,
                        ).replace(hour=20).timestamp()
                        * 1000
                    ),
                    "o": 100,
                    "h": 102,
                    "l": 99,
                    "c": 101,
                    "v": 600_000,
                }
                for row in sessions
            )
            return MassiveDailyBarsResponse(
                symbol, "OK", rows, {"status": "OK", "results": list(rows)}
            )

    repository = EnrichmentRepository()
    massive_clients: list[EnrichmentMassive] = []

    def build_massive(api_key: str, base_url: str) -> EnrichmentMassive:
        client = EnrichmentMassive()
        massive_clients.append(client)
        return client

    factory = DefaultWorkerRuntimeFactory(
        env=VALID_ENV,
        massive_builder=build_massive,
        alpaca_builder=lambda *args, **kwargs: FakeAlpacaCalendar(),
        repository_builder=lambda settings, *, release: repository,
        workflow_builder=lambda source, built_repository, *, release: FakeWorkflow(
            repository=built_repository,
        ),
        authority_builder=lambda settings: _BaselineAuthority(),
    )

    report = run_worker_cycle(
        settings=replace(_settings(), universe_discovery_enabled=True),
        factory=factory,
        now=NOW,
    )

    assert report.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert report.discovery_assessed == 1
    assert report.discovery_pending == 0
    assert repository.persisted is True
    assert massive_clients[0].closed is True


def test_plan_only_failure_is_sanitized_and_closes_both_clients() -> None:
    factory, massive, alpaca, _, _ = _factory(workflow=FakeWorkflow(fail=True))

    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.FAILED_CLOSED
    assert report.reason_codes == ("WORKER_CYCLE_FAILED",)
    assert massive[0].closed is True
    assert alpaca[0].closed is True


def test_bar_ingestion_failure_detail_is_logged_and_still_fails_closed(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging

    from swing_trading_assistant.ingestion import BarIngestionError

    class BarFailingWorkflow(FakeWorkflow):
        def run(self, **values: object) -> ChampionRunSummary:
            raise BarIngestionError(
                "Missing 1 complete session bars; first missing session: 2026-12-07"
            )

    name = "swing_trading_assistant.plan_only_runtime"
    # Alembic's fileConfig in migration tests disables existing loggers.
    monkeypatch.setattr(logging.getLogger(name), "disabled", False)
    factory, *_ = _factory(workflow=BarFailingWorkflow())
    with caplog.at_level(logging.ERROR, logger=name):
        report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.FAILED_CLOSED
    assert report.reason_codes == ("WORKER_CYCLE_FAILED",)
    assert any(
        "PLAN_ONLY_BAR_INGESTION_FAILED detail=Missing 1 complete session bars; "
        "first missing session: 2026-12-07" in record.getMessage()
        for record in caplog.records
    )


def test_other_planner_failures_do_not_log_their_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    factory, *_ = _factory(workflow=FakeWorkflow(fail=True))
    with caplog.at_level(logging.DEBUG):
        run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert "provider detail that must remain sanitized" not in caplog.text


@pytest.mark.parametrize("size, coverage_complete, expected_shadow_calls", [
    (2, True, 0), (99, True, 0), (100, True, 1), (100, False, 0),
])
def test_shadow_research_population_requirement_does_not_block_usable_planning(
    size: int, coverage_complete: bool, expected_shadow_calls: int,
) -> None:
    symbols = ("AAPL", "MSFT") + tuple(f"S{index}" for index in range(size - 2))

    class PopulationRepository(FakeRepository):
        def resolve_paper_research_universe(self, **values: object):
            core_count = min(size, 54)
            return replace(
                super().resolve_paper_research_universe(**values),
                symbols=symbols, core_count=core_count, dynamic_count=size - core_count,
                buckets=tuple((symbol, "core" if index < core_count else "dynamic_candidate")
                              for index, symbol in enumerate(symbols)),
                unavailable_nominations=() if coverage_complete else ({"symbol": "MISSING"},),
            )

    shadow = FakeShadowCloseCoordinator()
    factory, _, _, _, workflow = _factory(
        repository=PopulationRepository(durable_processed=True), shadow=shadow,
    )

    report = run_worker_cycle(
        settings=replace(_settings(), universe_discovery_enabled=True),
        factory=factory,
        now=NOW,
    )

    assert report.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert report.planner_task_status == "COMPLETE"
    assert report.planner_nomination_coverage_complete is coverage_complete
    assert report.reason_codes == (() if coverage_complete else (
        "PLAN_ONLY_NOMINATION_COVERAGE_UNAVAILABLE",
    ))
    assert workflow.run_count == 0
    assert len(shadow.calls) == expected_shadow_calls
    if expected_shadow_calls:
        assert shadow.calls[0]["symbols"] == symbols


def test_new_smaller_complete_population_finishes_without_research_failure() -> None:
    shadow = FakeShadowCloseCoordinator()
    repository = FakeRepository()
    factory, _, _, _, workflow = _factory(repository=repository, shadow=shadow)
    report = run_worker_cycle(
        settings=replace(_settings(), universe_discovery_enabled=True), factory=factory, now=NOW,
    )
    assert report.status == "PLAN_ONLY_COMPLETE" and report.plan_only_evaluated == 2
    assert report.planner_nomination_coverage_complete is True and report.reason_codes == ()
    assert workflow.run_count == 1 and shadow.calls == []
    assert repository.runtime_state.outcome == "SUCCESS"


@pytest.mark.parametrize("shadow_failure", ("raises", "failed_closed"))
def test_ps_072_shadow_failure_never_fails_completed_champion_planning(
    shadow_failure: str,
) -> None:
    """Production 2026-10-02: the first FROZEN Shadow program raised inside the planner
    after Champion output for the session was already durable. The planner went
    FAILED, the forced full recompute conflicted with the immutable evaluations
    once the provider revised bars, and planning stayed wedged. Shadow failure must
    stay Shadow-only: Champion completes, and no recompute is forced."""
    symbols = ("AAPL", "MSFT") + tuple(f"S{index}" for index in range(98))

    class PopulationRepository(FakeRepository):
        def resolve_paper_research_universe(self, **values: object):
            return replace(
                super().resolve_paper_research_universe(**values),
                symbols=symbols, core_count=54, dynamic_count=46,
                buckets=tuple((symbol, "core" if index < 54 else "dynamic_candidate")
                              for index, symbol in enumerate(symbols)),
                unavailable_nominations=(),
            )

    class FailingShadow(FakeShadowCloseCoordinator):
        def run(self, **values: object) -> ShadowClosePlanResult:
            self.calls.append(values)
            if shadow_failure == "raises":
                raise ValueError("Shadow plan identity, holdout, or authority is invalid.")
            return ShadowClosePlanResult(status="FAILED_CLOSED")

    shadow = FailingShadow()
    repository = PopulationRepository(durable_processed=True)
    factory, _, _, _, workflow = _factory(repository=repository, shadow=shadow)
    settings = replace(_settings(), universe_discovery_enabled=True)

    report = run_worker_cycle(settings=settings, factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert report.planner_task_status == "COMPLETE"
    assert report.reason_codes == ("SHADOW_PLANNING_RETRY_PENDING",)
    assert len(shadow.calls) == 1 and workflow.run_count == 0
    assert repository.runtime_state.outcome == "SUCCESS"
    # The next cycle is not an unresolved failure: no forced Champion recompute.
    later = run_worker_cycle(
        settings=settings, factory=factory, now=NOW + timedelta(minutes=15),
    )
    assert later.planner_task_status == "COMPLETE"
    assert workflow.run_count == 0


def test_successful_signal_session_is_idle_without_refetching_until_probe() -> None:
    factory, massive, alpaca, _, workflow = _factory()

    first = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    second = run_worker_cycle(
        settings=_settings(), factory=factory, now=NOW + timedelta(seconds=30)
    )

    assert first.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert second.status == WorkerCycleStatus.IDLE
    assert second.reason_codes == ("SIGNAL_SESSION_ALREADY_PROCESSED",)
    assert second.submission_attempted is False
    assert workflow.run_count == 1
    assert len(massive) == len(alpaca) == 1


def test_ps_038_restart_uses_durable_session_without_refetching_bars() -> None:
    factory, massive, alpaca, _, workflow = _factory(durable_processed=True)

    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.IDLE
    assert report.reason_codes == ("SIGNAL_SESSION_ALREADY_PROCESSED",)
    assert report.submission_attempted is False
    assert workflow.run_count == 0
    assert massive == []
    assert len(alpaca) == 1
    assert alpaca[0].closed is True


def test_partial_restart_replays_full_population_for_identical_global_ranking() -> None:
    factory, _, _, _, workflow = _factory(
        processed_symbols=frozenset({"AAPL"})
    )

    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert workflow.values["symbols"] == ("AAPL", "MSFT")
    assert workflow.values["universe_buckets"] == {
        "AAPL": "legacy_unclassified",
        "MSFT": "legacy_unclassified",
    }


def test_success_probe_reads_calendar_but_does_not_refetch_same_universe() -> None:
    repository = FakeRepository()
    factory, massive, alpaca, _, workflow = _factory(repository=repository)
    run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW + timedelta(hours=4))

    assert report.status == WorkerCycleStatus.IDLE
    assert report.reason_codes == ("SIGNAL_SESSION_ALREADY_PROCESSED",)
    assert workflow.run_count == 1
    assert len(massive) == 1
    assert len(alpaca) == 2
    assert all(client.closed for client in massive)
    assert all(client.closed for client in alpaca)
    assert len(repository.calendar_records) == 2
    assert repository.calendar_records[-1]["recorded_at"] == NOW + timedelta(hours=4)


def test_durable_already_processed_retry_persists_exact_activation_calendar() -> None:
    repository = FakeRepository(durable_processed=True)
    factory, massive, _, _, workflow = _factory(repository=repository)

    result = factory.create_plan_only(_settings()).run_cycle(now=NOW)

    assert result.already_processed
    assert massive == [] and workflow.run_count == 0
    _, activation = _calendar_windows(FakeAlpacaCalendar(), NOW)
    assert repository.calendar_records == [{"sessions": activation, "recorded_at": NOW}]


def test_failed_cycle_retry_is_deferred_until_bounded_interval() -> None:
    factory, massive, alpaca, _, workflow = _factory(workflow=FakeWorkflow(fail=True))

    first = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    deferred = run_worker_cycle(
        settings=_settings(), factory=factory, now=NOW + timedelta(minutes=1)
    )
    retried = run_worker_cycle(
        settings=_settings(), factory=factory, now=NOW + timedelta(minutes=15)
    )

    assert first.status == WorkerCycleStatus.FAILED_CLOSED
    assert deferred.status == WorkerCycleStatus.FAILED_CLOSED
    assert deferred.reason_codes == ("PLAN_ONLY_UNRESOLVED_FAILURE",)
    assert deferred.submission_attempted is False
    assert retried.status == WorkerCycleStatus.FAILED_CLOSED
    assert workflow.run_count == 2
    assert len(massive) == len(alpaca) == 2


def test_failure_survives_restart_and_only_completed_retry_clears_it() -> None:
    repository = FakeRepository()
    first_factory, *_ = _factory(repository=repository, workflow=FakeWorkflow(fail=True))
    first = run_worker_cycle(settings=_settings(), factory=first_factory, now=NOW)
    assert first.status == "FAILED_CLOSED"
    second_factory, massive, alpaca, _, _ = _factory(repository=repository)
    deferred = run_worker_cycle(
        settings=_settings(), factory=second_factory, now=NOW + timedelta(seconds=30),
    )
    assert deferred.status == "FAILED_CLOSED" and deferred.planner_task_status == "FAILED"
    assert massive == [] and alpaca == []
    completed = run_worker_cycle(
        settings=_settings(), factory=second_factory, now=NOW + timedelta(minutes=15),
    )
    assert completed.status == "PLAN_ONLY_COMPLETE" and completed.planner_task_status == "COMPLETE"
    assert repository.runtime_state.outcome == "SUCCESS"
    repository.durable_processed = True
    third_factory, *_ = _factory(repository=repository)
    idle = run_worker_cycle(
        settings=_settings(), factory=third_factory, now=NOW + timedelta(minutes=16),
    )
    assert idle.status == "IDLE" and idle.planner_task_status == "COMPLETE"


def test_restart_revalidates_completed_output_and_retains_degraded_coverage() -> None:
    class DegradedRepository(FakeRepository):
        def resolve_paper_research_universe(self, **values: object):
            return replace(super().resolve_paper_research_universe(**values),
                           unavailable_nominations=({"symbol": "MISSING"},))

    repository = DegradedRepository(durable_processed=True)
    repository.runtime_state = PlanOnlyRuntimeState(
        outcome="SUCCESS", updated_at=NOW, retry_after=NOW + timedelta(hours=4),
        signal_session=NOW.date(), nomination_coverage_complete=False,
    )
    factory, massive, alpaca, *_ = _factory(repository=repository)
    report = run_worker_cycle(
        settings=replace(_settings(), universe_discovery_enabled=True), factory=factory,
        now=NOW + timedelta(seconds=30),
    )
    assert report.status == "PLAN_ONLY_COMPLETE" and report.planner_task_status == "COMPLETE"
    assert report.planner_nomination_coverage_complete is False
    assert report.reason_codes == (
        "PLAN_ONLY_NOMINATION_COVERAGE_UNAVAILABLE",
    )
    assert len(massive) == 1 and len(alpaca) == 1
    idle = run_worker_cycle(
        settings=replace(_settings(), universe_discovery_enabled=True), factory=factory,
        now=NOW + timedelta(seconds=60),
    )
    assert idle.status == "IDLE" and idle.planner_nomination_coverage_complete is False
    assert len(massive) == 1 and len(alpaca) == 1


def test_failed_task_progress_cannot_claim_recovery() -> None:
    class PendingRepository(FakeRepository):
        def count_pending_universe_enrichments(self, **values: object) -> int:
            return 1

    repository = PendingRepository()
    repository.runtime_state = PlanOnlyRuntimeState(
        outcome="FAILURE", updated_at=NOW, retry_after=NOW + timedelta(minutes=15),
    )
    factory, *_ = _factory(repository=repository)
    report = run_worker_cycle(
        settings=replace(_settings(), universe_discovery_enabled=True), factory=factory,
        now=NOW + timedelta(minutes=15),
    )
    assert report.status == "FAILED_CLOSED" and report.discovery_pending == 1
    assert repository.runtime_state.outcome == "FAILURE"
    restarted, massive, alpaca, *_ = _factory(repository=repository)
    deferred = run_worker_cycle(
        settings=replace(_settings(), universe_discovery_enabled=True), factory=restarted,
        now=NOW + timedelta(minutes=15, seconds=30),
    )
    assert deferred.status == "FAILED_CLOSED" and massive == [] and alpaca == []


def test_failure_reservation_write_failure_prevents_provider_work() -> None:
    class BrokenStateRepository(FakeRepository):
        def persist_plan_only_runtime_state(self, *, state: PlanOnlyRuntimeState) -> None:
            raise RuntimeError("state write unavailable")

    factory, massive, alpaca, *_ = _factory(repository=BrokenStateRepository())
    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    assert report.status == "FAILED_CLOSED" and massive == [] and alpaca == []


def test_backward_clock_cannot_advertise_cached_success() -> None:
    repository = FakeRepository()
    repository.runtime_state = PlanOnlyRuntimeState(
        outcome="SUCCESS", updated_at=NOW, retry_after=NOW + timedelta(hours=4),
        signal_session=NOW.date(),
    )
    factory, massive, alpaca, *_ = _factory(repository=repository)
    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW - timedelta(seconds=1))
    assert report.status == "FAILED_CLOSED" and massive == [] and alpaca == []


def test_failed_state_read_cannot_restore_old_cached_success() -> None:
    class FlakyRepository(FakeRepository):
        unavailable = False

        def get_plan_only_runtime_state(self) -> PlanOnlyRuntimeState | None:
            if self.unavailable:
                raise RuntimeError("state read unavailable")
            return super().get_plan_only_runtime_state()

    repository = FlakyRepository()
    factory, _, _, _, workflow = _factory(repository=repository)
    completed = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    assert completed.status == "PLAN_ONLY_COMPLETE"
    repository.unavailable = True
    failed = run_worker_cycle(
        settings=_settings(), factory=factory, now=NOW + timedelta(seconds=30),
    )
    assert failed.status == "FAILED_CLOSED"
    repository.unavailable = False
    deferred = run_worker_cycle(
        settings=_settings(), factory=factory, now=NOW + timedelta(seconds=60),
    )
    assert deferred.status == "FAILED_CLOSED" and workflow.run_count == 1
    retried = run_worker_cycle(
        settings=_settings(), factory=factory, now=NOW + timedelta(minutes=16),
    )
    assert retried.status == "PLAN_ONLY_COMPLETE" and workflow.run_count == 2


def test_plan_only_rejects_a_workflow_reporting_submission() -> None:
    factory, massive, alpaca, _, _ = _factory(workflow=FakeWorkflow(submission_attempted=True))

    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.FAILED_CLOSED
    assert report.submission_attempted is False
    assert massive[0].closed is True
    assert alpaca[0].closed is True


@pytest.mark.parametrize("discovery", [False, True])
def test_quarantined_output_stays_failed_through_old_rows_and_restart(discovery: bool) -> None:
    class QuarantinedWorkflow(FakeWorkflow):
        def run(self, **values: object) -> ChampionRunSummary:
            return replace(super().run(**values), quarantined=1)

    repository = FakeRepository()
    workflow = QuarantinedWorkflow()
    factory, _, _, _, _ = _factory(repository=repository, workflow=workflow)
    settings = replace(_settings(), universe_discovery_enabled=discovery)
    first = run_worker_cycle(settings=settings, factory=factory, now=NOW)
    assert first.status == "FAILED_CLOSED"
    assert repository.runtime_state.outcome == "FAILURE"
    # Mere pre-existing rows must not turn the failed retry into completion.
    repository.durable_processed = True
    deferred = run_worker_cycle(settings=settings, factory=factory,
                                now=NOW + timedelta(minutes=1))
    assert deferred.status == "FAILED_CLOSED"
    restarted, _, _, _, _ = _factory(repository=repository, workflow=workflow)
    retried = run_worker_cycle(settings=settings, factory=restarted,
                              now=NOW + timedelta(minutes=15))
    assert retried.status == "FAILED_CLOSED" and workflow.run_count == 2
    assert repository.runtime_state.outcome == "FAILURE"


def test_prior_local_success_cannot_clear_a_later_failed_retry_without_work() -> None:
    repository = FakeRepository()
    workflow = FakeWorkflow()
    factory, _, _, _, _ = _factory(repository=repository, workflow=workflow)
    first = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)
    assert first.status == "PLAN_ONLY_COMPLETE"
    failed_at = NOW + timedelta(hours=1)
    repository.runtime_state = PlanOnlyRuntimeState(
        "FAILURE", failed_at, failed_at + timedelta(minutes=15),
    )
    repository.durable_processed = True
    workflow.fail = True
    retried = run_worker_cycle(settings=_settings(), factory=factory,
                              now=failed_at + timedelta(minutes=15))
    assert retried.status == "FAILED_CLOSED" and workflow.run_count == 2
    assert repository.runtime_state.outcome == "FAILURE"


@pytest.mark.parametrize("discovery", [False, True])
def test_clean_retry_summary_cannot_clear_durable_unusable_output(discovery: bool) -> None:
    symbols = ("AAPL", "MSFT") + (tuple(f"S{index}" for index in range(98)) if discovery else ())

    class QuarantinedRepository(FakeRepository):
        def has_processed_signal_session(
            self, *, signal_session: date, symbols: tuple[str, ...],
        ) -> bool:
            super().has_processed_signal_session(signal_session=signal_session, symbols=symbols)
            return False

        def resolve_paper_research_universe(self, **values: object):
            return replace(
                super().resolve_paper_research_universe(**values), symbols=symbols,
                buckets=tuple((symbol, "core") for symbol in symbols),
            )

    class CleanPopulationWorkflow(FakeWorkflow):
        def run(self, **values: object) -> ChampionRunSummary:
            return replace(super().run(**values), evaluated=len(symbols), rejected=len(symbols) - 1)

    repository = QuarantinedRepository()
    workflow = CleanPopulationWorkflow()
    shadow = FakeShadowCloseCoordinator()
    settings = replace(_settings(), universe_discovery_enabled=discovery)
    factory, _, _, _, _ = _factory(repository=repository, workflow=workflow, shadow=shadow)
    first = run_worker_cycle(settings=settings, factory=factory, now=NOW)
    assert first.status == "FAILED_CLOSED" and workflow.run_count == 1
    assert repository.runtime_state.outcome == "FAILURE"
    assert repository.completed_sessions  # The fake retry really wrote apparent output.
    assert repository.processed_checks[-1][1] == symbols
    assert shadow.calls == []

    restarted, massive, alpaca, _, _ = _factory(
        repository=repository, workflow=workflow, shadow=shadow,
    )
    deferred = run_worker_cycle(settings=settings, factory=restarted,
                                now=NOW + timedelta(minutes=1))
    assert deferred.status == "FAILED_CLOSED" and massive == [] and alpaca == []
    retried = run_worker_cycle(settings=settings, factory=restarted,
                              now=NOW + timedelta(minutes=15))
    assert retried.status == "FAILED_CLOSED" and workflow.run_count == 2
    assert repository.runtime_state.outcome == "FAILURE" and shadow.calls == []


def test_invalid_inputs_construct_no_provider_clients() -> None:
    factory, massive, alpaca, arms, _ = _factory(env={})

    report = run_worker_cycle(settings=_settings(), factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.FAILED_CLOSED
    assert massive == []
    assert alpaca == []
    assert arms == []


def test_default_factory_builds_only_explicitly_gated_paper_runtime_offline() -> None:
    factory, massive, alpaca, _, _ = _factory()
    settings = replace(
        _settings(),
        app_env="paper",
        paper_order_submission_enabled=True,
        live_execution_enabled=False,
    )

    runtime = factory.create_paper(settings, order_submission_enabled=True)
    broker = runtime.execution_workflow._broker  # type: ignore[attr-defined]
    try:
        assert str(broker._client.base_url) == "https://paper-api.alpaca.markets"  # noqa: SLF001
        assert broker._order_submission_enabled is True  # noqa: SLF001
    finally:
        runtime.close()

    assert massive == []
    assert alpaca == []


@pytest.mark.parametrize(
    ("settings", "armed"),
    (
        (_settings(), False),
        (replace(_settings(), app_env="paper"), False),
        (
            replace(
                _settings(),
                app_env="paper",
                paper_order_submission_enabled=True,
            ),
            False,
        ),
        (
            replace(
                _settings(),
                app_env="paper",
                paper_order_submission_enabled=True,
                live_execution_enabled=True,
            ),
            True,
        ),
    ),
)
def test_default_factory_rejects_false_or_mismatched_paper_gates(
    settings: Settings, armed: bool
) -> None:
    factory, massive, alpaca, _, _ = _factory()

    with pytest.raises(ConfigurationError):
        factory.create_paper(settings, order_submission_enabled=armed)

    assert massive == []
    assert alpaca == []


def test_ps_071_planner_stores_enough_future_sessions_for_shadow_nomination() -> None:
    """The provider request covers well over the 25 future sessions Shadow freezes."""

    class _Calendar:
        def __init__(self) -> None:
            self.calls: list[tuple[date, date]] = []

        def calendar(self, start: date, end: date) -> list[dict[str, Any]]:
            self.calls.append((start, end))
            rows = _calendar()[:252]
            day = NOW.date()
            while day < end:
                day += timedelta(days=1)
                if day.weekday() < 5:
                    rows.append({"date": day.isoformat(), "open": "09:30", "close": "16:00"})
            return rows

    source = _Calendar()
    stored: list[dict[str, Any]] = []
    _calendar_windows(source, NOW, persist_future=lambda **values: stored.append(values))

    assert source.calls[0][1] == (NOW + timedelta(days=60)).date()
    assert len(stored) == 1 and stored[0]["recorded_at"] == NOW
    future = [item for item in stored[0]["sessions"] if item.open_at > NOW]
    assert len(future) >= 30


_PRODUCTION_SYMBOLS = ("AAPL", "MSFT") + tuple(f"S{index}" for index in range(98))


class _PublishedRepository(FakeRepository):
    """Production shape: 100-symbol dynamic universe with a durable Champion status."""

    def __init__(self, status: str, **values: Any) -> None:
        super().__init__(**values)
        self.status = status
        self.status_checks = 0

    def champion_output_status(self, *, signal_session: date, symbols: tuple[str, ...]) -> str:
        self.status_checks += 1
        if signal_session in self.completed_sessions:
            return "VERIFIED"
        return self.status

    def resolve_paper_research_universe(self, **values: object):
        return replace(
            super().resolve_paper_research_universe(**values),
            symbols=_PRODUCTION_SYMBOLS, core_count=54, dynamic_count=46,
            buckets=tuple((symbol, "core" if index < 54 else "dynamic_candidate")
                          for index, symbol in enumerate(_PRODUCTION_SYMBOLS)),
            unavailable_nominations=(),
        )


class _PopulationWorkflow(FakeWorkflow):
    def run(self, **values: object) -> ChampionRunSummary:
        return replace(super().run(**values), evaluated=100, rejected=99)


def test_ps_073_published_champion_conflict_after_recompute_is_degraded_not_wedged() -> None:
    """Production 2026-10-02 00:33Z-22:30Z: Champion output for 2026-10-01 was durable
    and verified at 22:54Z; a later failure forced a full recompute, Massive had revised
    the bars, and 100 EVALUATION_INPUT_CONFLICT_QUARANTINED audits made every following
    cycle FAILED until the next cut. The same durable state must now report a degraded
    COMPLETE task: no recompute, published plans and audits untouched."""
    repository = _PublishedRepository("PUBLISHED_WITH_LATER_INPUT_CONFLICT")
    # The current production row: an unresolved FAILURE for the session.
    repository.runtime_state = PlanOnlyRuntimeState(
        outcome="FAILURE", updated_at=NOW - timedelta(minutes=15), retry_after=NOW,
    )
    workflow = _PopulationWorkflow()
    factory, massive, _, _, _ = _factory(repository=repository, workflow=workflow)
    settings = replace(_settings(), universe_discovery_enabled=True)

    report = run_worker_cycle(settings=settings, factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert report.planner_task_status == "COMPLETE"
    assert report.reason_codes == ("PLAN_ONLY_CHAMPION_INPUT_CONFLICT_AFTER_PUBLICATION",)
    assert workflow.run_count == 0 and report.plan_only_evaluated == 0
    assert repository.runtime_state.outcome == "SUCCESS"
    assert repository.runtime_state.signal_session == NOW.date() - timedelta(days=1)
    assert all(client.closed for client in massive)
    # Idle cycles keep the warning visible instead of flapping to healthy.
    idle = run_worker_cycle(settings=settings, factory=factory, now=NOW + timedelta(minutes=1))
    assert idle.status == WorkerCycleStatus.IDLE and idle.planner_task_status == "COMPLETE"
    assert idle.reason_codes == (
        "SIGNAL_SESSION_ALREADY_PROCESSED", "PLAN_ONLY_CHAMPION_INPUT_CONFLICT_AFTER_PUBLICATION",
    )
    # A cold restart re-derives the same degraded state from durable evidence only.
    restarted, *_ = _factory(repository=repository, workflow=workflow)
    cold = run_worker_cycle(settings=settings, factory=restarted, now=NOW + timedelta(minutes=2))
    assert cold.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert cold.reason_codes == ("PLAN_ONLY_CHAMPION_INPUT_CONFLICT_AFTER_PUBLICATION",)
    assert workflow.run_count == 0


@pytest.mark.parametrize("discovery", [False, True])
def test_ps_073_verified_output_is_never_recomputed_after_a_post_publication_failure(
    discovery: bool,
) -> None:
    """Any failure after Champion output is durable (here the SUCCESS state write)
    records FAILURE; the next cycle must find the verified output and not recompute."""

    class FlakyStateRepository(_PublishedRepository):
        fail_success_write = True

        def persist_plan_only_runtime_state(self, *, state: PlanOnlyRuntimeState) -> None:
            if state.outcome == "SUCCESS" and self.fail_success_write:
                self.fail_success_write = False
                raise RuntimeError("state write unavailable")
            super().persist_plan_only_runtime_state(state=state)

        def resolve_paper_research_universe(self, **values: object):
            if discovery:
                return super().resolve_paper_research_universe(**values)
            return FakeRepository.resolve_paper_research_universe(self, **values)

    repository = FlakyStateRepository("INCOMPLETE")
    workflow = _PopulationWorkflow() if discovery else FakeWorkflow()
    factory, _, _, _, _ = _factory(repository=repository, workflow=workflow)
    settings = replace(_settings(), universe_discovery_enabled=discovery)

    failed = run_worker_cycle(settings=settings, factory=factory, now=NOW)
    assert failed.status == WorkerCycleStatus.FAILED_CLOSED
    assert repository.runtime_state.outcome == "FAILURE" and workflow.run_count == 1
    # Provider bars are revised now: a recompute would quarantine. It must not run.
    workflow.fail = True
    retried = run_worker_cycle(
        settings=settings, factory=factory, now=NOW + timedelta(minutes=15),
    )
    assert retried.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert retried.planner_task_status == "COMPLETE" and retried.reason_codes == ()
    assert workflow.run_count == 1
    assert repository.runtime_state.outcome == "SUCCESS"


def test_ps_073_failed_post_publication_step_is_retried_alone_and_bounded(monkeypatch) -> None:
    """An unexpected exception in a post-publication step (study enrollment) used to
    escape and record FAILURE. It is now degraded: the session is processed for
    Champion, only that step is retried on the 15-minute cadence, at most 4 times."""
    from swing_trading_assistant import plan_only_runtime

    class _Study:
        failures = 2
        enrolled = 0

        def __init__(self, factory: object) -> None:
            pass

        def calendar_received(self, **values: object) -> None:
            return None

        def enroll_published_session(self, **values: object) -> int:
            if _Study.failures:
                _Study.failures -= 1
                raise TypeError("unexpected study defect")
            _Study.enrolled += 1
            return 1

        def record_failure(self, **values: object) -> None:
            raise AssertionError("unexpected defects are not study evidence failures")

        def close(self) -> None:
            return None

    monkeypatch.setattr(plan_only_runtime, "CancellationStudyPlanner", _Study)
    monkeypatch.setattr(plan_only_runtime, "build_session_factory", lambda settings: None)
    repository = _PublishedRepository("INCOMPLETE")
    workflow = _PopulationWorkflow()
    factory, _, _, _, _ = _factory(repository=repository, workflow=workflow)
    settings = replace(_settings(), universe_discovery_enabled=True,
                       cancellation_study_enabled=True)

    first = run_worker_cycle(settings=settings, factory=factory, now=NOW)
    assert first.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert first.reason_codes == ("PLAN_ONLY_POST_PUBLICATION_STEP_FAILED",)
    assert repository.runtime_state.outcome == "SUCCESS" and workflow.run_count == 1
    assert repository.runtime_state.retry_after == NOW + timedelta(minutes=15)
    deferred = run_worker_cycle(settings=settings, factory=factory,
                                now=NOW + timedelta(minutes=5))
    assert deferred.status == WorkerCycleStatus.IDLE
    assert deferred.reason_codes[-1] == "PLAN_ONLY_POST_PUBLICATION_STEP_FAILED"
    second = run_worker_cycle(settings=settings, factory=factory,
                              now=NOW + timedelta(minutes=15))
    assert second.reason_codes == (
        "SIGNAL_SESSION_ALREADY_PROCESSED", "PLAN_ONLY_POST_PUBLICATION_STEP_FAILED",
    )
    recovered = run_worker_cycle(settings=settings, factory=factory,
                                 now=NOW + timedelta(minutes=30))
    assert recovered.reason_codes == ("SIGNAL_SESSION_ALREADY_PROCESSED",)
    assert _Study.enrolled >= 1 and workflow.run_count == 1
    assert repository.runtime_state.retry_after == NOW + timedelta(minutes=30, hours=4)

    cadence = ProcessLocalPlanOnlyCadence()
    assert [cadence.reserve_post_publication_retry(NOW.date(), release=BASELINE_RELEASE)
            for _ in range(5)] == [True, True, True, True, False]
    assert cadence.reserve_post_publication_retry(
        NOW.date() + timedelta(days=1), release=BASELINE_RELEASE,
    )


class _FlakyShadow(FakeShadowCloseCoordinator):
    """Fails the first ``failures`` attempts (live or published-cut), then completes."""

    def __init__(self, failures: int, error: Exception | None = None) -> None:
        super().__init__()
        self.failures = failures
        self.error = error or RuntimeError("transient Shadow failure")

    def run(self, **values: object) -> ShadowClosePlanResult:
        self.calls.append(values)
        if self.failures:
            self.failures -= 1
            raise self.error
        return ShadowClosePlanResult(status="COMPLETE")


def _shadow_factory(shadow: FakeShadowCloseCoordinator, status: str = "INCOMPLETE"):  # type: ignore[no-untyped-def]
    repository = _PublishedRepository(status)
    workflow = _PopulationWorkflow()
    factory, *_ = _factory(repository=repository, workflow=workflow, shadow=shadow)
    return factory, repository, workflow, replace(_settings(), universe_discovery_enabled=True)


def test_ps_075_failed_shadow_session_is_retried_from_the_published_cut() -> None:
    """Production 2026-10-02 (after planfix): a Shadow planning failure was logged as
    SHADOW_PLANNING_FAILED_CLOSED and the holdout session was lost without any retry
    or health signal. One bounded Shadow-only retry now recovers it, from the
    published Champion cut, without re-running Champion."""
    shadow = _FlakyShadow(failures=1)
    factory, repository, workflow, settings = _shadow_factory(shadow)

    first = run_worker_cycle(settings=settings, factory=factory, now=NOW)
    assert first.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert first.reason_codes == ("SHADOW_PLANNING_RETRY_PENDING",)
    assert repository.runtime_state.outcome == "SUCCESS"
    assert repository.runtime_state.retry_after == NOW + timedelta(minutes=15)
    assert shadow.calls[0]["source"] is not None  # Champion's own provider cut.
    idle = run_worker_cycle(settings=settings, factory=factory, now=NOW + timedelta(minutes=1))
    assert idle.reason_codes == ("SIGNAL_SESSION_ALREADY_PROCESSED",
                                 "SHADOW_PLANNING_RETRY_PENDING")
    retried = run_worker_cycle(settings=settings, factory=factory,
                               now=NOW + timedelta(minutes=15))
    assert retried.status == WorkerCycleStatus.IDLE
    assert retried.reason_codes == ("SIGNAL_SESSION_ALREADY_PROCESSED",)
    assert len(shadow.calls) == 2 and shadow.calls[1]["source"] is None
    assert shadow.calls[1]["symbols"] == _PRODUCTION_SYMBOLS
    assert shadow.calls[1]["history_sessions"] == shadow.calls[0]["history_sessions"]
    assert workflow.run_count == 1
    # Completed: no further Shadow work for the session, normal 4-hour probe.
    assert repository.runtime_state.retry_after == NOW + timedelta(minutes=15, hours=4)
    later = run_worker_cycle(settings=settings, factory=factory,
                             now=NOW + timedelta(minutes=15, hours=4))
    assert later.reason_codes == ("SIGNAL_SESSION_ALREADY_PROCESSED",) and len(shadow.calls) == 2


def test_ps_075_repeated_shadow_failure_is_degraded_bounded_and_closed() -> None:
    shadow = _FlakyShadow(failures=99)
    factory, repository, workflow, settings = _shadow_factory(shadow)
    codes = [
        run_worker_cycle(settings=settings, factory=factory,
                         now=NOW + timedelta(minutes=15 * index)).reason_codes[-1]
        for index in range(5)
    ]
    assert codes == [
        "SHADOW_PLANNING_RETRY_PENDING",  # attempt 1: one failure is not yet a warning
        "SHADOW_PLANNING_FAILED_CLOSED",  # attempt 2: repeated failure, degraded
        "SHADOW_PLANNING_FAILED_CLOSED",  # attempt 3: closed for the session
        "SHADOW_PLANNING_FAILED_CLOSED",
        "SHADOW_PLANNING_FAILED_CLOSED",
    ]
    assert len(shadow.calls) == 3 and workflow.run_count == 1
    assert repository.runtime_state.outcome == "SUCCESS"
    # Closed: back on the normal probe cadence, still visibly degraded.
    assert repository.runtime_state.retry_after == NOW + timedelta(minutes=30, hours=4)


def test_ps_075_shadow_retry_stops_when_the_activation_session_opens() -> None:
    shadow = _FlakyShadow(failures=1)
    factory, repository, workflow, settings = _shadow_factory(shadow)
    run_worker_cycle(settings=settings, factory=factory, now=NOW)
    activation_open = shadow.calls[0]["activation_sessions"][0].open_at
    late = run_worker_cycle(settings=settings, factory=factory, now=activation_open)
    assert late.reason_codes[-1] == "SHADOW_PLANNING_FAILED_CLOSED"
    assert len(shadow.calls) == 1 and workflow.run_count == 1


@pytest.mark.parametrize("cause", ["revised_inputs", "cut_unavailable", "unsupported"])
def test_ps_075_inconsistent_shadow_inputs_close_the_session_without_planning(cause: str) -> None:
    """Never build Shadow plans on data that differs from the Champion cut."""
    from swing_trading_assistant.strategy.shadow_qualification import ShadowEvidenceError

    if cause == "cut_unavailable":
        shadow: FakeShadowCloseCoordinator = _FlakyShadow(
            failures=99, error=ShadowEvidenceError("Exact 252-bar Shadow source revisions"),
        )
        status = "VERIFIED"
    elif cause == "unsupported":
        class _LiveOnly:
            def __init__(self) -> None:
                self.calls: list[dict[str, object]] = []

            def run(self, **values: object) -> ShadowClosePlanResult:
                self.calls.append(values)
                return ShadowClosePlanResult(status="COMPLETE")

        shadow = _LiveOnly()  # type: ignore[assignment]
        status = "VERIFIED"
    else:
        shadow = FakeShadowCloseCoordinator()
        status = "PUBLISHED_WITH_LATER_INPUT_CONFLICT"
    factory, repository, workflow, settings = _shadow_factory(shadow, status)

    report = run_worker_cycle(settings=settings, factory=factory, now=NOW)

    assert report.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert report.reason_codes[-1] == "SHADOW_PLANNING_FAILED_CLOSED"
    assert workflow.run_count == 0
    assert len(shadow.calls) == (1 if cause == "cut_unavailable" else 0)
    again = run_worker_cycle(settings=settings, factory=factory,
                             now=NOW + timedelta(minutes=15))
    assert again.reason_codes[-1] == "SHADOW_PLANNING_FAILED_CLOSED"
    assert len(shadow.calls) == (1 if cause == "cut_unavailable" else 0)


class _DurableShadowRepository(_PublishedRepository):
    """Append-only Shadow planning progress, shared across planner restarts."""

    def __init__(self, status: str = "INCOMPLETE") -> None:
        super().__init__(status)
        self.events: list[tuple[date, str, int, str | None]] = []
        self.fail_writes = False

    def shadow_planning_progress(self, *, signal_session: date) -> tuple[int, str | None]:
        mine = [event for event in self.events if event[0] == signal_session]
        kinds = {event[1] for event in mine}
        return (
            len({event[2] for event in mine if event[1] == "STARTED"}),
            "COMPLETE" if "COMPLETED" in kinds else "FAILED_CLOSED" if "CLOSED" in kinds
            else None,
        )

    def record_shadow_planning_event(self, *, signal_session: date, event: str, attempt: int,
                                     reason: str | None, occurred_at: datetime) -> None:
        if self.fail_writes:
            raise RuntimeError("audit write unavailable")
        self.events.append((signal_session, event, attempt, reason))


def test_ps_075_shadow_attempt_bound_survives_planner_restarts() -> None:
    """A restart used to reset the process-local attempt count, so a crash-looping
    or redeployed planner could retry one Shadow session without bound."""
    repository = _DurableShadowRepository()
    shadow = _FlakyShadow(failures=99)
    workflow = _PopulationWorkflow()
    settings = replace(_settings(), universe_discovery_enabled=True)

    def restarted():  # type: ignore[no-untyped-def]
        factory, *_ = _factory(repository=repository, workflow=workflow, shadow=shadow)
        return factory

    run_worker_cycle(settings=settings, factory=restarted(), now=NOW)
    run_worker_cycle(settings=settings, factory=restarted(), now=NOW + timedelta(minutes=15))
    assert len(shadow.calls) == 2
    assert [event[1:3] for event in repository.events] == [("STARTED", 1), ("STARTED", 2)]
    third = run_worker_cycle(settings=settings, factory=restarted(),
                             now=NOW + timedelta(minutes=30))
    assert third.reason_codes[-1] == "SHADOW_PLANNING_FAILED_CLOSED"
    assert len(shadow.calls) == 3
    assert repository.events[-1][1:] == ("CLOSED", 3, "RETRY_LIMIT")
    closed = run_worker_cycle(settings=settings, factory=restarted(),
                              now=NOW + timedelta(minutes=45))
    assert closed.reason_codes[-1] == "SHADOW_PLANNING_FAILED_CLOSED"
    assert len(shadow.calls) == 3 and workflow.run_count == 1


def test_ps_075_durable_completion_and_unwritable_progress() -> None:
    repository = _DurableShadowRepository()
    shadow = _FlakyShadow(failures=0)
    settings = replace(_settings(), universe_discovery_enabled=True)
    factory, *_ = _factory(repository=repository, workflow=_PopulationWorkflow(), shadow=shadow)
    assert run_worker_cycle(settings=settings, factory=factory, now=NOW).reason_codes == ()
    assert [event[1] for event in repository.events] == ["STARTED", "COMPLETED"]
    # Restart: the completed session is not re-attempted or counted again.
    restarted, *_ = _factory(repository=repository, workflow=_PopulationWorkflow(), shadow=shadow)
    run_worker_cycle(settings=settings, factory=restarted, now=NOW + timedelta(minutes=1))
    assert len(shadow.calls) == 1

    # An attempt that cannot be reserved durably is never run.
    blocked = _DurableShadowRepository()
    blocked.fail_writes = True
    other = _FlakyShadow(failures=0)
    factory, *_ = _factory(repository=blocked, workflow=_PopulationWorkflow(), shadow=other)
    report = run_worker_cycle(settings=settings, factory=factory, now=NOW)
    assert report.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert report.reason_codes[-1] == "SHADOW_PLANNING_FAILED_CLOSED"
    assert other.calls == [] and blocked.runtime_state.outcome == "SUCCESS"


@pytest.mark.parametrize("failure", ["unexpected", "failure_record"])
def test_ps_077_study_calendar_failure_fails_closed_for_the_study_only(
    monkeypatch, failure: str,
) -> None:
    """An unexpected exception while freezing the cancellation-study calendar (or
    while recording its failure) escaped _calendar_windows and kept the planner
    FAILED every cycle. It now fails closed for the study only: Champion
    publishes, the step is retried on the bounded 15-minute cadence, degraded."""
    from swing_trading_assistant import plan_only_runtime

    class _Study:
        calendar_failures = 2
        frozen = 0

        def __init__(self, factory: object) -> None:
            pass

        def calendar_received(self, **values: object) -> None:
            if _Study.calendar_failures:
                _Study.calendar_failures -= 1
                if failure == "unexpected":
                    raise TypeError("unexpected study defect")
                raise ValueError("study calendar rejected")
            _Study.frozen += 1

        def enroll_published_session(self, **values: object) -> int:
            return 0

        def record_failure(self, **values: object) -> None:
            if failure == "failure_record":
                raise OSError("study failure record unavailable")
            raise AssertionError("unexpected defects are not study evidence failures")

        def close(self) -> None:
            return None

    monkeypatch.setattr(plan_only_runtime, "CancellationStudyPlanner", _Study)
    monkeypatch.setattr(plan_only_runtime, "build_session_factory", lambda settings: None)
    repository = _PublishedRepository("INCOMPLETE")
    workflow = _PopulationWorkflow()
    factory, _, _, _, _ = _factory(repository=repository, workflow=workflow)
    settings = replace(_settings(), universe_discovery_enabled=True,
                       cancellation_study_enabled=True)

    first = run_worker_cycle(settings=settings, factory=factory, now=NOW)
    assert first.status == WorkerCycleStatus.PLAN_ONLY_COMPLETE
    assert first.planner_task_status == "COMPLETE"
    assert first.reason_codes == ("PLAN_ONLY_POST_PUBLICATION_STEP_FAILED",)
    assert workflow.run_count == 1 and repository.runtime_state.outcome == "SUCCESS"
    assert repository.runtime_state.retry_after == NOW + timedelta(minutes=15)
    second = run_worker_cycle(settings=settings, factory=factory,
                              now=NOW + timedelta(minutes=15))
    assert second.reason_codes[-1] == "PLAN_ONLY_POST_PUBLICATION_STEP_FAILED"
    recovered = run_worker_cycle(settings=settings, factory=factory,
                                 now=NOW + timedelta(minutes=30))
    assert recovered.reason_codes == ("SIGNAL_SESSION_ALREADY_PROCESSED",)
    assert _Study.frozen == 1 and workflow.run_count == 1
