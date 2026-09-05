from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from swing_trading_assistant.config import Settings
from swing_trading_assistant.strategy.backtest import ChallengerTrial
from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS, DailyBar
from swing_trading_assistant.strategy.trials import (
    MAXIMUM_TRIALS_PER_GOVERNOR_CYCLE,
    TrialInput,
    run_trial_batch,
    run_trial_cycle,
    run_trial_loop,
)

NOW = datetime(2026, 9, 4, 8, tzinfo=UTC)


def _settings(*, enabled: bool = True) -> Settings:
    return Settings.from_env({"STRATEGY_TRIAL_ENABLED": "true" if enabled else "false"})


def _bars() -> tuple[DailyBar, ...]:
    first = date(2025, 9, 4)
    return tuple(
        DailyBar(
            session=first + timedelta(days=index),
            open=Decimal("99.8") + Decimal(index) / Decimal(10),
            high=Decimal("100.6") + Decimal(index) / Decimal(10),
            low=Decimal("99.4") + Decimal(index) / Decimal(10),
            close=Decimal("100") + Decimal(index) / Decimal(10),
            volume=Decimal("1000000"),
        )
        for index in range(252)
    )


def _source() -> TrialInput:
    bars = _bars()
    return TrialInput(
        hypothesis_id=uuid.uuid4(),
        hypothesis_hash="a" * 64,
        base_strategy_id="champion_trend_pullback",
        base_strategy_version="1.1.0",
        base_parameter_hash="b" * 64,
        base_parameters=DEFAULT_PARAMETERS,
        challenger_parameters=DEFAULT_PARAMETERS.from_mapping(
            {**DEFAULT_PARAMETERS.as_json_value(), "pullback_depth_max": "0.12"}
        ),
        bars_by_symbol={"SPY": bars, "QQQ": bars, "XLK": bars, "TEST": bars},
        source_set_hash="c" * 64,
    )


class _Repository:
    def __init__(
        self,
        source: TrialInput | None,
        *,
        created: bool = True,
        failure: Exception | None = None,
    ) -> None:
        self.source = source
        self.created = created
        self.failure = failure
        self.persisted: ChallengerTrial | None = None

    def next_input(self, *, evaluator_version: str) -> TrialInput | None:
        assert evaluator_version
        if self.failure is not None:
            raise self.failure
        return self.source

    def persist(self, *, source: TrialInput, trial: ChallengerTrial, created_at: datetime) -> bool:
        assert source == self.source
        assert created_at == NOW
        self.persisted = trial
        return self.created


class _QueueRepository:
    def __init__(self, sources: list[TrialInput]) -> None:
        self.sources = sources
        self.persisted: list[TrialInput] = []

    def next_input(self, *, evaluator_version: str) -> TrialInput | None:
        assert evaluator_version
        return self.sources[0] if self.sources else None

    def persist(
        self, *, source: TrialInput, trial: ChallengerTrial, created_at: datetime
    ) -> bool:
        assert created_at == NOW
        assert trial.evaluator_version
        assert source is self.sources.pop(0)
        self.persisted.append(source)
        return True


def test_trial_cycle_replays_and_persists_fail_closed_verdict() -> None:
    repository = _Repository(_source())

    result = run_trial_cycle(settings=_settings(), repository=repository, now=NOW)

    assert result.status == "COMPLETE"
    assert result.trial_created
    assert not result.promotable
    assert result.reason_codes
    assert repository.persisted is not None
    assert repository.persisted.base_parameter_hash == "b" * 64


def test_trial_record_identity_binds_identical_replay_to_each_hypothesis() -> None:
    first_source = _source()
    second_source = replace(
        first_source,
        hypothesis_id=uuid.uuid4(),
        hypothesis_hash="d" * 64,
    )

    first = run_trial_cycle(settings=_settings(), repository=_Repository(first_source), now=NOW)
    second = run_trial_cycle(settings=_settings(), repository=_Repository(second_source), now=NOW)

    assert first.trial_hash is not None
    assert second.trial_hash is not None
    assert first.trial_hash != second.trial_hash


def test_trial_cycle_waits_without_pending_hypothesis() -> None:
    repository = _Repository(None)
    result = run_trial_cycle(settings=_settings(), repository=repository, now=NOW)

    assert result.status == "IDLE"
    assert result.reason_codes == ("NO_PENDING_STRATEGY_HYPOTHESIS",)
    assert repository.persisted is None


def test_trial_cycle_is_independently_disabled_and_sanitizes_failures() -> None:
    disabled = _Repository(_source())
    result = run_trial_cycle(settings=_settings(enabled=False), repository=disabled, now=NOW)
    assert result.reason_codes == ("STRATEGY_TRIAL_DISABLED",)
    assert disabled.persisted is None

    failed = run_trial_cycle(
        settings=_settings(),
        repository=_Repository(_source(), failure=RuntimeError("secret-value")),
        now=NOW,
    )
    assert failed.status == "FAILED_CLOSED"
    assert failed.reason_codes == ("STRATEGY_TRIAL_RUNTIMEERROR",)


def test_trial_loop_emits_bounded_heartbeat() -> None:
    emitted: list[str] = []
    run_trial_loop(
        settings=_settings(),
        repository=_Repository(None),
        clock=lambda: NOW,
        emit=emitted.append,
        max_cycles=1,
    )

    assert len(emitted) == 1
    assert "NO_PENDING_STRATEGY_HYPOTHESIS" in emitted[0]
    assert "secret" not in emitted[0]


def test_trial_batch_drains_multiple_pending_hypotheses_without_polling_delay() -> None:
    repository = _QueueRepository([_source(), _source(), _source()])

    result = run_trial_batch(
        settings=_settings(), repository=repository, now=NOW
    )

    assert result.status == "COMPLETE"
    assert result.trials_created == 3
    assert result.trial_created
    assert not result.batch_limit_reached
    assert len(repository.persisted) == 3


def test_trial_batch_stops_at_a_hard_bound_and_reports_remaining_work() -> None:
    repository = _QueueRepository(
        [_source() for _ in range(MAXIMUM_TRIALS_PER_GOVERNOR_CYCLE + 1)]
    )

    result = run_trial_batch(
        settings=_settings(), repository=repository, now=NOW
    )

    assert result.trials_created == MAXIMUM_TRIALS_PER_GOVERNOR_CYCLE
    assert result.batch_limit_reached
    assert len(repository.sources) == 1
