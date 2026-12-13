"""W-16 against real PostgreSQL: provider ledger rows, canary storage, comparison SQL."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from test_advisor import _report_json, _source
from test_llm_anthropic import FakeMessages, FakeSDK, _message

from scripts.compare_llm_reports import PAIRS_SQL, compare_pair
from swing_trading_assistant.advisor import (
    CANARY_FAILED_ACTION,
    CANARY_REPORT_ACTION,
    PROMPT_VERSION,
    LLMAdvisorClient,
    PostgresAdvisorRepository,
    _hash_json,
    _weekly_fallback_report,
)
from swing_trading_assistant.config import LLMRoute
from swing_trading_assistant.llm.anthropic_client import AnthropicClient
from swing_trading_assistant.model_usage import (
    FINISHED,
    MODEL_USAGE_BY_MODEL_SQL,
    RESERVED,
    DurableModelUsage,
)

pytestmark = pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
                                reason="requires isolated PostgreSQL")


@pytest.fixture
def usage_factory():  # type: ignore[no-untyped-def]
    engine = create_engine(os.environ["DATABASE_URL"])
    schema = "llm_usage_" + uuid4().hex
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


def test_provider_neutral_call_records_provider_and_cache_tokens(usage_factory):  # type: ignore[no-untyped-def]
    since = datetime.now(UTC)
    usage = DurableModelUsage(usage_factory)
    value = usage.call(
        logical_key="one", purpose="advisor-canary", model="claude-opus-5-5",
        provider="anthropic", output_token_upper_bound=8000,
        attempt=lambda: ("ok", "COMPLETED", {
            "input_tokens": 3120, "output_tokens": 60, "cache_read_input_tokens": 3000,
            "cache_creation_input_tokens": 0}),
    )
    assert value == "ok"

    def fail() -> Any:
        raise TimeoutError("uncertain")

    with pytest.raises(TimeoutError):
        usage.call(logical_key="two", purpose="advisor", model="claude-opus-5-5",
                   provider="anthropic", attempt=fail)
    with usage_factory() as session:
        finished = session.execute(text(
            "SELECT event_data FROM audit_events WHERE action=:a ORDER BY occurred_at"),
            {"a": FINISHED}).scalars().all()
        reserved = session.execute(text(
            "SELECT event_data FROM audit_events WHERE action=:a"), {"a": RESERVED}
        ).scalars().all()
        rows = [dict(row) for row in session.execute(text(MODEL_USAGE_BY_MODEL_SQL), {
            "action": RESERVED, "since": since, "as_of": datetime.now(UTC)}).mappings()]
    assert {item["provider"] for item in reserved} == {"anthropic"}
    assert finished[0]["status"] == "COMPLETED" and finished[0]["provider"] == "anthropic"
    assert finished[0]["cache_read_input_tokens"] == 3000
    assert finished[1]["status"] == "FAILED" and finished[1]["error_type"] == "TimeoutError"
    assert finished[1]["input_tokens"] is None
    (row,) = rows
    assert row["model"] == "claude-opus-5-5" and row["provider"] == "anthropic"
    assert row["attempts"] == 2 and row["completed"] == 1 and row["failed"] == 1
    assert row["known_input_tokens"] == 3120
    assert row["known_cache_read_input_tokens"] == 3000
    assert row["known_cache_creation_input_tokens"] == 0


def test_canary_is_stored_in_audit_events_and_compares_with_the_primary() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(bind=connection, class_=Session, expire_on_commit=False,
                           join_transaction_mode="create_savepoint")
    try:
        source = _source()
        shadow = {key: value for key, value in source.facts["shadow_outcome_summary"].items()
                  if key != "content_hash"}
        strategy = "llm_canary_test_" + uuid4().hex[:8]
        shadow["scope"] = {**shadow["scope"], "strategy_id": strategy}
        shadow["content_hash"] = _hash_json(shadow)
        facts = {**source.facts, "shadow_outcome_summary": shadow}
        source = replace(source, strategy_id=strategy, facts=facts,
                         source_set_hash=_hash_json(facts))
        repository = PostgresAdvisorRepository(factory)
        primary = replace(_weekly_fallback_report(source, "COUNT_UNAVAILABLE"),
                          model="gpt-5.6-terra", provider="openai", response_id="resp_p")
        assert repository.persist(source=source, report=primary, reasoning_effort="medium",
                                  prompt_version=PROMPT_VERSION, created_at=source.as_of)
        sdk = FakeSDK(FakeMessages(_message(content=[SimpleNamespace(
            type="text", text=json.dumps(_report_json()))])))
        canary_client = LLMAdvisorClient(
            advisor=AnthropicClient(sdk_client=sdk),
            advisor_route=LLMRoute("anthropic", "claude-opus-5-5", "medium"),
            max_output_tokens=8000, purpose="advisor-canary", key_suffix=":canary:anthropic")
        canary = canary_client.analyze(source)
        assert repository.persist_canary(source=source, report=canary,
                                         prompt_version=PROMPT_VERSION, created_at=source.as_of)
        assert not repository.persist_canary(source=source, report=canary,
                                             prompt_version=PROMPT_VERSION,
                                             created_at=source.as_of)
        assert repository.record_canary_failure(
            source=source, provider="anthropic", model="claude-opus-5-5",
            reason="ADVISOR_RESPONSE_REFUSED", prompt_version=PROMPT_VERSION,
            created_at=source.as_of)
        # The canary never becomes an advisor report.
        reports = connection.execute(text(
            "SELECT count(*) FROM advisor_reports WHERE strategy_id=:s"), {"s": strategy}
        ).scalar_one()
        assert reports == 1
        stored = connection.execute(text(
            "SELECT action, event_data FROM audit_events "
            "WHERE event_data->>'strategy_id'=:s ORDER BY action"), {"s": strategy}
        ).mappings().all()
        assert [row["action"] for row in stored] == [CANARY_FAILED_ACTION, CANARY_REPORT_ACTION]
        report_event = stored[1]["event_data"]
        assert report_event["canary"] is True and report_event["provider"] == "anthropic"
        assert report_event["model"] == "claude-opus-5-5"
        assert report_event["report"]["llm_usage"]["cache_read_input_tokens"] == 3000
        rows = [dict(row) for row in connection.execute(
            text(PAIRS_SQL), {"since": source.signal_session.isoformat()}).mappings()
            if row["canary"]["strategy_id"] == strategy]
        assert len(rows) == 2
        pairs = {row["canary_action"]: compare_pair(row) for row in rows}
        compared = pairs[CANARY_REPORT_ACTION]
        assert compared["primary"]["provider"] == "openai"
        assert compared["canary"]["status"] == "VALID"
        assert compared["agreement"]["recommendation_set_equal"] is True
        assert pairs[CANARY_FAILED_ACTION]["canary"]["status"] == "FAILED"
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


def test_durable_input_budget_accepts_the_anthropic_cap() -> None:
    from swing_trading_assistant.token_budget import (
        MAX_INPUT_LIMIT,
        DurableInputBudget,
        InputBudgetError,
    )

    engine = create_engine(os.environ["DATABASE_URL"])
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(bind=connection, class_=Session, expire_on_commit=False,
                           join_transaction_mode="create_savepoint")
    try:
        budget = DurableInputBudget(factory)
        payload = {"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "x"}]}
        counted = budget.require(logical_key=str(uuid4()), payload=payload,
                                 limit=MAX_INPUT_LIMIT, counter=lambda request: 20_000)
        assert counted == 20_000 and MAX_INPUT_LIMIT == 80_000
        with pytest.raises(InputBudgetError, match="INPUT_BUDGET_EXCEEDED"):
            budget.require(logical_key=str(uuid4()), payload=payload, limit=16_000,
                           counter=lambda request: 20_000)
        with pytest.raises(InputBudgetError, match="COUNT_UNAVAILABLE"):
            budget.require(logical_key=str(uuid4()), payload=payload,
                           limit=MAX_INPUT_LIMIT + 1, counter=lambda request: 1)
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


def test_fallback_served_attempt_is_priced_by_the_served_model(usage_factory):  # type: ignore[no-untyped-def]
    from datetime import date
    from decimal import Decimal

    from swing_trading_assistant.model_usage import ModelPrice, price_model_usage

    since = datetime.now(UTC)
    usage = DurableModelUsage(usage_factory)
    tokens = {"input_tokens": 1_000_000, "output_tokens": 100_000,
              "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    usage.call(logical_key="served", purpose="advisor", model="claude-opus-5-5",
               provider="anthropic",
               attempt=lambda: (None, "COMPLETED", {**tokens, "served_model": "claude-opus-4-8"}))
    usage.call(logical_key="direct", purpose="advisor-canary", model="claude-opus-5-5",
               provider="anthropic",
               attempt=lambda: (None, "COMPLETED", {**tokens, "served_model": "claude-opus-5-5"}))
    with usage_factory() as session:
        finished = session.execute(text(
            "SELECT event_data FROM audit_events WHERE action=:a ORDER BY occurred_at"),
            {"a": FINISHED}).scalars().all()
        rows = [dict(row) for row in session.execute(text(MODEL_USAGE_BY_MODEL_SQL), {
            "action": RESERVED, "since": since, "as_of": datetime.now(UTC)}).mappings()]
    assert [item["served_model"] for item in finished] == ["claude-opus-4-8", None]
    assert [(row["model"], row["attempts"]) for row in rows] == [
        ("claude-opus-4-8", 1), ("claude-opus-5-5", 1)]
    table = {
        "claude-opus-5-5": ModelPrice(Decimal("4"), Decimal("20"), date(2026, 10, 19)),
        "claude-opus-4-8": ModelPrice(Decimal("5"), Decimal("25"), date(2026, 10, 19)),
    }
    priced = price_model_usage(rows, table)
    # 4.8: 1M x 5 + 0.1M x 25 = 7.5; 5.5: 1M x 4 + 0.1M x 20 = 6
    assert Decimal(priced["cost_usd"]) == Decimal("13.5")
    assert price_model_usage(rows, {"claude-opus-5-5": table["claude-opus-5-5"]})[
        "unpriced_models"] == ["claude-opus-4-8"]


def test_ledger_spent_reports_the_generation_a_key_used(usage_factory):  # type: ignore[no-untyped-def]
    usage = DurableModelUsage(usage_factory)
    assert usage.spent(logical_key="weekly-critique:s", purpose="weekly-critique") == {
        "generation_requests": 0, "status": "NOT_SENT", "input_tokens": 0, "output_tokens": 0}
    usage.call(logical_key="weekly-critique:s", purpose="weekly-critique",
               model="claude-fable-5-2", provider="anthropic", output_token_upper_bound=16000,
               attempt=lambda: ("cut", "INCOMPLETE", {"input_tokens": 31581,
                                                      "output_tokens": 16000}))
    assert usage.spent(logical_key="weekly-critique:s", purpose="weekly-critique") == {
        "generation_requests": 1, "status": "INCOMPLETE",
        "input_tokens": 31581, "output_tokens": 16000}
    # The same logical key under another purpose is another attempt.
    assert usage.spent(logical_key="weekly-critique:s",
                       purpose="weekly-critique-canary")["generation_requests"] == 0


def test_friday_can_spend_three_purposes_but_not_a_fourth(usage_factory):  # type: ignore[no-untyped-def]
    from swing_trading_assistant.model_usage import GLOBAL_DAILY_ATTEMPT_LIMIT, ModelUsageError

    usage = DurableModelUsage(usage_factory)
    assert GLOBAL_DAILY_ATTEMPT_LIMIT == 3
    for purpose in ("weekly-daily", "advisor", "weekly-critique"):
        usage.reserve(logical_key="friday", purpose=purpose, model="claude-fable-5-2",
                      provider="anthropic")
    with pytest.raises(ModelUsageError, match="MODEL_DAILY_ATTEMPT_LIMIT"):
        usage.reserve(logical_key="other", purpose="advisor", model="claude-opus-5-5",
                      provider="anthropic")
    with pytest.raises(ModelUsageError, match="MODEL_GLOBAL_DAILY_ATTEMPT_LIMIT"):
        usage.reserve(logical_key="friday", purpose="advisor-canary", model="claude-opus-5-5",
                      provider="anthropic")
