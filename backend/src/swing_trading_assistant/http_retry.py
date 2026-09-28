"""Bounded retry with jitter for idempotent, read-only provider GETs only.

Order submission and cancellation never use this helper: an ambiguous mutation
is reconciled by client order ID, not replayed. Retries stay inside a small
wall-clock budget so a slow provider cannot consume the worker's cycle.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable

import httpx

READ_RETRIES = 2
READ_RETRY_BUDGET_SECONDS = 8.0
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_BASE_DELAY_SECONDS = 0.25

# Module-level seams so tests stay fast and deterministic.
_sleep: Callable[[float], None] = time.sleep
_monotonic: Callable[[], float] = time.monotonic
_random: Callable[[], float] = random.random


def _delay(attempt: int) -> float:
    # Full jitter around an exponential base: 0.125-0.375s, then 0.25-0.75s.
    return _BASE_DELAY_SECONDS * (1 << attempt) * (0.5 + _random())


def read_with_retry(method: str, send: Callable[[], httpx.Response]) -> httpx.Response:
    """Send a read-only request, retrying transport errors and 429/5xx.

    The final response or transport error is returned/raised unchanged, so the
    caller's existing fail-closed handling and diagnostics still apply.
    """
    if method.upper() != "GET":
        return send()
    started = _monotonic()
    attempt = 0
    while True:
        try:
            response = send()
        except httpx.TransportError:
            if not _may_retry(attempt, started):
                raise
        else:
            if response.status_code not in RETRYABLE_STATUS or not _may_retry(attempt, started):
                return response
            response.close()
        _sleep(_delay(attempt))
        attempt += 1


def _may_retry(attempt: int, started: float) -> bool:
    """Retry only while the next attempt still fits inside the read budget."""
    return (
        attempt < READ_RETRIES
        and _monotonic() - started + _BASE_DELAY_SECONDS * (1 << attempt) * 1.5
        <= READ_RETRY_BUDGET_SECONDS
    )
