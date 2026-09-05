"""Fail-closed qualification for a Paper-only strategy signal drought."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

MINIMUM_SIGNAL_STARVATION_SESSIONS = 10
STARVATION_SCHEMA_VERSION = "paper-strategy-starvation-v1"
EXECUTION_STARVATION_REASON = "PER_SESSION_EXECUTION_HEALTH_EVIDENCE_UNAVAILABLE"

StarvationStatus = Literal["STARVED", "NOT_STARVED", "NOT_ASSESSABLE"]


@dataclass(frozen=True, slots=True)
class SignalStarvationWindow:
    closed_market_sessions: int
    fully_evaluated_sessions: int
    latest_session_matches_report: bool
    candidate_evaluations: int
    quarantined_evaluations: int

    def __post_init__(self) -> None:
        counts = (
            self.closed_market_sessions,
            self.fully_evaluated_sessions,
            self.candidate_evaluations,
            self.quarantined_evaluations,
        )
        if any(isinstance(value, bool) or value < 0 for value in counts):
            raise ValueError("Signal-starvation counts must be non-negative integers.")
        if not isinstance(self.latest_session_matches_report, bool):
            raise ValueError("Signal-starvation current-session evidence is invalid.")

    def evidence_value(self) -> dict[str, int | bool]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PaperStrategyStarvationAssessment:
    signal_status: StarvationStatus
    signal_reason_codes: tuple[str, ...]
    signal_window: SignalStarvationWindow

    def evidence_value(self) -> dict[str, object]:
        return {
            "schema_version": STARVATION_SCHEMA_VERSION,
            "signal_starvation": {
                "status": self.signal_status,
                "reason_codes": list(self.signal_reason_codes),
                "window": self.signal_window.evidence_value(),
            },
            "execution_starvation": {
                "status": "NOT_ASSESSABLE",
                "reason_codes": [EXECUTION_STARVATION_REASON],
            },
        }


def assess_paper_strategy_starvation(
    window: SignalStarvationWindow,
) -> PaperStrategyStarvationAssessment:
    """Classify signal drought only; execution drought lacks durable health facts."""
    reasons = signal_starvation_reason_codes(window)
    unassessable = {
        "SIGNAL_STARVATION_WINDOW_TOO_SHORT",
        "SIGNAL_STARVATION_WINDOW_NOT_CURRENT",
        "SIGNAL_STARVATION_POPULATION_INCOMPLETE",
        "SIGNAL_STARVATION_HAS_QUARANTINED_EVALUATION",
    }
    status: StarvationStatus
    if unassessable.intersection(reasons):
        status = "NOT_ASSESSABLE"
    elif "SIGNAL_STARVATION_HAS_CANDIDATE" in reasons:
        status = "NOT_STARVED"
    else:
        status = "STARVED"
    return PaperStrategyStarvationAssessment(status, reasons, window)


def signal_starvation_reason_codes(
    window: SignalStarvationWindow,
) -> tuple[str, ...]:
    """Return why a window cannot prove a complete Paper signal drought."""
    reasons: list[str] = []
    if window.closed_market_sessions < MINIMUM_SIGNAL_STARVATION_SESSIONS:
        reasons.append("SIGNAL_STARVATION_WINDOW_TOO_SHORT")
    if not window.latest_session_matches_report:
        reasons.append("SIGNAL_STARVATION_WINDOW_NOT_CURRENT")
    if window.fully_evaluated_sessions != window.closed_market_sessions:
        reasons.append("SIGNAL_STARVATION_POPULATION_INCOMPLETE")
    if window.quarantined_evaluations:
        reasons.append("SIGNAL_STARVATION_HAS_QUARANTINED_EVALUATION")
    if window.candidate_evaluations:
        reasons.append("SIGNAL_STARVATION_HAS_CANDIDATE")
    return tuple(reasons)
