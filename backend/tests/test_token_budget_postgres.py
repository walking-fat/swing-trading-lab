"""Durable count reservations bound retries across clients, polls and restarts."""

import hashlib
import json
import os
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from swing_trading_assistant.strategy.hypothesis import OpenAIHypothesisClient
from swing_trading_assistant.token_budget import DurableInputBudget, InputBudgetError
from tests.test_strategy_hypothesis import _proposal, _source

pytestmark = pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
                               reason="requires isolated migrated PostgreSQL")


@pytest.fixture
def factory():  # type: ignore[no-untyped-def]
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        yield sessionmaker(bind=engine)
    finally:
        engine.dispose()


def _payload() -> dict[str, object]:
    return {"model": "gpt-6-astra", "input": "facts", "instructions": "rules",
            "reasoning": {"effort": "low"}, "tools": [], "tool_choice": "none",
            "text": {"format": {"type": "json_schema", "schema": {"required": ["a"]}}},
            "max_output_tokens": 24000, "store": False, "truncation": "disabled"}


def test_count_cached_across_restarts_and_budget_limits(factory):  # type: ignore[no-untyped-def]
    logical = str(uuid4())
    key = hashlib.sha256(logical.encode()).hexdigest()
    observed = []

    def handler(request: httpx.Request) -> httpx.Response:
        with factory() as session:
            assert session.execute(text("SELECT count(*) FROM input_token_attempts "
                                        "WHERE logical_key=:key"), {"key": key}).scalar() == 1
        observed.append(json.loads(request.content))
        assert str(request.url) == "https://api.openai.com/v1/responses/input_tokens"
        return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 12000})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        for _ in range(3):
            assert DurableInputBudget(factory).require(logical_key=logical, payload=_payload(),
                                                       limit=16000, client=client) == 12000
        with pytest.raises(InputBudgetError, match="INPUT_BUDGET_EXCEEDED"):
            DurableInputBudget(factory).require(logical_key=logical, payload=_payload(),
                                                 limit=10000, client=client)
        with pytest.raises(InputBudgetError, match="COUNT_REQUEST_CHANGED"):
            DurableInputBudget(factory).require(logical_key=logical,
                                                 payload={**_payload(), "input": "changed asof"},
                                                 limit=16000, client=client)
    assert len(observed) == 1
    assert observed[0]["text"] == _payload()["text"]
    assert "max_output_tokens" not in observed[0]


@pytest.mark.parametrize("response", [
    {"object": "response.input_tokens", "input_tokens": True},
    {"object": "response.input_tokens", "input_tokens": -1},
    {"object": "response.input_tokens", "input_tokens": "123"},
    {"object": "wrong", "input_tokens": 123},
    None,
])
def test_count_failures_reserved_and_bounded(factory, response):  # type: ignore[no-untyped-def]
    logical = str(uuid4())
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(503 if response is None else 200, json=response)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        for _ in range(5):
            with pytest.raises(InputBudgetError, match="COUNT_UNAVAILABLE"):
                DurableInputBudget(factory).require(logical_key=logical, payload=_payload(),
                                                     limit=16000, client=client)
    assert len(calls) == 1


def test_unknown_reserved_count_does_not_retry_or_mutate(factory):  # type: ignore[no-untyped-def]
    logical = str(uuid4())
    key = hashlib.sha256(logical.encode()).hexdigest()
    budget = DurableInputBudget(factory)
    from swing_trading_assistant.token_budget import count_request

    encoded = json.dumps(count_request(_payload()), sort_keys=True, separators=(",", ":"))
    assert budget._reserve(key, hashlib.sha256(encoded.encode()).hexdigest(), encoded) == (None, 1)
    transport = httpx.MockTransport(lambda request: pytest.fail("No retry"))
    with (
        httpx.Client(transport=transport) as client,
        pytest.raises(InputBudgetError, match="COUNT_UNAVAILABLE"),
    ):
        DurableInputBudget(factory).require(logical_key=logical, payload=_payload(),
                                             limit=16000, client=client)
    for table in ("input_token_requests", "input_token_attempts"):
        with (
            pytest.raises(Exception, match="immutable|append-only|mutation"),
            factory.begin() as session,
        ):
            session.execute(text(f"DELETE FROM {table} WHERE logical_key=:key"), {"key": key})


def test_actual_hypothesis_count_matches_generation_and_blocks_concurrent_count(
    factory,
):  # type: ignore[no-untyped-def]
    source = _source()
    from dataclasses import replace

    source = replace(source, source_report_id=uuid4())
    observed = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        observed.append((request.url.path, payload))
        if request.url.path.endswith("input_tokens"):
            # Another process seeing the durable reservation cannot count again.
            with httpx.Client(transport=httpx.MockTransport(
                lambda _: pytest.fail("Concurrent count escaped reservation"),
            )) as other, pytest.raises(InputBudgetError):
                DurableInputBudget(factory).require(
                    logical_key=f"hypothesis:{source.source_report_id}:{source.base_parameter_hash}",
                    payload={**payload, "max_output_tokens": 24000, "store": False},
                    limit=16000, client=other,
                )
            return httpx.Response(200, json={
                "object": "response.input_tokens", "input_tokens": 400,
            })
        return httpx.Response(200, json={"status": "completed", "id": "offline-hypothesis",
                                        "model": "gpt-6-astra",
                                        "output_text": json.dumps(_proposal()),
                                        "usage": {"input_tokens": 400, "output_tokens": 100}})

    client = OpenAIHypothesisClient(
        "offline", model="gpt-6-astra", reasoning_effort="low", max_output_tokens=24000,
        base_url="https://api.openai.com/v1", input_budget=DurableInputBudget(factory),
        transport=httpx.MockTransport(handler),
    )
    try:
        assert client.propose(source).model == "gpt-6-astra"
    finally:
        client.close()
    assert len(observed) == 2
    assert observed[0][1] == {k: v for k, v in observed[1][1].items()
                              if k not in {"max_output_tokens", "store"}}


def test_count_timeout_never_retries_same_payload(factory):  # type: ignore[no-untyped-def]
    logical = str(uuid4())
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("uncertain provider response", request=request)
        return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 16000})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(InputBudgetError):
            DurableInputBudget(factory).require(logical_key=logical, payload=_payload(),
                                                 limit=16000, client=client)
        for _ in range(3):
            with pytest.raises(InputBudgetError, match="COUNT_UNAVAILABLE"):
                DurableInputBudget(factory).require(logical_key=logical, payload=_payload(),
                                                    limit=16000, client=client)
    assert len(calls) == 1
