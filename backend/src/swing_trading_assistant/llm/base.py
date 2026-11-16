"""Provider-neutral contract for the in-app JSON-output LLM calls (W-16).

A client turns one ``LLMRequest`` into one schema-constrained JSON object or one
typed ``LLMError``. It has no tools, no execution capability and no retries of
its own beyond what the provider SDK does for transport errors. Domain
validation (the advisor report, the weekly critique) stays with the caller.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

Provider = Literal["openai", "anthropic"]
Path = Literal["advisor", "critique"]

# LLMError.kind values. Response kinds come back from a completed HTTP exchange;
# transport kinds are the SDK/HTTP failures; accounting kinds never reached (or
# could not account for) a generation.
RESPONSE_KINDS = frozenset({"refusal", "truncated", "incomplete", "invalid_json", "no_output"})
TRANSPORT_KINDS = frozenset({"not_found", "rate_limited", "api_status", "timeout", "connection"})
ACCOUNTING_KINDS = frozenset({"input_budget", "usage", "unavailable"})


@dataclass(frozen=True, slots=True)
class LLMRequest:
    """One system prompt, one user message (the facts, last), one JSON schema.

    The optional fields bind the durable accounting the advisor already uses:
    ``budget_key``/``input_limit`` for the preflight input count
    (``token_budget.DurableInputBudget``) and ``usage_key``/``purpose`` for the
    reserved generation attempt (``model_usage.DurableModelUsage``).
    ``require_input_count`` turns a missing input budget into the deterministic
    fallback instead of an uncounted call (weekly and event reports).
    """

    system: str
    user: str
    schema: Mapping[str, Any]
    schema_name: str
    max_output_tokens: int
    purpose: str | None = None
    usage_key: str | None = None
    budget_key: str | None = None
    input_limit: int | None = None
    require_input_count: bool = False
    # Generation timeout floor in seconds (Anthropic; capped at 600 s). None uses
    # the client's configured timeout, stretched for the output ceiling.
    timeout_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class LLMResult:
    """A completed, parsed JSON object plus what it cost to get it.

    ``usage`` keys: ``input_tokens`` (total prompt tokens, cached included),
    ``output_tokens``, ``cache_read_input_tokens``, ``cache_creation_input_tokens``
    (None when the provider did not report one) and ``cost_usd`` (exact decimal
    text, or None when ``cost_status`` is UNKNOWN).
    """

    json: dict[str, Any]
    model: str
    provider: str
    usage: dict[str, Any]
    cost_status: str
    raw_id: str | None
    stop_reason: str
    counted_input_tokens: int | None = None
    latency_ms: int | None = None
    # The model asked for; differs from ``model`` only after a server-side
    # refusal fallback served the request on another model.
    request_model: str | None = None


class LLMError(RuntimeError):
    """Typed provider failure. ``reason_code`` is set when the failure must turn
    into the deterministic fallback report (budget refused, reservation refused,
    or a generation whose usage could not be accounted); otherwise the caller
    fails closed."""

    def __init__(
        self,
        provider: str,
        kind: str,
        message: str,
        retryable: bool,
        *,
        status_code: int | None = None,
        reason_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.kind = kind
        self.message = message
        self.retryable = retryable
        self.status_code = status_code
        self.reason_code = reason_code

    def __repr__(self) -> str:
        return (f"LLMError(provider={self.provider!r}, kind={self.kind!r}, "
                f"retryable={self.retryable!r}, status_code={self.status_code!r}, "
                f"reason_code={self.reason_code!r})")


class LLMClient(Protocol):
    @property
    def provider(self) -> str: ...

    def complete_json(self, request: LLMRequest, *, model: str, effort: str) -> LLMResult: ...

    def close(self) -> None: ...
