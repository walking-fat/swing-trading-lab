"""W-16: the OpenAI request body is byte-for-byte what the pre-W-16 advisor sent.

The fixtures under ``tests/fixtures/llm/`` were captured from the advisor code
before the provider abstraction moved it (commit before W-16 step 2). Any change
to the OpenAI wire body for the same inputs fails here. No network: a mock
transport captures the bytes.
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from test_advisor import _report_json, _source
from test_event_advisor import _context
from test_weekly_advisor import Budget, _critique

from swing_trading_assistant.advisor import AdvisorInput, OpenAIAdvisorClient

FIXTURES = Path(__file__).parent / "fixtures" / "llm"


def _sources() -> dict[str, AdvisorInput]:
    daily = _source()
    weekly = replace(daily, facts={
        **daily.facts,
        "weekly_review": {"as_of": daily.as_of.isoformat(), "versions": ["v1", "v2"],
                          "coverage": "INCOMPLETE", "costs": None},
        "learning_activity": {"eligibility": {"status": "UNKNOWN"}},
    })
    event = replace(daily, facts={**daily.facts, "event_context": _context()})
    return {"daily": daily, "weekly": weekly, "event": event}


def capture(name: str) -> bytes:
    """Return the exact /responses request bytes the advisor sends for ``name``."""
    sent: list[bytes] = []
    source = _sources()[name]

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        value = _report_json()
        if name == "weekly":
            value["weekly_critique"] = _critique()
        if name == "event":
            value["event_analysis"] = {"assessments": [], "coverage_note": "None."}
        return httpx.Response(200, json={
            "id": "resp_snapshot", "model": "gpt-5.6-terra", "status": "completed",
            "output_text": json.dumps(value),
            "usage": {"input_tokens": 100, "output_tokens": 50},
        })

    client = OpenAIAdvisorClient(
        "not-a-real-key", model="gpt-5.6-terra", reasoning_effort="medium",
        max_output_tokens=8000, base_url="https://api.openai.com/v1",
        input_budget=Budget(), transport=httpx.MockTransport(handler),
    )
    try:
        client.analyze(source)
    finally:
        client.close()
    assert len(sent) == 1
    return sent[0]


@pytest.mark.parametrize("name", ["daily", "weekly", "event"])
def test_openai_request_body_matches_pre_w16_snapshot(name: str) -> None:
    expected = (FIXTURES / f"openai_advisor_request_{name}.json").read_bytes()
    assert capture(name) == expected
