"""Representative bounded packets; byte counts are not official token counts."""
import copy
import json

import pytest
from test_advisor import _source

from swing_trading_assistant.advisor import _event_analysis_or_fallback
from swing_trading_assistant.event_input import compact_event_input


def representative_facts():
    facts = copy.deepcopy(dict(_source().facts))
    facts["notable_candidate_evaluations"] *= 9  # Full18-focus population.
    facts["open_internal_positions"] = [
        {"symbol": f"S{i}", "quantity": 40, "entry": "100.50", "stop": "95.10",
         "status": "INITIAL_PROTECTION", "availability": "UNKNOWN"} for i in range(12)
    ]
    events = [{
        "source_id": f"{i:064x}", "provider": "FED" if i < 3 else "MASSIVE",
        "kind": "CONFIRMED_RELEASE" if i < 3 else "REPORTED_NEWS",
        "title": "Verified publication " * 10, "summary": "Sourced metadata only. " * 17,
        "source_url": f"https://example.com/news/{i}",
        "symbols": [] if i < 3 else [f"S{i}"],
        "published_at": "2026-09-03T20:15:00Z",
        "first_observed_at": "2026-09-03T20:30:00Z",
        "retrieved_at": "2026-09-03T20:30:00Z",
    } for i in range(12)]
    prior = [{
        "report_id": str(i), "forecast_anchor": "2026-08-24T22:00:00Z",
        "outcome_status": "NARRATIVE_NOT_SCORED", "reason": "Price movement is not causality.",
        "assessments": [{
            "source_ids": ["previous-source"], "symbol": "S3", "horizon_sessions": 5,
            "interpretation": "Conditional hypothesis. " * 20,
            "uncertainty": "Counterevidence not conclusive. " * 9,
            "what_to_watch": "Observe the next full-session price path. " * 7,
            "subsequent_price_path": {
                "status": "COMPLETE" if i < 2 else "INCOMPLETE", "observed_sessions": 5,
                "horizon_sessions": 5, "checkpoint_at": "2026-09-02T20:00:00Z",
                "expected_sessions": [f"2026-08-{25+j}" for j in range(5)],
                "adjustment_basis": "split-adjusted-dividend-unadjusted",
                "raw_price_change_fraction": "0.0123",
                "bars": [{"open": "100", "close": "101", "hash": "a" * 64}] * 5,
            },
        }] * 3,
    } for i in range(3)]
    facts["event_context"] = {
        "schema_version": "event-context-v1", "status": "PARTIAL",
        "signal_asof": "2026-09-03T20:00:00Z", "context_asof": "2026-09-03T21:00:00Z",
        "covered_symbols": [f"S{i}" for i in range(12)], "events": events,
        "prior_assessments": prior, "provider_requests": 15,
        "coverage": [{"provider": "MASSIVE", "scope": f"S{i}", "status": "PARTIAL",
                      "reason": "BOUNDED_OR_INVALID_ITEMS"} for i in range(15)],
    }
    return facts


@pytest.mark.parametrize("weekly,limit", [(False, 5000), (True, 3000)])
def test_full_size_packet_preserves_core_and_mature_followup_before_current_news(weekly, limit):
    facts = representative_facts()
    unchanged = copy.deepcopy(facts)
    prompt, validation = compact_event_input(facts, weekly=weekly)
    context = prompt["event_context"]
    assert facts == unchanged
    assert {k: v for k, v in prompt.items() if k != "event_context"} == {
        k: v for k, v in facts.items() if k != "event_context"
    }
    assert len(json.dumps(context, sort_keys=True, separators=(",", ":")).encode()) <= limit
    assert len(context["events"]) <= 6 and len(context["prior_assessments"]) <= 2
    assert any(event["symbols"] for event in context["events"])
    assert any(not event["symbols"] for event in context["events"])
    mature = context["prior_assessments"][0]["assessments"][0]["subsequent_price_path"]
    assert mature["status"] == "COMPLETE"
    assert mature["observed_sessions"] == 5 and "bars" not in mature
    assert mature["raw_price_change_fraction"] == "0.0123"
    assert context["compaction"]["omitted_events"] > 0
    supplied = {e["source_id"] for e in context["events"]}
    assert supplied == {e["source_id"] for e in validation["event_context"]["events"]}
    withheld = next(e for e in facts["event_context"]["events"] if e["source_id"] not in supplied)
    analysis = {"coverage_note": "Partial", "assessments": [{
        "source_ids": [withheld["source_id"]], "symbol": "PORTFOLIO",
        "interpretation": "Hypothesis", "uncertainty": "Unknown", "what_to_watch": "Observe",
        "horizon_sessions": 5,
    }]}
    assert _event_analysis_or_fallback(analysis, validation["event_context"])["assessments"] == []
