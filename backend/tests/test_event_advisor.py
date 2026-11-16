"""No live requests: event context shares the existing daily generation."""
import json
from dataclasses import replace

import httpx
import pytest
from test_advisor import _report_json, _source
from test_weekly_advisor import Budget, _critique

from swing_trading_assistant.advisor import OpenAIAdvisorClient


def _context():
    return {
        "schema_version": "event-context-v1",
        "signal_asof": "2026-09-03T20:00:00Z",
        "context_asof": "2026-09-03T21:00:00Z",
        "status": "AVAILABLE",
        "events": [{
            "source_id": "a" * 64, "provider": "fed", "source_url":
            "https://www.federalreserve.gov/newsevents/pressreleases/monetary20260903a.htm",
            "title": "Policy release", "summary": "A verified release exists.",
            "published_at": "2026-09-03T20:15:00Z",
            "first_observed_at": "2026-09-03T20:30:00Z",
            "retrieved_at": "2026-09-03T20:30:00Z",
            "kind": "CONFIRMED_RELEASE", "symbols": [],
        }],
        "coverage": [], "provider_requests": 1, "limitations": [],
    }


def _run(budget, analysis, *, weekly=False):
    requests = []
    source = _source()
    source = replace(source, facts={**source.facts, "event_context": _context()})
    if weekly:
        source = replace(source, facts={**source.facts, "weekly_review": {"coverage": "PARTIAL"}})

    def handler(request):
        requests.append(json.loads(request.content))
        value = _report_json()
        if analysis is not None:
            value["event_analysis"] = analysis
        if "verdict" in requests[-1]["text"]["format"]["schema"]["properties"]:
            value = _critique()  # the separate weekly critique request
        return httpx.Response(200, json={
            "id": "event-response", "model": "gpt-5.6-terra", "status": "completed",
            "output_text": json.dumps(value),
            "usage": {"input_tokens": 1234, "output_tokens": 234},
        })

    client = OpenAIAdvisorClient(
        "mock", model="gpt-5.6-terra", reasoning_effort="medium", max_output_tokens=8000,
        base_url="https://api.openai.com/v1", input_budget=budget,
        transport=httpx.MockTransport(handler),
    )
    try:
        report = client.analyze(source)
    finally:
        client.close()
    return report, requests


def test_daily_events_count_complete_payload_once_without_removing_execution_facts():
    budget = Budget()
    analysis = {"assessments": [], "coverage_note": "No supported assessment."}
    report, requests = _run(budget, analysis)
    assert len(requests) == len(budget.calls) == 1
    assert budget.calls[0]["payload"] == requests[0]
    assert budget.calls[0]["limit"] == 16000
    assert "event_analysis" in requests[0]["text"]["format"]["schema"]["required"]
    sent = json.loads(requests[0]["input"])
    assert sent["paper_activity"] == _source().facts["paper_activity"]
    assert sent["event_context"]["context_asof"] != sent["event_context"]["signal_asof"]
    assert report.weekly_critique is None
    assert report.input_tokens == 1234 and report.output_tokens == 234
    assert report.event_analysis is not None


@pytest.mark.parametrize("bad", [None, {"assessments": [{"source_ids": ["invented"]}],
                                      "coverage_note": "invalid"}])
def test_invalid_event_analysis_preserves_existing_daily_brief_without_retry(bad):
    report, requests = _run(Budget(), bad)
    assert len(requests) == 1
    assert report.model == "gpt-5.6-terra"
    assert report.executive_summary == _report_json()["executive_summary"]
    assert report.event_analysis["assessments"] == []


def test_weekly_event_daily_keeps_the_daily_cap_and_the_critique_its_own_count():
    budget = Budget()
    report, requests = _run(budget, {"assessments": [], "coverage_note": "Partial"}, weekly=True)
    assert len(requests) == len(budget.calls) == 2
    assert [call["payload"] for call in budget.calls] == requests
    # The daily request (with event analysis) is the Mon-Thu one; the critique
    # keeps the weekly event compaction and its own 10k (OpenAI) cap.
    assert budget.calls[0]["limit"] == report.input_budget["hard_limit"] == 16000
    assert "event_analysis" in requests[0]["text"]["format"]["schema"]["required"]
    assert budget.calls[1]["limit"] == 10000
    assert "event_analysis" not in requests[1]["text"]["format"]["schema"]["properties"]
    assert report.event_analysis is not None
    assert report.weekly_critique is not None and report.weekly_critique["verdict"] == "CHANGE"


@pytest.mark.parametrize("weekly,limits", [(False, [16000]), (True, [16000, 10000])])
def test_even_core_over_limit_never_recounts_or_generates(weekly, limits):
    from swing_trading_assistant.token_budget import InputBudgetError

    class OverLimit(Budget):
        def require(self, **kwargs):
            self.calls.append(kwargs)
            raise InputBudgetError("INPUT_BUDGET_EXCEEDED")

    budget = OverLimit()
    report, requests = _run(budget, None, weekly=weekly)
    assert requests == [] and [call["limit"] for call in budget.calls] == limits
    assert report.input_budget["hard_limit"] == 16000
    assert report.input_budget["generation_requests"] == 0


@pytest.mark.parametrize("reason", ["COUNT_UNAVAILABLE", "INPUT_BUDGET_EXCEEDED"])
def test_daily_event_budget_failure_preserves_deterministic_brief_without_generation(reason):
    report, requests = _run(Budget(reason), None)
    assert requests == []
    assert report.model == "deterministic-fallback"
    assert report.owner_recommendations is not None
    assert report.weekly_critique is None
    assert report.input_budget["generation_requests"] == 0
    assert report.event_analysis["assessments"] == []
