from __future__ import annotations

from dataclasses import replace

import pytest

from swing_trading_assistant.strategy.signal_starvation import (
    EXECUTION_STARVATION_REASON,
    MINIMUM_SIGNAL_STARVATION_SESSIONS,
    STARVATION_SCHEMA_VERSION,
    SignalStarvationWindow,
    assess_paper_strategy_starvation,
    signal_starvation_reason_codes,
)


def _window(**changes: object) -> SignalStarvationWindow:
    value = SignalStarvationWindow(
        closed_market_sessions=MINIMUM_SIGNAL_STARVATION_SESSIONS,
        fully_evaluated_sessions=MINIMUM_SIGNAL_STARVATION_SESSIONS,
        latest_session_matches_report=True,
        candidate_evaluations=0,
        quarantined_evaluations=0,
    )
    return replace(value, **changes)


def test_complete_ten_session_signal_drought_qualifies() -> None:
    assert signal_starvation_reason_codes(_window()) == ()
    assessment = assess_paper_strategy_starvation(_window())
    assert assessment.signal_status == "STARVED"
    assert assessment.evidence_value() == {
        "schema_version": STARVATION_SCHEMA_VERSION,
        "signal_starvation": {
            "status": "STARVED",
            "reason_codes": [],
            "window": _window().evidence_value(),
        },
        "execution_starvation": {
            "status": "NOT_ASSESSABLE",
            "reason_codes": [EXECUTION_STARVATION_REASON],
        },
    }


@pytest.mark.parametrize(
    ("changes", "reason"),
    (
        (
            {"closed_market_sessions": MINIMUM_SIGNAL_STARVATION_SESSIONS - 1},
            "SIGNAL_STARVATION_WINDOW_TOO_SHORT",
        ),
        (
            {"fully_evaluated_sessions": MINIMUM_SIGNAL_STARVATION_SESSIONS - 1},
            "SIGNAL_STARVATION_POPULATION_INCOMPLETE",
        ),
        (
            {"latest_session_matches_report": False},
            "SIGNAL_STARVATION_WINDOW_NOT_CURRENT",
        ),
        (
            {"quarantined_evaluations": 1},
            "SIGNAL_STARVATION_HAS_QUARANTINED_EVALUATION",
        ),
        ({"candidate_evaluations": 1}, "SIGNAL_STARVATION_HAS_CANDIDATE"),
    ),
)
def test_signal_starvation_fails_closed_at_every_boundary(
    changes: dict[str, object], reason: str
) -> None:
    assert reason in signal_starvation_reason_codes(_window(**changes))


def test_negative_or_boolean_counts_are_rejected() -> None:
    for changes in ({"candidate_evaluations": -1}, {"closed_market_sessions": True}):
        with pytest.raises(ValueError, match="non-negative integers"):
            _window(**changes)


def test_candidate_drought_and_incomplete_evidence_have_distinct_statuses() -> None:
    candidate = assess_paper_strategy_starvation(_window(candidate_evaluations=1))
    incomplete = assess_paper_strategy_starvation(
        _window(fully_evaluated_sessions=MINIMUM_SIGNAL_STARVATION_SESSIONS - 1)
    )

    assert candidate.signal_status == "NOT_STARVED"
    assert incomplete.signal_status == "NOT_ASSESSABLE"
