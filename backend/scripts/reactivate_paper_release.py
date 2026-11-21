"""Owner re-activation of the frozen Paper release (W-28), operator-only.

The scheduler never runs this. It calls
``PostgresPaperStrategyGovernor.reactivate_frozen_release`` once:

    python -m scripts.reactivate_paper_release \\
        --approval-reference owner-2026-12-10-reactivate \\
        --expected-version research-conditional-hold-v1 \\
        --expected-parameter-hash <64 hex> [--execute]

Without ``--execute`` it is a preflight: every precondition is checked, nothing
is written, the result is printed as JSON and the exit code is 0 only when the
result is READY. ``--execute`` appends the re-activation row and its audit
event; it refuses to run from a ``.claude/worktrees/`` checkout or unless
``Settings.is_production`` holds, like the other journal-writing operator tools.
With ``--execute`` the exit code is 0 for COMPLETE, or IDLE when this freeze
was already re-activated; every refusal or deferral exits 1.
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import ConfigurationError, Settings
from swing_trading_assistant.strategy.promotion import (
    PostgresPaperStrategyGovernor,
    StrategyActivationCycleResult,
)

TOOL_CONFIGURATION = "REACTIVATION_TOOL_CONFIGURATION_INVALID"
TOOL_WORKTREE = "REACTIVATION_TOOL_REFUSED_IN_WORKTREE"
TOOL_NOT_PRODUCTION = "REACTIVATION_TOOL_REQUIRES_PRODUCTION"
TOOL_INVALID_REQUEST = "REACTIVATION_TOOL_INVALID_REQUEST"


def _in_worktree(path: Path) -> bool:
    parts = path.resolve().parts
    return any(
        parts[index] == ".claude" and parts[index + 1] == "worktrees"
        for index in range(len(parts) - 1)
    )


def environment_refusal(
    *, settings: Settings, cwd: Path, script: Path, execute: bool
) -> str | None:
    """A preflight may run anywhere; a write only from production, never a worktree."""
    if not execute:
        return None
    if _in_worktree(cwd) or _in_worktree(script):
        return TOOL_WORKTREE
    if not settings.is_production:
        return TOOL_NOT_PRODUCTION
    return None


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="python -m scripts.reactivate_paper_release",
        description=(__doc__ or "").splitlines()[0],
    )
    root.add_argument("--approval-reference", required=True)
    root.add_argument("--expected-version", required=True)
    root.add_argument("--expected-parameter-hash", required=True)
    root.add_argument(
        "--execute", action="store_true",
        help="append the re-activation; without it nothing is written",
    )
    return root


def _emit(report: Mapping[str, Any], *, ok: bool) -> int:
    print(json.dumps(report, indent=1, sort_keys=True, default=str))
    return 0 if ok else 1


def _succeeded(result: StrategyActivationCycleResult, *, execute: bool) -> bool:
    if not execute:
        return result.status == "READY"
    return result.status in {"COMPLETE", "IDLE"}


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    script: Path | None = None,
    factory: sessionmaker[Session] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> int:
    args = parser().parse_args(argv)
    base = {"execute": bool(args.execute), "stored": False}
    try:
        settings = Settings.from_env(os.environ if env is None else env)
    except ConfigurationError as error:
        return _emit({**base, "status": "REFUSED", "reason_codes": [TOOL_CONFIGURATION],
                      "message": str(error)}, ok=False)
    refusal = environment_refusal(
        settings=settings,
        cwd=Path.cwd() if cwd is None else cwd,
        script=Path(__file__) if script is None else script,
        execute=args.execute,
    )
    if refusal is not None:
        return _emit({**base, "status": "REFUSED", "reason_codes": [refusal]}, ok=False)
    engine = None
    try:
        if factory is None:
            engine = create_engine(settings.database_url, pool_pre_ping=True)
            factory = sessionmaker(engine)
        governor = PostgresPaperStrategyGovernor(factory)
        try:
            result = governor.reactivate_frozen_release(
                now=(clock or (lambda: datetime.now(UTC)))(),
                approval_reference=args.approval_reference,
                expected_version=args.expected_version,
                expected_parameter_hash=args.expected_parameter_hash,
                execute=args.execute,
            )
        except ValueError as error:
            return _emit({**base, "status": "REFUSED", "reason_codes": [TOOL_INVALID_REQUEST],
                          "message": str(error)}, ok=False)
        report = {
            **base, **asdict(result),
            "stored": bool(args.execute) and result.status == "COMPLETE",
        }
        return _emit(report, ok=_succeeded(result, execute=args.execute))
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
