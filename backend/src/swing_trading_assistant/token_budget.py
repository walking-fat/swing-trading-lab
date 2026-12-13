"""Durable, bounded preflight counts, separate from generation token usage."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

COUNT_FIELDS = frozenset({
    "model", "instructions", "input", "reasoning", "text", "tools", "tool_choice",
    "parallel_tool_calls", "personality", "truncation",
})
NON_INPUT_FIELDS = frozenset({"max_output_tokens", "store"})
# Absolute ceiling on any preflight cap. Per-route ceilings are tighter
# (config.ROUTE_INPUT_CEILINGS: advisor 80k, W-44 owner 2026-12-12; the weekly
# critique 64k, owner 2026-11-16); OpenAI paths stay at 16k/10k.
MAX_INPUT_LIMIT = 80_000


class InputBudgetError(RuntimeError):
    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


def count_request(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Reject unknown/contextual inputs instead of undercounting a request."""
    if (set(payload) - COUNT_FIELDS - NON_INPUT_FIELDS
            or payload.get("truncation") != "disabled"
            or not isinstance(payload.get("model"), str)):
        raise InputBudgetError("COUNT_UNAVAILABLE")
    # JSON roundtrip freezes caller-owned nested fields before reservation/I/O.
    try:
        result: dict[str, Any] = json.loads(json.dumps(
            {k: v for k, v in payload.items() if k in COUNT_FIELDS},
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        ))
        return result
    except (TypeError, ValueError) as error:
        raise InputBudgetError("COUNT_UNAVAILABLE") from error


def frozen_count_request(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Provider-counted form (W-16): the caller passes exactly the fields its
    provider's count endpoint prices, frozen by a JSON roundtrip."""
    if not isinstance(payload.get("model"), str):
        raise InputBudgetError("COUNT_UNAVAILABLE")
    try:
        result: dict[str, Any] = json.loads(json.dumps(
            dict(payload), sort_keys=True, separators=(",", ":"), allow_nan=False,
        ))
        return result
    except (TypeError, ValueError) as error:
        raise InputBudgetError("COUNT_UNAVAILABLE") from error


class DurableInputBudget:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def require(self, *, logical_key: str, payload: Mapping[str, Any], limit: int,
                client: httpx.Client | None = None,
                counter: Callable[[dict[str, Any]], int] | None = None) -> int:
        """Count once per logical key, durably. ``client`` counts through the
        OpenAI endpoint (unchanged); ``counter`` is a provider SDK's own count
        call (W-16) and any failure it raises is recorded as COUNT_UNAVAILABLE."""
        if (not logical_key or not 0 < limit <= MAX_INPUT_LIMIT
                or (client is None) == (counter is None)):
            raise InputBudgetError("COUNT_UNAVAILABLE")
        request = count_request(payload) if counter is None else frozen_count_request(payload)
        encoded = json.dumps(request, sort_keys=True, separators=(",", ":"))
        key = hashlib.sha256(logical_key.encode()).hexdigest()
        request_hash = hashlib.sha256(encoded.encode()).hexdigest()
        try:
            cached, attempt = self._reserve(key, request_hash, encoded)
            if cached is None:
                if attempt is None:
                    raise InputBudgetError("COUNT_UNAVAILABLE")
                count: int | None = None
                if counter is not None:
                    try:
                        counted = counter(request)
                        if type(counted) is int and 0 <= counted <= 2_147_483_647:
                            count = counted
                    except Exception:  # recorded below as COUNT_UNAVAILABLE, never retried
                        count = None
                else:
                    assert client is not None
                    try:
                        # Absolute official endpoint prevents a supplied client's base URL
                        # from redirecting credentials or evidence to another origin.
                        response = client.post(
                            "https://api.openai.com/v1/responses/input_tokens",
                            json=request, follow_redirects=False)
                        response.raise_for_status()
                        body = response.json()
                        if (isinstance(body, dict)
                                and body.get("object") == "response.input_tokens"
                                and type(body.get("input_tokens")) is int
                                and 0 <= body["input_tokens"] <= 2_147_483_647):
                            count = body["input_tokens"]
                    except (httpx.HTTPError, ValueError):
                        pass
                with self._factory.begin() as session:
                    session.execute(text("""
                        INSERT INTO input_token_results
                          (logical_key, attempt, input_tokens, reason_code)
                        VALUES (:key, :attempt, :count, :reason)
                    """), {"key": key, "attempt": attempt, "count": count,
                           "reason": "COUNTED" if count is not None else "COUNT_UNAVAILABLE"})
                if count is None:
                    raise InputBudgetError("COUNT_UNAVAILABLE")
                cached = count
        except InputBudgetError:
            raise
        except Exception as error:
            raise InputBudgetError("COUNT_UNAVAILABLE") from error
        if cached > limit:
            raise InputBudgetError("INPUT_BUDGET_EXCEEDED")
        return cached

    def _reserve(self, key: str, request_hash: str, encoded: str) -> tuple[int | None, int | None]:
        with self._factory.begin() as session:
            session.execute(text("SELECT pg_advisory_xact_lock(:key)"),
                            {"key": int(key[:15], 16)})
            session.execute(text("""
                INSERT INTO input_token_requests(logical_key, request_hash, request_value)
                VALUES (:key, :hash, CAST(:value AS jsonb)) ON CONFLICT DO NOTHING
            """), {"key": key, "hash": request_hash, "value": encoded})
            stored = session.execute(text("""
                SELECT request_hash, request_value FROM input_token_requests WHERE logical_key=:key
            """), {"key": key}).mappings().one()
            if (stored["request_hash"] != request_hash
                    or stored["request_value"] != json.loads(encoded)):
                # Same logical key, different prompt: never a second count or a
                # second paid attempt for one key; named so the fallback says why.
                raise InputBudgetError("COUNT_REQUEST_CHANGED")
            rows = session.execute(text("""
                SELECT a.attempt, r.reason_code, r.input_tokens FROM input_token_attempts a
                LEFT JOIN input_token_results r USING (logical_key, attempt)
                WHERE a.logical_key=:key ORDER BY a.attempt
            """), {"key": key}).mappings().all()
            for row in rows:
                if row["reason_code"] == "COUNTED":
                    return int(row["input_tokens"]), None
            # No same-payload polling retries, including a completed error. A
            # second request is reserved for explicit deterministic compaction,
            # which this implementation deliberately does not perform.
            if rows:
                return None, None
            attempt = len(rows) + 1
            session.execute(text("""
                INSERT INTO input_token_attempts(logical_key, attempt) VALUES (:key, :attempt)
            """), {"key": key, "attempt": attempt})
            return None, attempt
