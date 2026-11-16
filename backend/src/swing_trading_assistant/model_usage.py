"""Append-only generation accounting; unknown usage is never reported as zero cost."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, TypeVar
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
# Optional per-model prompt-cache prices (W-16). Absent means cached input tokens
# are priced at the plain input rate: a documented approximation, never a guess.
_OPTIONAL_PRICE_FIELDS = ("cache_read_usd_per_million", "cache_write_usd_per_million")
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
    cache_read_usd_per_million: Decimal | None = None
    cache_write_usd_per_million: Decimal | None = None


# Built-in dated list prices that fill gaps in a configured MODEL_PRICE_TABLE_JSON
# (an entry there always wins). They never turn an absent table into a priced
# one: no table still means UNKNOWN. Critique-model list prices (owner,
# 2026-11-16): claude-fable-5-1 $10 in / $50 out per M, claude-fable-5-2 $8 / $40.
# No cache rates (these calls set no cache breakpoint; cached input would be
# priced at the input rate).
BUILTIN_MODEL_PRICES: dict[str, ModelPrice] = {
    "claude-fable-5-1": ModelPrice(Decimal("10.00"), Decimal("50.00"), date(2026, 11, 16)),
    "claude-fable-5-2": ModelPrice(Decimal("8.00"), Decimal("40.00"), date(2026, 11, 16)),
}
# Generation attempts per UTC day across all purposes. Three since 2026-11-16:
# a Friday may spend the Fable daily report, its advisor-model fallback and the
# weekly critique (each purpose still has its own daily limit of one).
GLOBAL_DAILY_ATTEMPT_LIMIT = 3


def with_builtin_prices(table: Mapping[str, ModelPrice] | None) -> dict[str, ModelPrice] | None:
    """``table`` plus any built-in price it lacks; None stays None."""
    if table is None:
        return None
    return {**BUILTIN_MODEL_PRICES, **table}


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

    An entry may also carry ``cache_read_usd_per_million`` and
    ``cache_write_usd_per_million`` (prompt-cache rates, W-16).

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
        if (not isinstance(entry, dict) or not set(_PRICE_FIELDS) <= set(entry)
                or not set(entry) <= {*_PRICE_FIELDS, *_OPTIONAL_PRICE_FIELDS}):
            raise ModelPriceTableError(
                f"MODEL_PRICE_TABLE_JSON {model!r} must have exactly: "
                + ", ".join(_PRICE_FIELDS) + " (optional: "
                + ", ".join(_OPTIONAL_PRICE_FIELDS) + ").")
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
            cache_read_usd_per_million=(
                _price(model, "cache_read_usd_per_million", entry["cache_read_usd_per_million"])
                if "cache_read_usd_per_million" in entry else None),
            cache_write_usd_per_million=(
                _price(model, "cache_write_usd_per_million", entry["cache_write_usd_per_million"])
                if "cache_write_usd_per_million" in entry else None),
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


_T = TypeVar("_T")
_USAGE_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
                       "cache_creation_input_tokens")


def known_usage(reported: Mapping[str, Any]) -> dict[str, int | None]:
    """Non-negative integer token counts only; anything else stays unknown (None)."""
    def token(name: str) -> int | None:
        value = reported.get(name)
        return value if type(value) is int and value >= 0 else None
    return {name: token(name) for name in _USAGE_TOKEN_FIELDS}


def attempt_key(*, purpose: str, logical_key: str) -> str:
    """The ledger's attempt identity: one reservation per (purpose, logical key)."""
    return hashlib.sha256(f"{purpose}:{logical_key}".encode()).hexdigest()


class DurableModelUsage:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def spent(self, *, logical_key: str, purpose: str) -> dict[str, Any]:
        """What the ledger holds for one attempt key: ``generation_requests``
        (0 or 1, one reservation per key), its finished ``status`` (NOT_SENT,
        COMPLETED, INCOMPLETE, FAILED, or UNKNOWN while unfinished) and the
        recorded token counts (None when unknown). Read-only."""
        key = attempt_key(purpose=purpose, logical_key=logical_key)
        with self._factory() as session:
            rows = session.execute(text("""
                SELECT action, event_data FROM audit_events
                WHERE idempotency_key IN (:reserved, :finished)
            """), {"reserved": f"model-generation:reserved:{key}",
                   "finished": f"model-generation:finished:{key}"}).mappings().all()
        by_action = {row["action"]: row["event_data"] for row in rows}
        if RESERVED not in by_action:
            return {"generation_requests": 0, "status": "NOT_SENT",
                    "input_tokens": 0, "output_tokens": 0}
        finished = by_action.get(FINISHED)
        data = finished if isinstance(finished, Mapping) else {}
        tokens = known_usage(data)
        return {"generation_requests": 1,
                "status": str(data.get("status") or "UNKNOWN"),
                "input_tokens": tokens["input_tokens"],
                "output_tokens": tokens["output_tokens"]}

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
                    "provider": "openai", "status": status, "error_type": error_type,
                    **usage_fields(body)}
            with self._factory.begin() as session:
                _append(session, key=f"model-generation:finished:{key}", action=FINISHED,
                        data=data, now=datetime.now(UTC))

    def call(self, *, logical_key: str, purpose: str, model: str, provider: str,
             attempt: Callable[[], tuple[_T, str, Mapping[str, Any]]],
             output_token_upper_bound: int | None = None,
             input_token_upper_bound: int | None = None, daily_limit: int = 1) -> _T:
        """Provider-neutral form of ``request`` (W-16): reserve once, run one
        SDK-level attempt, record its status and usage even when it fails.

        ``attempt`` returns ``(value, status, usage)``: status is COMPLETED or
        INCOMPLETE; usage carries ``input_tokens`` (total prompt tokens, cached
        included), ``output_tokens`` and optionally ``cache_read_input_tokens`` /
        ``cache_creation_input_tokens``, and ``served_model`` (the model that
        actually answered). An exception records FAILED with unknown usage and
        is re-raised.
        """
        key = self.reserve(logical_key=logical_key, purpose=purpose, model=model,
                           daily_limit=daily_limit, provider=provider,
                           input_token_upper_bound=input_token_upper_bound,
                           output_token_upper_bound=output_token_upper_bound)
        status = "FAILED"
        error_type: str | None = None
        usage: dict[str, Any] = usage_fields(None)
        try:
            value, status, reported = attempt()
            usage = {**usage, **known_usage(reported)}
            served = reported.get("served_model")
            # Recorded only when another model served the request (server-side
            # refusal fallback); MODEL_USAGE_BY_MODEL_SQL then prices by it.
            usage["served_model"] = (
                served if isinstance(served, str) and served and served != model else None)
            return value
        except Exception as error:
            status = "FAILED"
            error_type = type(error).__name__
            raise
        finally:
            data = {"attempt_key": key, "purpose": purpose, "model": model,
                    "provider": provider, "status": status, "error_type": error_type,
                    **usage}
            with self._factory.begin() as session:
                _append(session, key=f"model-generation:finished:{key}", action=FINISHED,
                        data=data, now=datetime.now(UTC))

    def reserve(self, *, logical_key: str, purpose: str, model: str,
                daily_limit: int = 1, input_token_upper_bound: int | None = None,
                output_token_upper_bound: int | None = None,
                provider: str = "openai") -> str:
        if not logical_key or not purpose or not model or daily_limit != 1:
            raise ModelUsageError("MODEL_RESERVATION_INVALID")
        for bound in (input_token_upper_bound, output_token_upper_bound):
            if bound is not None and (type(bound) is not int or bound <= 0):
                raise ModelUsageError("MODEL_TOKEN_BOUND_INVALID")
        key = attempt_key(purpose=purpose, logical_key=logical_key)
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
            if global_count >= GLOBAL_DAILY_ATTEMPT_LIMIT:
                raise ModelUsageError("MODEL_GLOBAL_DAILY_ATTEMPT_LIMIT")
            _append(session, key=f"model-generation:reserved:{key}", action=RESERVED,
                    data={"attempt_key": key, "purpose": purpose, "model": model,
                          "provider": provider,
                          "status": "RESERVED", "daily_limit": daily_limit,
                          "global_daily_limit": GLOBAL_DAILY_ATTEMPT_LIMIT,
                          "input_token_upper_bound": input_token_upper_bound,
                          "output_token_upper_bound": output_token_upper_bound,
                          **usage_fields(None)}, now=now)
        return key


# One row per model; the same SQL serves a SQLAlchemy session and the scorecard's
# read-only QueryRunner (``:name`` binds). ``model`` is the model that served the
# attempt: the finished row's ``served_model`` after a server-side fallback (W-16),
# else the reserved model, so ``price_model_usage`` prices by the served model.
MODEL_USAGE_BY_MODEL_SQL = """
    SELECT coalesce(f.event_data->>'served_model', r.event_data->>'model') AS model,
      coalesce(r.event_data->>'provider', 'openai') AS provider,
      count(*) AS attempts,
      count(*) FILTER (WHERE f.event_data->>'status'='COMPLETED') AS completed,
      count(*) FILTER (WHERE f.event_data->>'status'='FAILED') AS failed,
      count(*) FILTER (WHERE f.event_data->>'status'='INCOMPLETE') AS incomplete,
      count(*) FILTER (WHERE f.id IS NULL) AS pending_or_unknown,
      count(*) FILTER (WHERE f.event_data->>'input_tokens' IS NULL
                           OR f.event_data->>'output_tokens' IS NULL) AS unknown_usage_attempts,
      coalesce(sum((f.event_data->>'input_tokens')::bigint),0) AS known_input_tokens,
      coalesce(sum((f.event_data->>'output_tokens')::bigint),0) AS known_output_tokens,
      coalesce(sum((f.event_data->>'cache_read_input_tokens')::bigint),0)
        AS known_cache_read_input_tokens,
      coalesce(sum((f.event_data->>'cache_creation_input_tokens')::bigint),0)
        AS known_cache_creation_input_tokens
    FROM audit_events r LEFT JOIN audit_events f
      ON f.idempotency_key='model-generation:finished:' || (r.event_data->>'attempt_key')
      AND f.occurred_at<=:as_of
    WHERE r.action=:action AND r.occurred_at>=:since AND r.occurred_at<=:as_of
    GROUP BY coalesce(f.event_data->>'served_model', r.event_data->>'model'),
             coalesce(r.event_data->>'provider', 'openai')
    ORDER BY coalesce(f.event_data->>'served_model', r.event_data->>'model'),
             coalesce(r.event_data->>'provider', 'openai')
"""
_COUNT_KEYS = ("attempts", "completed", "failed", "incomplete", "pending_or_unknown",
               "unknown_usage_attempts", "known_input_tokens", "known_output_tokens")


def token_cost(price: ModelPrice, *, input_tokens: int, output_tokens: int,
               cache_read_input_tokens: int = 0,
               cache_creation_input_tokens: int = 0) -> Decimal:
    """Exact USD for one usage record. ``input_tokens`` is the total prompt count
    with cached tokens included (OpenAI semantics; the Anthropic client
    normalises to it). Cache reads/writes use their own rate when the table has
    one, else the plain input rate (documented approximation)."""
    cached = cache_read_input_tokens + cache_creation_input_tokens
    uncached = max(input_tokens - cached, 0)
    read_rate = price.cache_read_usd_per_million
    write_rate = price.cache_write_usd_per_million
    return (Decimal(uncached) * price.input_usd_per_million
            + Decimal(cache_read_input_tokens)
            * (price.input_usd_per_million if read_rate is None else read_rate)
            + Decimal(cache_creation_input_tokens)
            * (price.input_usd_per_million if write_rate is None else write_rate)
            + Decimal(output_tokens) * price.output_usd_per_million) / _TOKENS_PER_MILLION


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
        cost += token_cost(
            price_table[row["model"]],
            input_tokens=int(row["known_input_tokens"]),
            output_tokens=int(row["known_output_tokens"]),
            cache_read_input_tokens=int(row.get("known_cache_read_input_tokens") or 0),
            cache_creation_input_tokens=int(row.get("known_cache_creation_input_tokens") or 0),
        )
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
