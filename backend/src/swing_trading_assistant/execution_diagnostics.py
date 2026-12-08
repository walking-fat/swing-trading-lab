"""Best-effort, bounded operational evidence; never execution authority.

Only worker-owned contexts emit. Provider payloads, exception messages, URLs,
headers, account/order IDs and arbitrary fields never enter this channel.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

STAGES = frozenset(
    {
        "capability_reporting",
        "closed_pre_journal",
        "closed_post_journal",
        "cycle",
        "identity",
        "emergency",
        "orders",
        "fills",
        "positions",
        "clock",
        "closed_session",
        "calendar",
        "broker_validation",
        "slow_facts",
        "history",
        "events",
        "market_snapshot",
        "market_validation",
        "assembly",
        "exit_validation",
        "degraded_exit",
        "account",
        "order_lookup",
        "other_read",
        "cycle_exit_supervision",
        "cycle_entry_preflight",
        "cycle_entry_recovery",
        "cycle_post_recovery_preflight",
        "cycle_research_observation",
        "cycle_entry_claim",
        "cycle_entry_execution",
    }
)
REASONS = frozenset(
    {
        "SLOW_CACHE_HIT", "SLOW_REFRESH_ATTEMPT", "SLOW_REFRESH_FAILED", "SLOW_REFRESH_SUCCESS",
        "BOUND_EVENT_CONTEXT", "BOUND_SESSION_CLOSE", "BOUND_DAY_TEN_CUTOFF",
        "BOUND_CHECKPOINT_AGE", "BOUND_BROKER_AGE",
        "BOUND_SLOW_TTL", "BOUND_EVENT_CUTOFF", "BOUND_POST_CLOSE",
        "PROOF_TIME_INVALID",
        "PROOF_OBLIGATION_PRESENT",
        "PROOF_STATE_INVALID",
        "PROOF_ENTRY_INVALID",
        "PROOF_FILLS_INVALID",
        "PROOF_ORDERS_INVALID",
        "PROOF_PRICE_INVALID",
        "PROOF_OBSERVATION_INVALID",
        "PROOF_FULL_UNAVAILABLE",
        "CAPABILITY_COVERAGE_INCOMPLETE",
        "CAPABILITY_CONTEXT_INVALID",
        "CAPABILITY_PREFLIGHT_INVALID",
        "CAPABILITY_VERIFIER_REJECTED",
        "CAPABILITY_EXPIRED",
        "CAPABILITY_EXCEPTION",
        "VERIFY_INPUT_INVALID",
        "VERIFY_CHECKPOINT_INVALID",
        "VERIFY_POSITION_SHAPE_INVALID",
        "VERIFY_POSITION_VALUE_INVALID",
        "VERIFY_POSITION_HASH_INVALID",
        "VERIFY_EXPOSURE_MISMATCH",
        "VERIFY_SNAPSHOT_SUPERSEDED",
        "VERIFY_ORDERS_MISMATCH",
        "VERIFY_LIFECYCLE_CHANGED",
        "VERIFY_EMERGENCY_UNCLEAR",
        "CLOSED_TIMING_MISSING",
        "CLOSED_TIMEZONE_INVALID",
        "CLOSED_MONOTONIC_INVALID",
        "CLOSED_WALL_ORDER_INVALID",
        "CLOSED_COLLECTION_WALL_EXPIRED",
        "CLOSED_COLLECTION_MONOTONIC_EXPIRED",
        "CLOSED_CONSUME_MONOTONIC_EXPIRED",
        "CLOSED_COLLECTION_CLOCK_SKEW",
        "CLOSED_CONSUME_CLOCK_SKEW",
        "CLOSED_BROKER_CLOCK_AGE_INVALID",
        "CLOSED_CONSUME_WALL_EXPIRED",
        "CLOSED_CLOCK_DEADLINE_EXPIRED",
        "CLOSED_NEXT_OPEN_REACHED",
        "CLOSED_MONOTONIC_ORDER_INVALID",
        "CLOSED_LOCAL_STATE_CHANGED",
        "CLOSED_EMERGENCY_RECHECK_FAILED",
        "CLOSED_SETUP_MISMATCH",
        "CLOSED_PLAN_MISMATCH",
        "CLOSED_ENTRY_MISMATCH",
        "CLOSED_SYMBOL_MISMATCH",
        "CLOSED_SNAPSHOT_INCOMPLETE",
        "CLOSED_SESSION_REOPENED",
        "CLOSED_SNAPSHOT_CLOCK_INVALID",
        "CLOSED_NEXT_OPEN_INVALID",
        "CLOSED_OBSERVATION_NOT_NEW",
        "HTTP_ERROR",
        "CONNECT_TIMEOUT",
        "READ_TIMEOUT",
        "WRITE_TIMEOUT",
        "POOL_TIMEOUT",
        "TRANSPORT_ERROR",
        "INVALID_RESPONSE",
        "PROVIDER_ERROR",
        "VALIDATION_FAILED",
        "FACTS_UNAVAILABLE",
        "SLOW_OPERATION",
        "COLLECTION_COMPLETE",
        "CYCLE_COMPLETE",
        "PHASE_COMPLETE",
        "IDENTITY_INVALID",
        "EMERGENCY_UNAVAILABLE",
        "FILL_HISTORY_INVALID",
        "ORDER_LIMIT_REACHED",
        "CLOCK_INVALID",
        "CLOSED_SESSION_INVALID",
        "BROKER_FACTS_INVALID",
        "CALENDAR_INVALID",
        "SLOW_FACTS_UNAVAILABLE",
        "MARKET_INVALID",
        "ASSEMBLY_EXPIRED",
        "HOLDING_DAY_UNAVAILABLE",
        "EXIT_FACTS_INVALID",
        "DEGRADATION_REJECTED",
        "DEGRADATION_ACCEPTED",
        "QUOTE_STALE",
        "TRADE_STALE",
        "LAST_FULL_STALE",
        "SPREAD_TOO_WIDE",
        "DEGRADATION_OBSERVATION_INVALID",
        "DEGRADATION_STATE_INVALID",
        "DEGRADATION_BROKER_INVALID",
        "DEGRADATION_TIME_INVALID",
        "DEGRADATION_BOUNDARY_INVALID",
        "DEGRADATION_EXPIRED",
        "BAR_STAMP_TOLERANCE_MAPPED",
    }
)
METRICS = frozenset(
    {
        "headroom_ms", "remaining_ms",
        "collection_wall_ms",
        "consume_age_ms",
        "after_collection_ms",
        "clock_age_ms",
        "clock_skew_ms",
        "http_status",
        "quote_age_ms",
        "trade_age_ms",
        "last_full_age_ms",
        "spread_bps",
        "limit_ms",
        "collection_ms",
        "cycle_age_ms",
        "assembly_limit_ms",
        "dropped_records",
    }
)


@dataclass
class _Context:
    emit: Callable[[str], None]
    cycle_id: str
    revision: str
    symbol: str = "PORTFOLIO"
    stage: str = "cycle"
    started: float = field(default_factory=lambda: time.monotonic())
    stage_started: float = field(default_factory=lambda: time.monotonic())
    rejected: bool = False
    phase: str = "cycle"
    records: list[dict[str, object]] = field(default_factory=list)
    dropped: list[int] = field(default_factory=lambda: [0])


_current: ContextVar[_Context | None] = ContextVar("execution_diagnostics", default=None)


def _write(record: dict[str, object]) -> None:
    context = _current.get()
    if context is None:
        return
    try:
        if record.get("event_type") in {"worker_cycle_started", "worker_cycle_exception"}:
            context.emit(json.dumps(record, sort_keys=True, allow_nan=False))
        elif len(context.records) < 256 or record.get("reason") == "CYCLE_COMPLETE":
            context.records.append(record)
        else:
            context.dropped[0] += 1
    except Exception:
        # Failure to log must not change a return value or retry a broker action.
        pass


def event(reason: str, *, elapsed_ms: float | None = None, **metrics: object) -> None:
    context = _current.get()
    if context is None or reason not in REASONS:
        return
    try:
        record: dict[str, object] = {
            "event_type": "execution_diagnostic",
            "schema_version": 1,
            "observed_at": datetime.now(UTC).isoformat(),
            "cycle_id": context.cycle_id,
            "revision": context.revision,
            "symbol": context.symbol,
            "stage": context.stage,
            "reason": reason,
            "elapsed_ms": round(
                max(
                    0.0,
                    min(
                        86_400_000.0,
                        elapsed_ms
                        if elapsed_ms is not None
                        else (time.monotonic() - context.stage_started) * 1000,
                    ),
                ),
                3,
            ),
        }
        if metrics.get("provider") in {
            "alpaca_paper",
            "alpaca_market_data",
            "massive",
            "alphavantage",
            "local",
        }:
            record["provider"] = metrics["provider"]
        for key, value in metrics.items():
            if (key in {"source_refreshed_at", "source_expires_at", "source_checked_at"}
                    and isinstance(value, datetime) and value.tzinfo is not None):
                record[key] = value.astimezone(UTC).isoformat()
            if key in METRICS and isinstance(value, (int, float)) and not isinstance(value, bool):
                number = float(value)
                if math.isfinite(number) and abs(number) <= 1e12:
                    record[key] = round(number, 3)
        _write(record)
    except Exception:
        pass


def stage(name: str) -> None:
    context = _current.get()
    if context is not None and name in STAGES:
        context.stage, context.stage_started = name, time.monotonic()


@contextmanager
def worker_phases() -> Iterator[Callable[[str], None]]:
    """Time local phases without moving work or changing execution authority.

    Child contexts preserve provider stages and rejection state. Records remain
    buffered until cycle completion, including early returns and raised errors.
    """
    name: str | None = None
    started: float | None = None

    def advance(next_name: str) -> None:
        nonlocal name, started
        try:
            context = _current.get()
            if context is not None and next_name in STAGES:
                context.phase = next_name
            ended = time.monotonic()
            if name is not None and started is not None:
                with collection("PORTFOLIO"):
                    stage(name)
                    event("PHASE_COMPLETE", elapsed_ms=(ended - started) * 1000,
                          provider="local")
            name = next_name if next_name in STAGES else None
            started = ended
        except Exception:
            name, started = None, None

    try:
        yield advance
    finally:
        advance("")


def reject(reason: str, **metrics: float | None) -> None:
    context = _current.get()
    if context is not None:
        context.rejected = True
    event(reason, **metrics)


_MAX_EXCEPTION_CHAIN = 4
_MAX_TRACEBACK_FRAMES = 24
_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,159}")
_FRAME_NAME = re.compile(r"[A-Za-z_<>][A-Za-z0-9_.<>]{0,79}")


def _exception_type(error: BaseException) -> str:
    kind = type(error)
    name = f"{kind.__module__}.{kind.__qualname__}"
    return name if _TYPE_NAME.fullmatch(name) else "UNKNOWN"


def _traceback_frames(error: BaseException) -> list[str]:
    """Code locations only (file:line:function); no message, locals or source text."""
    frames: list[str] = []
    for frame in traceback.extract_tb(error.__traceback__)[-_MAX_TRACEBACK_FRAMES:]:
        path = frame.filename.replace("\\", "/")
        marker = "swing_trading_assistant/"
        path = (
            path[path.rindex(marker):] if marker in path else path.rsplit("/", 1)[-1]
        )[-120:]
        function = frame.name if _FRAME_NAME.fullmatch(frame.name) else "UNKNOWN"
        frames.append(f"{path}:{frame.lineno}:{function}")
    return frames


def worker_cycle_exception(error: BaseException) -> None:
    """Emit one structured record for an exception that failed a worker cycle closed.

    Exception messages can carry provider URLs, payloads or credentials, so only the
    exception class, its cause/context chain and code locations are recorded.
    """
    context = _current.get()
    if context is None:
        return
    try:
        chain: list[dict[str, object]] = []
        seen: set[int] = set()
        current: BaseException | None = error
        while current is not None and id(current) not in seen:
            if len(chain) >= _MAX_EXCEPTION_CHAIN:
                break
            seen.add(id(current))
            chain.append({
                "exception_type": _exception_type(current),
                "traceback": _traceback_frames(current),
            })
            current = current.__cause__ or (
                None if current.__suppress_context__ else current.__context__
            )
        _write({
            "event_type": "worker_cycle_exception",
            "schema_version": 1,
            "observed_at": datetime.now(UTC).isoformat(),
            "cycle_id": context.cycle_id,
            "revision": context.revision,
            "phase": context.phase,
            "exception_type": chain[0]["exception_type"],
            "exception_chain": chain,
        })
    except Exception:
        # Failure to log must not change the fail-closed cycle result.
        pass


_SHADOW_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_MAX_SHADOW_CODES = 8


def shadow_evidence_failed(error: BaseException) -> None:
    """Record why research-only Shadow evidence failed closed (PS-090).

    Uses the existing ``VALIDATION_FAILED`` reason at the research-observation
    stage, so health tooling parses it as an ordinary diagnostic. Only fixed
    reason codes carried by the error (pattern-checked, bounded) and exception
    class names are written: never messages, payloads or provider values.
    Never raises.
    """
    try:
        context = _current.get()
        if context is None:
            return
        raw = getattr(error, "reason_codes", None)
        codes = sorted(
            {
                code
                for code in (raw if isinstance(raw, tuple) else ())
                if isinstance(code, str) and _SHADOW_CODE.fullmatch(code)
            }
        )[:_MAX_SHADOW_CODES] or ["SHADOW_OBSERVER_EXCEPTION"]
        chain: list[str] = []
        seen: set[int] = set()
        current: BaseException | None = error
        while current is not None and id(current) not in seen and len(chain) < 4:
            seen.add(id(current))
            chain.append(_exception_type(current))
            current = current.__cause__ or (
                None if current.__suppress_context__ else current.__context__
            )
        _write({
            "event_type": "execution_diagnostic",
            "schema_version": 1,
            "observed_at": datetime.now(UTC).isoformat(),
            "cycle_id": context.cycle_id,
            "revision": context.revision,
            "symbol": "PORTFOLIO",
            "stage": "cycle_research_observation",
            "reason": "VALIDATION_FAILED",
            "provider": "local",
            "elapsed_ms": 0.0,
            "shadow_failure_codes": codes,
            "exception_type": chain[0],
            "exception_chain": chain,
        })
    except Exception:
        # Shadow is research-only: logging must never affect the cycle.
        pass


def exception_reason(error: Exception) -> str:
    # Class identity only: exception text often contains provider URLs or data.
    import httpx

    for kind, reason in (
        (httpx.ConnectTimeout, "CONNECT_TIMEOUT"),
        (httpx.ReadTimeout, "READ_TIMEOUT"),
        (httpx.WriteTimeout, "WRITE_TIMEOUT"),
        (httpx.PoolTimeout, "POOL_TIMEOUT"),
        (httpx.HTTPError, "TRANSPORT_ERROR"),
    ):
        if isinstance(error, kind):
            return reason
    return "PROVIDER_ERROR"


@contextmanager
def cycle(emit: Callable[[str], None]) -> Iterator[_Context]:
    revision = os.environ.get("EXECUTION_DIAGNOSTICS_REVISION", "unknown")
    if not re.fullmatch(r"[a-f0-9]{7,64}", revision):
        revision = "unknown"
    context = _Context(emit=emit, cycle_id=str(uuid4()), revision=revision)
    token = _current.set(context)
    try:
        _write(
            {
                "event_type": "worker_cycle_started",
                "schema_version": 1,
                "observed_at": datetime.now(UTC).isoformat(),
                "cycle_id": context.cycle_id,
                "revision": revision,
            }
        )
        yield context
    finally:
        stage("cycle")
        event(
            "CYCLE_COMPLETE",
            elapsed_ms=(time.monotonic() - context.started) * 1000,
            dropped_records=context.dropped[0],
        )
        for record in context.records:
            with suppress(Exception):
                context.emit(json.dumps(record, sort_keys=True, allow_nan=False))
        _current.reset(token)


@contextmanager
def collection(symbol: str) -> Iterator[None]:
    parent = _current.get()
    if parent is None:
        yield
        return
    child = _Context(
        parent.emit,
        parent.cycle_id,
        parent.revision,
        symbol
        if isinstance(symbol, str) and re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,14}", symbol)
        else "UNKNOWN",
        records=parent.records,
        dropped=parent.dropped,
    )
    token = _current.set(child)
    try:
        yield
    finally:
        _current.reset(token)


def observed_collection[T](function: Callable[..., T]) -> Callable[..., T]:
    from functools import wraps

    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> T:
        with collection(getattr(kwargs.get("plan"), "symbol", "UNKNOWN")):
            started = time.monotonic()
            result = function(*args, **kwargs)
            context = _current.get()
            if result is None:
                if context is not None and not context.rejected:
                    reject("FACTS_UNAVAILABLE")
            else:
                event("COLLECTION_COMPLETE", collection_ms=(time.monotonic() - started) * 1000)
            return result

    return wrapped


def age_ms(now: datetime, observed: datetime | None) -> float | None:
    try:
        return (now - observed).total_seconds() * 1000 if observed is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


@contextmanager
def request(provider: str) -> Iterator[None]:
    started = time.monotonic()
    try:
        yield
    except Exception as error:
        event(
            exception_reason(error),
            elapsed_ms=(time.monotonic() - started) * 1000,
            provider=provider,
        )
        raise
    else:
        elapsed = (time.monotonic() - started) * 1000
        if elapsed >= 1000:
            event("SLOW_OPERATION", elapsed_ms=elapsed, provider=provider)


def _market_metrics(
    now: datetime,
    quote_at: datetime,
    trade_at: datetime,
    bid: Any,
    ask: Any,
    last_full: datetime | None,
) -> None:
    if _current.get() is None:
        return
    try:
        quote_age = age_ms(now, quote_at)
        trade_age = age_ms(now, trade_at)
        full_age = age_ms(now, last_full)
        spread = float((ask - bid) / ((ask + bid) / 2) * 10_000)
        values = {
            "quote_age_ms": quote_age,
            "trade_age_ms": trade_age,
            "last_full_age_ms": full_age,
            "spread_bps": spread,
        }
        if quote_age is not None and quote_age > 5000:
            event("QUOTE_STALE", limit_ms=5000, **values)
        if trade_age is not None and trade_age > 5000:
            event("TRADE_STALE", limit_ms=5000, **values)
        if full_age is not None and full_age > 60_000:
            event("LAST_FULL_STALE", limit_ms=60_000, **values)
        if math.isfinite(spread) and spread > 25:
            event("SPREAD_TOO_WIDE", **values)
    except Exception:
        pass


def market_ages(market: Any, now: datetime, last_full: datetime | None) -> None:
    with suppress(Exception):
        _market_metrics(now, market.quote_at, market.trade_at, market.bid, market.ask, last_full)


def degraded_metrics(facts: Any, last_full: datetime | None) -> None:
    try:
        _market_metrics(
            facts.observation.observed_at,
            facts.quote_at,
            facts.observation.last_trade_at,
            facts.bid,
            facts.ask,
            last_full,
        )
        event(
            "SLOW_OPERATION",
            collection_ms=age_ms(facts.observation.observed_at, facts.facts_started_at),
            assembly_limit_ms=5000,
        ) if (facts.observation.observed_at - facts.facts_started_at).total_seconds() > 5 else None
    except Exception:
        pass


def parsed_response[T](function: Callable[..., T]) -> Callable[..., T]:
    """Preserve parser failures while recording their category, never their text."""
    from functools import wraps

    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> T:
        try:
            return function(*args, **kwargs)
        except Exception:
            event("INVALID_RESPONSE")
            raise

    return wrapped



def reporting_rejection(reason: str, symbol: str = "PORTFOLIO") -> None:
    """Fixed reason tokens only; preserve existing emission bounds and safety decisions."""
    try:
        with collection(symbol):
            stage("capability_reporting")
            event(reason)
    except Exception:
        pass


def slow_facts_evidence(symbol: str, refreshed: datetime, expires: datetime,
                        checked: datetime, headroom: timedelta, reason: str) -> None:
    try:
        with collection(symbol):
            stage("slow_facts")
            event(reason, source_refreshed_at=refreshed, source_expires_at=expires,
                  source_checked_at=checked, headroom_ms=headroom.total_seconds()*1000,
                  remaining_ms=(expires-checked).total_seconds()*1000)
    except Exception:
        pass


def capability_deadline(symbol: str, source: str, deadline: datetime, now: datetime) -> None:
    try:
        with collection(symbol):
            stage("capability_reporting")
            event(source, source_expires_at=deadline, source_checked_at=now,
                  remaining_ms=(deadline-now).total_seconds()*1000)
    except Exception:
        pass
