"""Independent deterministic strategy-trial service."""

from __future__ import annotations

from swing_trading_assistant.config import Settings
from swing_trading_assistant.strategy.trials import build_trial_runtime, run_trial_loop


def main() -> None:
    settings = Settings.from_env()
    run_trial_loop(settings=settings, repository=build_trial_runtime(settings))


if __name__ == "__main__":
    main()
