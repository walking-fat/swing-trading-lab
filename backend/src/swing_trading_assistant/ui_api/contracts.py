"""First UI contracts: pure projections, without HTTP or execution authority.

These models are the executable contract for frontend fixtures and later FastAPI
responses. They do not register routes, read a database, or authenticate callers.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from swing_trading_assistant.opportunities import Opportunity, OpportunitySnapshot


class UiContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class UiGuidanceView(UiContract):
    """Real-account eligibility is not implemented, rather than a negative verdict."""

    schema_version: Literal["ui-guidance-v1"] = "ui-guidance-v1"
    generated_at: AwareDatetime
    availability: Literal["NOT_ASSESSED"] = "NOT_ASSESSED"
    freshness: Literal["NOT_APPLICABLE"] = "NOT_APPLICABLE"
    reason_codes: tuple[Literal["REAL_ACCOUNT_ELIGIBILITY_NOT_IMPLEMENTED"]] = (
        "REAL_ACCOUNT_ELIGIBILITY_NOT_IMPLEMENTED",
    )
    assessed_at: None = None
    policy_version: None = None
    items: tuple[()] = ()
    execution_authority: Literal[False] = False


class UiPaperPlanView(UiContract):
    plan_id: UUID
    status: Literal[
        "PLAN_PENDING", "PLAN_CANCELED", "PLAN_EXPIRED", "ENTRY_PENDING",
        "ENTRY_SUBMITTED", "FILL_RECORDED", "ENTRY_CANCELED", "ENTRY_EXPIRED",
        "ENTRY_REJECTED", "UNKNOWN",
    ]
    checked_at: AwareDatetime


class UiOpportunityView(Opportunity):
    """Existing validated research plus explicit absence of a current-price check."""

    price_check: Literal["NOT_CHECKED"] = "NOT_CHECKED"
    market_observation: None = None
    paper_plan: UiPaperPlanView | None = None


class UiOpportunitiesView(UiContract):
    schema_version: Literal["ui-opportunities-v1"] = "ui-opportunities-v1"
    generated_at: AwareDatetime
    availability: Literal["AVAILABLE", "EMPTY", "UNAVAILABLE"]
    # The source contract verifies signal lineage, not live price freshness.
    freshness: Literal["UNKNOWN"] = "UNKNOWN"
    reason_codes: tuple[str, ...] = Field(max_length=8)
    source_checked_at: AwareDatetime | None = None
    source_as_of: None = None
    signal_session: date | None = None
    strategy_id: str | None = Field(default=None, max_length=200)
    strategy_version: str | None = Field(default=None, max_length=200)
    evaluated_symbols: int | None = Field(default=None, ge=0, le=100)
    total: int | None = Field(default=None, ge=0, le=100)
    active_total: int | None = Field(default=None, ge=0, le=100)
    items: tuple[UiOpportunityView, ...] = Field(default=(), max_length=100)
    latest_price_verified: Literal[False] = False
    research_only: Literal[True] = True
    real_account_action: Literal["NOT_ASSESSED"] = "NOT_ASSESSED"
    execution_authority: Literal[False] = False

    @model_validator(mode="after")
    def _validate_counts_and_availability(self) -> Self:
        if self.availability == "UNAVAILABLE":
            if self.items or any(
                value is not None
                for value in (
                    self.evaluated_symbols,
                    self.total,
                    self.active_total,
                )
            ):
                raise ValueError("Unknown evidence must not supply zero or positive counts.")
            return self
        if self.source_checked_at is None or self.source_checked_at != self.generated_at:
            raise ValueError("Current opportunity status requires a same-evaluation source.")
        if self.evaluated_symbols is None or self.evaluated_symbols < len(self.items):
            raise ValueError("Known list requires a sufficient evaluated population.")
        if self.total != len(self.items) or self.active_total != _active_count(self.items):
            raise ValueError("Opportunity counts must match item states.")
        if (self.availability == "EMPTY") != (len(self.items) == 0):
            raise ValueError("Empty is a complete, verified absence of source records.")
        return self


def _active_count(items: tuple[UiOpportunityView, ...]) -> int:
    return sum(
        item.entry_status
        in {
            "UPCOMING",
            "WINDOW_OPEN_PRICE_UNCHECKED",
            "BETWEEN_SESSIONS",
        }
        for item in items
    )


def build_guidance_view(*, now: datetime) -> UiGuidanceView:
    return UiGuidanceView(generated_at=now)


def build_opportunities_view(
    snapshot: OpportunitySnapshot | None,
    *,
    now: datetime,
) -> UiOpportunitiesView:
    """Project a source evaluated at `now`; never refresh old evidence by relabeling it.

    The caller must evaluate the existing repository at the same cutoff. A cached
    snapshot could miss new invalidation or strategy activation, so it is unavailable
    until re-evaluated, even if its time windows still appear open.
    """

    def unavailable(reason: str) -> UiOpportunitiesView:
        return UiOpportunitiesView(
            generated_at=now,
            availability="UNAVAILABLE",
            reason_codes=(reason,),
        )

    if snapshot is None:
        return unavailable("SIGNAL_COHORT_NOT_AVAILABLE")
    if snapshot.status != "AVAILABLE":
        return unavailable("SIGNAL_EVIDENCE_UNVERIFIED")
    if snapshot.generated_at != now:
        return unavailable("SIGNAL_SOURCE_REQUIRES_REEVALUATION")
    items = tuple(UiOpportunityView.model_validate(item.model_dump()) for item in snapshot.items)
    return UiOpportunitiesView(
        generated_at=now,
        availability="AVAILABLE" if items else "EMPTY",
        reason_codes=("CURRENT_PRICE_NOT_CHECKED",),
        source_checked_at=snapshot.generated_at,
        signal_session=snapshot.signal_session,
        strategy_id=snapshot.strategy_id,
        strategy_version=snapshot.strategy_version,
        evaluated_symbols=snapshot.evaluated_symbols,
        total=len(items),
        active_total=_active_count(items),
        items=items,
    )
