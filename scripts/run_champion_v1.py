"""Run one default read-only Champion PLAN_ONLY worker cycle."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime

from swing_trading_assistant.config import Settings
from swing_trading_assistant.plan_only_runtime import DefaultWorkerRuntimeFactory
from swing_trading_assistant.worker import WorkerCycleStatus, run_worker_cycle


def main() -> None:
    settings = _plan_only_settings(Settings.from_env())
    report = run_worker_cycle(
        settings=settings,
        factory=DefaultWorkerRuntimeFactory(),
        now=datetime.now(UTC),
    )
    print(json.dumps(asdict(report), indent=2, sort_keys=True))
    if report.status == WorkerCycleStatus.FAILED_CLOSED:
        raise SystemExit(1)


def _plan_only_settings(settings: Settings) -> Settings:
    """Remove every execution authority from the one-shot planning command.

    This remains safe even if an operator accidentally combines ``make plan``
    with the cloud worker override, where Paper submission is enabled for the
    long-running worker service.
    """
    return replace(
        settings,
        universe_discovery_enabled=False,
        paper_order_submission_enabled=False,
        live_execution_enabled=False,
    )


if __name__ == "__main__":
    main()
