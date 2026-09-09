"""First UI read endpoints. Remote exposure requires the separate identity milestone."""

from datetime import UTC, datetime

from fastapi import APIRouter, Response
from sqlalchemy.exc import SQLAlchemyError

from swing_trading_assistant.config import Settings
from swing_trading_assistant.opportunities import OpportunityError, latest_signal_opportunities
from swing_trading_assistant.ui_api.contracts import (
    UiGuidanceView,
    UiOpportunitiesView,
    build_guidance_view,
    build_opportunities_view,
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
