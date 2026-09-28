from copy import deepcopy

import pytest

from swing_trading_assistant.event_analysis import (
    EVENT_ANALYSIS_SCHEMA,
    event_context_lines,
    event_email_text,
    fallback_event_analysis,
    validate_event_analysis,
)


def _context():
    return {
        "schema_version": "event-context-v1",
        "signal_asof": "2026-09-21T20:00:00Z",
        "context_asof": "2026-09-21T22:00:00Z",
        "covered_symbols": ["MSFT"],
        "status": "PARTIAL",
        "events": [
            {
                "source_id": "a" * 64,
                "provider": "alpaca",
                "source_url": "https://example.com/company-update",
                "title": "Company update",
                "summary": "Management revised its outlook.",
                "published_at": "2026-09-21T21:00:00Z",
                "first_observed_at": "2026-09-21T21:30:00Z",
                "retrieved_at": "2026-09-21T21:30:00Z",
                "kind": "REPORTED_NEWS",
                "symbols": ["MSFT"],
            }
        ],
        "coverage": [
            {
                "provider": "alpaca",
                "scope": "MSFT",
                "status": "PARTIAL",
                "reason": "Bounded source window",
                "retrieved_at": "2026-09-21T21:30:00Z",
                "request_count": 1,
            }
        ],
        "provider_requests": 1,
        "limitations": ["No comprehensive geopolitical coverage."],
    }


def _analysis():
    return {
        "assessments": [
            {
                "source_ids": ["a" * 64],
                "symbol": "MSFT",
                "interpretation": "Outlook changes may alter sentiment.",
                "uncertainty": "Market response and counterevidence remain unknown.",
                "what_to_watch": (
                    "Watch the next sourced company update and observed price response."),
                "horizon_sessions": 5,
            }
        ],
        "coverage_note": "Partial source coverage only.",
    }


def test_source_bound_hypothesis_accepts_later_context_not_original_reason():
    assert validate_event_analysis(_analysis(), _context()) == _analysis()
    text = "\n".join(
        event_context_lines(
            {
                "event_context": _context(),
                "event_analysis": _analysis(),
                "event_assessment_published_at": "2026-09-21T22:01:00Z",
            }
        )
    )
    assert "hypothesis" in text and "not the original selection reason" in text
    assert "20:00:00Z" in text and "22:00:00Z" in text and "22:01:00Z" in text
    assert "https://example.com/company-update" in text and "published 2026-09-21T21:00:00Z" in text
    assert "five upcoming trading sessions from report publication" in text


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_ids", ["invented"]),
        ("source_ids", []),
        ("source_ids", ["a" * 64] * 2),
        ("symbol", "AAPL"),
        ("horizon_sessions", 4),
        ("horizon_sessions", True),
        ("interpretation", "x" * 501),
        ("uncertainty", ""),
        ("what_to_watch", "x" * 301),
        ("interpretation", "See https://invented.example/story"),
    ],
)
def test_invalid_output_rejected(field, value):
    analysis = _analysis()
    analysis["assessments"][0][field] = value
    with pytest.raises(ValueError):
        validate_event_analysis(analysis, _context())


@pytest.mark.parametrize(
    "field,value",
    [
        ("published_at", "2026-09-21T23:00:00Z"),
        ("first_observed_at", "2026-09-21T23:00:00Z"),
        ("retrieved_at", "2026-09-21T23:00:00Z"),
        ("published_at", "2026-09-21T21:00:00"),
        ("symbols", "MSFT"),
        ("source_url", "javascript:alert(1)"),
        ("source_url", "https://user:secret@example.com/x"),
    ],
)
def test_malformed_or_postdated_sources_rejected(field, value):
    context = _context()
    context["events"][0][field] = value
    with pytest.raises(ValueError):
        validate_event_analysis(_analysis(), context)


def test_macro_only_is_portfolio_hypothesis_with_official_source():
    context, analysis = _context(), _analysis()
    context["events"][0].update(provider="fed", kind="CONFIRMED_RELEASE", symbols=[])
    analysis["assessments"][0]["symbol"] = "PORTFOLIO"
    assert validate_event_analysis(analysis, context) == analysis
    analysis["assessments"][0]["symbol"] = "MSFT"
    with pytest.raises(ValueError):
        validate_event_analysis(analysis, context)


def test_multi_company_sources_cannot_be_attached_to_unrelated_symbol():
    context = _context()
    other = deepcopy(context["events"][0])
    other.update(source_id="b" * 64, symbols=["AAPL"])
    context["events"].append(other)
    analysis = _analysis()
    analysis["assessments"][0]["source_ids"].append("b" * 64)
    with pytest.raises(ValueError):
        validate_event_analysis(analysis, context)


def test_source_ticker_outside_current_holdings_and_candidates_is_rejected():
    context = _context()
    context["covered_symbols"] = ["AAPL"]
    with pytest.raises(ValueError):
        validate_event_analysis(_analysis(), context)


def test_large_coverage_email_preserves_first_hypothesis_watch_and_source():
    context, analysis = _context(), _analysis()
    context["coverage"] *= 15
    analysis["assessments"] *= 3
    for item in analysis["assessments"]:
        item["interpretation"] = "Outlook changes may alter sentiment. " + "x" * 460
        item["what_to_watch"] = "Watch next official update. " + "x" * 270
    appendix = event_email_text({"event_context": context, "event_analysis": analysis})
    assert len(appendix) <= 1500
    assert "MSFT hypothesis: Outlook changes may alter sentiment." in appendix
    assert "Watch next: Watch next official update." in appendix
    assert "PARTIAL 15" in appendix
    assert "https://example.com/company-update" in appendix


def test_strict_schema_and_output_bounds():
    assert EVENT_ANALYSIS_SCHEMA["additionalProperties"] is False
    for analysis in (
        {**_analysis(), "orders": []},
        {**_analysis(), "coverage_note": "x" * 401},
        {**_analysis(), "assessments": _analysis()["assessments"] * 4},
    ):
        with pytest.raises(ValueError):
            validate_event_analysis(analysis, _context())


def test_unknown_coverage_and_invalid_ai_keep_deterministic_sources():
    context = _context()
    context["coverage"] = []
    fallback = fallback_event_analysis(context, "INVALID_SOURCE_IDS")
    assert fallback["assessments"] == []
    text = "\n".join(event_context_lines({"event_context": context, "event_analysis": {}}))
    assert "coverage UNKNOWN" in text and "no geopolitical risk" in text
    assert "Company update" in text and "https://example.com/company-update" in text
    assert "UNAVAILABLE_OR_INVALID" in text
    assert event_context_lines({}) == ()


def test_event_email_appendix_has_independent_bound_and_keeps_source_metadata():
    context, analysis = _context(), _analysis()
    analysis["assessments"][0].update(
        interpretation="Hypothesis " + "x" * 480,
        uncertainty="Unknown " + "x" * 280,
        what_to_watch="Observe " + "x" * 280,
    )
    report = {"event_context": context, "event_analysis": analysis}
    appendix = event_email_text(report)
    assert len(appendix) <= 1500
    assert "https://example.com/company-update" in appendix and "Company update" in appendix
    assert "2026-09-21T21:00:00Z" in appendix and "no geopolitical risk" in appendix


def _report_row():
    from datetime import UTC, date, datetime, timedelta
    from uuid import uuid4

    from swing_trading_assistant.advisor import _hash_json

    created = datetime(2065, 1, 3, 18, tzinfo=UTC)
    body = dict(
        signal_session=date(2065, 1, 2).isoformat(),
        as_of=(created - timedelta(hours=1)).isoformat(),
        executive_summary="Summary.",
        paper_activity_summary="No paper fills.",
        strategy_observations=["Research only."],
        risk_observations=[],
        data_quality_observations=[],
        next_review_actions=[],
        strategy_change_rationale="Insufficient sample.",
        candidate_notes=[],
    )
    return dict(
        id=uuid4(), signal_session=date(2065, 1, 2), as_of=created - timedelta(hours=1),
        strategy_id="champion_trend_pullback", strategy_version="test",
        source_set_hash="a" * 64, report_hash=_hash_json(body), report=body,
        created_at=created, model="test", prompt_version=uuid4().hex,
        reasoning_effort="high", response_id=uuid4().hex, input_tokens=0, output_tokens=0,
    )


def test_email_preserves_existing_core_and_appends_event_context():
    from swing_trading_assistant.notifier import render_advisor_email

    row = _report_row()
    _, original = render_advisor_email(row)
    row["report"].update(event_context=_context(), event_analysis=_analysis())
    _, updated = render_advisor_email(row)
    assert updated.startswith(original + "\n\nEVENT CONTEXT")
    assert len(updated) <= len(original) + 1500


def test_followup_remains_incomplete_until_five_observed_sessions():
    context = _context()
    context["prior_assessments"] = [
        {
            "forecast_anchor": "2026-09-14T22:00:00Z",
            "assessments": [
                {
                    "symbol": "MSFT",
                    "subsequent_price_path": {
                        "status": "INCOMPLETE",
                        "observed_sessions": 2,
                        "checkpoint_at": "2026-09-22T20:00:00Z",
                        "raw_price_change_fraction": "0.5",
                    },
                }
            ],
        }
    ]
    text = "\n".join(event_context_lines({"event_context": context, "event_analysis": _analysis()}))
    assert "Follow-up MSFT: INCOMPLETE (2/5 sessions)" in text
    assert "not forecast accuracy or causal attribution" in text
    assert "50.0000%" not in text
    assert "Scheduled macro calendar: UNKNOWN" in text


def test_complete_followup_is_labeled_raw_unadjusted_not_a_prediction():
    context = _context()
    dates = [f"2026-09-{day}" for day in (15, 16, 17, 18, 21)]
    context["prior_assessments"] = [
        {
            "forecast_anchor": "2026-09-14T22:00:00Z",
            "assessments": [
                {
                    "symbol": "MSFT",
                    "subsequent_price_path": {
                        "status": "COMPLETE",
                        "observed_sessions": 5,
                        "expected_sessions": dates,
                        "bars": [{"session": day} for day in dates],
                        "checkpoint_at": "2026-09-21T20:00:00Z",
                        "raw_price_change_fraction": "0.02",
                    },
                }
            ],
        }
    ]
    text = "\n".join(event_context_lines({"event_context": context, "event_analysis": _analysis()}))
    assert "Raw next-full-session open to fifth close change: 2.0000%" in text
    assert "Price basis: UNKNOWN; not forecast accuracy" in text
