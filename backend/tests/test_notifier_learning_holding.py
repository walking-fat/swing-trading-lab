"""Dated report evidence and holding semantics survive the compact email budget."""

from copy import deepcopy
from datetime import timedelta

import pytest
from test_holding_recommendations import NOW, _holding

from swing_trading_assistant.notifier import (
    _format_owner_recommendations,
    _paper_learning_lines,
    _render_email_html,
    render_advisor_email,
)
from swing_trading_assistant.opportunities import Opportunity, OpportunitySnapshot
from swing_trading_assistant.recommendations import (
    effective_recommendation_snapshot,
    parse_recommendation_snapshot,
)


def _row():
    return {
        "signal_session": NOW.date(), "strategy_id": "test", "strategy_version": "v1",
        "model": "test-model", "input_tokens": 12, "output_tokens": 3,
        "report": {"owner_recommendations": _holding().as_json_value(),
                   "executive_summary": "Paper position remains held."},
    }


def _activity():
    return {
        "schema_version": "learning-activity-v1", "as_of": NOW.isoformat(),
        "strategy_id": "test", "strategy_version": "v1", "week_start": "2026-09-14T04:00:00Z",
        "weekly_counts": {
            "new_saved_hypotheses": 2, "unique_hypotheses_replayed": 1,
            "persisted_replay_attempts": 3, "terminal_replay_attempts": 2,
            "new_prospective_programs": 1, "first_completed_prospective_programs": 0,
        },
        "last_saved_daily_report": {"recorded_at": NOW.isoformat(), "model": "test-model",
                                    "reasoning_effort": "medium"},
        "last_saved_hypothesis": None, "paid_call_count": None,
    }


def _critique():
    return {
        "verdict": "KEEP", "assessment": "Keep current rules while evidence matures.",
        "supporting_evidence": ["Existing evidence is reproducible."],
        "counterevidence": ["Few completed lifecycles."],
        "limitations": ["No verified net return evidence."],
        "next_experiment": {"hypothesis": "Measure cancellation timing", "comparator": "Base",
                            "measurement": "Paired missed opportunities",
                            "checkpoint": "15 sessions"},
    }


def test_fresh_held_zero_available_is_not_no_position_or_protection_claim():
    _, body = render_advisor_email(_row(), now=NOW)
    assert "HOLD MSFT" in body
    assert "held 14 / available 0 / broker unavailable 14 sh as of" in body
    assert "exit lifecycle INITIAL_PROTECTION" in body
    assert "protection / reservation reason UNKNOWN" in body
    assert "expires " not in body and "valid from" not in body
    assert "protected 14" not in body


def test_lifecycle_revalidation_keeps_holding_but_does_not_refresh_old_quantities():
    snapshot = effective_recommendation_snapshot(
        _holding(), now=NOW + timedelta(minutes=11), current_state_verified=True,
    )
    _, body = render_advisor_email(_row(), effective_recommendations=snapshot)
    assert "HOLD MSFT" in body
    assert "current held / available / broker unavailable quantities UNKNOWN" in body
    assert "available 0" not in body and "expires " not in body


@pytest.mark.parametrize("action", ["HOLD", "SELL", "WATCH"])
def test_legacy_held_dates_do_not_render_as_entry_or_exit_urgency(action):
    saved = _holding().as_json_value()
    saved["items"][0].pop("holding_context")
    saved["items"][0].update(action=action,
                              valid_from="2026-09-09T18:00:00Z",
                              expires_at="2026-09-11T18:00:00Z")
    before = deepcopy(saved)
    body = "\n".join(_format_owner_recommendations(parse_recommendation_snapshot(saved), limit=8))
    assert "expires " not in body and "valid from" not in body
    assert "entry expiry does not exit holdings" in body
    assert "UNKNOWN (legacy report)" in body
    assert saved == before


def test_learning_legacy_unknown_is_not_zero_or_asserted_running_work():
    row = _row()
    row["report"]["sample_sufficient_for_strategy_change"] = True
    _, body = render_advisor_email(row)
    assert "Recorded learning activity: UNKNOWN" in body
    assert "absence of saved results is not zero calls" in body
    assert "Governor continues" not in body and "Closed-trade evidence: READY" not in body
    assert "bootstrap exploration and replay continue" not in body


def test_learning_counts_are_dated_distinct_and_not_paid_call_counts():
    row = _row()
    row["report"]["learning_activity"] = _activity()
    _, body = render_advisor_email(row, now=NOW)
    assert "Saved hypotheses=2; unique hypotheses replayed=1; persisted replay attempts=3" in body
    assert "first completed programs=0" in body
    assert "Recorded evidence as of 2026-09-15T18:00:00+00:00" in body
    assert "Source: advisor_reports, strategy_hypotheses, strategy_trials" in body
    assert "test-model / medium" in body
    assert "Paid provider calls: UNKNOWN" in body
    assert "eligibility / waiting reason: UNKNOWN" in body
    assert len(body) <= 4000


@pytest.mark.parametrize("field,value", [("strategy_version", "other"),
    ("as_of", "2026-09-16T18:00:00Z"), ("as_of", "2026-09-15T18:00:00"),
    ("schema_version", "unsupported")])
def test_unbound_or_future_activity_cannot_render_zero_counts(field, value):
    row = _row()
    row["report"]["learning_activity"] = {**_activity(), field: value}
    lines = "\n".join(_paper_learning_lines(row, row["report"], now=NOW))
    assert "Recorded learning activity: UNKNOWN" in lines
    assert "programs=0" not in lines


def test_malformed_or_missing_activity_count_is_unknown_not_zero():
    row = _row()
    activity = _activity()
    activity["weekly_counts"] = {"persisted_replay_attempts": True, "new_saved_hypotheses": -1}
    row["report"]["learning_activity"] = activity
    lines = "\n".join(_paper_learning_lines(row, row["report"], now=NOW))
    assert "Saved hypotheses=UNKNOWN" in lines
    assert "persisted replay attempts=UNKNOWN" in lines
    assert "programs=UNKNOWN" in lines


@pytest.mark.parametrize("verdict", ["KEEP", "CHANGE", "INCONCLUSIVE"])
def test_weekly_critique_is_research_only_not_activated(verdict):
    row = _row()
    row["report"].update(weekly_review={"as_of": NOW.isoformat()},
                         weekly_critique={**_critique(), "verdict": verdict})
    _, body = render_advisor_email(row)
    assert f"{verdict}: Keep current rules" in body
    assert "WEEKLY REVIEW — RESEARCH ONLY" in body
    assert "Proposed test (not activated)" in body
    assert "Counterevidence: Few completed lifecycles" in body
    assert "No strategy change or real-money trade is authorized" in body
    assert "<h2>WEEKLY REVIEW" in _render_email_html(body)


def test_weekly_budget_fallback_keeps_explicit_reason_without_fake_ai_completion():
    row = _row()
    row["report"]["weekly_critique"] = {
        "verdict": "INCONCLUSIVE", "assessment": "DAILY_BUDGET_EXHAUSTED: critique not called.",
        "supporting_evidence": [], "counterevidence": [], "next_experiment": None,
        "limitations": ["No AI assessment completed."],
    }
    _, body = render_advisor_email(row)
    assert "INCONCLUSIVE: DAILY_BUDGET_EXHAUSTED" in body
    assert "No AI assessment completed" in body
    assert "Proposed test" not in body


def test_ordinary_daily_asdict_null_weekly_critique_does_not_create_weekly_section():
    row = _row()
    row["report"]["weekly_critique"] = None
    _, body = render_advisor_email(row)
    assert "WEEKLY REVIEW" not in body
    assert "weekly critique is unavailable" not in body


def test_weekly_activity_and_caveats_survive_long_narrative_and_research_append():
    row = _row()
    row["report"].update(
        executive_summary="Long context " * 2000,
        strategy_observations=["Long strategy " * 2000] * 8,
        risk_observations=["Long risk " * 2000] * 8,
        learning_activity=_activity(), weekly_critique=_critique(),
    )
    research = OpportunitySnapshot.model_validate({
        "schema_version": "signal-opportunities-v1", "generated_at": NOW,
        "status": "UNVERIFIED", "reasons": ["EVIDENCE_UNAVAILABLE"], "items": [],
        "evaluated_symbols": 0,
    })
    _, body = render_advisor_email(row, now=NOW, signal_opportunities=research)
    assert len(body) <= 4000
    for retained in ("WEEKLY REVIEW — RESEARCH ONLY", "Counterevidence:", "Limits:",
                     "PAPER LEARNING", "Paid provider calls: UNKNOWN", "MANUAL_ONLY",
                     "verify real holdings and size manually", "no real order authorized",
                     "SIGNAL OPPORTUNITIES — CONDITIONAL RESEARCH ONLY", "No real-money BUY"):
        assert retained in body


def test_maximum_bounded_weekly_fields_and_four_research_items_keep_email_cap():
    row = _row()
    activity = _activity()
    for key in ("last_saved_daily_report", "last_saved_hypothesis"):
        activity[key] = {"recorded_at": NOW.isoformat(), "model": "M" * 100,
                         "reasoning_effort": "medium"}
    critique = _critique()
    critique.update(assessment="A" * 2000, supporting_evidence=["S" * 2000],
                     counterevidence=["C" * 2000], limitations=["L" * 2000],
                     next_experiment={key: "E" * 2000 for key in critique["next_experiment"]})
    row["report"].update(learning_activity=activity, weekly_critique=critique,
                         weekly_review={"schema_version": "weekly-review-v1",
                                        "as_of": NOW.isoformat(), "strategy_version": "V" * 100})
    # This unit fixture exercises rendering limits, not opportunity validation.
    items = tuple(Opportunity.model_construct(
        rank=rank, symbol="A" * 15, entry_status="WINDOW_OPEN_PRICE_UNCHECKED",
        entry_trigger="1" * 24, maximum_entry="2" * 24, initial_stop="3" * 24,
        expires_at=NOW + timedelta(days=2),
    ) for rank in range(1, 5))
    research = OpportunitySnapshot(generated_at=NOW, status="AVAILABLE", reasons=(),
                                   evaluated_symbols=100, items=items)
    _, body = render_advisor_email(row, now=NOW, signal_opportunities=research)
    assert len(body) <= 4000
    assert "WEEKLY REVIEW — RESEARCH ONLY" in body
    assert "MANUAL_ONLY" in body and "Paper only; no real order authorized" in body
    assert "Counterevidence:" in body and "Limits:" in body and "checkpoint=" in body


def test_unavailable_legacy_recommendations_still_show_weekly_budget_reason_and_activity():
    row = _row()
    row["report"] = {"learning_activity": _activity(),
                      "weekly_critique": {**_critique(), "verdict": "INCONCLUSIVE",
                                          "assessment": "Budget prevented AI critique."}}
    _, body = render_advisor_email(row, now=NOW)
    assert "RECOMMENDATIONS UNAVAILABLE" in body
    assert "INCONCLUSIVE: Budget prevented AI critique" in body
    assert "Saved hypotheses=2" in body
    assert "Paper only; no real order authorized" in body
