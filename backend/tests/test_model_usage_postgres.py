"""Real PostgreSQL tests for generation reservation and uncertain failures."""
import os
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from swing_trading_assistant.model_usage import (
    DurableModelUsage,
    ModelUsageError,
    summarize_model_usage,
    usage_fields,
)

pytestmark = pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
                               reason="requires isolated PostgreSQL")


@pytest.fixture
def factory():
    engine = create_engine(os.environ["DATABASE_URL"])
    schema = "usage_" + uuid4().hex
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(text(
            f'CREATE TABLE "{schema}".audit_events (LIKE public.audit_events INCLUDING ALL)'))
    isolated = create_engine(os.environ["DATABASE_URL"],
                             connect_args={"options": f"-csearch_path={schema}"})
    yield sessionmaker(bind=isolated)
    isolated.dispose()
    with engine.begin() as connection:
        connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    engine.dispose()


def test_timeout_consumes_attempt_and_global_daily_cap(factory):
    purpose = str(uuid4())
    calls = []
    def fail(request):
        calls.append(request)
        raise httpx.ReadTimeout("uncertain", request=request)
    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        args = dict(logical_key="one", purpose=purpose, model="test", payload={}, client=client)
        with pytest.raises(httpx.ReadTimeout):
            DurableModelUsage(factory).request(**args)
        with pytest.raises(ModelUsageError, match="ALREADY_RESERVED"):
            DurableModelUsage(factory).request(**args)
        with pytest.raises(ModelUsageError, match="DAILY_ATTEMPT_LIMIT"):
            DurableModelUsage(factory).request(**{**args, "logical_key": "two"})
    assert len(calls) == 1


def test_precommit_concurrent_reservation_is_visible_and_incomplete_usage_recorded(factory):
    purpose = str(uuid4())
    since = datetime.now(UTC)
    def handler(request):
        with pytest.raises(ModelUsageError, match="ALREADY_RESERVED"):
            DurableModelUsage(factory).reserve(logical_key="one", purpose=purpose, model="test")
        return httpx.Response(200, json={"status": "incomplete",
            "usage": {"input_tokens": 7, "output_tokens": 11}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        body = DurableModelUsage(factory).request(logical_key="one", purpose=purpose,
                                                  model="test", payload={}, client=client)
    assert body["status"] == "incomplete"
    with factory() as session:
        summary = summarize_model_usage(session, since=since)
    assert summary["incomplete"] >= 1
    assert summary["known_input_tokens"] >= 7
    assert summary["known_output_tokens"] >= 11
    assert summary["cost_usd"] is None


def test_abandoned_reservation_remains_unknown(factory):
    since = datetime.now(UTC)
    DurableModelUsage(factory).reserve(logical_key="one", purpose=str(uuid4()), model="test")
    with factory() as session:
        summary = summarize_model_usage(session, since=since)
    assert summary["pending_or_unknown"] >= 1
    assert summary["unknown_usage_attempts"] >= 1


def test_http_failure_preserves_provider_usage_without_claiming_zero(factory):
    since = datetime.now(UTC)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(500, json={
        "usage": {"input_tokens": 19}}))) as client, pytest.raises(httpx.HTTPStatusError):
        DurableModelUsage(factory).request(logical_key="one", purpose=str(uuid4()),
                                          model="test", payload={}, client=client)
    with factory() as session:
        summary = summarize_model_usage(session, since=since)
    assert summary["failed"] >= 1
    assert summary["known_input_tokens"] >= 19
    assert summary["unknown_usage_attempts"] >= 1
    assert usage_fields({"usage": {"input_tokens": True, "output_tokens": -1}}) == {
        "input_tokens": None, "output_tokens": None, "cost_usd": None, "cost_status": "UNKNOWN"}


def test_global_cap_is_shared_and_cutoff_excludes_later_result(factory):
    budget = DurableModelUsage(factory)
    budget.reserve(logical_key="first", purpose="advisor", model="test",
                   input_token_upper_bound=16000, output_token_upper_bound=24000)
    cutoff = datetime.now(UTC)
    budget.reserve(logical_key="second", purpose="hypothesis", model="test")
    # Global cap 3 per UTC day since 2026-11-16 (Friday: Fable daily, advisor
    # fallback, weekly critique).
    budget.reserve(logical_key="third", purpose="weekly-critique", model="test")
    with pytest.raises(ModelUsageError, match="GLOBAL_DAILY"):
        budget.reserve(logical_key="fourth", purpose="other", model="test")
    with factory() as session:
        summary = summarize_model_usage(session, since=cutoff, as_of=datetime.now(UTC))
        assert summary["attempts"] == 2
        assert summarize_model_usage(session, since=cutoff, as_of=cutoff)["attempts"] == 0
