"""Durable optional event context. No execution or strategy-authority dependency."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

_LOGGER = logging.getLogger(__name__)
_STATUSES = {"AVAILABLE", "PARTIAL", "UNAVAILABLE", "UNAUTHORIZED", "STALE"}
_KINDS = {"CONFIRMED_RELEASE", "REPORTED_NEWS", "SCHEDULED_EVENT"}


class EventCollector(Protocol):
    def collect(
        self, *, symbols: tuple[str, ...], massive_disabled: bool = False
    ) -> dict[str, Any]: ...


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _datetime(value: object) -> datetime:
    if not isinstance(value, (datetime, str)):
        raise ValueError("Event timestamp is missing.")
    result = (
        datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    )
    if result.tzinfo is None:
        raise ValueError("Event timestamp must be timezone-aware.")
    return result.astimezone(UTC)


class PostgresEventContextRepository:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def close(self) -> None:
        bind = self._factory.kw.get("bind")
        if isinstance(bind, Engine):
            bind.dispose()

    def reserve(
        self, *, signal_session: date, strategy_id: str, strategy_version: str, now: datetime
    ) -> tuple[UUID, tuple[str, ...]] | None:
        identity = uuid5(
            NAMESPACE_URL, f"event-context-v1:{signal_session}:{strategy_id}:{strategy_version}"
        )
        with self._factory.begin() as session:
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                {"key": f"event-context:{identity}"},
            )
            if (
                session.execute(
                    text("SELECT 1 FROM event_context_attempts WHERE id=:id"), {"id": identity}
                ).scalar_one_or_none()
                is not None
            ):
                return None
            # Latest known broker holdings take priority; no inferred ownership.
            held: tuple[str, ...] = tuple(
                session.execute(
                    text(
                        "SELECT instrument.symbol FROM paper_position_snapshot_items item "
                        "JOIN instruments instrument ON instrument.id=item.instrument_id "
                        "WHERE item.quantity<>0 AND item.snapshot_id=("
                        "SELECT checkpoint.position_snapshot_id "
                        "FROM paper_broker_checkpoints checkpoint "
                        "JOIN portfolios portfolio ON portfolio.id=checkpoint.portfolio_id "
                        "WHERE portfolio.portfolio_key='CHAMPION_PAPER' "
                        "AND checkpoint.broker_observed_at<=:now AND checkpoint.recorded_at<=:now "
                        "ORDER BY checkpoint.broker_observed_at DESC,checkpoint.id DESC LIMIT 1) "
                        "ORDER BY instrument.symbol"
                    ),
                    {"now": now},
                ).scalars()
            )
            candidates: tuple[str, ...] = tuple(
                session.execute(
                    text(
                        "SELECT instrument.symbol FROM strategy_evaluations evaluation "
                        "JOIN instruments instrument ON instrument.id=evaluation.instrument_id "
                        "JOIN strategy_versions strategy "
                        "ON strategy.id=evaluation.strategy_version_id "
                        "WHERE evaluation.signal_session=:day AND strategy.strategy_id=:strategy "
                        "AND strategy.version=:version AND evaluation.created_at<=:now "
                        "AND evaluation.status IN ('ACCEPTED','CAPACITY_SKIPPED') "
                        "ORDER BY CASE WHEN evaluation.status='ACCEPTED' THEN 0 ELSE 1 END, "
                        "CASE WHEN evaluation.decision_snapshot->'portfolio_selection'"
                        "->>'selection_rank' "
                        "~ '^[0-9]+$' THEN CAST(evaluation.decision_snapshot->'portfolio_selection'"
                        "->>'selection_rank' AS integer) END NULLS LAST,instrument.symbol"
                    ),
                    {
                        "day": signal_session,
                        "strategy": strategy_id,
                        "version": strategy_version,
                        "now": now,
                    },
                ).scalars()
            )
            all_symbols = tuple(dict.fromkeys((*held, *candidates)))
            symbols, omitted = all_symbols[:12], all_symbols[12:]
            session.execute(
                text(
                    "INSERT INTO event_context_attempts "
                    "(id,signal_session,strategy_id,strategy_version,symbols,"
                    "omitted_symbols,reserved_at) "
                    "VALUES (:id,:day,:strategy,:version,CAST(:symbols AS jsonb),"
                    "CAST(:omitted AS jsonb),:now)"
                ),
                {
                    "id": identity,
                    "day": signal_session,
                    "strategy": strategy_id,
                    "version": strategy_version,
                    "symbols": _json(symbols),
                    "omitted": _json(omitted),
                    "now": now,
                },
            )
            return identity, symbols

    def massive_disabled(self) -> bool:
        with self._factory() as session:
            return (
                session.execute(
                    text("SELECT 1 FROM event_context_provider_blocks WHERE provider='MASSIVE'")
                ).scalar_one_or_none()
                is not None
            )

    def complete(self, *, attempt_id: UUID, payload: dict[str, Any]) -> None:
        collected = _datetime(payload.get("collected_at"))
        events = payload.get("events")
        coverage = payload.get("coverage")
        requests = payload.get("provider_requests")
        if (
            not isinstance(events, list)
            or len(events) > 100
            or not isinstance(coverage, list)
            or len(coverage) > 16
            or (requests is not None and (type(requests) is not int or not 0 <= requests <= 15))
        ):
            raise ValueError("Event collection exceeds its bounded contract.")
        with self._factory.begin() as session:
            reserved: datetime = session.execute(
                text("SELECT reserved_at FROM event_context_attempts WHERE id=:id FOR SHARE"),
                {"id": attempt_id},
            ).scalar_one()
            if collected < reserved:
                raise ValueError("Collection cannot precede reservation.")
            for row in coverage:
                if (
                    not isinstance(row, dict)
                    or row.get("status") not in _STATUSES
                    or _datetime(row.get("retrieved_at")) > collected
                ):
                    raise ValueError("Provider coverage receipt is malformed.")
                if (
                    str(row.get("provider", "")).upper() == "MASSIVE"
                    and row["status"] == "UNAUTHORIZED"
                ):
                    session.execute(
                        text(
                            "INSERT INTO event_context_provider_blocks "
                            "(provider,reason,attempt_id) "
                            "VALUES ('MASSIVE','HTTP_UNAUTHORIZED',:id) "
                            "ON CONFLICT DO NOTHING"
                        ),
                        {"id": attempt_id},
                    )
            digest = hashlib.sha256(_json(payload).encode()).hexdigest()
            existing = session.execute(
                text("SELECT payload_hash FROM event_context_receipts WHERE attempt_id=:id"),
                {"id": attempt_id},
            ).scalar_one_or_none()
            if existing is not None:
                if existing != digest:
                    raise ValueError("Event context completion is immutable.")
                return
            session.execute(
                text(
                    "INSERT INTO event_context_receipts "
                    "(attempt_id,collected_at,payload_hash,payload) "
                    "VALUES (:id,:at,:hash,CAST(:payload AS jsonb))"
                ),
                {"id": attempt_id, "at": collected, "hash": digest, "payload": _json(payload)},
            )
            for event in events:
                if not isinstance(event, dict):
                    raise ValueError("Event source must be structured.")
                source_id = event.get("source_id")
                if (
                    not isinstance(source_id, str)
                    or len(source_id) != 64
                    or any(character not in "0123456789abcdef" for character in source_id)
                    or event.get("kind") not in _KINDS
                ):
                    raise ValueError("Event content identity or kind is invalid.")
                retrieved = _datetime(event.get("retrieved_at"))
                if not reserved <= retrieved <= collected:
                    raise ValueError("Event retrieval is outside its collection interval.")
                content = {
                    key: value
                    for key, value in event.items()
                    if key not in {"source_id", "first_observed_at", "retrieved_at"}
                }
                if hashlib.sha256(_json(content).encode()).hexdigest() != source_id:
                    raise ValueError("Event source identity must bind its normalized content.")
                if (
                    event["kind"] != "SCHEDULED_EVENT"
                    and _datetime(event.get("published_at")) > retrieved
                ):
                    raise ValueError("Published event cannot be future evidence.")
                first = retrieved
                clean = dict(event)
                clean["first_observed_at"] = first.isoformat()
                session.execute(
                    text(
                        "INSERT INTO event_context_sources "
                        "(source_id,event,first_observed_at) "
                        "VALUES (:source,CAST(:event AS jsonb),:at) "
                        "ON CONFLICT DO NOTHING"
                    ),
                    {"source": source_id, "event": _json(clean), "at": first},
                )
                previous: dict[str, Any] = session.execute(
                    text("SELECT event FROM event_context_sources WHERE source_id=:source"),
                    {"source": source_id},
                ).scalar_one()
                if {
                    k: v
                    for k, v in previous.items()
                    if k not in {"first_observed_at", "retrieved_at"}
                } != {
                    k: v for k, v in clean.items() if k not in {"first_observed_at", "retrieved_at"}
                }:
                    raise ValueError("Changed event content requires a new source identity.")
                session.execute(
                    text(
                        "INSERT INTO event_context_receipt_sources "
                        "(attempt_id,source_id,retrieved_at) VALUES (:id,:source,:at) "
                        "ON CONFLICT DO NOTHING"
                    ),
                    {"id": attempt_id, "source": source_id, "at": retrieved},
                )


class EventContextPlanner:
    def __init__(
        self,
        repository: PostgresEventContextRepository,
        client: EventCollector,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.repository = repository
        self.client = client
        self.clock = clock

    def close(self) -> None:
        self.repository.close()

    def collect(self, *, signal_session: date, strategy_id: str, strategy_version: str) -> None:
        # Optional collection cannot change publication or health. A committed
        # reservation deliberately stays UNKNOWN after a process crash: no retry.
        try:
            reservation = self.repository.reserve(
                signal_session=signal_session,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                now=self.clock(),
            )
            if reservation is None:
                return
            identity, symbols = reservation
            try:
                payload = self.client.collect(
                    symbols=symbols, massive_disabled=self.repository.massive_disabled()
                )
            except Exception:
                failed_at = self.clock().isoformat()
                payload = {
                    "collected_at": failed_at,
                    "events": [],
                    "coverage": [
                        {
                            "provider": "COLLECTOR",
                            "scope": "ALL",
                            "status": "UNAVAILABLE",
                            "reason": "COLLECTION_FAILED",
                            "retrieved_at": failed_at,
                            "request_count": None,
                        }
                    ],
                    "provider_requests": None,
                }
            self.repository.complete(attempt_id=identity, payload=payload)
        except Exception:
            _LOGGER.error(
                "Optional event context unavailable; deterministic planning is unchanged."
            )


def collect_event_context(
    session: Session,
    *,
    signal_session: date,
    signal_asof: datetime,
    context_asof: datetime,
    strategy_id: str,
    strategy_version: str,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "schema_version": "event-context-v1",
        "signal_asof": signal_asof.isoformat(),
        "context_asof": context_asof.isoformat(),
        "status": "UNKNOWN",
        "events": [],
        "coverage": [],
        "provider_requests": None,
        "provider_request_count_basis": "CLIENT_REQUEST_ATTEMPTS_NOT_BILLING",
        "provider_cost": "UNKNOWN",
        "limitations": [
            "Reporting context only; not a trading signal or causal attribution.",
            "SCHEDULED_MACRO_CALENDAR_NOT_COVERED",
            "GEOPOLITICAL_COVERAGE_NOT_COMPREHENSIVE",
        ],
        "prior_assessments": [],
        "covered_symbols": [],
    }
    row = (
        session.execute(
            text(
                "SELECT attempt.*,receipt.payload,receipt.collected_at "
                "FROM event_context_attempts attempt LEFT JOIN event_context_receipts receipt "
                "ON receipt.attempt_id=attempt.id AND receipt.recorded_at<=:asof "
                "AND receipt.collected_at<=:asof WHERE attempt.signal_session=:day "
                "AND attempt.strategy_id=:strategy AND attempt.strategy_version=:version "
                "AND attempt.recorded_at<=:asof AND attempt.reserved_at<=:asof"
            ),
            {
                "asof": context_asof,
                "day": signal_session,
                "strategy": strategy_id,
                "version": strategy_version,
            },
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        result["limitations"].append("NO_SAVED_COLLECTION_ATTEMPT")
    elif row["payload"] is None:
        result["covered_symbols"] = list(row["symbols"])
        result["reserved_at"] = row["reserved_at"].isoformat()
        result["limitations"].append("CAPTURE_IN_PROGRESS_OR_INTERRUPTED; request count unknown")
    else:
        result["covered_symbols"] = list(row["symbols"])
        result["reserved_at"] = row["reserved_at"].isoformat()
        result["collected_at"] = row["collected_at"].isoformat()
        payload = row["payload"]
        coverage = [
            dict(item)
            for item in payload["coverage"]
            if _datetime(item["retrieved_at"]) <= context_asof
        ][:16]
        stale = context_asof - row["collected_at"] > timedelta(hours=36)
        if stale:
            coverage = [
                {**item, "status": "STALE", "original_status": item["status"]}
                if item["status"] == "AVAILABLE"
                else item
                for item in coverage
            ]
        result.update(
            coverage=coverage,
            provider_requests=payload["provider_requests"],
            status="STALE"
            if stale
            else (
                "AVAILABLE"
                if coverage and all(c["status"] == "AVAILABLE" for c in coverage)
                else "PARTIAL"
                if any(c["status"] in {"AVAILABLE", "PARTIAL"} for c in coverage)
                else "UNAVAILABLE"
            ),
        )
        rows = session.execute(
            text(
                "SELECT source.event,first_seen.observed_at AS first_observed_at,link.retrieved_at "
                "FROM event_context_receipt_sources link JOIN event_context_sources source "
                "ON source.source_id=link.source_id JOIN LATERAL ("
                "SELECT min(known.retrieved_at) AS observed_at "
                "FROM event_context_receipt_sources known "
                "JOIN event_context_receipts receipt ON receipt.attempt_id=known.attempt_id "
                "WHERE known.source_id=source.source_id AND known.recorded_at<=:asof "
                "AND receipt.recorded_at<=:asof AND receipt.collected_at<=:asof "
                "AND known.retrieved_at<=:asof) first_seen ON true WHERE link.attempt_id=:id "
                "AND link.recorded_at<=:asof AND source.recorded_at<=:asof "
                "AND source.first_observed_at<=:asof AND link.retrieved_at<=:asof "
                "ORDER BY first_seen.observed_at DESC,source.source_id LIMIT 12"
            ),
            {"id": row["id"], "asof": context_asof},
        ).mappings()
        result["events"] = [
            {
                **item["event"],
                "first_observed_at": item["first_observed_at"].isoformat(),
                "retrieved_at": item["retrieved_at"].isoformat(),
                "known_at_signal": item["first_observed_at"] <= signal_asof,
                "freshness": "STALE" if stale else "CURRENT",
            }
            for item in rows
        ]
        if row["omitted_symbols"]:
            result["limitations"].append(
                "SYMBOL_COVERAGE_OMITTED: " + ",".join(row["omitted_symbols"])
            )
    reports = session.execute(
        text(
            "WITH prior AS (SELECT id,signal_session,created_at,"
            "report->>'event_assessment_published_at' AS published_at,report->'event_analysis' "
            "AS analysis, COALESCE(CAST(report->>'event_assessment_published_at' AS timestamptz),"
            "created_at) AS forecast_anchor FROM advisor_reports "
            "WHERE strategy_id=:strategy AND strategy_version=:version "
            "AND created_at<=:asof AND created_at>=:since AND signal_session<:day "
            "AND report ? 'event_analysis'), eligible AS ("
            "SELECT prior.*, (checkpoint.expected_count=5 AND checkpoint.ends_at<=:asof) "
            "AS matured FROM prior JOIN LATERAL ("
            "SELECT count(*) AS expected_count,max(expected.close_at) AS ends_at FROM ("
            "SELECT close_at FROM market_sessions WHERE open_at>prior.forecast_anchor "
            "AND ingested_at<=:asof ORDER BY session_date LIMIT 5) expected) checkpoint ON true "
            "WHERE prior.forecast_anchor<=:asof), ranked AS ("
            "SELECT eligible.*,row_number() OVER (PARTITION BY matured "
            "ORDER BY created_at DESC,id DESC) AS cohort_rank FROM eligible) "
            "SELECT * FROM ranked WHERE (matured AND cohort_rank<=2) "
            "OR (NOT matured AND cohort_rank<=1) ORDER BY matured DESC,created_at DESC LIMIT 3"
        ),
        {
            "strategy": strategy_id,
            "version": strategy_version,
            "asof": context_asof,
            "since": context_asof - timedelta(days=30),
            "day": signal_session,
        },
    ).mappings()
    for report in reports:
        analysis = report["analysis"]
        if isinstance(analysis, dict) and isinstance(analysis.get("assessments"), list):
            anchor = (
                _datetime(report["published_at"])
                if report["published_at"]
                else report["created_at"]
            )
            if anchor > context_asof:
                continue
            assessments = []
            for assessment in analysis["assessments"][:3]:
                if not isinstance(assessment, dict):
                    continue
                assessment = dict(assessment)
                assessment["subsequent_price_path"] = _price_path(
                    session, symbol=assessment.get("symbol"), anchor=anchor, as_of=context_asof
                )
                assessments.append(assessment)
            result["prior_assessments"].append(
                {
                    "report_id": str(report["id"]),
                    "signal_session": str(report["signal_session"]),
                    "saved_at": report["created_at"].isoformat(),
                    "forecast_anchor": anchor.isoformat(),
                    "assessments": assessments,
                    "outcome_status": "NARRATIVE_NOT_SCORED",
                    "reason": (
                        "Subsequent raw price paths are noncausal context, not forecast accuracy."
                    ),
                }
            )
    return result


def _price_path(
    session: Session, *, symbol: object, anchor: datetime, as_of: datetime
) -> dict[str, Any]:
    if not isinstance(symbol, str) or not symbol or len(symbol) > 16 or symbol == "PORTFOLIO":
        return {"status": "UNASSESSABLE", "reason": "NO_SINGLE_SYMBOL_PRICE_CONTRACT"}
    expected = tuple(
        session.execute(
            text(
                "SELECT session_date,open_at,close_at "
                "FROM market_sessions WHERE open_at>:anchor AND ingested_at<=:asof "
                "ORDER BY session_date LIMIT 5"
            ),
            {"anchor": anchor, "asof": as_of},
        ).mappings()
    )
    if len(expected) != 5:
        return {"status": "UNASSESSABLE", "reason": "FIVE_SESSION_CALENDAR_UNAVAILABLE"}
    dates = [row["session_date"] for row in expected]
    rows = tuple(
        session.execute(
            text(
                "WITH lineage AS (SELECT bar.session_date,bar.open,bar.close,bar.high,bar.low,"
                "bar.ingested_at,bar.raw_content_hash FROM daily_bars bar "
                "JOIN instruments instrument ON instrument.id=bar.instrument_id "
                "WHERE instrument.symbol=:symbol AND bar.provider='massive' "
                "AND bar.adjustment_basis='split-adjusted-dividend-unadjusted' "
                "AND bar.quality_status='VALID' AND bar.is_complete=true UNION ALL "
                "SELECT revision.session_date,revision.open,revision.close,"
                "revision.high,revision.low,"
                "revision.observed_at,revision.raw_content_hash FROM daily_bar_revisions revision "
                "JOIN instruments instrument ON instrument.id=revision.instrument_id "
                "WHERE instrument.symbol=:symbol AND revision.provider='massive' "
                "AND revision.adjustment_basis='split-adjusted-dividend-unadjusted'), "
                "canonical AS ("
                "SELECT DISTINCT ON (session_date) * FROM lineage WHERE ingested_at<=:asof "
                "ORDER BY session_date,ingested_at DESC) SELECT canonical.*,market.close_at "
                "FROM canonical JOIN market_sessions market USING(session_date) "
                "WHERE session_date=ANY(:days) AND market.close_at<=:asof ORDER BY session_date"
            ),
            {"symbol": symbol, "asof": as_of, "days": dates},
        ).mappings()
    )
    bars = [
        {
            "session": str(row["session_date"]),
            "open": str(row["open"]),
            "close": str(row["close"]),
            "high": str(row["high"]),
            "low": str(row["low"]),
            "source_hash": row["raw_content_hash"],
            "known_at": row["ingested_at"].isoformat(),
        }
        for row in rows
    ]
    result: dict[str, Any] = {
        "status": "COMPLETE" if len(rows) == 5 else "INCOMPLETE",
        "horizon_sessions": 5,
        "expected_sessions": [str(day) for day in dates],
        "checkpoint_at": expected[-1]["close_at"].isoformat(),
        "observed_sessions": len(rows),
        "bars": bars,
        "basis": "NEXT_FULL_SESSION_OPEN_TO_FIFTH_CLOSE",
        "adjustment_basis": "split-adjusted-dividend-unadjusted",
        "limitations": "No dividend or execution adjustment; no causal attribution.",
    }
    if len(rows) == 5 and Decimal(rows[0]["open"]) > 0:
        result["raw_price_change_fraction"] = str(
            Decimal(rows[-1]["close"]) / Decimal(rows[0]["open"]) - Decimal(1)
        )
    return result
