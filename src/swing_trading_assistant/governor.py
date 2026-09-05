"""Independent deterministic Paper strategy trial and activation service."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Protocol

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.strategy.promotion import (
    PaperStrategyGovernor,
    PostgresPaperStrategyGovernor,
    StrategyActivationCycleResult,
    run_strategy_activation_cycle,
)
from swing_trading_assistant.strategy.shadow_runtime import ShadowGovernanceCycleResult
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
    shadow: ShadowGovernanceCycleResult
    activation: StrategyActivationCycleResult


class ShadowGovernanceCycleSource(Protocol):
    def run(self, *, now: datetime) -> ShadowGovernanceCycleResult: ...


def run_governor_cycle(
    *,
    settings: Settings,
    trial_repository: TrialRepository,
    strategy_governor: PaperStrategyGovernor,
    shadow_governance: ShadowGovernanceCycleSource | None = None,
    now: datetime,
) -> GovernorCycleResult:
    trial = run_trial_batch(settings=settings, repository=trial_repository, now=now)
    shadow = (
        ShadowGovernanceCycleResult(status="IDLE")
        if shadow_governance is None
        else shadow_governance.run(now=now)
    )
    activation = run_strategy_activation_cycle(
        settings=settings, governor=strategy_governor, now=now
    )
    status = (
        "FAILED_CLOSED"
        if "FAILED_CLOSED" in {trial.status, shadow.status, activation.status}
        else "COMPLETE"
        if "COMPLETE" in {trial.status, shadow.status, activation.status}
        else "DEFERRED"
        if activation.status == "DEFERRED"
        else "IDLE"
    )
    return GovernorCycleResult(
        status=status,
        trial=trial,
        shadow=shadow,
        activation=activation,
    )


def run_governor_loop(
    *,
    settings: Settings,
    trial_repository: TrialRepository,
    strategy_governor: PaperStrategyGovernor,
    shadow_governance: ShadowGovernanceCycleSource | None = None,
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
            shadow_governance=shadow_governance,
            now=clock(),
        )
        emit(json.dumps(asdict(result), sort_keys=True))
        completed += 1
        if max_cycles is None or completed < max_cycles:
            sleep(float(settings.strategy_trial_poll_seconds))


def main() -> None:
    from swing_trading_assistant.strategy.shadow_repository import (
        PostgresShadowChallengerRepository,
    )
    from swing_trading_assistant.strategy.shadow_runtime import ShadowGovernanceRunner

    settings = Settings.from_env()
    factory = build_session_factory(settings)
    shadow_repository = PostgresShadowChallengerRepository(factory)
    run_governor_loop(
        settings=settings,
        trial_repository=build_trial_runtime(settings),
        strategy_governor=PostgresPaperStrategyGovernor(
            factory,
            shadow_repository=shadow_repository,
        ),
        shadow_governance=ShadowGovernanceRunner(shadow_repository),
    )


if __name__ == "__main__":
    main()
