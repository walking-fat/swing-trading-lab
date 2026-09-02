"""Run one default read-only Champion PLAN_ONLY worker cycle."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime

from swing_trading_assistant.config import Settings
from swing_trading_assistant.plan_only_runtime import DefaultWorkerRuntimeFactory
from swing_trading_assistant.worker import WorkerCycleStatus, run_worker_cycle


def main() -> None:
    report = run_worker_cycle(
        settings=Settings.from_env(),
        factory=DefaultWorkerRuntimeFactory(),
        now=datetime.now(UTC),
    )
    print(json.dumps(asdict(report), indent=2, sort_keys=True))
    if report.status == WorkerCycleStatus.FAILED_CLOSED:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
