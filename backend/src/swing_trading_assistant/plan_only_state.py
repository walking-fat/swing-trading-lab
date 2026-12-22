"""Durable planner task outcome, separate from process liveness."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

# Durable Champion output status for one signal session and population.
# VERIFIED: complete, attributable, unquarantined output (the only completion).
# PUBLISHED_WITH_LATER_INPUT_CONFLICT: the same complete output was published
#   and verifiable before any EVALUATION_INPUT_CONFLICT_QUARANTINED audit was
#   recorded for it (a later recompute met revised provider bars). The
#   published rows and plans are unchanged and the audit stays visible; the
#   planner reports this as degraded and never recomputes the session.
# INCOMPLETE: anything else (missing, partial, corrupt or conflicted at publish).
CHAMPION_OUTPUT_VERIFIED = "VERIFIED"
CHAMPION_OUTPUT_LATER_CONFLICT = "PUBLISHED_WITH_LATER_INPUT_CONFLICT"
CHAMPION_OUTPUT_INCOMPLETE = "INCOMPLETE"

# Planner report reason codes for a COMPLETE task with a degraded, non-Champion
# part. Health classifies them as degraded warnings (never critical, never mailed).
CHAMPION_CONFLICT_AFTER_PUBLICATION = "PLAN_ONLY_CHAMPION_INPUT_CONFLICT_AFTER_PUBLICATION"
POST_PUBLICATION_STEP_FAILED = "PLAN_ONLY_POST_PUBLICATION_STEP_FAILED"
# Shadow planning for the signal session failed once and a bounded retry is
# pending (informational), or failed repeatedly / closed for the session (degraded).
SHADOW_PLANNING_RETRY_PENDING = "SHADOW_PLANNING_RETRY_PENDING"
SHADOW_PLANNING_FAILED_CLOSED = "SHADOW_PLANNING_FAILED_CLOSED"
# W-47 Part B (20.8.2 item 3): the session's stored universe release is not bound to this
# publisher's cut marker (another identity's, or unbound). Nothing is evaluated or
# published for the session; the next session proceeds.
RELEASE_BINDING_REFUSED = "PLAN_ONLY_RELEASE_BINDING_REFUSED"
PLANNER_DEGRADED_REASON_CODES = (
    CHAMPION_CONFLICT_AFTER_PUBLICATION,
    POST_PUBLICATION_STEP_FAILED,
    SHADOW_PLANNING_RETRY_PENDING,
    SHADOW_PLANNING_FAILED_CLOSED,
    RELEASE_BINDING_REFUSED,
)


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
