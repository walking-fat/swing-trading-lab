#!/usr/bin/env python3
"""Post-deploy acceptance: require continuous healthy healthcheck samples for N minutes.

Usage: accept_window.py [--minutes 5] [--interval 60] [--max-gap 150]
       accept_window.py --minutes 5 --next-session --sessions-json FILE [--deployed-at WHEN]

Window mode (default): exit 0 when every sample in the window is healthy, samples arrive
at least every --max-gap seconds and there are >= minutes-1 of them; exit 1 otherwise
(fails fast on the first unhealthy sample). Prints a JSON summary including any
protection/reconciliation fields found in the last payload.

Next-session mode (T2 releases): after the window passes, keep sampling at --interval
through the first eligible regular US session following the deploy; when deployed in
session that is the remainder of the current session plus the next full one. Sessions
come from --sessions-json: Alpaca ``GET /v2/calendar`` rows ``{"date", "open", "close"}``
(America/New_York), the rows the planner normalizes in ingestion.daily_bars, captured
read-only on the host. Holidays are the dates absent from the rows and early closes are
the row's close time; nothing is hand-coded here. Outcome and exit code:
  ACCEPTED (0)  window accepted and every session sample healthy or degraded, coverage
                continuous and at least one sample reported session_open=true;
  FAILED   (1)  window rejected, a session sample whose status is neither healthy nor
                degraded (critical), or a worker_cycle_failed page during the session;
  PENDING  (2)  calendar unknown, a session gap > --max-gap, sampling stopped before the
                close, or no sample reported session_open. PENDING is never success.
--deployed-at (UTC ISO 8601 or epoch seconds, default now) anchors both windows to the
deploy, and every poll re-reads the journal from that anchor, so an interrupted run can be
restarted (or evaluated after the close) with the same --deployed-at. Read-only.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, timezone
from datetime import time as dt_time
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402
from _common import HEALTH_JOURNAL_ARGS, HEALTH_UNIT, health_status  # noqa: E402

KEYWORDS = ("protect", "reconcil")
NEW_YORK = ZoneInfo("America/New_York")
WORKER_PAGE_KEY = "worker_cycle_failed"
OK_STATUSES = ("healthy", "degraded")
MAX_IDLE_SLEEP = 3600.0  # while waiting for a session to open
EXIT_CODES = {"ACCEPTED": 0, "FAILED": 1, "PENDING": 2}


def fetch_samples(since_epoch: int) -> list[tuple[float, dict]]:
    raw = _common.ssh(f"sudo journalctl -u {HEALTH_UNIT} --since @{since_epoch} "
                      f"{HEALTH_JOURNAL_ARGS}")
    return _common.health_samples(raw)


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


# ---------------------------------------------------------------------------
# Next-session mode (W-09b). The window functions above are unchanged.

def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def local_clock(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, NEW_YORK).strftime("%H:%M")


def parse_when(text: str) -> float:
    """--deployed-at: epoch seconds or ISO 8601 with a UTC offset (``Z`` accepted)."""
    try:
        return float(text)
    except ValueError:
        pass
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"not a timestamp: {text!r}") from error
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError("--deployed-at needs a timezone offset (use Z)")
    return value.timestamp()


def load_sessions(path: Path) -> list[tuple[str, float, float]]:
    """(session date, open epoch, close epoch), sorted, from Alpaca calendar rows.

    Accepts the bare ``/v2/calendar`` list or an object holding it under ``sessions``
    or ``calendar``. Validates like ingestion.daily_bars.normalize_market_calendar:
    every row needs date/open/close, no duplicate dates, close after open. Raises
    ValueError (or OSError) when the calendar is unusable.
    """
    raw = json.loads(Path(path).read_text())
    rows = raw.get("sessions", raw.get("calendar")) if isinstance(raw, dict) else raw
    if not isinstance(rows, list) or not rows:
        raise ValueError("no calendar rows")
    sessions: list[tuple[str, float, float]] = []
    seen: set[date] = set()
    for row in rows:
        try:
            day = date.fromisoformat(str(row["date"]))
            open_at = datetime.combine(day, dt_time.fromisoformat(str(row["open"])), NEW_YORK)
            close_at = datetime.combine(day, dt_time.fromisoformat(str(row["close"])), NEW_YORK)
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise ValueError(f"invalid calendar row {str(row)[:120]!r}") from error
        if day in seen:
            raise ValueError(f"duplicate session {day.isoformat()}")
        if close_at <= open_at:
            raise ValueError(f"session {day.isoformat()} closes before it opens")
        seen.add(day)
        sessions.append((day.isoformat(), open_at.timestamp(), close_at.timestamp()))
    return sorted(sessions)


def coverage_intervals(sessions: list[tuple[str, float, float]], deployed_at: float) -> list[dict]:
    """Session spans that must be observed for a deploy at ``deployed_at``.

    Deployed outside a session: the next session in the calendar. Deployed in session:
    the remainder of that session plus the following full session. ValueError when the
    calendar does not reach the required full session.
    """
    intervals: list[dict] = []
    for day, open_at, close_at in sessions:
        if close_at <= deployed_at:
            continue
        partial = open_at <= deployed_at < close_at
        intervals.append({"session": day, "from": max(open_at, deployed_at), "to": close_at,
                          "partial": partial})
        if not partial:
            break
    if not intervals or intervals[-1]["partial"]:
        raise ValueError(f"calendar has no full session after {iso(deployed_at)}")
    return intervals


def _health(payload: dict) -> dict:
    health = payload.get("health")
    return health if isinstance(health, dict) else {}


def worker_cycle_failed_page(payload: dict) -> bool:
    """The host paged (or is paging) on repeated WORKER_CYCLE_FAILED cycles (W-09a)."""
    incidents = payload.get("open_incidents")
    if isinstance(incidents, list) and WORKER_PAGE_KEY in incidents:
        return True
    conditions = _health(payload).get("conditions")
    return isinstance(conditions, list) and any(
        isinstance(item, dict) and item.get("key") == WORKER_PAGE_KEY
        and item.get("severity") == "critical" for item in conditions)


def sample_fails(payload: dict) -> bool:
    return health_status(payload) not in OK_STATUSES or worker_cycle_failed_page(payload)


def _within(t: float, intervals: list[dict]) -> bool:
    return any(item["from"] <= t <= item["to"] for item in intervals)


def evaluate_session(samples: list[tuple[float, dict]], intervals: list[dict], now: float,
                     max_gap: float, stopped_early: bool = False,
                     fetch_errors: int = 0) -> dict:
    """Classify session coverage; ``failed`` reasons win over ``pending`` reasons."""
    in_session = [(t, p) for t, p in samples if _within(t, intervals)]
    critical = [{"at": iso(t), "status": health_status(p), "failed": _health(p).get("failed"),
                 "open_incidents": p.get("open_incidents")}
                for t, p in in_session if health_status(p) not in OK_STATUSES]
    pages = [iso(t) for t, p in in_session if worker_cycle_failed_page(p)]
    degraded = [t for t, p in in_session if health_status(p) == "degraded"]
    warnings = sorted({str(w) for t, p in in_session if health_status(p) == "degraded"
                       for w in (_health(p).get("warnings") or [])})
    failed: list[str] = []
    pending: list[str] = []
    if critical:
        failed.append(f"critical sample at {critical[0]['at']} ({critical[0]['status']})")
    if pages:
        failed.append(f"worker_cycle_failed page at {pages[0]}")
    coverage = []
    for item in intervals:
        end = min(item["to"], now)
        times = [t for t, _ in in_session if item["from"] <= t <= item["to"]]
        points = [item["from"]] + [t for t in times if t <= end] + [max(end, item["from"])]
        gap = max(b - a for a, b in zip(points, points[1:]))
        complete = now >= item["to"] and gap <= max_gap
        coverage.append({"session": item["session"], "from": iso(item["from"]),
                         "to": iso(item["to"]), "open_local": local_clock(item["from"]),
                         "close_local": local_clock(item["to"]), "partial": item["partial"],
                         "samples": len(times), "max_gap_seconds": round(gap, 1),
                         "complete": complete})
        if now < item["to"]:
            pending.append(f"session {item['session']} not observed to its close")
        elif gap > max_gap:
            pending.append(f"sample gap {gap:.0f}s > {max_gap:.0f}s in session {item['session']}")
    if not any(_health(p).get("session_open") is True for _, p in in_session):
        pending.append("no sample reported session_open=true")
    if stopped_early:
        pending.append("sampling stopped early")
    outcome = "FAILED" if failed else "PENDING" if pending else "ACCEPTED"
    return {"outcome": outcome, "reasons": failed or pending, "coverage": coverage,
            "samples": len(in_session), "critical": critical[:5],
            "worker_cycle_failed_pages": pages[:5], "degraded_samples": len(degraded),
            "degraded_warnings": warnings, "fetch_errors": fetch_errors,
            "stopped_early": stopped_early}


def _next_start(intervals: list[dict], now: float) -> Optional[float]:
    """Start of the next interval when ``now`` is outside every interval, else None."""
    if _within(now, intervals):
        return None
    starts = [item["from"] for item in intervals if item["from"] > now]
    return min(starts) if starts else None


def run_next_session(minutes: float, interval: float, max_gap: float, sessions_path: Path,
                     deployed_at: Optional[float] = None,
                     clock: Optional[Callable[[], float]] = None,
                     sleep: Optional[Callable[[float], None]] = None,
                     fetch: Callable[[int], list[tuple[float, dict]]] = fetch_samples,
                     log: Any = None) -> dict:
    clock = clock or time.time
    sleep = sleep or time.sleep
    log = log or sys.stderr
    start = clock() if deployed_at is None else deployed_at
    result: dict = {"mode": "next-session", "deployed_at": iso(start),
                    "calendar": {"source": str(sessions_path)}}

    def finish(outcome: str, reasons: list[str], window: Optional[dict], session: Optional[dict],
               last: dict) -> dict:
        result.update({"outcome": outcome, "accepted": outcome == "ACCEPTED",
                       "reasons": reasons, "window": window, "session": session,
                       "last_status": health_status(last) if last else None,
                       "last_warnings": _health(last).get("warnings") if last else None,
                       "protection_reconciliation": find_keys(last)})
        return result

    try:
        intervals = coverage_intervals(load_sessions(sessions_path), start)
    except (OSError, ValueError) as error:
        return finish("PENDING", [f"calendar unknown: {error}"], None, None, {})
    result["calendar"]["sessions"] = [item["session"] for item in intervals]

    # Phase 1: the deploy window, evaluated exactly like window mode.
    window_end = start + minutes * 60
    window_samples: list[tuple[float, dict]] = []
    while True:
        now = clock()
        window_samples = [s for s in fetch(int(start)) if start <= s[0] <= window_end]
        if any(health_status(p) != "healthy" for _, p in window_samples) or now >= window_end:
            break
        sleep(min(interval, max(0.0, window_end - now)))
    window = evaluate(window_samples, start, min(clock(), window_end), minutes, max_gap)
    last = window_samples[-1][1] if window_samples else {}
    if not window["accepted"]:
        return finish("FAILED", [f"window: {r}" for r in window["reasons"]], window, None, last)

    # Phase 2: the session(s). Every poll re-reads the journal from the first interval.
    first_start = intervals[0]["from"]
    last_end = intervals[-1]["to"]
    samples: list[tuple[float, dict]] = []
    stopped = False
    fetch_errors = 0
    try:
        while True:
            now = clock()
            idle_until = _next_start(intervals, now)
            if idle_until is not None and not samples and now < first_start:
                sleep(min(idle_until - now, MAX_IDLE_SLEEP))
                continue
            try:
                samples = [s for s in fetch(int(first_start)) if s[0] >= first_start]
            except RuntimeError as error:  # transient ssh/journal failure; the journal catches up
                fetch_errors += 1
                print(f"fetch failed ({fetch_errors}): {error}", file=log)
            if any(sample_fails(p) for t, p in samples if _within(t, intervals)) or now >= last_end:
                break
            if idle_until is not None:
                sleep(min(idle_until - now, MAX_IDLE_SLEEP))
            else:
                sleep(min(interval, max(0.0, last_end - now)))
    except KeyboardInterrupt:
        stopped = True
    session = evaluate_session(samples, intervals, clock(), max_gap, stopped_early=stopped,
                               fetch_errors=fetch_errors)
    if samples:
        last = samples[-1][1]
    return finish(session["outcome"], session["reasons"], window, session, last)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--minutes", type=float, default=5)
    parser.add_argument("--interval", type=float, default=60)
    parser.add_argument("--max-gap", type=float, default=150)
    parser.add_argument("--next-session", action="store_true",
                        help="after the window, observe the next eligible regular session (T2)")
    parser.add_argument("--sessions-json", type=Path, default=None,
                        help="Alpaca /v2/calendar rows (date/open/close); required with --next-session")
    parser.add_argument("--deployed-at", type=parse_when, default=None,
                        help="deploy time (UTC ISO 8601 or epoch); default now")
    args = parser.parse_args(argv)
    if not args.next_session:
        result = run(args.minutes, args.interval, args.max_gap)
        print(json.dumps(result, indent=2, default=str))
        return 0 if result["accepted"] else 1
    if args.sessions_json is None:
        parser.error("--next-session requires --sessions-json")
    result = run_next_session(args.minutes, args.interval, args.max_gap, args.sessions_json,
                              deployed_at=args.deployed_at)
    print(json.dumps(result, indent=2, default=str))
    return EXIT_CODES[result["outcome"]]


if __name__ == "__main__":
    raise SystemExit(main())
