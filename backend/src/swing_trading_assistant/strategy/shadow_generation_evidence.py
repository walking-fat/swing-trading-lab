"""Generation reads: Shadow ledgers -> W-06 core+satellite -> v3 (W-05 step 4).

Pure, no database. Per program the Shadow lifecycle chain becomes dated
``SleeveFill``s (raw prices, funding price = the plan's limit), daily close
marks per open position and, with the generation's QQQ total-return levels and
DTB3 cash factors, one ``core_satellite.CoreSatelliteInputs``.

- Descriptive reads (sessions 126, 252, 504, 756) compute and persist the same
  inputs and diagnostics. They never run the family test and never produce a
  winner: no significance look happens before session 1,070.
- The terminal read (session 1,070) builds ``paper_autopilot.ShadowAssessmentV3``
  (B0 baseline, V1/V2/V3 in that order) and applies ``shadow_assessment_v3``
  once. B0's curve is the single baseline reused by all three paired
  comparisons; it is never counted as independent repetitions.

Every missing input fails closed into incompleteness: a missing mark, QQQ level
or cash factor, a planning session without its run, an INCOMPLETE plan, an
unresolved plan at the terminal read, or evidence from another program
(capital or fill leakage). Incompleteness is never a statistical rejection.

N-09 (W-05b): each read uses one actual-session grid, the ORIGINAL frozen
prefix 1..index minus the full-exchange closures confirmed by the read's fixed
cutoff (``shadow_generation_closures.effective_grid``). B0, V1, V2, V3 and QQQ
share it; levels, paired returns, settlement and block lengths count its
sessions; the first retained session initialises every curve; a closed read
session values at the last retained session before it. Planning completeness
exempts only those confirmed dates. Distributions with an ex-date on a closed
date are credited at the next retained session, and the DTB3 factor of that
session spans the whole calendar-day gap, so no income is lost.
"""

from __future__ import annotations

import uuid
from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from swing_trading_assistant.strategy import core_satellite, evidence_stats
from swing_trading_assistant.strategy.core_satellite import (
    COST_PER_SIDE,
    CoreSatelliteInputs,
    FillSide,
    SleeveFill,
)
from swing_trading_assistant.strategy.paper_autopilot import (
    AUTOPILOT_POLICY_VERSION_V3,
    ShadowAssessmentV3,
    ShadowDecisionV3,
    ShadowVariantEvidenceV3,
    maximum_drawdown_fraction,
    shadow_assessment_v3,
    terminal_wealth_reasons,
)
from swing_trading_assistant.strategy.shadow_challenger import (
    GENERATION_ADMISSION_SESSIONS,
    GENERATION_COHORT_LABELS,
    GENERATION_DESCRIPTIVE_READ_INDEXES,
    GENERATION_INITIAL_EQUITY,
    GENERATION_TERMINAL_SESSION_INDEX,
    FrozenShadowProgram,
)
from swing_trading_assistant.strategy.shadow_generation import (
    DESCRIPTIVE,
    TERMINAL,
    GenerationCalendar,
    canonical_hash,
    read_due_at,
)
from swing_trading_assistant.strategy.shadow_generation_closures import (
    CLOSURE_LIMIT_EXCEEDED,
    EffectiveGrid,
    GenerationClosure,
    effective_grid,
)

# v2: N-09 grid fields (original/effective calendar hashes, closures, counts).
GENERATION_READ_SCHEMA_VERSION = "shadow-generation-read-v2"

# Program evidence reasons (stable; persisted in reports).
PLANNING_SESSION_MISSING = "SHADOW_GENERATION_PLANNING_SESSION_MISSING"
PLAN_INCOMPLETE = "SHADOW_GENERATION_PLAN_INCOMPLETE"
EVIDENCE_LEAKAGE = "SHADOW_GENERATION_CROSS_PROGRAM_EVIDENCE"
FILL_OFF_CALENDAR = "SHADOW_GENERATION_FILL_OFF_CALENDAR"
FILL_MALFORMED = "SHADOW_GENERATION_FILL_MALFORMED"
VALUATION_UNAVAILABLE = "SHADOW_GENERATION_VALUATION_UNAVAILABLE"
PROGRAM_MISSING = "SHADOW_GENERATION_PROGRAM_MISSING"

_RESOLVED = frozenset(("CLOSED", "CANCELED"))
_HELD = frozenset(("OPEN", "REDUCED", "CLOSED"))


@dataclass(frozen=True, slots=True)
class LifecycleEventFact:
    sequence: int
    state: str
    occurred_at: datetime
    program_hash: str
    data: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class PlanEvidence:
    """One Shadow plan and its lifecycle chain, as stored at the read cutoff."""

    plan_id: uuid.UUID
    program_id: uuid.UUID
    program_hash: str
    instrument_id: uuid.UUID
    symbol: str
    signal_session: date
    funding_price: Decimal  # the plan's limit (maximum entry)
    events: tuple[LifecycleEventFact, ...] = ()

    @property
    def state(self) -> str:
        return self.events[-1].state if self.events else "WAITING"


@dataclass(frozen=True, slots=True)
class ProgramEvidence:
    program: FrozenShadowProgram
    plans: tuple[PlanEvidence, ...]
    # Signal sessions with a complete planning run for this program.
    planned_sessions: frozenset[date]
    # Close mark per (instrument, session) from the stored daily bars.
    marks: Mapping[tuple[uuid.UUID, date], Decimal]


@dataclass(frozen=True, slots=True)
class MarketSeries:
    """Generation-wide series; ``None`` marks an unavailable session."""

    qqq_levels: Mapping[date, Decimal | None]
    cash_factors: Mapping[date, Decimal | None]
    sources: Mapping[str, str] = field(default_factory=dict)
    # Distributions whose ex-date lies in the read's original window but outside
    # its actual-session grid (before the first or after the last retained
    # session): reported, never silently dropped.
    uncredited_distributions: tuple[tuple[date, Decimal], ...] = ()


@dataclass(frozen=True, slots=True)
class ProgramRead:
    label: str
    inputs: CoreSatelliteInputs | None
    result: core_satellite.CoreSatelliteResult | None
    closed_trades: int
    profit_factor: Decimal | None
    profit_factor_unbounded: bool
    drawdown: Decimal | None
    data_complete: bool
    unresolved_outcomes: int
    average_r: Decimal | None
    reasons: tuple[str, ...]

    @property
    def curve(self) -> dict[date, Decimal | None]:
        return {} if self.result is None else self.result.curve()


@dataclass(frozen=True, slots=True)
class GenerationReadReport:
    kind: str
    session_index: int
    status: str  # DESCRIPTIVE, or the v3 decision status at the terminal read
    winner: str | None
    reason_codes: tuple[str, ...]
    report: Mapping[str, object]
    decision: ShadowDecisionV3 | None = None


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    result = Decimal(str(value))
    return result if result.is_finite() else None


def _datetime(value: object) -> datetime | None:
    if value is None:
        return None
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value))


def session_of(
    calendar: GenerationCalendar, instant: datetime, closed: frozenset[date] = frozenset()
) -> date | None:
    """The frozen session a fill at ``instant`` belongs to.

    That is the latest session whose open is at or before ``instant``: a fill
    inside a session's regular window belongs to it, and a fill observed after
    a close (before the next open) is counted at that session's close rather
    than invented on a later date. Before session 1 opens there is none.

    A confirmed closed session (N-09) is skipped: an instant after its frozen
    close belongs to the previous retained session; an instant inside its
    frozen hours is a fill on a day the exchange did not trade (none).
    """
    opens = [item.open_at for item in calendar.sessions]
    position = bisect_right(opens, instant)
    while position > 0:
        item = calendar.sessions[position - 1]
        if item.session_date not in closed:
            return item.session_date
        if instant <= item.close_at:
            return None
        position -= 1
    return None


def plan_fills(
    plan: PlanEvidence, calendar: GenerationCalendar, closed: frozenset[date] = frozenset()
) -> tuple[tuple[SleeveFill, ...], tuple[str, ...]]:
    """Dated fills from the lifecycle chain: the entry, then each quantity drop.

    A sale's price is reconstructed from the exact realized P&L change, so a
    half sale and the final exit are both priced as the lifecycle priced them.
    """
    fills: list[SleeveFill] = []
    reasons: list[str] = []
    entered = False
    held = 0
    realized = Decimal("0")
    entry_price: Decimal | None = None
    position_id = str(plan.plan_id)
    for event in sorted(plan.events, key=lambda item: item.sequence):
        data = event.data
        if event.state in _HELD and not entered:
            entry_price = _decimal(data.get("entry_price"))
            entry_at = _datetime(data.get("entry_at"))
            quantity = int(data.get("quantity") or 0)
            if entry_price is None or entry_price <= 0 or entry_at is None or quantity <= 0:
                reasons.append(FILL_MALFORMED)
                break
            session = session_of(calendar, entry_at, closed)
            if session is None:
                reasons.append(FILL_OFF_CALENDAR)
                break
            fills.append(SleeveFill(
                session=session, position_id=position_id, side=FillSide.BUY,
                quantity=Decimal(quantity), price=entry_price,
                funding_price=plan.funding_price,
            ))
            entered, held = True, quantity
        if not entered:
            continue
        remaining = 0 if event.state == "CLOSED" else int(data.get("remaining_quantity") or 0)
        current_realized = _decimal(data.get("realized_pnl")) or Decimal("0")
        if remaining < held:
            sold = held - remaining
            assert entry_price is not None
            price = entry_price + (current_realized - realized) / Decimal(sold)
            at = _datetime(
                data.get("exit_at") if event.state == "CLOSED"
                else data.get("last_evidence_cutoff_at")
            ) or event.occurred_at
            session = session_of(calendar, at, closed)
            if price <= 0:
                reasons.append(FILL_MALFORMED)
                break
            if session is None:
                reasons.append(FILL_OFF_CALENDAR)
                break
            fills.append(SleeveFill(
                session=session, position_id=position_id, side=FillSide.SELL,
                quantity=Decimal(sold), price=price,
            ))
            held, realized = remaining, current_realized
    return tuple(fills), tuple(reasons)


def position_marks(
    plans: Sequence[PlanEvidence],
    fills: Mapping[uuid.UUID, tuple[SleeveFill, ...]],
    dates: Sequence[date],
    marks: Mapping[tuple[uuid.UUID, date], Decimal],
) -> dict[date, dict[str, Decimal]]:
    """Close mark for every position held at a session's close (none invented)."""
    result: dict[date, dict[str, Decimal]] = {day: {} for day in dates}
    for plan in plans:
        held = Decimal("0")
        by_session: dict[date, list[SleeveFill]] = {}
        for fill in fills.get(plan.plan_id, ()):
            by_session.setdefault(fill.session, []).append(fill)
        for day in dates:
            for fill in by_session.get(day, ()):
                held += fill.quantity if fill.side is FillSide.BUY else -fill.quantity
            if held > 0 and (plan.instrument_id, day) in marks:
                result[day][str(plan.plan_id)] = marks[(plan.instrument_id, day)]
    return result


def net_trade_results(
    plans: Sequence[PlanEvidence], fills: Mapping[uuid.UUID, tuple[SleeveFill, ...]]
) -> tuple[Decimal, ...]:
    """Net P&L of each closed plan after 0.10 % per side (for net PF)."""
    results: list[Decimal] = []
    for plan in plans:
        if plan.state != "CLOSED":
            continue
        value = Decimal("0")
        for fill in fills.get(plan.plan_id, ()):
            notional = fill.quantity * fill.price
            if fill.side is FillSide.BUY:
                value -= notional * (1 + COST_PER_SIDE)
            else:
                value += notional * (1 - COST_PER_SIDE)
        results.append(value)
    return tuple(results)


def program_read(
    evidence: ProgramEvidence | None,
    *,
    label: str,
    calendar: GenerationCalendar,
    session_index: int,
    market: MarketSeries,
    terminal: bool,
    grid: EffectiveGrid | None = None,
) -> ProgramRead:
    """One program's evidence on the shared actual-session grid of a read at ``index``.

    Without ``grid`` no closure is exempted: the grid is the frozen prefix 1..index.
    """
    if evidence is None:
        return ProgramRead(label, None, None, 0, None, False, None, False, 0, None,
                           (PROGRAM_MISSING,))
    if grid is None:
        grid = effective_grid(
            calendar, session_index, (), cutoff=read_due_at(calendar, session_index)
        )
    program = evidence.program
    dates = grid.sessions
    reasons: list[str] = []
    if grid.limit_exceeded:
        reasons.append(CLOSURE_LIMIT_EXCEEDED)
    plans = evidence.plans
    if any(
        plan.program_id != program.id
        or plan.program_hash != program.program_hash
        or any(event.program_hash != program.program_hash for event in plan.events)
        for plan in plans
    ):
        reasons.append(EVIDENCE_LEAKAGE)
        plans = tuple(
            plan for plan in plans
            if plan.program_id == program.id and plan.program_hash == program.program_hash
            and all(event.program_hash == program.program_hash for event in plan.events)
        )
    # ORIGINAL-index admission prefix; only confirmed closures are exempt.
    admission = tuple(
        day for day in grid.original[: min(session_index, GENERATION_ADMISSION_SESSIONS)]
        if day not in grid.closed
    )
    if any(day not in evidence.planned_sessions for day in admission):
        reasons.append(PLANNING_SESSION_MISSING)
    if any(plan.state == "INCOMPLETE" for plan in plans):
        reasons.append(PLAN_INCOMPLETE)
    fills: dict[uuid.UUID, tuple[SleeveFill, ...]] = {}
    retained = set(dates)
    for plan in plans:
        plan_result, plan_reasons = plan_fills(plan, calendar, grid.closed)
        fills[plan.plan_id] = tuple(item for item in plan_result if item.session in retained)
        reasons.extend(plan_reasons)
    inputs = CoreSatelliteInputs(
        calendar=tuple(dates),
        qqq_levels={day: market.qqq_levels.get(day) for day in dates},
        cash_factors={day: market.cash_factors.get(day) for day in dates},
        fills=tuple(
            fill
            for plan in plans
            for fill in sorted(fills[plan.plan_id], key=lambda item: item.session)
        ),
        marks=position_marks(plans, fills, dates, evidence.marks),
        initial_equity=GENERATION_INITIAL_EQUITY,
    )
    result = core_satellite.reconstruct_core_satellite(inputs)
    if result.status != core_satellite.AVAILABLE:
        reasons.append(VALUATION_UNAVAILABLE)
    curve = result.curve()
    unresolved = sum(1 for plan in plans if plan.state not in _RESOLVED)
    closed = sum(1 for plan in plans if plan.state == "CLOSED")
    trades = net_trade_results(plans, fills)
    wins = sum((value for value in trades if value > 0), Decimal("0"))
    losses = -sum((value for value in trades if value < 0), Decimal("0"))
    realized_r = [
        value for plan in plans if plan.state == "CLOSED"
        if (value := _decimal(plan.events[-1].data.get("realized_r"))) is not None
    ]
    drawdown = (
        maximum_drawdown_fraction(value for value in curve.values() if value is not None)
        if curve else None
    )
    unique = tuple(dict.fromkeys(reasons))
    return ProgramRead(
        label=label,
        inputs=inputs,
        result=result,
        closed_trades=closed,
        profit_factor=(wins / losses) if losses > 0 else None,
        profit_factor_unbounded=bool(wins > 0 and losses == 0),
        drawdown=drawdown,
        # Open positions are expected at a descriptive read; at the terminal
        # read they are reported separately as unresolved outcomes.
        data_complete=not unique,
        unresolved_outcomes=unresolved if terminal else 0,
        average_r=(sum(realized_r, Decimal("0")) / len(realized_r)) if realized_r else None,
        reasons=unique,
    )


def _program_report(read: ProgramRead, qqq_curve: Mapping[date, Decimal | None],
                    dates: Sequence[date], unresolved: int) -> dict[str, object]:
    curve = read.curve
    result = read.result
    return {
        "closed_trades": read.closed_trades,
        "profit_factor": read.profit_factor,
        "profit_factor_unbounded": read.profit_factor_unbounded,
        "drawdown": read.drawdown,
        "average_r": read.average_r,
        "data_complete": read.data_complete,
        "unresolved_outcomes": unresolved,
        "reasons": list(read.reasons),
        "status": None if result is None else result.status,
        "missing": [] if result is None else [[day, what] for day, what in result.missing[:20]],
        "terminal_wealth": curve.get(dates[-1]) if curve else None,
        "terminal_wealth_vs_qqq": list(terminal_wealth_reasons(dates, curve, qqq_curve)),
        "curve_hash": canonical_hash(sorted(curve.items())),
        "inputs_hash": None if read.inputs is None else canonical_hash({
            "fills": [
                [fill.session, fill.position_id, fill.side.value, fill.quantity, fill.price,
                 fill.funding_price] for fill in read.inputs.fills
            ],
            "marks": sorted(
                [day, position, value]
                for day, values in read.inputs.marks.items() for position, value in values.items()
            ),
        }),
        "costs": None if result is None else result.costs(),
        "funding_shortfalls": 0 if result is None else len(result.funding_shortfalls),
    }


FamilyAssessor = Callable[
    [Sequence[date], evidence_stats.WealthCurve, Sequence[tuple[str, evidence_stats.WealthCurve]]],
    evidence_stats.FamilyAssessment,
]


def build_generation_read(
    *,
    kind: str,
    session_index: int,
    calendar: GenerationCalendar,
    programs: Mapping[str, ProgramEvidence],
    market: MarketSeries,
    family_assessor: FamilyAssessor = evidence_stats.assess_family,
    closures: Sequence[GenerationClosure] = (),
) -> GenerationReadReport:
    """A descriptive read (diagnostics only) or the sole terminal read (v3).

    ``closures`` are the generation's confirmed closures; only those known at
    this read's fixed cutoff (the ORIGINAL index session's close + 12 h) are
    exempted. Later evidence never changes this read.
    """
    if not (
        (kind == TERMINAL and session_index == GENERATION_TERMINAL_SESSION_INDEX)
        or (kind == DESCRIPTIVE and session_index in GENERATION_DESCRIPTIVE_READ_INDEXES)
    ):
        raise ValueError(
            "Reads are descriptive at 126/252/504/756 and terminal only at session 1,070."
        )
    terminal = kind == TERMINAL
    grid = effective_grid(
        calendar, session_index, closures, cutoff=read_due_at(calendar, session_index)
    )
    dates = grid.sessions
    reads = {
        label: program_read(
            programs.get(label), label=label, calendar=calendar,
            session_index=session_index, market=market, terminal=terminal, grid=grid,
        )
        for label in GENERATION_COHORT_LABELS
    }
    qqq = core_satellite.qqq_comparator_curve(
        dates, {day: market.qqq_levels.get(day) for day in dates}, GENERATION_INITIAL_EQUITY,
    )
    report: dict[str, object] = {
        "schema_version": GENERATION_READ_SCHEMA_VERSION,
        "autopilot_policy_version": AUTOPILOT_POLICY_VERSION_V3,
        "kind": kind,
        "session_index": session_index,
        # N-09: original prefix hash ("calendar_hash"), signed calendar hash,
        # effective grid hash, exclusions and actual session / return counts.
        **grid.report(),
        "market_sources": dict(market.sources),
        "uncredited_distributions": [list(item) for item in market.uncredited_distributions],
        "qqq_comparator": {
            "status": qqq.status,
            "terminal_value": qqq.curve.get(dates[-1]) if qqq.curve else None,
            "curve_hash": canonical_hash(sorted(qqq.curve.items())),
        },
        # B0 is one baseline reused by the three paired comparisons, never
        # counted as independent repetitions (N-02).
        "baseline_reuse": "B0_SHARED_BY_V1_V2_V3_NOT_INDEPENDENT",
        "programs": {
            label: _program_report(
                read, qqq.curve, dates,
                sum(1 for plan in (programs[label].plans if label in programs else ())
                    if plan.state not in _RESOLVED),
            )
            for label, read in reads.items()
        },
    }
    if not terminal:
        # Descriptive only: no family test, no p-values, no winner, no action.
        report["status"] = DESCRIPTIVE
        report["promotable"] = False
        return GenerationReadReport(
            kind=kind, session_index=session_index, status=DESCRIPTIVE, winner=None,
            reason_codes=(), report=report,
        )
    baseline = reads["B0"]
    assessment = ShadowAssessmentV3(
        calendar=tuple(dates),
        baseline_curve=baseline.curve,
        baseline_drawdown=baseline.drawdown,
        qqq_curve=qqq.curve,
        variants=tuple(
            ShadowVariantEvidenceV3(
                label=label,
                primary_curve=reads[label].curve,
                closed_trades=reads[label].closed_trades,
                profit_factor=reads[label].profit_factor,
                profit_factor_unbounded=reads[label].profit_factor_unbounded,
                drawdown=reads[label].drawdown,
                data_complete=reads[label].data_complete,
                unresolved_outcomes=reads[label].unresolved_outcomes,
                average_r=reads[label].average_r,
            )
            for label in evidence_stats.VARIANT_ORDER
        ),
        baseline_data_complete=baseline.data_complete,
        baseline_unresolved_outcomes=baseline.unresolved_outcomes,
        baseline_average_r=baseline.average_r,
    )
    decision = shadow_assessment_v3(assessment, family_assessor=family_assessor)
    report["status"] = decision.status
    report["winner"] = decision.winner
    report["variant_status"] = dict(decision.variant_status)
    report["variant_reasons"] = {key: list(value) for key, value in decision.reasons.items()}
    report["family"] = _family_report(decision.family)
    report["diagnostics"] = {key: dict(value) for key, value in decision.diagnostics.items()}
    reasons = tuple(sorted({code for codes in decision.reasons.values() for code in codes}))
    return GenerationReadReport(
        kind=kind, session_index=session_index, status=decision.status,
        winner=decision.winner, reason_codes=reasons, report=report, decision=decision,
    )


def _family_report(family: evidence_stats.FamilyAssessment | None) -> object:
    if family is None:
        return None
    blocks: dict[str, object] = {}
    for name, block in (("primary", family.primary), ("sensitivity", family.sensitivity)):
        if block is None:
            blocks[name] = None
            continue
        blocks[name] = {
            "block_length": block.block_length,
            "holm_rejected": sorted(block.holm.rejected),
            "comparisons": {
                item.label: {
                    "observed": item.observed,
                    "p_value": item.p_value,
                    "basic_lower_bound": item.basic_lower_bound,
                }
                for item in block.comparisons
            },
        }
    return blocks


def variant_assessment_status(decision: ShadowDecisionV3, label: str) -> str:
    """Per-variant row: the winner QUALIFIED; INCOMPLETE stays INCOMPLETE; else REJECTED."""
    status = decision.variant_status[label]
    if label == decision.winner:
        return "QUALIFIED"
    if status == "INCOMPLETE":
        return "INCOMPLETE"
    return "REJECTED"


def total_return_levels(
    dates: Sequence[date],
    closes: Mapping[date, Decimal | None],
    dividends: Mapping[date, Decimal] | None,
) -> dict[date, Decimal | None]:
    """QQQ total-return level, reinvesting each cash distribution at its ex-date close.

    ``dividends is None`` means no distribution source exists: total return
    cannot be built, so every level is unavailable (never price-only).

    ``dates`` is the actual-session grid. A distribution is credited at the
    first grid session on or after its ex-date, i.e. every ex-date in
    (previous session, session] counts at that session: an ex-date on a
    confirmed closed date (N-09) reaches the next retained close, never lost.
    """
    levels: dict[date, Decimal | None] = {day: None for day in dates}
    if dividends is None:
        return levels
    level: Decimal | None = None
    previous: Decimal | None = None
    previous_day: date | None = None
    for day in dates:
        close = closes.get(day)
        if close is None or not close.is_finite() or close <= 0:
            break  # the chain is broken: this and every later level is unavailable.
        if level is None or previous is None or previous_day is None:
            level = close
        else:
            distribution = sum(
                (amount for ex_date, amount in dividends.items()
                 if previous_day < ex_date <= day),
                Decimal("0"),
            )
            level = level * (close + distribution) / previous
        levels[day], previous, previous_day = level, close, day
    return levels


def uncredited_distributions(
    original: Sequence[date], grid: Sequence[date], dividends: Mapping[date, Decimal] | None
) -> tuple[tuple[date, Decimal], ...]:
    """Distributions in the original window that no grid session can credit.

    Before or on the first retained session the curves start from that close;
    after the last one (a closed read session) there is no retained close to
    credit it in this read. Both are reported, never silently dropped.
    """
    if not dividends or not original or not grid:
        return ()
    return tuple(
        (ex_date, dividends[ex_date]) for ex_date in sorted(dividends)
        if original[0] <= ex_date <= original[-1] and not grid[0] < ex_date <= grid[-1]
    )


def cash_factors_from_rates(
    dates: Sequence[date], rates: Mapping[date, Decimal] | None
) -> dict[date, Decimal | None]:
    """P-01 DTB3 accrual: 1 + rate/100 x calendar days/365 for cash held from the
    previous close, using the latest rate dated no later than the previous session.

    ``dates`` is the actual-session grid, so across a confirmed closure the
    factor of the next retained session spans the whole calendar-day gap.
    """
    factors: dict[date, Decimal | None] = {day: None for day in dates}
    if rates is None:
        return factors
    ordered = sorted(rates)
    for previous, day in zip(dates, dates[1:], strict=False):
        known = [stamp for stamp in ordered if stamp <= previous]
        if known:
            rate = rates[known[-1]]
            factors[day] = Decimal(1) + rate / Decimal(100) * Decimal((day - previous).days) / 365
    return factors
