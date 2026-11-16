import json
from dataclasses import replace

import httpx
import pytest
from test_advisor import _report_json, _source

from swing_trading_assistant.advisor import OpenAIAdvisorClient
from swing_trading_assistant.ai_critique import validate_critique
from swing_trading_assistant.token_budget import InputBudgetError


def _critique():
    return {
        "verdict": "CHANGE", "assessment": "Test cancellation attribution, not position size.",
        "supporting_evidence": ["weekly_review: zero reconciled closed trades."],
        "counterevidence": ["learning_activity: execution evidence is incomplete."],
        "limitations": ["Research only; no promotion or execution authority."],
        "next_experiment": {"hypothesis": "Cancellation may discard valid recovery windows.",
                            "comparator": "Pullback low versus initial stop.",
                            "measurement": "Paired eligible opportunities with coverage.",
                            "checkpoint": "15 prospective sessions; unknown gaps stay unknown."},
    }


class Budget:
    def __init__(self, reason=None):
        self.reason = reason
        self.calls = []

    def require(self, **kwargs):
        self.calls.append(kwargs)
        if self.reason:
            raise InputBudgetError(self.reason)
        return 9999


def _weekly_source():
    source = _source()
    return replace(source, facts={**source.facts,
        "weekly_review": {"as_of": source.as_of.isoformat(), "versions": ["v1", "v2"],
                          "coverage": "INCOMPLETE", "costs": None},
        "learning_activity": {"eligibility": {"status": "UNKNOWN"}},
    })


def _client(budget, requests):
    def handler(request):
        requests.append(json.loads(request.content))
        # The critique is its own request whose schema is the critique object.
        if "verdict" in requests[-1]["text"]["format"]["schema"]["properties"]:
            value = _critique()
        else:
            value = _report_json()
        return httpx.Response(200, json={"id": "response_weekly", "model": "gpt-5.6-terra",
            "status": "completed", "output_text": json.dumps(value),
            "usage": {"input_tokens": 9998, "output_tokens": 500}})
    return OpenAIAdvisorClient("mock", model="gpt-5.6-terra", reasoning_effort="medium",
        max_output_tokens=8000, base_url="https://api.openai.com/v1", input_budget=budget,
        transport=httpx.MockTransport(handler))


def test_weekly_daily_report_then_a_separate_counted_critique():
    requests = []
    budget = Budget()
    client = _client(budget, requests)
    try:
        report = client.analyze(_weekly_source())
    finally:
        client.close()
    assert len(requests) == len(budget.calls) == 2
    daily, critique = requests
    # The daily request is the Mon-Thu request: no weekly facts, schema or prompt.
    assert budget.calls[0]["payload"] == daily and budget.calls[0]["limit"] == 16000
    assert budget.calls[0]["logical_key"].startswith("daily-advisor:")
    assert "weekly_critique" not in daily["text"]["format"]["schema"]["properties"]
    assert "weekly_review" not in json.loads(daily["input"])
    assert "Rejection reasons overlap" not in daily["instructions"]
    assert budget.calls[1]["payload"] == critique and budget.calls[1]["limit"] == 10000
    assert budget.calls[1]["logical_key"].startswith("weekly-critique:")
    assert set(critique["text"]["format"]["schema"]["required"]) == set(_critique())
    assert "weekly_review" in json.loads(critique["input"])
    assert "Rejection reasons overlap" in critique["instructions"]
    assert daily["max_output_tokens"] == critique["max_output_tokens"] == 8000
    assert critique["truncation"] == "disabled"
    assert report.weekly_critique["verdict"] == "CHANGE"
    assert report.input_budget["usage_minus_count"] == -1
    assert report.sample_sufficient_for_strategy_change is False
    assert report.llm_usage["weekly_critique"]["status"] == "VALID"
    assert report.llm_usage["weekly_critique"]["generation_requests"] == 1


@pytest.mark.parametrize("reason", ["COUNT_UNAVAILABLE", "INPUT_BUDGET_EXCEEDED"])
def test_weekly_count_failure_is_deterministic_no_generation(reason):
    requests = []
    client = _client(Budget(reason), requests)
    try:
        report = client.analyze(_weekly_source())
    finally:
        client.close()
    assert requests == []
    assert report.weekly_critique["verdict"] == "INCONCLUSIVE"
    assert reason in report.weekly_critique["assessment"]
    assert "no generation was requested" in report.weekly_critique["assessment"]
    assert report.llm_usage["weekly_critique"]["generation_requests"] == 0
    assert report.llm_usage["weekly_critique"]["generation_usage_status"] == "NOT_SENT"
    assert report.model == "deterministic-fallback"
    assert report.input_tokens == report.output_tokens == 0
    assert report.owner_recommendations is not None


def test_daily_requires_input_budget_without_weekly_schema_dependency():
    requests = []
    budget = Budget("COUNT_UNAVAILABLE")
    client = _client(budget, requests)
    try:
        report = client.analyze(_source())
    finally:
        client.close()
    assert len(budget.calls) == 1
    assert budget.calls[0]["limit"] == 16000
    assert requests == []
    assert report.model == "deterministic-fallback"
    assert report.weekly_critique is None


def test_weekly_requires_bounded_test_for_change_and_rejects_extra_authority():
    value = _critique()
    assert validate_critique(value) == value
    with pytest.raises(ValueError):
        validate_critique({**value, "next_experiment": None})
    with pytest.raises(ValueError):
        validate_critique({**value, "submit_order": True})
    with pytest.raises(ValueError):
        validate_critique({**value, "verdict": "PROMOTE"})
