"""Append-only generation accounting; unknown usage is never reported as zero cost."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

RESERVED = "MODEL_GENERATION_RESERVED"
FINISHED = "MODEL_GENERATION_FINISHED"
COST_KNOWN = "KNOWN"
COST_PARTIAL = "PARTIAL"  # priced known tokens only; token totals are lower bounds
COST_UNKNOWN = "UNKNOWN"
_PRICE_FIELDS = ("input_usd_per_million", "output_usd_per_million", "as_of")
_TOKENS_PER_MILLION = Decimal(1_000_000)


class ModelUsageError(RuntimeError):
    """Generation refused before network I/O or usage recording failed."""


class ModelPriceTableError(ValueError):
    """MODEL_PRICE_TABLE_JSON is malformed; a price is never guessed."""


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """Owner-entered list price for one model, dated (ledger M-07 provenance)."""

    input_usd_per_million: Decimal
    output_usd_per_million: Decimal
    as_of: date


def _price(model: str, field: str, value: object) -> Decimal:
    # bool is an int subclass; floats are parsed as Decimal by parse_model_price_table.
    if isinstance(value, bool) or not isinstance(value, int | Decimal | str):
        raise ModelPriceTableError(
            f"MODEL_PRICE_TABLE_JSON {model!r}: {field} must be a decimal USD amount.")
    try:
        parsed = Decimal(str(value).strip())
    except InvalidOperation as error:
        raise ModelPriceTableError(
            f"MODEL_PRICE_TABLE_JSON {model!r}: {field} must be a decimal USD amount.") from error
    if not parsed.is_finite() or parsed < 0:
        raise ModelPriceTableError(
            f"MODEL_PRICE_TABLE_JSON {model!r}: {field} must be finite and non-negative.")
    return parsed


def parse_model_price_table(raw: str | None) -> dict[str, ModelPrice] | None:
    """``{"<model>": {"input_usd_per_million", "output_usd_per_million", "as_of"}}``.

    Empty or absent means no price table (cost stays UNKNOWN). Anything else that
    is not exactly this shape is rejected with the offending model and field.
    """
    if raw is None or not raw.strip():
        return None
    try:
        loaded = json.loads(raw, parse_float=Decimal)
    except ValueError as error:
        raise ModelPriceTableError(f"MODEL_PRICE_TABLE_JSON is not valid JSON: {error}") from error
    if not isinstance(loaded, dict) or not loaded:
        raise ModelPriceTableError(
            "MODEL_PRICE_TABLE_JSON must be a non-empty JSON object keyed by model name.")
    table: dict[str, ModelPrice] = {}
    for model, entry in loaded.items():
        if not model.strip():
            raise ModelPriceTableError("MODEL_PRICE_TABLE_JSON has an empty model name.")
        if not isinstance(entry, dict) or set(entry) != set(_PRICE_FIELDS):
            raise ModelPriceTableError(
                f"MODEL_PRICE_TABLE_JSON {model!r} must have exactly: "
                + ", ".join(_PRICE_FIELDS) + ".")
        try:
            as_of = date.fromisoformat(entry["as_of"]) if isinstance(entry["as_of"], str) else None
        except ValueError:
            as_of = None
        if as_of is None:
            raise ModelPriceTableError(
                f"MODEL_PRICE_TABLE_JSON {model!r}: as_of must be an ISO date (YYYY-MM-DD).")
        table[model] = ModelPrice(
            _price(model, "input_usd_per_million", entry["input_usd_per_million"]),
            _price(model, "output_usd_per_million", entry["output_usd_per_million"]),
            as_of,
        )
    return table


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


# One row per model; the same SQL serves a SQLAlchemy session and the scorecard's
# read-only QueryRunner (``:name`` binds).
MODEL_USAGE_BY_MODEL_SQL = """
    SELECT r.event_data->>'model' AS model,
      count(*) AS attempts,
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
    GROUP BY r.event_data->>'model'
    ORDER BY r.event_data->>'model'
"""
_COUNT_KEYS = ("attempts", "completed", "failed", "incomplete", "pending_or_unknown",
               "unknown_usage_attempts", "known_input_tokens", "known_output_tokens")


def price_model_usage(by_model: Sequence[Mapping[str, Any]],
                      price_table: Mapping[str, ModelPrice] | None) -> dict[str, Any]:
    """Token cost of the known-token part, from the owner's dated price table.

    No table, or any used model missing from it: cost UNKNOWN (never a guessed
    price, never 0). Otherwise KNOWN when every attempt reported both token
    counts, PARTIAL when some did not (the cost is then a lower bound).
    ``cost_usd`` is exact decimal text, unrounded.
    """
    used = [row for row in by_model if int(row["attempts"]) > 0]
    if price_table is None:
        return {"cost_usd": None, "cost_status": COST_UNKNOWN, "price_as_of": {},
                "unpriced_models": [], "price_table": "absent"}
    unpriced = sorted({str(row["model"]) for row in used if row["model"] not in price_table})
    price_as_of = {str(row["model"]): price_table[row["model"]].as_of.isoformat()
                   for row in used if row["model"] in price_table}
    if unpriced:
        return {"cost_usd": None, "cost_status": COST_UNKNOWN, "price_as_of": price_as_of,
                "unpriced_models": unpriced, "price_table": "present"}
    cost = Decimal(0)
    for row in used:
        price = price_table[row["model"]]
        cost += (Decimal(int(row["known_input_tokens"])) * price.input_usd_per_million
                 + Decimal(int(row["known_output_tokens"])) * price.output_usd_per_million
                 ) / _TOKENS_PER_MILLION
    unknown = sum(int(row["unknown_usage_attempts"]) for row in used)
    return {"cost_usd": str(cost), "cost_status": COST_PARTIAL if unknown else COST_KNOWN,
            "price_as_of": price_as_of, "unpriced_models": [], "price_table": "present"}


def summarize_model_usage(session: Session, *, since: datetime,
                          as_of: datetime | None = None,
                          price_table: Mapping[str, ModelPrice] | None = None) -> dict[str, Any]:
    """Aggregate bounded-time evidence; known tokens are lower bounds, not an invoice.

    Without ``price_table`` the cost is UNKNOWN (unchanged behaviour). With it,
    see ``price_model_usage``.
    """
    rows = [dict(row) for row in session.execute(text(MODEL_USAGE_BY_MODEL_SQL), {
        "action": RESERVED, "since": since, "as_of": as_of or datetime.now(UTC),
    }).mappings().all()]
    totals = {key: sum(int(row[key]) for row in rows) for key in _COUNT_KEYS}
    priced = price_model_usage(rows, price_table)
    return {**totals, "cost_usd": priced["cost_usd"], "cost_status": priced["cost_status"],
            "price_as_of": priced["price_as_of"], "unpriced_models": priced["unpriced_models"],
            "token_totals_are_lower_bounds": True,
            "scope": "generation_attempts_only; input-count requests and provider invoice excluded"}
