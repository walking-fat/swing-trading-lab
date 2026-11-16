"""Anthropic Messages API behind ``LLMClient`` (W-16 canary / switch target).

One non-streaming ``beta.messages.create`` per request:
- structured output through ``output_config.format`` with the caller's JSON
  schema, passed through the SDK's own ``transform_schema`` (the same step
  ``messages.parse`` applies) so unsupported constraints such as ``maxItems`` /
  ``maxLength`` become descriptions; the caller still validates them;
- adaptive thinking, ``output_config.effort`` from config;
- server-side refusal fallback (``fallbacks="default"`` + its beta header);
- no prompt-cache breakpoint: the advisor makes one call a day, so a 5-minute
  entry is never read and would only add the write premium. The usage and
  ledger still record cache read/creation tokens, and the price table keeps
  cache rates, for a future multi-call path;
- ``stop_reason`` checked before any content is read.
No tools, no execution capability. ``max_retries`` 0: one ledgered attempt is
exactly one HTTP request (the advisor cycle and the durable ledger own retries).
Each call has a bounded timeout (``LLM_REQUEST_TIMEOUT_SECONDS``, default 180 s,
raised only when the request's output-token ceiling or its ``timeout_seconds``
floor needs longer, never above 600 s); a timeout is a retryable
``LLMError(kind="timeout")``. The weekly critique (16k output, adaptive
thinking) asks for the 600 s ceiling, the SDK's own non-streaming default; a
16k ``max_tokens`` stays a non-streaming request per the SDK guidance.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import Any

import anthropic

from swing_trading_assistant.llm.base import LLMError, LLMRequest, LLMResult
from swing_trading_assistant.llm.pricing import priced_usage
from swing_trading_assistant.model_usage import DurableModelUsage, ModelPrice, ModelUsageError

FALLBACK_BETA = "server-side-fallback-2026-07-01"
DEFAULT_REQUEST_TIMEOUT_SECONDS = 180.0
MAX_REQUEST_TIMEOUT_SECONDS = 600.0
SDK_MAX_RETRIES = 0
# Generation time floor used to stretch the timeout for a large output ceiling:
# a request may produce max_output_tokens at no less than this rate.
MIN_OUTPUT_TOKENS_PER_SECOND = 60


def request_timeout_seconds(max_output_tokens: int, configured: float) -> float:
    """The configured timeout, raised only when the output ceiling needs longer
    at MIN_OUTPUT_TOKENS_PER_SECOND; never above MAX_REQUEST_TIMEOUT_SECONDS."""
    needed = max_output_tokens / MIN_OUTPUT_TOKENS_PER_SECOND
    return min(max(configured, needed), MAX_REQUEST_TIMEOUT_SECONDS)


class AnthropicClient:
    provider = "anthropic"

    def __init__(
        self,
        api_key: str | None = None,
        *,
        sdk_client: Any = None,
        input_budget: Any = None,
        model_usage: DurableModelUsage | None = None,
        price_table: Mapping[str, ModelPrice] | None = None,
        timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        if not 0 < timeout_seconds <= MAX_REQUEST_TIMEOUT_SECONDS:
            raise ValueError("AnthropicClient timeout must be 1 through 600 seconds.")
        self._timeout_seconds = float(timeout_seconds)
        if sdk_client is None:
            if not api_key:
                raise ValueError("AnthropicClient requires ANTHROPIC_API_KEY.")
            sdk_client = anthropic.Anthropic(
                api_key=api_key, timeout=self._timeout_seconds, max_retries=SDK_MAX_RETRIES,
            )
        self._sdk = sdk_client
        self._input_budget = input_budget
        self._model_usage = model_usage
        self._price_table = price_table

    @staticmethod
    def count_params(request: LLMRequest, *, model: str, effort: str) -> dict[str, Any]:
        """Everything that shapes the prompt: what ``count_tokens`` prices."""
        return {
            "model": model,
            "system": request.system,
            "messages": [{"role": "user", "content": request.user}],
            "thinking": {"type": "adaptive"},
            "output_config": {
                "effort": effort,
                "format": {
                    "type": "json_schema",
                    "schema": anthropic.transform_schema(dict(request.schema)),
                },
            },
        }

    @classmethod
    def build_params(cls, request: LLMRequest, *, model: str, effort: str) -> dict[str, Any]:
        return {
            **cls.count_params(request, model=model, effort=effort),
            "max_tokens": request.max_output_tokens,
            "fallbacks": "default",
            "betas": [FALLBACK_BETA],
        }

    def complete_json(self, request: LLMRequest, *, model: str, effort: str) -> LLMResult:
        params = self.build_params(request, model=model, effort=effort)
        counted = self._count(request, model=model, effort=effort)
        started = time.monotonic()
        message = self._generate(request, params, model=model, counted=counted)
        latency_ms = int((time.monotonic() - started) * 1000)
        usage = _usage(getattr(message, "usage", None))
        stop_reason = str(getattr(message, "stop_reason", None))
        # Check the stop reason before reading any content.
        if stop_reason == "refusal":
            details = getattr(message, "stop_details", None)
            category = getattr(details, "category", None)
            raise LLMError(self.provider, "refusal",
                           f"Anthropic refused the request (category {category}).", False)
        if stop_reason in {"max_tokens", "model_context_window_exceeded"}:
            raise LLMError(self.provider, "truncated",
                           "Anthropic response exceeded its output-token limit.", False)
        if stop_reason != "end_turn":
            raise LLMError(self.provider, "incomplete",
                           f"Anthropic response was not completed (stop_reason {stop_reason}).",
                           False)
        text = _final_text(getattr(message, "content", None))
        if text is None:
            raise LLMError(self.provider, "no_output",
                           "Anthropic response contained no output text.", False)
        try:
            value = json.loads(text)
        except (TypeError, json.JSONDecodeError) as error:
            raise LLMError(self.provider, "invalid_json",
                           "Anthropic response was not valid JSON.", False) from error
        if not isinstance(value, dict):
            raise LLMError(self.provider, "invalid_json",
                           "Anthropic response was not valid JSON object output.", False)
        served = getattr(message, "model", None)
        served_model = served if isinstance(served, str) else ""
        cost_usd, cost_status = priced_usage(served_model, usage, self._price_table)
        raw_id = getattr(message, "id", None)
        return LLMResult(
            json=value,
            model=served_model,
            provider=self.provider,
            usage={**usage, "cost_usd": cost_usd},
            cost_status=cost_status,
            raw_id=raw_id if isinstance(raw_id, str) else None,
            stop_reason=stop_reason,
            counted_input_tokens=counted,
            latency_ms=latency_ms,
            request_model=model,
        )

    def _count(self, request: LLMRequest, *, model: str, effort: str) -> int | None:
        if self._input_budget is None and not request.require_input_count:
            return None
        from swing_trading_assistant.token_budget import InputBudgetError

        if (self._input_budget is None or request.budget_key is None
                or request.input_limit is None):
            raise LLMError(self.provider, "input_budget", "Input count is unavailable.", False,
                           reason_code="COUNT_UNAVAILABLE")

        def counter(frozen: dict[str, Any]) -> int:
            result = self._sdk.beta.messages.count_tokens(**frozen,
                                                          timeout=self._timeout_seconds)
            tokens = getattr(result, "input_tokens", None)
            if type(tokens) is not int:
                raise ValueError("count_tokens returned no input_tokens")
            return tokens

        try:
            counted: int = self._input_budget.require(
                logical_key=request.budget_key,
                payload=self.count_params(request, model=model, effort=effort),
                limit=request.input_limit,
                counter=counter,
            )
        except InputBudgetError as error:
            raise LLMError(self.provider, "input_budget", "Input budget refused the request.",
                           False, reason_code=error.reason_code) from error
        return counted

    def _generate(self, request: LLMRequest, params: dict[str, Any], *, model: str,
                  counted: int | None) -> Any:
        if self._model_usage is None:
            try:
                return self._sdk.beta.messages.create(
                    **params, timeout=self._request_timeout(request))
            except anthropic.APIError as error:
                raise _sdk_error(error) from error
        if request.usage_key is None or request.purpose is None:
            raise LLMError(self.provider, "usage", "Usage key is missing.", False,
                           reason_code="MODEL_RESERVATION_INVALID")

        def attempt() -> tuple[Any, str, Mapping[str, Any]]:
            message = self._sdk.beta.messages.create(
                **params, timeout=self._request_timeout(request))
            completed = getattr(message, "stop_reason", None) == "end_turn"
            # The served model differs from ``model`` after a server-side
            # refusal fallback; the ledger prices by the served model.
            return message, "COMPLETED" if completed else "INCOMPLETE", {
                **_usage(getattr(message, "usage", None)),
                "served_model": getattr(message, "model", None),
            }

        try:
            return self._model_usage.call(
                logical_key=request.usage_key,
                purpose=request.purpose,
                model=model,
                provider=self.provider,
                attempt=attempt,
                output_token_upper_bound=request.max_output_tokens,
                input_token_upper_bound=counted,
            )
        except ModelUsageError as error:
            raise LLMError(self.provider, "usage", str(error), False,
                           reason_code=str(error)) from error
        except anthropic.APIError as error:
            raise _sdk_error(error, reason_code="MODEL_NETWORK_USAGE_UNKNOWN") from error

    def _request_timeout(self, request: LLMRequest) -> float:
        configured = max(self._timeout_seconds, request.timeout_seconds or 0.0)
        return request_timeout_seconds(request.max_output_tokens, configured)

    def close(self) -> None:
        close = getattr(self._sdk, "close", None)
        if callable(close):
            close()


def _sdk_error(error: anthropic.APIError, *, reason_code: str | None = None) -> LLMError:
    """Most-specific first; retryable mirrors what the SDK itself retries."""
    if isinstance(error, anthropic.NotFoundError):
        return LLMError("anthropic", "not_found", "Anthropic model or endpoint not found.",
                        False, status_code=404, reason_code=reason_code)
    if isinstance(error, anthropic.RateLimitError):
        return LLMError("anthropic", "rate_limited", "Anthropic rate limit.", True,
                        status_code=429, reason_code=reason_code)
    if isinstance(error, anthropic.APIStatusError):
        status = error.status_code
        retryable = status in {408, 409} or status >= 500
        return LLMError("anthropic", "api_status", f"Anthropic HTTP {status}.", retryable,
                        status_code=status, reason_code=reason_code)
    if isinstance(error, anthropic.APITimeoutError):
        return LLMError("anthropic", "timeout", "Anthropic request timed out.", True,
                        reason_code=reason_code)
    if isinstance(error, anthropic.APIConnectionError):
        return LLMError("anthropic", "connection", "Anthropic connection failed.", True,
                        reason_code=reason_code)
    return LLMError("anthropic", "api_status", "Anthropic API error.", False,
                    reason_code=reason_code)


def _usage(value: object) -> dict[str, Any]:
    """Normalise to OpenAI semantics: ``input_tokens`` is the total prompt count.

    Anthropic reports uncached ``input_tokens`` separately from cache reads and
    writes; the ledger and the advisor's input-budget check compare totals.
    """
    def token(name: str) -> int | None:
        raw = getattr(value, name, None)
        return raw if type(raw) is int and raw >= 0 else None

    if value is None:
        return {}
    uncached = token("input_tokens")
    read = token("cache_read_input_tokens")
    created = token("cache_creation_input_tokens")
    total = None if uncached is None else uncached + (read or 0) + (created or 0)
    return {
        "input_tokens": total,
        "output_tokens": token("output_tokens"),
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": created,
    }


def _final_text(content: object) -> str | None:
    """The structured-output text block. After a server-side fallback the
    served model's answer follows the last ``fallback`` block."""
    if not isinstance(content, list):
        return None
    text: str | None = None
    for block in content:
        block_type = getattr(block, "type", None)
        if block_type == "fallback":
            text = None
        elif block_type == "text":
            value = getattr(block, "text", None)
            if isinstance(value, str):
                text = value
    return text
