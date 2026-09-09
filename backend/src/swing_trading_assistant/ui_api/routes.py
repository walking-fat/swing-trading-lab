"""First UI read endpoints. Remote exposure requires the separate identity milestone."""

from datetime import UTC, datetime
from functools import lru_cache
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from sqlalchemy.exc import SQLAlchemyError

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.opportunities import OpportunityError, latest_signal_opportunities
from swing_trading_assistant.ui_api.contracts import (
    UiGuidanceView,
    UiOpportunitiesView,
    build_guidance_view,
    build_opportunities_view,
)
from swing_trading_assistant.ui_api.positions import (
    PositionDetailView,
    PositionsView,
    PostgresPositionsRepository,
    unavailable_positions,
)

router = APIRouter(prefix="/api/v1", tags=["UI read models"])


@router.get("/guidance", response_model=UiGuidanceView)
def guidance() -> UiGuidanceView:
    return build_guidance_view(now=datetime.now(UTC))


@router.get(
    "/opportunities", response_model=UiOpportunitiesView,
    responses={503: {"model": UiOpportunitiesView}},
)
def opportunities(response: Response) -> UiOpportunitiesView:
    now = datetime.now(UTC)
    try:
        source = latest_signal_opportunities(Settings.from_env(), now=now)
        view = build_opportunities_view(source, now=now)
    except (SQLAlchemyError, OpportunityError, ValueError):
        # Never send database/provider diagnostics to the browser.
        view = UiOpportunitiesView(
            generated_at=now, availability="UNAVAILABLE",
            reason_codes=("SIGNAL_SOURCE_UNAVAILABLE",),
        )
    if view.availability == "UNAVAILABLE":
        response.status_code = 503
    return view


@lru_cache(maxsize=1)
def positions_repository() -> PostgresPositionsRepository:
    return PostgresPositionsRepository(build_session_factory(Settings.from_env()))


@router.get("/positions", response_model=PositionsView,
            responses={503: {"model": PositionsView}})
def positions(response: Response) -> PositionsView:
    now = datetime.now(UTC)
    try:
        view = positions_repository().latest(now=now)
    except (SQLAlchemyError, ValueError):
        view = unavailable_positions(now, "POSITION_SOURCE_UNAVAILABLE")
    if view.availability == "UNAVAILABLE":
        response.status_code = 503
    return view


@router.get("/positions/{position_id}", response_model=PositionDetailView | PositionsView,
            responses={503: {"model": PositionsView}})
def position_detail(position_id: UUID, response: Response) -> PositionDetailView | PositionsView:
    view = positions(response)
    if view.availability == "UNAVAILABLE":
        return view
    for item in view.items:
        if item.position_id == position_id:
            return PositionDetailView(generated_at=view.generated_at, freshness=view.freshness,
                                      fresh_until=view.fresh_until,
                                      reconciliation=view.reconciliation, position=item)
    raise HTTPException(status_code=404, detail="Position not found in current snapshot")
