"""Durable planner task outcome, separate from process liveness."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal


@dataclass(frozen=True, slots=True)
class PlanOnlyRuntimeState:
    outcome: Literal["FAILURE", "PROGRESS", "SUCCESS"]
    updated_at: datetime
    retry_after: datetime
    signal_session: date | None = None
    nomination_coverage_complete: bool = True

    def __post_init__(self) -> None:
        if self.outcome not in {"FAILURE", "PROGRESS", "SUCCESS"}:
            raise ValueError("Unknown planner task outcome.")
        if (self.updated_at.tzinfo is None or self.retry_after.tzinfo is None
                or self.retry_after < self.updated_at):
            raise ValueError("Invalid planner task timestamps.")
        if type(self.nomination_coverage_complete) is not bool:
            raise ValueError("Invalid planner coverage state.")
        if self.outcome == "SUCCESS" and self.signal_session is None:
            raise ValueError("Planner success requires a signal session.")
        if self.outcome != "SUCCESS" and not self.nomination_coverage_complete:
            raise ValueError("Coverage degradation requires completed planner output.")
