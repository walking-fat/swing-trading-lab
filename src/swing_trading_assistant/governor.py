"""Independent deterministic Paper strategy trial and activation service."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.strategy.promotion import (
    PaperStrategyGovernor,
    PostgresPaperStrategyGovernor,
    StrategyActivationCycleResult,
    run_strategy_activation_cycle,
)
from swing_trading_assistant.strategy.trials import (
    TrialCycleResult,
    TrialRepository,
    build_trial_runtime,
    run_trial_batch,
)


@dataclass(frozen=True, slots=True)
class GovernorCycleResult:
    status: str
    trial: TrialCycleResult
    activation: StrategyActivationCycleResult


def run_governor_cycle(
    *,
    settings: Settings,
    trial_repository: TrialRepository,
    strategy_governor: PaperStrategyGovernor,
    now: datetime,
) -> GovernorCycleResult:
    trial = run_trial_batch(settings=settings, repository=trial_repository, now=now)
    activation = run_strategy_activation_cycle(
        settings=settings, governor=strategy_governor, now=now
    )
    status = (
        "FAILED_CLOSED"
        if "FAILED_CLOSED" in {trial.status, activation.status}
        else "COMPLETE"
        if "COMPLETE" in {trial.status, activation.status}
        else "DEFERRED"
        if activation.status == "DEFERRED"
        else "IDLE"
    )
    return GovernorCycleResult(status=status, trial=trial, activation=activation)


def run_governor_loop(
    *,
    settings: Settings,
    trial_repository: TrialRepository,
    strategy_governor: PaperStrategyGovernor,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    emit: Callable[[str], None] = print,
    max_cycles: int | None = None,
) -> None:
    completed = 0
    while max_cycles is None or completed < max_cycles:
        result = run_governor_cycle(
            settings=settings,
            trial_repository=trial_repository,
            strategy_governor=strategy_governor,
            now=clock(),
        )
        emit(json.dumps(asdict(result), sort_keys=True))
        completed += 1
        if max_cycles is None or completed < max_cycles:
            sleep(float(settings.strategy_trial_poll_seconds))


def main() -> None:
    settings = Settings.from_env()
    run_governor_loop(
        settings=settings,
        trial_repository=build_trial_runtime(settings),
        strategy_governor=PostgresPaperStrategyGovernor(
            build_session_factory(settings)
        ),
    )


if __name__ == "__main__":
    main()
