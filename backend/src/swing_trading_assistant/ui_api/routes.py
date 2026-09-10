"""First UI read endpoints. Remote exposure requires the separate identity milestone."""

from datetime import UTC, date, datetime
from functools import lru_cache
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.opportunities import OpportunityError, PostgresOpportunityRepository
from swing_trading_assistant.review import StrategyReviewError
from swing_trading_assistant.ui_api.context import (
    FunnelView,
    PostgresContextRepository,
    StrategyView,
    SystemView,
    read_funnel,
)
from swing_trading_assistant.ui_api.contracts import (
    UiGuidanceView,
    UiOpportunitiesView,
    build_guidance_view,
    build_opportunities_view,
)
from swing_trading_assistant.ui_api.paper_context import with_paper_plans
from swing_trading_assistant.ui_api.positions import (
    PositionDetailView,
    PositionsView,
    PostgresPositionsRepository,
    unavailable_positions,
)
from swing_trading_assistant.ui_api.reports import (
    PostgresReportsRepository,
    ReportsView,
    decode_cursor,
)

router = APIRouter(prefix="/api/v1", tags=["UI read models"])


@lru_cache(maxsize=1)
def ui_session_factory() -> sessionmaker[Session]:
    return build_session_factory(Settings.from_env())


@router.get("/guidance", response_model=UiGuidanceView)
def guidance() -> UiGuidanceView:
    return build_guidance_view(now=datetime.now(UTC))


@router.get(
    "/opportunities",
    response_model=UiOpportunitiesView,
    responses={503: {"model": UiOpportunitiesView}},
)
def opportunities(response: Response) -> UiOpportunitiesView:
    now = datetime.now(UTC)
    try:
        source = PostgresOpportunityRepository(ui_session_factory()).latest(now=now)
        view = build_opportunities_view(source, now=now)
        view = with_paper_plans(ui_session_factory(), view, now=now)
    except (SQLAlchemyError, OpportunityError, ValueError):
        # Never send database/provider diagnostics to the browser.
        view = UiOpportunitiesView(
            generated_at=now,
            availability="UNAVAILABLE",
            reason_codes=("SIGNAL_SOURCE_UNAVAILABLE",),
        )
    if view.availability == "UNAVAILABLE":
        response.status_code = 503
    return view


@lru_cache(maxsize=1)
def positions_repository() -> PostgresPositionsRepository:
    return PostgresPositionsRepository(ui_session_factory())


@router.get("/positions", response_model=PositionsView, responses={503: {"model": PositionsView}})
def positions(response: Response) -> PositionsView:
    now = datetime.now(UTC)
    try:
        view = positions_repository().latest(now=now)
    except (SQLAlchemyError, ValueError):
        view = unavailable_positions(now, "POSITION_SOURCE_UNAVAILABLE")
    if view.availability == "UNAVAILABLE":
        response.status_code = 503
    return view


@router.get(
    "/positions/{position_id}",
    response_model=PositionDetailView | PositionsView,
    responses={503: {"model": PositionsView}},
)
def position_detail(position_id: UUID, response: Response) -> PositionDetailView | PositionsView:
    view = positions(response)
    if view.availability == "UNAVAILABLE":
        return view
    for item in view.items:
        if item.position_id == position_id:
            return PositionDetailView(
                generated_at=view.generated_at,
                freshness=view.freshness,
                fresh_until=view.fresh_until,
                reconciliation=view.reconciliation,
                position=item,
            )
    raise HTTPException(status_code=404, detail="Position not found in current snapshot")


@lru_cache(maxsize=1)
def reports_repository() -> PostgresReportsRepository:
    return PostgresReportsRepository(ui_session_factory())


def read_reports(
    response: Response,
    *,
    limit: int,
    cursor: str | None = None,
    session_date: date | None = None,
    report_id: UUID | None = None,
    detail: bool = False,
) -> ReportsView:
    now = datetime.now(UTC)
    if cursor:
        try:
            decode_cursor(cursor, now)
        except ValueError as error:
            raise HTTPException(status_code=422, detail="Invalid page cursor") from error
    try:
        return reports_repository().read(
            now=now,
            limit=limit,
            cursor=cursor,
            session_date=session_date,
            report_id=report_id,
            detail=detail,
        )
    except (SQLAlchemyError, ValueError, KeyError, TypeError):
        response.status_code = 503
        return ReportsView(generated_at=now, availability="UNAVAILABLE")


@router.get("/analyses/latest", response_model=ReportsView, responses={503: {"model": ReportsView}})
def latest_analysis(response: Response) -> ReportsView:
    return read_reports(response, limit=1, detail=True)


@router.get("/daily-reviews", response_model=ReportsView, responses={503: {"model": ReportsView}})
def daily_reviews(
    response: Response,
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = Query(None, max_length=512),
) -> ReportsView:
    return read_reports(response, limit=limit, cursor=cursor)


@router.get(
    "/daily-reviews/{session_date}",
    response_model=ReportsView,
    responses={503: {"model": ReportsView}},
)
def daily_review(
    session_date: date, response: Response, report_id: UUID | None = None
) -> ReportsView:
    view = read_reports(
        response, limit=1, session_date=session_date, report_id=report_id, detail=True
    )
    if view.availability == "EMPTY":
        raise HTTPException(status_code=404, detail="Report not found")
    return view


@lru_cache(maxsize=1)
def context_repository() -> PostgresContextRepository:
    return PostgresContextRepository(ui_session_factory())


@router.get("/strategy", response_model=StrategyView, responses={503: {"model": StrategyView}})
def strategy(response: Response) -> StrategyView:
    now = datetime.now(UTC)
    try:
        view = context_repository().strategy(now=now)
    except (SQLAlchemyError, StrategyReviewError, ValueError, KeyError, TypeError):
        view = StrategyView(generated_at=now, availability="UNAVAILABLE")
    if view.availability == "UNAVAILABLE":
        response.status_code = 503
    return view


@router.get("/system", response_model=SystemView, responses={503: {"model": SystemView}})
def system(response: Response) -> SystemView:
    now = datetime.now(UTC)
    try:
        return context_repository().system(now=now)
    except (SQLAlchemyError, ValueError, KeyError, TypeError):
        response.status_code = 503
        return SystemView(generated_at=now, availability="UNAVAILABLE")


@router.get("/funnel", response_model=FunnelView, responses={503: {"model": FunnelView}})
def funnel(response: Response) -> FunnelView:
    now = datetime.now(UTC)
    try:
        view = read_funnel(ui_session_factory(), now=now)
    except (SQLAlchemyError, OpportunityError, ValueError, KeyError, TypeError):
        view = FunnelView(generated_at=now, availability="UNAVAILABLE")
    if view.availability == "UNAVAILABLE":
        response.status_code = 503
    return view
