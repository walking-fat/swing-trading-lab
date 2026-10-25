"""OpenAI Responses API behind ``LLMClient``: the pre-W-16 advisor HTTP path, moved.

The request body is byte-for-byte what ``OpenAIAdvisorClient`` sent before W-16
for the same inputs (pinned by ``tests/test_llm_openai_snapshot.py``): strict JSON
schema, no tools, ``store`` false, truncation disabled, one attempt.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import Any

import httpx

from swing_trading_assistant.llm.base import LLMError, LLMRequest, LLMResult
from swing_trading_assistant.llm.pricing import priced_usage
from swing_trading_assistant.model_usage import DurableModelUsage, ModelPrice, ModelUsageError

OPENAI_BASE_URL = "https://api.openai.com/v1"


class OpenAIClient:
    """Strict Responses API client with no tools and no execution capabilities."""

    provider = "openai"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = OPENAI_BASE_URL,
        transport: httpx.BaseTransport | None = None,
        input_budget: Any = None,
        model_usage: DurableModelUsage | None = None,
        price_table: Mapping[str, ModelPrice] | None = None,
    ) -> None:
        if base_url.rstrip("/") != OPENAI_BASE_URL:
            raise ValueError("OpenAIAdvisorClient only permits the official API endpoint.")
        self._input_budget = input_budget
        self._model_usage = model_usage
        self._price_table = price_table
        self._client = httpx.Client(
            base_url=OPENAI_BASE_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            # A complete 100-symbol evidence report can legitimately take longer
            # than the original small-universe budget. Keep the call bounded while
            # avoiding repeated retries of the same expensive request.
            timeout=httpx.Timeout(300.0, connect=10.0),
            transport=transport,
        )

    @staticmethod
    def build_payload(request: LLMRequest, *, model: str, effort: str) -> dict[str, Any]:
        # Key order and values are the pre-W-16 wire body; do not reorder.
        return {
            "model": model,
            "reasoning": {"effort": effort},
            "instructions": request.system,
            "input": request.user,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": request.schema_name,
                    "strict": True,
                    "schema": request.schema,
                }
            },
            "max_output_tokens": request.max_output_tokens,
            "tools": [],
            "tool_choice": "none",
            "store": False,
            "truncation": "disabled",
        }

    def complete_json(self, request: LLMRequest, *, model: str, effort: str) -> LLMResult:
        payload = self.build_payload(request, model=model, effort=effort)
        counted = self._count(request, payload)
        started = time.monotonic()
        body = self._generate(request, payload, model=model, counted=counted)
        latency_ms = int((time.monotonic() - started) * 1000)
        if not isinstance(body, dict) or body.get("status") != "completed":
            details = body.get("incomplete_details") if isinstance(body, dict) else None
            reason = details.get("reason") if isinstance(details, dict) else None
            if reason == "max_output_tokens":
                raise LLMError(self.provider, "truncated",
                               "OpenAI response exceeded its output-token limit.", False)
            raise LLMError(self.provider, "incomplete", "OpenAI response was not completed.",
                           False)
        try:
            value = json.loads(_output_text(body))
        except (TypeError, json.JSONDecodeError) as error:
            raise LLMError(self.provider, "invalid_json", "OpenAI response was not valid JSON.",
                           False) from error
        if not isinstance(value, dict):
            raise LLMError(self.provider, "invalid_json",
                           "OpenAI response was not valid JSON object output.", False)
        usage = _usage(body.get("usage"))
        served = body.get("model")
        served_model = served if isinstance(served, str) else ""
        cost_usd, cost_status = priced_usage(served_model, usage, self._price_table)
        raw_id = body.get("id")
        return LLMResult(
            json=value,
            model=served_model,
            provider=self.provider,
            usage={**usage, "cost_usd": cost_usd},
            cost_status=cost_status,
            raw_id=raw_id if isinstance(raw_id, str) else None,
            stop_reason="completed",
            counted_input_tokens=counted,
            latency_ms=latency_ms,
            request_model=model,
        )

    def _count(self, request: LLMRequest, payload: dict[str, Any]) -> int | None:
        if self._input_budget is None and not request.require_input_count:
            return None
        from swing_trading_assistant.token_budget import InputBudgetError

        if (self._input_budget is None or request.budget_key is None
                or request.input_limit is None):
            raise LLMError(self.provider, "input_budget", "Input count is unavailable.", False,
                           reason_code="COUNT_UNAVAILABLE")
        try:
            counted: int = self._input_budget.require(
                logical_key=request.budget_key,
                payload=payload,
                limit=request.input_limit,
                client=self._client,
            )
        except InputBudgetError as error:
            raise LLMError(self.provider, "input_budget", "Input budget refused the request.",
                           False, reason_code=error.reason_code) from error
        return counted

    def _generate(self, request: LLMRequest, payload: dict[str, Any], *, model: str,
                  counted: int | None) -> Any:
        if self._model_usage is not None:
            if request.usage_key is None or request.purpose is None:
                raise LLMError(self.provider, "usage", "Usage key is missing.", False,
                               reason_code="MODEL_RESERVATION_INVALID")
            try:
                return self._model_usage.request(
                    logical_key=request.usage_key,
                    purpose=request.purpose,
                    model=model,
                    payload=payload,
                    client=self._client,
                    input_token_upper_bound=counted,
                )
            except ModelUsageError as error:
                raise LLMError(self.provider, "usage", str(error), False,
                               reason_code=str(error)) from error
            except httpx.HTTPError as error:
                raise _http_error(error, reason_code="MODEL_NETWORK_USAGE_UNKNOWN") from error
        try:
            response = self._client.post("/responses", json=payload)
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise _http_error(error) from error
        try:
            return response.json()
        except ValueError as error:
            raise LLMError(self.provider, "invalid_json", "OpenAI response was not valid JSON.",
                           False) from error

    def close(self) -> None:
        self._client.close()


def _http_error(error: httpx.HTTPError, *, reason_code: str | None = None) -> LLMError:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        kind = {404: "not_found", 429: "rate_limited"}.get(status, "api_status")
        retryable = status in {408, 409, 429} or status >= 500
        return LLMError("openai", kind, f"OpenAI HTTP {status}.", retryable,
                        status_code=status, reason_code=reason_code)
    if isinstance(error, httpx.TimeoutException):
        return LLMError("openai", "timeout", "OpenAI request timed out.", True,
                        reason_code=reason_code)
    return LLMError("openai", "connection", "OpenAI request failed.", True,
                    reason_code=reason_code)


def _usage(value: object) -> dict[str, Any]:
    """Provider-neutral usage; an absent usage object stays empty (invalid)."""
    if not isinstance(value, Mapping):
        return {}
    details = value.get("input_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, Mapping) else None
    return {
        "input_tokens": value.get("input_tokens"),
        "output_tokens": value.get("output_tokens"),
        "cache_read_input_tokens": cached if type(cached) is int else None,
        "cache_creation_input_tokens": None,
    }


def _output_text(body: Mapping[str, Any]) -> str:
    direct = body.get("output_text")
    if isinstance(direct, str) and direct:
        return direct
    output = body.get("output")
    if not isinstance(output, list):
        raise LLMError("openai", "no_output", "OpenAI response contained no output.", False)
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "refusal":
                raise LLMError("openai", "refusal", "OpenAI refused the request.", False)
            if isinstance(part, dict) and part.get("type") == "output_text":
                value = part.get("text")
                if isinstance(value, str) and value:
                    return value
    raise LLMError("openai", "no_output", "OpenAI response contained no output text.", False)
