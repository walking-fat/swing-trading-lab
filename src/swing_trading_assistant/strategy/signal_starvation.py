"""Fail-closed qualification for a Paper-only strategy signal drought."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

MINIMUM_SIGNAL_STARVATION_SESSIONS = 10
EARLY_DIAGNOSTIC_SIGNAL_STARVATION_SESSIONS = 5
STARVATION_SCHEMA_VERSION = "paper-strategy-starvation-v1"
EXECUTION_STARVATION_REASON = "PER_SESSION_EXECUTION_HEALTH_EVIDENCE_UNAVAILABLE"

StarvationStatus = Literal["STARVED", "NOT_STARVED", "NOT_ASSESSABLE"]
EarlyDiagnosticStatus = Literal["READY", "NOT_READY", "NOT_ASSESSABLE"]


@dataclass(frozen=True, slots=True)
class SignalStarvationWindow:
    closed_market_sessions: int
    fully_evaluated_sessions: int
    latest_session_matches_report: bool
    candidate_evaluations: int
    quarantined_evaluations: int
    published_plans: int = 0

    def __post_init__(self) -> None:
        counts = (
            self.closed_market_sessions,
            self.fully_evaluated_sessions,
            self.candidate_evaluations,
            self.quarantined_evaluations,
            self.published_plans,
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


@dataclass(frozen=True, slots=True)
class EarlySignalDiagnosticAssessment:
    status: EarlyDiagnosticStatus
    reason_codes: tuple[str, ...]
    window: SignalStarvationWindow

    def evidence_value(self) -> dict[str, object]:
        return {
            "status": self.status,
            "reason_codes": list(self.reason_codes),
            "minimum_sessions": EARLY_DIAGNOSTIC_SIGNAL_STARVATION_SESSIONS,
            "promotable": False,
            "window": self.window.evidence_value(),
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
    elif {
        "SIGNAL_STARVATION_HAS_CANDIDATE",
        "SIGNAL_STARVATION_HAS_PUBLISHED_PLAN",
    }.intersection(reasons):
        status = "NOT_STARVED"
    else:
        status = "STARVED"
    return PaperStrategyStarvationAssessment(status, reasons, window)


def assess_early_signal_diagnostic(
    window: SignalStarvationWindow,
) -> EarlySignalDiagnosticAssessment:
    """Admit early replay diagnosis without granting Paper-promotion authority."""
    reasons = _signal_drought_reason_codes(
        window,
        minimum_sessions=EARLY_DIAGNOSTIC_SIGNAL_STARVATION_SESSIONS,
        window_too_short="EARLY_DIAGNOSTIC_WINDOW_TOO_SHORT",
    )
    unassessable = {
        "EARLY_DIAGNOSTIC_WINDOW_TOO_SHORT",
        "SIGNAL_STARVATION_WINDOW_NOT_CURRENT",
        "SIGNAL_STARVATION_POPULATION_INCOMPLETE",
        "SIGNAL_STARVATION_HAS_QUARANTINED_EVALUATION",
    }
    status: EarlyDiagnosticStatus
    if unassessable.intersection(reasons):
        status = "NOT_ASSESSABLE"
    elif {
        "SIGNAL_STARVATION_HAS_CANDIDATE",
        "SIGNAL_STARVATION_HAS_PUBLISHED_PLAN",
    }.intersection(reasons):
        status = "NOT_READY"
    else:
        status = "READY"
    return EarlySignalDiagnosticAssessment(status, reasons, window)


def signal_starvation_reason_codes(
    window: SignalStarvationWindow,
) -> tuple[str, ...]:
    """Return why a window cannot prove a complete Paper signal drought."""
    return _signal_drought_reason_codes(
        window,
        minimum_sessions=MINIMUM_SIGNAL_STARVATION_SESSIONS,
        window_too_short="SIGNAL_STARVATION_WINDOW_TOO_SHORT",
    )


def _signal_drought_reason_codes(
    window: SignalStarvationWindow,
    *,
    minimum_sessions: int,
    window_too_short: str,
) -> tuple[str, ...]:
    reasons: list[str] = []
    if window.closed_market_sessions < minimum_sessions:
        reasons.append(window_too_short)
    if not window.latest_session_matches_report:
        reasons.append("SIGNAL_STARVATION_WINDOW_NOT_CURRENT")
    if window.fully_evaluated_sessions != window.closed_market_sessions:
        reasons.append("SIGNAL_STARVATION_POPULATION_INCOMPLETE")
    if window.quarantined_evaluations:
        reasons.append("SIGNAL_STARVATION_HAS_QUARANTINED_EVALUATION")
    if window.candidate_evaluations:
        reasons.append("SIGNAL_STARVATION_HAS_CANDIDATE")
    if window.published_plans:
        reasons.append("SIGNAL_STARVATION_HAS_PUBLISHED_PLAN")
    return tuple(reasons)
