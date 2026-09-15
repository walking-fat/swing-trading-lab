"""Count/generation equivalence and fail-closed hypothesis preflight."""

from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest

from swing_trading_assistant.strategy.hypothesis import OpenAIHypothesisClient
from swing_trading_assistant.token_budget import InputBudgetError, count_request
from tests.test_strategy_hypothesis import _source


def test_complete_count_request_preserves_schema_and_instructions() -> None:
    payload = {"model": "gpt-6-astra", "input": "facts", "instructions": "rules",
               "reasoning": {"effort": "low"}, "tools": [], "tool_choice": "none",
               "text": {"format": {"type": "json_schema", "schema": {"required": ["a"]}}},
               "max_output_tokens": 24000, "store": False, "truncation": "disabled"}
    count = count_request(payload)
    assert count == {k: v for k, v in payload.items() if k not in {"store", "max_output_tokens"}}
    assert count["text"] is not payload["text"]
    for bad in ({"truncation": "auto"}, {"previous_response_id": "unverifiable"},
                {"conversation": "unverifiable"}, {"unknown_input": "facts"}):
        with pytest.raises(InputBudgetError, match="COUNT_UNAVAILABLE"):
            count_request({**payload, **bad})


@pytest.mark.parametrize("reason", ["COUNT_UNAVAILABLE", "INPUT_BUDGET_EXCEEDED"])
def test_failed_count_never_generates(reason: str) -> None:
    calls = []
    budget = Mock(require=Mock(side_effect=InputBudgetError(reason)))
    client = OpenAIHypothesisClient(
        "fake", model="gpt-6-astra", reasoning_effort="low", max_output_tokens=24000,
        base_url="https://api.openai.com/v1", input_budget=budget,
        transport=httpx.MockTransport(lambda request: calls.append(request)),
    )
    try:
        with pytest.raises(InputBudgetError, match=reason):
            client.propose(_source())
    finally:
        client.close()
    assert calls == []
    kwargs = budget.require.call_args.kwargs
    assert kwargs["limit"] == 16000
    assert kwargs["payload"]["truncation"] == "disabled"
    assert kwargs["payload"]["max_output_tokens"] == 24000


def test_hypothesis_without_durable_budget_cannot_call_provider() -> None:
    client = OpenAIHypothesisClient(
        "fake", model="gpt-6-astra", reasoning_effort="low", max_output_tokens=24000,
        base_url="https://api.openai.com/v1",
        transport=httpx.MockTransport(lambda request: pytest.fail("Unexpected network request")),
    )
    try:
        with pytest.raises(InputBudgetError, match="COUNT_UNAVAILABLE"):
            client.propose(_source())
    finally:
        client.close()


def test_hypothesis_count_identity_does_not_reset_on_changing_asof() -> None:
    budget = Mock(require=Mock(side_effect=InputBudgetError("COUNT_UNAVAILABLE")))
    client = OpenAIHypothesisClient(
        "fake", model="gpt-6-astra", reasoning_effort="low", max_output_tokens=24000,
        base_url="https://api.openai.com/v1", input_budget=budget,
        transport=httpx.MockTransport(lambda request: pytest.fail("No generation")),
    )
    source = _source()
    try:
        for asof in ("2026-09-15T10:00:00Z", "2026-09-15T10:05:00Z"):
            with pytest.raises(InputBudgetError):
                client.propose(replace(source, evidence={**source.evidence, "as_of": asof}))
    finally:
        client.close()
    first, second = budget.require.call_args_list
    assert first.kwargs["logical_key"] == second.kwargs["logical_key"]
    assert first.kwargs["payload"]["input"] != second.kwargs["payload"]["input"]
