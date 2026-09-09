"""Small projections of persisted strategy and operational evidence."""

from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import AwareDatetime, Field
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.opportunities import OpportunitySnapshot, PostgresOpportunityRepository
from swing_trading_assistant.review import PostgresStrategyReviewRepository
from swing_trading_assistant.ui_api.contracts import UiContract


class StrategyView(UiContract):
    generated_at: AwareDatetime
    availability: Literal["AVAILABLE", "UNAVAILABLE"]
    strategy_id: str | None = None
    version: str | None = None
    action: str | None = None
    activated_at: AwareDatetime | None = None
    parameter_hash: str | None = None
    reason_codes: tuple[str, ...] = Field(default=(), max_length=100)
    assessment_status: str | None = None
    assessment_as_of: AwareDatetime | None = None
    assessment_fresh_until: AwareDatetime | None = None
    assessment_reasons: tuple[str, ...] = Field(default=(), max_length=100)
    execution_authority: Literal[False] = False


class SourceObservation(UiContract):
    source: Literal["BROKER_CHECKPOINT", "SAVED_REPORT", "STRATEGY_ASSESSMENT"]
    observed_at: AwareDatetime | None
    # Evidence timestamps alone cannot establish a process's health or last attempt.
    process_health: Literal["UNKNOWN"] = "UNKNOWN"


class SystemAlert(UiContract):
    kind: str = Field(max_length=64)
    state: Literal["OPEN", "HALF_OPEN"]
    reason_code: str = Field(max_length=64)
    observed_at: AwareDatetime


class SystemView(UiContract):
    generated_at: AwareDatetime
    availability: Literal["AVAILABLE", "UNAVAILABLE"]
    sources: tuple[SourceObservation, ...] = Field(default=(), max_length=3)
    alerts: tuple[SystemAlert, ...] = Field(default=(), max_length=100)
    alert_total: int | None = Field(default=None, ge=0)
    execution_authority: Literal[False] = False


class PostgresContextRepository:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def strategy(self, *, now: datetime) -> StrategyView:
        source = PostgresStrategyReviewRepository(self._factory).latest()
        if source is None:
            return StrategyView(generated_at=now, availability="UNAVAILABLE")
        activation = source["activation"]
        assessment = source["runtime_assessment"]
        if not isinstance(activation, dict):
            raise ValueError("Invalid activation")
        assessed = (
            datetime.fromisoformat(str(assessment["evidence_cutoff"]).replace("Z", "+00:00"))
            if isinstance(assessment, dict)
            else None
        )
        result = StrategyView.model_validate(
            dict(
                generated_at=now,
                availability="AVAILABLE",
                strategy_id=source["strategy_id"],
                version=source["version"],
                parameter_hash=source["parameter_hash"],
                action=activation["action"],
                activated_at=activation["occurred_at"],
                reason_codes=activation["reason_codes"],
                assessment_status=assessment["status"] if isinstance(assessment, dict) else None,
                assessment_as_of=assessed,
                assessment_fresh_until=assessed + timedelta(minutes=20) if assessed else None,
                assessment_reasons=assessment["reason_codes"]
                if isinstance(assessment, dict)
                else (),
            )
        )
        if (
            result.activated_at is not None
            and result.activated_at > now
            or assessed is not None
            and assessed > now
        ):
            raise ValueError("Future strategy evidence")
        return result

    def system(self, *, now: datetime) -> SystemView:
        with self._factory() as session, session.begin():
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            session.execute(text("SET LOCAL statement_timeout = '5s'"))
            times = (
                session.execute(
                    text("""
                SELECT 'BROKER_CHECKPOINT' AS source, max(c.broker_observed_at) AS observed_at
                FROM paper_broker_checkpoints c JOIN portfolios p ON p.id=c.portfolio_id
                WHERE p.portfolio_key='CHAMPION_PAPER'
                UNION ALL SELECT 'SAVED_REPORT', max(created_at) FROM advisor_reports
                UNION ALL SELECT 'STRATEGY_ASSESSMENT', max(evidence_cutoff)
                FROM paper_strategy_runtime_assessments
            """)
                )
                .mappings()
                .all()
            )
            alerts = (
                session.execute(
                    text("""
                WITH latest AS (
                    SELECT DISTINCT ON (scope_type, scope_key, breaker_type)
                      breaker_type AS kind, state, reason_code, occurred_at AS observed_at
                    FROM circuit_breaker_events
                    WHERE (scope_type='PORTFOLIO' AND scope_key='CHAMPION_PAPER')
                       OR (scope_type='SYSTEM' AND scope_key='PAPER_EXECUTION')
                    ORDER BY scope_type, scope_key, breaker_type, event_version DESC
                ) SELECT *, count(*) OVER () AS total FROM latest
                WHERE state IN ('OPEN', 'HALF_OPEN')
                ORDER BY observed_at DESC, kind LIMIT 100
            """)
                )
                .mappings()
                .all()
            )
        sources = tuple(SourceObservation.model_validate(dict(row)) for row in times)
        projected = tuple(
            SystemAlert.model_validate(
                {key: row[key] for key in ("kind", "state", "reason_code", "observed_at")}
            )
            for row in alerts
        )
        if any(
            observed is not None and observed > now
            for observed in (
                [row.observed_at for row in sources] + [row.observed_at for row in projected]
            )
        ):
            raise ValueError("Future source evidence")
        return SystemView(
            generated_at=now,
            availability="AVAILABLE",
            sources=sources,
            alerts=projected,
            alert_total=int(alerts[0]["total"]) if alerts else 0,
        )


class FunnelView(UiContract):
    generated_at: AwareDatetime
    availability: Literal["AVAILABLE", "UNAVAILABLE"]
    session_date: date | None = None
    evaluated: int | None = None
    qualified: int | None = None
    capacity_skipped: int | None = None
    active_windows: int | None = None
    saved_plan_symbols: int | None = None
    entry_order_symbols: int | None = None
    filled_symbols: int | None = None
    last_execution_observed_at: AwareDatetime | None = None
    reason_codes: tuple[str, ...] = Field(default=(), max_length=8)
    execution_authority: Literal[False] = False


def read_funnel(factory: sessionmaker[Session], *, now: datetime) -> FunnelView:
    with factory() as session, session.begin():
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        session.execute(text("SET LOCAL statement_timeout = '5s'"))
        source = PostgresOpportunityRepository(factory)._latest(session, now)
        return _funnel(session, source, now=now)


def _funnel(session: Session, source: OpportunitySnapshot | None, *, now: datetime) -> FunnelView:
    if source is None or source.status != "AVAILABLE":
        return FunnelView(generated_at=now, availability="UNAVAILABLE")
    row = (
        session.execute(
            text("""
        WITH cohort AS (
            SELECT s.instrument_id, p.id FROM signals s
            JOIN trade_plans p ON p.signal_id=s.id
            WHERE s.decision_hash = ANY(CAST(:hashes AS text[]))
              AND p.portfolio='CHAMPION_PAPER' AND p.published_at<=:now
        ), orders AS (
            SELECT c.instrument_id, o.observed_at FROM cohort c
            JOIN order_intents i ON i.trade_plan_id=c.id AND i.purpose='ENTRY'
            JOIN paper_order_observations o ON o.order_intent_id=i.id
            WHERE o.broker='ALPACA_PAPER' AND o.observation_quality IN ('CURRENT','STALE')
              AND o.observed_at<=:now
        ), fills AS (
            SELECT c.instrument_id, f.observed_at FROM cohort c
            JOIN order_intents i ON i.trade_plan_id=c.id AND i.purpose='ENTRY'
            JOIN paper_fill_observations f ON f.order_intent_id=i.id
            WHERE f.broker='ALPACA_PAPER' AND f.observed_at<=:now AND f.executed_at<=:now
        ) SELECT
            (SELECT count(DISTINCT instrument_id) FROM cohort) AS saved_plan_symbols,
            (SELECT count(DISTINCT instrument_id) FROM orders) AS entry_order_symbols,
            (SELECT count(DISTINCT instrument_id) FROM fills) AS filled_symbols,
            (SELECT max(observed_at) FROM (
                SELECT observed_at FROM orders UNION ALL SELECT observed_at FROM fills
            ) observations) AS last_execution_observed_at
    """),
            {"hashes": [item.source_decision_hash for item in source.items], "now": now},
        )
        .mappings()
        .one()
    )
    return FunnelView(
        generated_at=now,
        availability="AVAILABLE",
        session_date=source.signal_session,
        evaluated=source.evaluated_symbols,
        qualified=len(source.items),
        capacity_skipped=sum(i.signal_status == "CAPACITY_SKIPPED" for i in source.items),
        active_windows=sum(
            i.entry_status in {"UPCOMING", "WINDOW_OPEN_PRICE_UNCHECKED", "BETWEEN_SESSIONS"}
            for i in source.items
        ),
        reason_codes=("CURRENT_PRICE_NOT_CHECKED",),
        **dict(row),
    )
