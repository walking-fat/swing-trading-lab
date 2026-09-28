from datetime import UTC, datetime

import pytest

from swing_trading_assistant.learning_health import assess_learning_health


def health(**overrides):
    values = dict(
        strategy_id="s",
        strategy_version="v",
        as_of=datetime(2026, 9, 25, tzinfo=UTC),
        population_complete=True,
        sample_sufficient=False,
        budget=dict(
            complete_recent_sessions=5,
            history_symbols=50,
            recent_attempts=0,
            sessions_since_attempt=5,
            last_attempt_at=None,
        ),
    )
    values.update(overrides)
    return assess_learning_health(**values)


def test_small_normal_trade_sample_can_research_but_never_promote():
    result = health()
    assert result["prerequisite_research_eligible"] is True
    assert result["research_eligible"] is False
    assert result["status"] == "PREREQUISITES_READY"
    assert result["promotion_sample_eligible"] is False
    assert result["promotion_eligible"] is False
    assert result["paper_authority"] is result["live_authority"] is False
    assert health(sample_sufficient=True)["promotion_eligible"] is False


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"population_complete": False}, "CURRENT_POPULATION_INCOMPLETE"),
        (
            {
                "budget": dict(
                    complete_recent_sessions=5,
                    history_symbols=49,
                    recent_attempts=0,
                    sessions_since_attempt=5,
                )
            },
            "REPLAY_HISTORY_INSUFFICIENT",
        ),
        (
            {
                "budget": dict(
                    complete_recent_sessions=5,
                    history_symbols=50,
                    attempts_this_week=3,
                )
            },
            "RESEARCH_WEEKLY_CYCLE_COMPLETE",
        ),
    ],
)
def test_waits_explain_next_condition_without_paid_calls(change, reason):
    result = health(**change)
    assert result["research_eligible"] is False
    assert reason in result["wait_reasons"]
    assert result["next_condition"]
    assert result["diagnostic_eligible"] is True


def test_incomplete_trades_remain_diagnostic_without_blocking_nonexecuting_research():
    result = health(incomplete_trades=1)
    assert result["prerequisite_research_eligible"] is True
    assert result["research_eligible"] is False
    assert result["promotion_sample_eligible"] is False
    assert result["data_quality_warnings"] == ["EXECUTED_TRADE_EVIDENCE_INCOMPLETE"]
    assert "reserve shared model budget" in result["next_condition"]


def test_weekly_cycle_allows_three_attempts_regardless_of_closed_trades():
    # Two attempts already this week and only one session since the last one:
    # the weekly cycle still has budget; the closed-trade gate is promotion-only.
    result = health(budget=dict(
        complete_recent_sessions=5, history_symbols=50, recent_attempts=2,
        sessions_since_attempt=1, attempts_this_week=2,
    ))
    assert result["prerequisite_research_eligible"] is True
    assert result["research_cadence"]["attempts_per_cycle"] == 3
    assert result["research_cadence"]["closed_trade_gate"] == "PROMOTION_ONLY"
