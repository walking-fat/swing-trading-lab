#!/usr/bin/env python3
"""Post-deploy acceptance: require continuous healthy healthcheck samples for N minutes.

Usage: accept_window.py [--minutes 5] [--interval 60] [--max-gap 150]
Exit 0 when every sample in the window is healthy, samples arrive at least every
--max-gap seconds and there are >= minutes-1 of them; exit 1 otherwise (fails fast on the
first unhealthy sample). Prints a JSON summary including any protection/reconciliation
fields found in the last payload. Read-only.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402
from _common import HEALTH_UNIT, health_status  # noqa: E402

KEYWORDS = ("protect", "reconcil")


def fetch_samples(since_epoch: int) -> list[tuple[float, dict]]:
    # --all: journalctl -o json encodes fields > 4096 bytes as null without it, and the
    # health payload is 7-19 KB, so every sample would silently be dropped.
    raw = _common.ssh(f"sudo journalctl -u {HEALTH_UNIT} --since @{since_epoch} "
                      "--no-pager -o json --all --output-fields=MESSAGE")
    samples = []
    for line in raw.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = entry.get("MESSAGE")
        if not isinstance(message, str):
            continue
        payload = _common.parse_health_line(message)
        if payload is not None:
            samples.append((int(entry["__REALTIME_TIMESTAMP"]) / 1e6, payload))
    return samples


def find_keys(value: Any, path: str = "") -> dict[str, Any]:
    """Collect scalar/list fields whose key mentions protection or reconciliation."""
    found: dict[str, Any] = {}
    if isinstance(value, dict):
        for key, child in value.items():
            here = f"{path}.{key}" if path else str(key)
            if any(k in str(key).lower() for k in KEYWORDS) and not isinstance(child, dict):
                found[here] = child
            else:
                found.update(find_keys(child, here))
    return found


def evaluate(samples: list[tuple[float, dict]], start: float, end: float,
             minutes: float, max_gap: float) -> dict:
    times = [t for t, _ in samples]
    unhealthy = [{"at": t, "status": health_status(p),
                  "failed": (p.get("health") or {}).get("failed")}
                 for t, p in samples if health_status(p) != "healthy"]
    points = [start] + times + [end]
    gap = max((b - a for a, b in zip(points, points[1:])), default=end - start)
    needed = max(1, int(minutes) - 1)
    reasons = []
    if unhealthy:
        reasons.append("unhealthy sample")
    if len(samples) < needed:
        reasons.append(f"only {len(samples)} samples (< {needed})")
    if gap > max_gap:
        reasons.append(f"sample gap {gap:.0f}s > {max_gap:.0f}s")
    last = samples[-1][1] if samples else {}
    return {"accepted": not reasons, "reasons": reasons, "samples": len(samples),
            "max_gap_seconds": round(gap, 1), "unhealthy": unhealthy[:5],
            "last_status": health_status(last) if last else None,
            "last_warnings": (last.get("health") or {}).get("warnings") if last else None,
            "protection_reconciliation": find_keys(last)}


def run(minutes: float, interval: float, max_gap: float,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep) -> dict:
    start = clock()
    end = start + minutes * 60
    samples: list[tuple[float, dict]] = []
    while True:
        now = clock()
        samples = [s for s in fetch_samples(int(start)) if s[0] >= start]
        if any(health_status(p) != "healthy" for _, p in samples) or now >= end:
            break
        sleep(min(interval, max(0.0, end - now)))
    return evaluate(samples, start, min(clock(), end), minutes, max_gap)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--minutes", type=float, default=5)
    parser.add_argument("--interval", type=float, default=60)
    parser.add_argument("--max-gap", type=float, default=150)
    args = parser.parse_args(argv)
    result = run(args.minutes, args.interval, args.max_gap)
    print(json.dumps(result, indent=2, default=str))
    return 0 if result["accepted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
