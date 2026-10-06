"""PostgreSQL producers for generation reads (W-05 step 4; W-06 interface).

Hydrates each program's Shadow ledger as of a read's fixed evidence cutoff,
runs ``shadow_generation_evidence.build_generation_read`` and appends the read.
Descriptive reads write only the read. The terminal read additionally writes
one assessment row per variant (the winner QUALIFIED, the others REJECTED or
INCOMPLETE); that row is the only thing the governor can promote, and only
through ``shadow_qualification`` and every gate in ``promotion.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.strategy.paper_autopilot import (
    AUTOPILOT_POLICY_VERSION_V3,
    CORE_SYMBOL,
)
from swing_trading_assistant.strategy.shadow_challenger import (
    GENERATION_SCHEMA_VERSION,
    FrozenShadowProgram,
    ShadowPromotionAssessment,
)
from swing_trading_assistant.strategy.shadow_generation import (
    TERMINAL,
    GenerationCalendar,
    canonical_hash,
    canonical_json,
    due_reads,
)
from swing_trading_assistant.strategy.shadow_generation_closures import effective_grid
from swing_trading_assistant.strategy.shadow_generation_evidence import (
    GenerationReadReport,
    LifecycleEventFact,
    MarketSeries,
    PlanEvidence,
    ProgramEvidence,
    build_generation_read,
    cash_factors_from_rates,
    total_return_levels,
    uncredited_distributions,
    variant_assessment_status,
)
from swing_trading_assistant.strategy.shadow_generation_manifest import (
    GENERATION_EVALUATOR_VERSION,
)
from swing_trading_assistant.strategy.shadow_generation_store import (
    append_generation_read,
    generation_read_hash,
    load_generation_calendar,
    load_generation_closures,
    load_generation_manifest_row,
    load_generation_programs,
    lock_strategy_generations,
    recorded_reads,
)

UNAVAILABLE_SOURCE = "UNAVAILABLE"

# (session, dates, cutoff) -> per-date values, or None when no source exists.
SeriesReader = Callable[[Session, tuple[date, ...], datetime], Mapping[date, Decimal] | None]


def no_source(session: Session, dates: tuple[date, ...], cutoff: datetime) -> None:
    del session, dates, cutoff
    return None


class GenerationMarketSource(Protocol):
    """Market series of one read.

    ``dates`` is the ORIGINAL frozen prefix. When the read exempts confirmed
    closures (N-09) they are passed as ``closed``; the series is then built on
    the actual-session grid (``dates`` minus ``closed``).
    """

    def series(self, session: Session, *, dates: tuple[date, ...], cutoff: datetime,
               closed: frozenset[date] = frozenset()) -> MarketSeries: ...


_BAR_CLOSES_SQL = """
WITH available AS (
  SELECT bar.instrument_id, bar.session_date, bar.close, bar.raw_content_hash,
         bar.ingested_at AS source_at
  FROM daily_bars bar
  WHERE bar.instrument_id = ANY(:instruments) AND bar.provider = 'massive'
    AND bar.quality_status = 'VALID' AND bar.is_complete = true
    AND bar.session_date >= :first AND bar.session_date <= :last
    AND bar.ingested_at <= :cutoff
  UNION ALL
  SELECT revision.instrument_id, revision.session_date, revision.close,
         revision.raw_content_hash, revision.observed_at AS source_at
  FROM daily_bar_revisions revision
  WHERE revision.instrument_id = ANY(:instruments) AND revision.provider = 'massive'
    AND revision.session_date >= :first AND revision.session_date <= :last
    AND revision.observed_at <= :cutoff
), ranked AS (
  SELECT available.*, row_number() OVER (
           PARTITION BY instrument_id, session_date
           ORDER BY source_at DESC, raw_content_hash DESC) AS rank
  FROM available
)
SELECT instrument_id, session_date, close FROM ranked WHERE rank = 1
"""


def stored_closes(
    session: Session,
    *,
    instruments: tuple[uuid.UUID, ...],
    dates: tuple[date, ...],
    cutoff: datetime,
) -> dict[tuple[uuid.UUID, date], Decimal]:
    """Daily close per (instrument, session) as stored at the cutoff (no look-ahead)."""
    if not instruments or not dates:
        return {}
    rows = session.execute(
        text(_BAR_CLOSES_SQL),
        {"instruments": list(instruments), "first": dates[0], "last": dates[-1],
         "cutoff": cutoff},
    ).mappings()
    wanted = set(dates)
    return {
        (row["instrument_id"], row["session_date"]): Decimal(str(row["close"]))
        for row in rows
        if row["session_date"] in wanted
    }


class StoredBarsMarketSource:
    """QQQ closes from the stored daily bars; distributions and DTB3 from readers.

    Total return needs QQQ distributions (W-01a) and cash accrual needs DTB3
    (P-01, W-01b). Until those readers are supplied they report UNAVAILABLE, so
    every read stays incomplete instead of silently using price-only levels.
    """

    def __init__(
        self,
        *,
        dividends: SeriesReader = no_source,
        dtb3_rates: SeriesReader = no_source,
        dividend_source: str = UNAVAILABLE_SOURCE,
        rate_source: str = UNAVAILABLE_SOURCE,
    ) -> None:
        self._dividends = dividends
        self._rates = dtb3_rates
        self._sources = {
            "qqq_closes": "daily_bars:massive",
            "qqq_distributions": dividend_source,
            "cash_proxy": rate_source,
        }

    def series(
        self,
        session: Session,
        *,
        dates: tuple[date, ...],
        cutoff: datetime,
        closed: frozenset[date] = frozenset(),
    ) -> MarketSeries:
        """Readers see the ORIGINAL window; levels and factors use the actual grid.

        A distribution with an ex-date on a confirmed closed date is credited
        at the next retained close and the DTB3 factor spans the whole gap
        (N-09); one outside the grid is reported as uncredited.
        """
        grid = tuple(day for day in dates if day not in closed)
        qqq = session.execute(
            text("SELECT id FROM instruments WHERE symbol = :symbol"), {"symbol": CORE_SYMBOL}
        ).scalar_one_or_none()
        closes: dict[date, Decimal | None] = (
            {}
            if qqq is None
            else {
                day: value
                for (_, day), value in stored_closes(
                    session, instruments=(qqq,), dates=dates, cutoff=cutoff
                ).items()
            }
        )
        dividends = self._dividends(session, dates, cutoff)
        return MarketSeries(
            qqq_levels=total_return_levels(grid, closes, dividends),
            cash_factors=cash_factors_from_rates(grid, self._rates(session, dates, cutoff)),
            sources=dict(self._sources),
            uncredited_distributions=uncredited_distributions(dates, grid, dividends),
        )


def load_program_evidence(
    session: Session,
    *,
    program: FrozenShadowProgram,
    calendar: GenerationCalendar,
    session_index: int,
    cutoff: datetime,
) -> ProgramEvidence:
    """One program's own plans, lifecycle chain, runs and marks at the cutoff."""
    plan_rows = tuple(
        session.execute(
            text(
                """
                SELECT plan.id, plan.program_id, program.program_hash, plan.symbol,
                       plan.signal_session, plan.plan_snapshot, evaluation.instrument_id
                FROM paper_shadow_challenger_plans plan
                JOIN paper_shadow_challenger_programs program ON program.id = plan.program_id
                JOIN paper_shadow_challenger_evaluations evaluation
                  ON evaluation.id = plan.source_evaluation_id
                WHERE plan.program_id = :program_id AND plan.created_at <= :cutoff
                ORDER BY plan.signal_session, plan.selection_rank, plan.id
                """
            ),
            {"program_id": program.id, "cutoff": cutoff},
        ).mappings()
    )
    events: dict[uuid.UUID, list[LifecycleEventFact]] = {}
    # Every observation appends a lifecycle event, so over 1,070 sessions a
    # plan has thousands. A fill or a state change is all a read needs: keep
    # the first event, every event whose state or remaining quantity differs
    # from the one before, the latest event, and any event that carries a
    # different program hash (so leakage is still seen).
    for row in session.execute(
        text(
            """
            WITH chain AS (
              SELECT event.shadow_plan_id, event.sequence, event.state, event.event_data,
                     event.occurred_at, event.program_hash,
                     lag(event.state) OVER plan_order AS prior_state,
                     lag(event.event_data ->> 'remaining_quantity') OVER plan_order
                       AS prior_remaining,
                     lead(event.sequence) OVER plan_order AS next_sequence
              FROM paper_shadow_challenger_lifecycle_events event
              JOIN paper_shadow_challenger_plans plan ON plan.id = event.shadow_plan_id
              WHERE plan.program_id = :program_id AND event.occurred_at <= :cutoff
              WINDOW plan_order AS (PARTITION BY event.shadow_plan_id ORDER BY event.sequence)
            )
            SELECT shadow_plan_id, sequence, state, event_data, occurred_at, program_hash
            FROM chain
            WHERE prior_state IS NULL
               OR prior_state <> state
               OR prior_remaining IS DISTINCT FROM event_data ->> 'remaining_quantity'
               OR next_sequence IS NULL
               OR program_hash <> :program_hash
            ORDER BY shadow_plan_id, sequence
            """
        ),
        {"program_id": program.id, "cutoff": cutoff, "program_hash": program.program_hash},
    ).mappings():
        events.setdefault(row["shadow_plan_id"], []).append(
            LifecycleEventFact(
                sequence=int(row["sequence"]),
                state=str(row["state"]),
                occurred_at=row["occurred_at"],
                program_hash=str(row["program_hash"]),
                data=row["event_data"],
            )
        )
    planned: frozenset[date] = frozenset(
        session.execute(
            text(
                """
                SELECT signal_session FROM paper_shadow_challenger_session_runs
                WHERE program_id = :program_id AND cohort = 'CHALLENGER'
                  AND complete = true AND created_at <= :cutoff
                  AND market_calendar_hash = :calendar_hash
                """
            ),
            {"program_id": program.id, "cutoff": cutoff,
             "calendar_hash": program.market_calendar_hash},
        ).scalars()
    )
    plans = tuple(
        PlanEvidence(
            plan_id=row["id"],
            program_id=row["program_id"],
            program_hash=str(row["program_hash"]),
            instrument_id=row["instrument_id"],
            symbol=str(row["symbol"]),
            signal_session=row["signal_session"],
            funding_price=Decimal(str(row["plan_snapshot"]["maximum_entry"])),
            events=tuple(events.get(row["id"], ())),
        )
        for row in plan_rows
    )
    marks = stored_closes(
        session,
        instruments=tuple(sorted({plan.instrument_id for plan in plans}, key=str)),
        dates=calendar.prefix(session_index),
        cutoff=cutoff,
    )
    return ProgramEvidence(program=program, plans=plans, planned_sessions=planned, marks=marks)


def build_read(
    session: Session,
    *,
    generation_id: uuid.UUID,
    kind: str,
    session_index: int,
    cutoff: datetime,
    market: GenerationMarketSource,
) -> tuple[dict[str, Any], tuple[FrozenShadowProgram, ...], GenerationReadReport]:
    manifest_row = load_generation_manifest_row(session, generation_id=generation_id)
    calendar = load_generation_calendar(session, generation_id=generation_id)
    programs = load_generation_programs(session, generation_id=generation_id)
    # N-09: only closures recorded (with evidence fetched) by this read's fixed
    # cutoff are exempted; the pure read re-applies the same filter.
    closures = load_generation_closures(session, generation_id=generation_id, cutoff=cutoff)
    closed = effective_grid(calendar, session_index, closures, cutoff=cutoff).closed
    dates = calendar.prefix(session_index)
    evidence = {
        str(program.cohort_label): load_program_evidence(
            session, program=program, calendar=calendar, session_index=session_index,
            cutoff=cutoff,
        )
        for program in programs
    }
    # Without closures the call is exactly the W-05 one (sources need no change).
    series = (
        market.series(session, dates=dates, cutoff=cutoff, closed=closed)
        if closed else market.series(session, dates=dates, cutoff=cutoff)
    )
    report = build_generation_read(
        kind=kind,
        session_index=session_index,
        calendar=calendar,
        programs=evidence,
        market=series,
        closures=closures,
    )
    return manifest_row, programs, report


def read_hash(
    manifest_row: Mapping[str, Any],
    calendar: GenerationCalendar,
    report: GenerationReadReport,
    cutoff: datetime,
) -> str:
    return generation_read_hash(
        generation_id=manifest_row["generation_id"],
        manifest_hash=str(manifest_row["manifest_hash"]),
        kind=report.kind,
        session_index=report.session_index,
        read_session=calendar.session(report.session_index).session_date,
        evidence_cutoff=cutoff,
        status=report.status,
        winner=report.winner,
        reason_codes=report.reason_codes,
        report=report.report,
    )


def variant_assessment(
    *,
    program: FrozenShadowProgram,
    manifest_hash: str,
    terminal_read_hash: str,
    report: GenerationReadReport,
    source_outcome_hashes: tuple[str, ...],
    cutoff: datetime,
) -> ShadowPromotionAssessment:
    """The per-variant terminal row (v3 policy); only the winner is promotable."""
    decision = report.decision
    label = str(program.cohort_label)
    if decision is None or label not in decision.variant_status:
        raise ValueError("Only V1, V2 and V3 receive a terminal assessment row.")
    status = variant_assessment_status(decision, label)
    reasons = tuple(decision.reasons[label]) if status != "QUALIFIED" else ()
    metrics: dict[str, object] = {
        "schema_version": GENERATION_SCHEMA_VERSION,
        "evaluator_version": GENERATION_EVALUATOR_VERSION,
        "autopilot_policy_version": AUTOPILOT_POLICY_VERSION_V3,
        "program_hash": program.program_hash,
        "generation_id": str(program.generation_id),
        "cohort_label": label,
        "manifest_hash": manifest_hash,
        "terminal_read_hash": terminal_read_hash,
        "generation_status": decision.status,
        "winner": decision.winner,
        "variant_status": decision.variant_status[label],
        "source_outcome_hashes": sorted(source_outcome_hashes),
        "paper_authority": False,
        "live_authority": False,
    }
    verdict = {
        "evidence": metrics,
        "status": status,
        "reason_codes": list(reasons),
        "promotable": status == "QUALIFIED",
    }
    return ShadowPromotionAssessment(
        status=status,
        reason_codes=reasons,
        promotable=status == "QUALIFIED",
        complete=status != "INCOMPLETE",
        evidence_cutoff=cutoff,
        evidence_hash=canonical_hash(verdict),
        metrics=metrics,
    )


def program_outcome_hashes(
    session: Session, *, program_id: uuid.UUID, cutoff: datetime
) -> tuple[str, ...]:
    values: list[object] = list(
        session.execute(
            text(
                """
                SELECT outcome.outcome_hash FROM paper_shadow_challenger_outcomes outcome
                JOIN paper_shadow_challenger_plans plan ON plan.id = outcome.shadow_plan_id
                WHERE plan.program_id = :program_id AND outcome.exit_at <= :cutoff
                ORDER BY outcome.outcome_hash
                """
            ),
            {"program_id": program_id, "cutoff": cutoff},
        ).scalars()
    )
    return tuple(str(value) for value in values)


def _append_assessment(session: Session, *, program_id: uuid.UUID,
                       assessment: ShadowPromotionAssessment) -> None:
    session.execute(
        text(
            """
            INSERT INTO paper_shadow_challenger_assessments
              (id, program_id, evidence_cutoff, evidence_hash, status, reason_codes,
               metrics, source_outcome_hashes, complete, promotable,
               paper_authority, live_authority, created_at)
            VALUES
              (:id, :program_id, :evidence_cutoff, :evidence_hash, :status,
               CAST(:reason_codes AS jsonb), CAST(:metrics AS jsonb),
               CAST(:source_outcome_hashes AS jsonb), :complete, :promotable,
               false, false, :created_at)
            ON CONFLICT (program_id, evidence_hash) DO NOTHING
            """
        ),
        {
            "id": uuid.uuid5(uuid.NAMESPACE_URL, assessment.evidence_hash),
            "program_id": program_id,
            "evidence_cutoff": assessment.evidence_cutoff,
            "evidence_hash": assessment.evidence_hash,
            "status": assessment.status,
            "reason_codes": canonical_json(list(assessment.reason_codes)),
            "metrics": canonical_json(assessment.metrics),
            "source_outcome_hashes": canonical_json(
                assessment.metrics.get("source_outcome_hashes", [])
            ),
            "complete": assessment.complete,
            "promotable": assessment.promotable,
            "created_at": assessment.evidence_cutoff,
        },
    )


def run_due_reads(
    session: Session,
    *,
    generation_id: uuid.UUID,
    now: datetime,
    market: GenerationMarketSource,
) -> int:
    """Append every due read of one generation, in schedule order."""
    current = now.astimezone(UTC)
    manifest_row = load_generation_manifest_row(session, generation_id=generation_id)
    lock_strategy_generations(session, strategy_id=str(manifest_row["strategy_id"]))
    calendar = load_generation_calendar(session, generation_id=generation_id)
    written = 0
    for kind, index, cutoff in due_reads(
        calendar, now=current, recorded=recorded_reads(session, generation_id=generation_id)
    ):
        _, programs, report = build_read(
            session, generation_id=generation_id, kind=kind, session_index=index,
            cutoff=cutoff, market=market,
        )
        digest = append_generation_read(
            session,
            generation_id=generation_id,
            manifest_hash=str(manifest_row["manifest_hash"]),
            kind=report.kind,
            session_index=index,
            read_session=calendar.session(index).session_date,
            evidence_cutoff=cutoff,
            status=report.status,
            winner=report.winner,
            reason_codes=report.reason_codes,
            report=report.report,
            created_at=current,
        )
        if kind == TERMINAL:
            for program in programs:
                if program.cohort_label == "B0":
                    continue  # the shared baseline is never a candidate.
                _append_assessment(
                    session,
                    program_id=program.id,
                    assessment=variant_assessment(
                        program=program,
                        manifest_hash=str(manifest_row["manifest_hash"]),
                        terminal_read_hash=digest,
                        report=report,
                        source_outcome_hashes=program_outcome_hashes(
                            session, program_id=program.id, cutoff=cutoff
                        ),
                        cutoff=cutoff,
                    ),
                )
        written += 1
    return written


class PostgresShadowGenerationReadRunner:
    """Governor hook: run due descriptive reads and the sole terminal read."""

    def __init__(
        self, factory: sessionmaker[Session], market: GenerationMarketSource | None = None
    ) -> None:
        self._factory = factory
        self._market = market or StoredBarsMarketSource()

    @property
    def market(self) -> GenerationMarketSource:
        return self._market

    def run(self, *, now: datetime) -> int:
        with self._factory() as session:
            generation_ids: tuple[uuid.UUID, ...] = tuple(
                session.execute(
                    text(
                        """
                        SELECT manifest.generation_id
                        FROM paper_shadow_generation_manifests manifest
                        WHERE NOT EXISTS (
                          SELECT 1 FROM paper_shadow_generation_reads closing
                          WHERE closing.generation_id = manifest.generation_id
                            AND closing.read_kind IN ('TERMINAL', 'EARLY_STOP'))
                        ORDER BY manifest.frozen_at, manifest.generation_id
                        """
                    )
                ).scalars()
            )
        written = 0
        for generation_id in generation_ids:
            with self._factory.begin() as session:
                written += run_due_reads(
                    session, generation_id=generation_id, now=now, market=self._market
                )
        return written
