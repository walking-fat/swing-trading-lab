"""Append-only generation accounting; unknown usage is never reported as zero cost."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

RESERVED = "MODEL_GENERATION_RESERVED"
FINISHED = "MODEL_GENERATION_FINISHED"


class ModelUsageError(RuntimeError):
    """Generation refused before network I/O or usage recording failed."""


def _append(session: Session, *, key: str, action: str, data: dict[str, Any],
            now: datetime) -> None:
    session.execute(text("""
        INSERT INTO audit_events
          (id, actor, action, entity_type, entity_id, event_data, occurred_at, idempotency_key)
        VALUES (:id, 'system:model-usage', :action, 'model_generation', :entity,
                CAST(:data AS jsonb), :now, :key)
    """), {"id": uuid5(NAMESPACE_URL, key), "action": action,
           "entity": uuid5(NAMESPACE_URL, data["attempt_key"]),
           "data": json.dumps(data, sort_keys=True), "now": now, "key": key})


def usage_fields(body: object) -> dict[str, Any]:
    usage = body.get("usage") if isinstance(body, Mapping) else None
    def token(name: str) -> int | None:
        value = usage.get(name) if isinstance(usage, Mapping) else None
        return value if type(value) is int and value >= 0 else None
    return {"input_tokens": token("input_tokens"), "output_tokens": token("output_tokens"),
            "cost_usd": None, "cost_status": "UNKNOWN"}


class DurableModelUsage:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def request(self, *, logical_key: str, purpose: str, model: str,
                payload: Mapping[str, Any], client: httpx.Client,
                daily_limit: int = 1, input_token_upper_bound: int | None = None) -> Any:
        """Reserve once, perform one HTTP attempt, record even failed/incomplete usage.

        Caller still validates completed status and domain schema. Timeout/crash
        consumes the reservation; an unfinished reservation remains unknown.
        """
        key = self.reserve(logical_key=logical_key, purpose=purpose, model=model,
                           daily_limit=daily_limit, input_token_upper_bound=input_token_upper_bound,
                           output_token_upper_bound=payload.get("max_output_tokens"))
        body: Any = None
        status = "FAILED"
        error_type: str | None = None
        try:
            response = client.post("https://api.openai.com/v1/responses", json=dict(payload),
                                   follow_redirects=False)
            with suppress(ValueError):
                body = response.json()
            response.raise_for_status()
            if body is None:
                raise ModelUsageError("MODEL_RESPONSE_INVALID_JSON")
            status = ("COMPLETED" if isinstance(body, Mapping)
                      and body.get("status") == "completed" else "INCOMPLETE")
            return body
        except Exception as error:
            error_type = type(error).__name__
            raise
        finally:
            data = {"attempt_key": key, "purpose": purpose, "model": model,
                    "status": status, "error_type": error_type, **usage_fields(body)}
            with self._factory.begin() as session:
                _append(session, key=f"model-generation:finished:{key}", action=FINISHED,
                        data=data, now=datetime.now(UTC))

    def reserve(self, *, logical_key: str, purpose: str, model: str,
                daily_limit: int = 1, input_token_upper_bound: int | None = None,
                output_token_upper_bound: int | None = None) -> str:
        if not logical_key or not purpose or not model or daily_limit != 1:
            raise ModelUsageError("MODEL_RESERVATION_INVALID")
        for bound in (input_token_upper_bound, output_token_upper_bound):
            if bound is not None and (type(bound) is not int or bound <= 0):
                raise ModelUsageError("MODEL_TOKEN_BOUND_INVALID")
        key = hashlib.sha256(f"{purpose}:{logical_key}".encode()).hexdigest()
        now = datetime.now(UTC)
        # Shared lock serializes global and per-purpose caps across processes.
        lock = int(hashlib.sha256(b"model-generation:global").hexdigest()[:15], 16)
        with self._factory.begin() as session:
            session.execute(text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": lock})
            existing = session.execute(text("""
                SELECT 1 FROM audit_events WHERE idempotency_key=:key
            """), {"key": f"model-generation:reserved:{key}"}).first()
            if existing:
                raise ModelUsageError("MODEL_ATTEMPT_ALREADY_RESERVED")
            count: int = session.execute(text("""
                SELECT count(*) FROM audit_events WHERE action=:action
                  AND event_data->>'purpose'=:purpose AND occurred_at>=:start
            """), {"action": RESERVED, "purpose": purpose,
                   "start": now.replace(hour=0, minute=0, second=0, microsecond=0)}).scalar_one()
            if count >= daily_limit:
                raise ModelUsageError("MODEL_DAILY_ATTEMPT_LIMIT")
            global_count: int = session.execute(text("""
                SELECT count(*) FROM audit_events WHERE action=:action AND occurred_at>=:start
            """), {"action": RESERVED,
                   "start": now.replace(hour=0, minute=0, second=0, microsecond=0)}).scalar_one()
            if global_count >= 2:
                raise ModelUsageError("MODEL_GLOBAL_DAILY_ATTEMPT_LIMIT")
            _append(session, key=f"model-generation:reserved:{key}", action=RESERVED,
                    data={"attempt_key": key, "purpose": purpose, "model": model,
                          "status": "RESERVED", "daily_limit": daily_limit,
                          "global_daily_limit": 2,
                          "input_token_upper_bound": input_token_upper_bound,
                          "output_token_upper_bound": output_token_upper_bound,
                          **usage_fields(None)}, now=now)
        return key


def summarize_model_usage(session: Session, *, since: datetime,
                          as_of: datetime | None = None) -> dict[str, Any]:
    """Aggregate bounded-time evidence; known tokens are lower bounds, not an invoice."""
    row = session.execute(text("""
        SELECT count(*) AS attempts,
          count(*) FILTER (WHERE f.event_data->>'status'='COMPLETED') AS completed,
          count(*) FILTER (WHERE f.event_data->>'status'='FAILED') AS failed,
          count(*) FILTER (WHERE f.event_data->>'status'='INCOMPLETE') AS incomplete,
          count(*) FILTER (WHERE f.id IS NULL) AS pending_or_unknown,
          count(*) FILTER (WHERE f.event_data->>'input_tokens' IS NULL
                               OR f.event_data->>'output_tokens' IS NULL) AS unknown_usage_attempts,
          coalesce(sum((f.event_data->>'input_tokens')::bigint),0) AS known_input_tokens,
          coalesce(sum((f.event_data->>'output_tokens')::bigint),0) AS known_output_tokens
        FROM audit_events r LEFT JOIN audit_events f
          ON f.idempotency_key='model-generation:finished:' || (r.event_data->>'attempt_key')
          AND f.occurred_at<=:as_of
        WHERE r.action=:action AND r.occurred_at>=:since AND r.occurred_at<=:as_of
    """), {"action": RESERVED, "since": since,
           "as_of": as_of or datetime.now(UTC)}).mappings().one()
    return {**{key: int(value) for key, value in row.items()},
            "cost_usd": None, "cost_status": "UNKNOWN", "token_totals_are_lower_bounds": True,
            "scope": "generation_attempts_only; input-count requests and provider invoice excluded"}
