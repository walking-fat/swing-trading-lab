"""W-16 AnthropicClient against a mocked SDK client. No network anywhere."""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest

from swing_trading_assistant.llm.anthropic_client import (
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    FALLBACK_BETA,
    SDK_MAX_RETRIES,
    AnthropicClient,
    request_timeout_seconds,
)
from swing_trading_assistant.llm.base import LLMError, LLMRequest
from swing_trading_assistant.model_usage import ModelUsageError

SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["KEEP", "CHANGE"]},
        "notes": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "summary": {"type": "string", "maxLength": 400},
    },
    "required": ["verdict", "notes", "summary"],
    "additionalProperties": False,
}
REQUEST = LLMRequest(system="SYSTEM PROMPT", user='{"facts":1}', schema=SCHEMA,
                     schema_name="daily_paper_evidence_report", max_output_tokens=8000)
OUTPUT = {"verdict": "KEEP", "notes": ["one"], "summary": "Fine."}


def _usage(input_tokens: int = 120, output_tokens: int = 60, read: int | None = 3000,
           created: int | None = 0) -> SimpleNamespace:
    return SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                           cache_read_input_tokens=read, cache_creation_input_tokens=created)


def _message(*, stop_reason: str = "end_turn", content: Any = None,
             model: str = "claude-opus-5-5", usage: Any = None,
             stop_details: Any = None) -> SimpleNamespace:
    if content is None:
        content = [SimpleNamespace(type="thinking", thinking=""),
                   SimpleNamespace(type="text", text=json.dumps(OUTPUT))]
    return SimpleNamespace(id="msg_01", model=model, stop_reason=stop_reason,
                           stop_details=stop_details, content=content,
                           usage=usage or _usage())


class _Unreadable:
    """Content that must not be read: the stop reason is checked first."""

    def __iter__(self) -> Any:
        raise AssertionError("content read before stop_reason was checked")


class FakeMessages:
    def __init__(self, result: Any = None, count: int = 4321) -> None:
        self.result = result if result is not None else _message()
        self.count = count
        self.calls: list[dict[str, Any]] = []
        self.count_calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        # A list answers the calls in order (the weekly daily + critique pair).
        result = (self.result[min(len(self.calls), len(self.result)) - 1]
                  if isinstance(self.result, list) else self.result)
        if isinstance(result, Exception):
            raise result
        return result

    def count_tokens(self, **kwargs: Any) -> Any:
        self.count_calls.append(kwargs)
        return SimpleNamespace(input_tokens=self.count)


class FakeSDK:
    def __init__(self, messages: FakeMessages) -> None:
        self.beta = SimpleNamespace(messages=messages)
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _client(result: Any = None, **kwargs: Any) -> tuple[AnthropicClient, FakeMessages]:
    messages = FakeMessages(result)
    return AnthropicClient(sdk_client=FakeSDK(messages), **kwargs), messages


def test_structured_output_parsed_and_request_shape() -> None:
    client, messages = _client()
    result = client.complete_json(REQUEST, model="claude-opus-5-5", effort="medium")
    assert result.json == OUTPUT
    assert result.provider == "anthropic" and result.model == "claude-opus-5-5"
    assert result.raw_id == "msg_01" and result.stop_reason == "end_turn"
    # Normalised to total prompt tokens (cached included), breakdown kept.
    assert result.usage["input_tokens"] == 3120
    assert result.usage["cache_read_input_tokens"] == 3000
    assert result.usage["cache_creation_input_tokens"] == 0
    assert result.cost_status == "UNKNOWN" and result.usage["cost_usd"] is None
    (params,) = messages.calls
    assert params["model"] == "claude-opus-5-5"
    assert params["max_tokens"] == 8000
    assert params["thinking"] == {"type": "adaptive"}
    assert params["output_config"]["effort"] == "medium"
    fmt = params["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["schema"] == anthropic.transform_schema(SCHEMA)
    # Unsupported constraints are moved to descriptions, not sent as keywords.
    assert "maxItems" not in fmt["schema"]["properties"]["notes"]
    assert "maxLength" not in fmt["schema"]["properties"]["summary"]
    assert params["fallbacks"] == "default" and params["betas"] == [FALLBACK_BETA]
    assert "tools" not in params and "tool_choice" not in params
    # Facts last: the only message is the user facts after the system prompt.
    assert params["messages"] == [{"role": "user", "content": '{"facts":1}'}]


def test_no_prompt_cache_breakpoint() -> None:
    """One call a day never reads a 5-minute cache entry, so none is written."""
    client, messages = _client()
    client.complete_json(REQUEST, model="claude-opus-5-5", effort="high")
    params = messages.calls[0]
    assert params["system"] == "SYSTEM PROMPT"
    assert "cache_control" not in json.dumps(params)
    assert "cache_control" not in json.dumps(messages.count_calls)


def test_refusal_is_typed_and_checked_before_content() -> None:
    message = _message(stop_reason="refusal", content=_Unreadable(),
                       stop_details=SimpleNamespace(category="cyber"))
    client, _ = _client(message)
    with pytest.raises(LLMError) as raised:
        client.complete_json(REQUEST, model="claude-opus-5-5", effort="medium")
    assert raised.value.kind == "refusal" and raised.value.retryable is False
    assert raised.value.reason_code is None


@pytest.mark.parametrize("stop", ["max_tokens", "model_context_window_exceeded"])
def test_truncation_is_typed(stop: str) -> None:
    client, _ = _client(_message(stop_reason=stop, content=_Unreadable()))
    with pytest.raises(LLMError) as raised:
        client.complete_json(REQUEST, model="claude-opus-5-5", effort="medium")
    assert raised.value.kind == "truncated" and raised.value.retryable is False


def test_other_stop_reason_and_bad_json_fail_closed() -> None:
    client, _ = _client(_message(stop_reason="pause_turn", content=_Unreadable()))
    with pytest.raises(LLMError, match="not completed") as raised:
        client.complete_json(REQUEST, model="m", effort="medium")
    assert raised.value.kind == "incomplete"
    bad = _message(content=[SimpleNamespace(type="text", text="{not json")])
    client, _ = _client(bad)
    with pytest.raises(LLMError) as raised:
        client.complete_json(REQUEST, model="m", effort="medium")
    assert raised.value.kind == "invalid_json"
    client, _ = _client(_message(content=[]))
    with pytest.raises(LLMError) as raised:
        client.complete_json(REQUEST, model="m", effort="medium")
    assert raised.value.kind == "no_output"


def test_server_side_fallback_reads_the_served_answer() -> None:
    content = [SimpleNamespace(type="text", text="partial"),
               SimpleNamespace(type="fallback"),
               SimpleNamespace(type="text", text=json.dumps(OUTPUT))]
    client, _ = _client(_message(content=content, model="claude-opus-4-8"))
    result = client.complete_json(REQUEST, model="claude-opus-5-5", effort="medium")
    assert result.json == OUTPUT
    assert result.model == "claude-opus-4-8" and result.request_model == "claude-opus-5-5"


_REQ = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def _status(cls: type[anthropic.APIStatusError], code: int) -> anthropic.APIStatusError:
    return cls(f"HTTP {code}", response=httpx2.Response(code, request=_REQ), body=None)


@pytest.mark.parametrize(("error", "kind", "retryable", "status"), [
    (_status(anthropic.NotFoundError, 404), "not_found", False, 404),
    (_status(anthropic.RateLimitError, 429), "rate_limited", True, 429),
    (_status(anthropic.InternalServerError, 500), "api_status", True, 500),
    (_status(anthropic.APIStatusError, 529), "api_status", True, 529),
    (_status(anthropic.BadRequestError, 400), "api_status", False, 400),
    (_status(anthropic.AuthenticationError, 401), "api_status", False, 401),
    (anthropic.APITimeoutError(request=_REQ), "timeout", True, None),
    (anthropic.APIConnectionError(request=_REQ), "connection", True, None),
])
def test_sdk_errors_map_most_specific_first(error: Exception, kind: str, retryable: bool,
                                            status: int | None) -> None:
    client, _ = _client(error)
    with pytest.raises(LLMError) as raised:
        client.complete_json(REQUEST, model="claude-opus-5-5", effort="medium")
    assert raised.value.provider == "anthropic"
    assert (raised.value.kind, raised.value.retryable, raised.value.status_code) == (
        kind, retryable, status)
    assert raised.value.reason_code is None
    assert raised.value.__cause__ is error


def test_sdk_client_makes_no_retries_and_has_a_bounded_timeout() -> None:
    client = AnthropicClient("sk-ant-test-not-real")
    sdk = client._sdk  # construction only; no request is made
    assert sdk.max_retries == SDK_MAX_RETRIES == 0
    assert sdk.timeout == DEFAULT_REQUEST_TIMEOUT_SECONDS == 180.0
    client.close()
    longer = AnthropicClient("sk-ant-test-not-real", timeout_seconds=240)
    assert longer._sdk.timeout == 240.0
    longer.close()
    with pytest.raises(ValueError, match="timeout"):
        AnthropicClient("sk-ant-test-not-real", timeout_seconds=601)
    with pytest.raises(ValueError):
        AnthropicClient(None)


class _Usage:
    """Stands in for DurableModelUsage.call: records what the client reports."""

    def __init__(self, refuse: str | None = None) -> None:
        self.refuse = refuse
        self.calls: list[dict[str, Any]] = []
        self.recorded: list[tuple[str, dict[str, Any]]] = []

    def call(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.refuse:
            raise ModelUsageError(self.refuse)
        value, status, usage = kwargs["attempt"]()
        self.recorded.append((status, dict(usage)))
        return value


def _usage_request() -> LLMRequest:
    return LLMRequest(system="S", user="U", schema=SCHEMA, schema_name="x",
                      max_output_tokens=8000, purpose="advisor-canary",
                      usage_key="advisor:2026-09-02:s:v:canary:anthropic")


def test_usage_ledger_records_provider_status_and_cache_tokens() -> None:
    usage = _Usage()
    client, _ = _client(model_usage=usage)
    client.complete_json(_usage_request(), model="claude-opus-5-5", effort="medium")
    (call,) = usage.calls
    assert call["provider"] == "anthropic" and call["purpose"] == "advisor-canary"
    assert call["model"] == "claude-opus-5-5" and call["output_token_upper_bound"] == 8000
    status, recorded = usage.recorded[0]
    assert status == "COMPLETED"
    assert recorded == {"input_tokens": 3120, "output_tokens": 60,
                        "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 0,
                        "served_model": "claude-opus-5-5"}


def test_usage_ledger_reports_the_fallback_served_model() -> None:
    usage = _Usage()
    content = [SimpleNamespace(type="fallback"),
               SimpleNamespace(type="text", text=json.dumps(OUTPUT))]
    client, _ = _client(_message(content=content, model="claude-opus-4-8"), model_usage=usage)
    result = client.complete_json(_usage_request(), model="claude-opus-5-5", effort="medium")
    assert usage.calls[0]["model"] == "claude-opus-5-5"  # reserved as requested
    assert usage.recorded[0][1]["served_model"] == "claude-opus-4-8"
    assert result.model == "claude-opus-4-8" and result.request_model == "claude-opus-5-5"


def test_usage_ledger_marks_refusal_incomplete_then_raises() -> None:
    usage = _Usage()
    client, _ = _client(_message(stop_reason="refusal", content=_Unreadable()),
                        model_usage=usage)
    with pytest.raises(LLMError) as raised:
        client.complete_json(_usage_request(), model="claude-opus-5-5", effort="medium")
    assert raised.value.kind == "refusal"
    assert usage.recorded[0][0] == "INCOMPLETE"


def test_reservation_refusal_and_network_failure_become_fallback_reasons() -> None:
    client, messages = _client(model_usage=_Usage(refuse="MODEL_DAILY_ATTEMPT_LIMIT"))
    with pytest.raises(LLMError) as raised:
        client.complete_json(_usage_request(), model="claude-opus-5-5", effort="medium")
    assert raised.value.kind == "usage"
    assert raised.value.reason_code == "MODEL_DAILY_ATTEMPT_LIMIT"
    assert messages.calls == []
    client, _ = _client(_status(anthropic.InternalServerError, 503), model_usage=_Usage())
    with pytest.raises(LLMError) as raised:
        client.complete_json(_usage_request(), model="claude-opus-5-5", effort="medium")
    assert raised.value.kind == "api_status" and raised.value.retryable is True
    assert raised.value.reason_code == "MODEL_NETWORK_USAGE_UNKNOWN"


class _Budget:
    def __init__(self, limit_reason: str | None = None) -> None:
        self.limit_reason = limit_reason
        self.calls: list[dict[str, Any]] = []

    def require(self, **kwargs: Any) -> int:
        from swing_trading_assistant.token_budget import InputBudgetError

        self.calls.append(kwargs)
        if self.limit_reason:
            raise InputBudgetError(self.limit_reason)
        counted: int = kwargs["counter"](kwargs["payload"])
        return counted


def _budget_request(**changes: Any) -> LLMRequest:
    values: dict[str, Any] = {"system": "S", "user": "U", "schema": SCHEMA,
                              "schema_name": "x", "max_output_tokens": 8000,
                              "budget_key": "daily-advisor:k:anthropic", "input_limit": 16000}
    values.update(changes)
    return LLMRequest(**values)


def test_input_budget_counts_with_the_sdk_and_enforces_the_limit() -> None:
    budget = _Budget()
    client, messages = _client(input_budget=budget)
    result = client.complete_json(_budget_request(), model="claude-opus-5-5", effort="medium")
    assert result.counted_input_tokens == 4321
    (counted,) = messages.count_calls
    assert counted.pop("timeout") == 180.0
    generated = messages.calls[0]
    assert counted == {key: generated[key] for key in
                       ("model", "system", "messages", "thinking", "output_config")}
    assert budget.calls[0]["limit"] == 16000
    assert "client" not in budget.calls[0]
    refused, messages = _client(input_budget=_Budget("INPUT_BUDGET_EXCEEDED"))
    with pytest.raises(LLMError) as raised:
        refused.complete_json(_budget_request(), model="claude-opus-5-5", effort="medium")
    assert raised.value.kind == "input_budget"
    assert raised.value.reason_code == "INPUT_BUDGET_EXCEEDED"
    assert messages.calls == []


def test_required_count_without_budget_is_the_deterministic_fallback() -> None:
    client, messages = _client()
    with pytest.raises(LLMError) as raised:
        client.complete_json(_budget_request(require_input_count=True),
                             model="claude-opus-5-5", effort="medium")
    assert raised.value.reason_code == "COUNT_UNAVAILABLE"
    assert messages.calls == []


def test_close_closes_the_sdk_client() -> None:
    messages = FakeMessages()
    sdk = FakeSDK(messages)
    AnthropicClient(sdk_client=sdk).close()
    assert sdk.closed


def test_every_call_carries_a_bounded_timeout() -> None:
    client, messages = _client()
    client.complete_json(REQUEST, model="claude-opus-5-5", effort="medium")
    assert messages.calls[0]["timeout"] == 180.0  # 8000 tokens fit in 180 s at 60/s
    assert request_timeout_seconds(8000, 180) == 180
    assert request_timeout_seconds(24000, 180) == 400  # a larger ceiling justifies more
    assert request_timeout_seconds(128000, 180) == 600  # never above the SDK default
    assert request_timeout_seconds(8000, 300) == 300


def test_request_timeout_floor_is_bounded_and_only_where_asked() -> None:
    # The weekly critique (16k output) asks for the 600 s ceiling; the daily
    # request keeps the configured 180 s.
    critique = LLMRequest(system="S", user="{}", schema=SCHEMA, schema_name="c",
                          max_output_tokens=16000, timeout_seconds=600.0)
    client, messages = _client([_message(), _message()])
    client.complete_json(critique, model="claude-fable-5-1", effort="medium")
    client.complete_json(REQUEST, model="claude-opus-5-5", effort="medium")
    assert [call["timeout"] for call in messages.calls] == [600.0, 180.0]
    assert messages.calls[0]["max_tokens"] == 16000
    huge = LLMRequest(system="S", user="{}", schema=SCHEMA, schema_name="c",
                      max_output_tokens=16000, timeout_seconds=9999.0)
    client.complete_json(huge, model="claude-fable-5-1", effort="medium")
    assert messages.calls[-1]["timeout"] == 600.0


def test_fable_is_priced_from_the_built_in_row_when_the_table_lacks_it() -> None:
    from datetime import date
    from decimal import Decimal

    from swing_trading_assistant.model_usage import ModelPrice, with_builtin_prices

    table = with_builtin_prices({"claude-opus-5-5": ModelPrice(
        Decimal("4.00"), Decimal("20.00"), date(2026, 10, 19))})
    usage = _usage(input_tokens=31_581, output_tokens=8_000, read=None, created=None)
    client, _ = _client(_message(model="claude-fable-5-1", usage=usage), price_table=table)
    result = client.complete_json(REQUEST, model="claude-fable-5-1", effort="medium")
    assert result.cost_status == "KNOWN"
    # 31,581 x $10/M + 8,000 x $50/M
    assert Decimal(result.usage["cost_usd"]) == Decimal("0.71581")


def test_timeout_is_one_retryable_attempt_and_a_fallback_reason_under_the_ledger() -> None:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    usage = _Usage()
    client, messages = _client(anthropic.APITimeoutError(request=request), model_usage=usage)
    with pytest.raises(LLMError) as raised:
        client.complete_json(_usage_request(), model="claude-opus-5-5", effort="medium")
    assert raised.value.kind == "timeout" and raised.value.retryable is True
    assert raised.value.reason_code == "MODEL_NETWORK_USAGE_UNKNOWN"
    assert len(messages.calls) == 1 and len(usage.calls) == 1
