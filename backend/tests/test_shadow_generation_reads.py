"""W-05 step 5: generation reads, terminal v3 assessment and their fail-closed rules.

Fixtures cover N-01/N-02/N-03 and the W-06 interface: the full 1,070-session
horizon with its activation tail, the sole terminal read through
``CoreSatelliteInputs`` -> ``ShadowAssessmentV3`` -> paper-auto-promotion-v3,
descriptive reads that never act on a winner, slow cadence / unresolved outcome
/ missing mark / missing total-return source as INCOMPLETE (never REJECTED),
cross-program leakage, B0 as a research reference, manifest-only admission and
the unchanged legacy program.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest
from test_shadow_challenger import _program as legacy_program
from test_shadow_generation_lifecycle import CALENDAR
from test_shadow_generation_manifest import AUTHORITY, registration

from swing_trading_assistant.strategy import evidence_stats as es
from swing_trading_assistant.strategy.paper_autopilot import (
    AUTOPILOT_POLICY_VERSION_V3,
    V3_BASELINE_UNRESOLVED_OUTCOMES,
    V3_DATA_INCOMPLETE,
    V3_STATISTIC_UNAVAILABLE,
    V3_TRADES_INSUFFICIENT,
    V3_UNRESOLVED_OUTCOMES,
)
from swing_trading_assistant.strategy.shadow_challenger import (
    GENERATION_ADMISSION_SESSIONS,
    GENERATION_DESCRIPTIVE_READ_INDEXES,
    GENERATION_INITIAL_EQUITY,
    GENERATION_TERMINAL_SESSION_INDEX,
    LEGACY_HOLDOUT_SESSIONS,
    LEGACY_LIFECYCLE_VERSION,
    FrozenShadowProgram,
    assess_shadow_promotion,
)
from swing_trading_assistant.strategy.shadow_generation import (
    DESCRIPTIVE,
    TERMINAL,
    GenerationCalendar,
)
from swing_trading_assistant.strategy.shadow_generation_evidence import (
    EVIDENCE_LEAKAGE,
    PLAN_INCOMPLETE,
    PLANNING_SESSION_MISSING,
    PROGRAM_MISSING,
    VALUATION_UNAVAILABLE,
    LifecycleEventFact,
    MarketSeries,
    PlanEvidence,
    ProgramEvidence,
    build_generation_read,
    cash_factors_from_rates,
    plan_fills,
    program_read,
    total_return_levels,
)
from swing_trading_assistant.strategy.shadow_generation_manifest import (
    ADMISSION_ALREADY_OPEN,
    ActiveAuthority,
    GenerationAdmissionRefused,
    GenerationManifest,
    GenerationRegistration,
    build_generation_manifest,
)
from swing_trading_assistant.strategy.shadow_generation_reads import (
    UNAVAILABLE_SOURCE,
    StoredBarsMarketSource,
    variant_assessment,
)
from swing_trading_assistant.strategy.shadow_qualification import (
    generation_promotion_blockers,
)
from swing_trading_assistant.strategy.shadow_runtime import (
    GenerationAdmissionResult,
    ManifestGenerationAdmission,
    ShadowGovernanceRunner,
)

MANIFEST = build_generation_manifest(registration(), authority=AUTHORITY)
PROGRAMS = {str(program.cohort_label): program for program in MANIFEST.programs}
DATES = CALENDAR.dates
# The legacy program fixture's hash as computed by main before W-05 (6cd5b4b).
LEGACY_PROGRAM_HASH = "be6fe52d1d59e1aae373bfbdd05bf2ee42b5fab25e4fb45da1a96edba2925884"


# --- synthetic full-horizon evidence ----------------------------------------


def _at(index: int, minutes: int, calendar: GenerationCalendar = CALENDAR) -> datetime:
    """``minutes`` after the open of frozen session ``index`` (1-based)."""
    return calendar.session(index).open_at + timedelta(minutes=minutes)


def _event(program: FrozenShadowProgram, sequence: int, state: str, **data: object) -> (
    LifecycleEventFact
):
    return LifecycleEventFact(
        sequence=sequence,
        state=state,
        occurred_at=data.pop("occurred_at", _at(1, 1)),  # type: ignore[arg-type]
        program_hash=program.program_hash,
        data={key: (value.isoformat() if isinstance(value, datetime) else value)
              for key, value in data.items()},
    )


def _trade(
    program: FrozenShadowProgram,
    instrument: uuid.UUID,
    number: int,
    *,
    entry_index: int,
    exit_index: int | None,
    exit_price: Decimal,
    quantity: int = 100,
    calendar: GenerationCalendar = CALENDAR,
) -> PlanEvidence:
    """One plan entered at 100 on ``entry_index``; closed on ``exit_index`` (None: open)."""
    entry_at = _at(entry_index, 60, calendar)
    opened = _event(
        program, 1, "OPEN", entry_price="100", entry_at=entry_at, quantity=quantity,
        remaining_quantity=quantity, realized_pnl="0", occurred_at=entry_at,
    )
    events = [opened]
    if exit_index is not None:
        exit_at = _at(exit_index, 120, calendar)
        realized = Decimal(quantity) * (exit_price - 100)
        events.append(_event(
            program, 2, "CLOSED", entry_price="100", entry_at=entry_at, quantity=quantity,
            remaining_quantity=0, realized_pnl=str(realized),
            realized_r=str(realized / Decimal(quantity * 2)), exit_at=exit_at,
            occurred_at=exit_at,
        ))
    return PlanEvidence(
        plan_id=uuid.uuid5(program.id, f"plan:{number}"),
        program_id=program.id,
        program_hash=program.program_hash,
        instrument_id=instrument,
        symbol="AAA",
        signal_session=calendar.dates[entry_index - 3],
        funding_price=Decimal("100.5"),
        events=tuple(events),
    )


def _evidence(
    label: str,
    *,
    trades: int = 300,
    exit_price: Decimal = Decimal("103"),
    open_last: bool = False,
    drop_mark: bool = False,
    planned: frozenset[date] | None = None,
    extra: Sequence[PlanEvidence] = (),
    program: FrozenShadowProgram | None = None,
    calendar: GenerationCalendar = CALENDAR,
) -> ProgramEvidence:
    """``trades`` closed plans, three sessions apart, each held over two closes."""
    program = program or PROGRAMS[label]
    dates = calendar.dates
    if planned is None:
        planned = frozenset(dates[:GENERATION_ADMISSION_SESSIONS])
    instrument = uuid.uuid5(program.id, "instrument")
    plans = [
        _trade(program, instrument, number, entry_index=4 + 3 * number,
               exit_index=6 + 3 * number, exit_price=exit_price, calendar=calendar)
        for number in range(trades)
    ]
    if open_last:
        # Admitted on session 1,008; entered on the second activation session and
        # still open at session 1,070 (an unresolved outcome).
        plans.append(_trade(program, instrument, trades, entry_index=1010,
                            exit_index=None, exit_price=exit_price, calendar=calendar))
    marks = {(instrument, day): Decimal("100") for day in dates}
    if drop_mark:
        del marks[(instrument, dates[3])]  # a close of the first held position
    return ProgramEvidence(
        program=program, plans=(*plans, *extra), planned_sessions=planned, marks=marks,
    )


def _market(
    *, qqq: bool = True, cash: bool = True, dates: Sequence[date] = DATES
) -> MarketSeries:
    levels = {day: Decimal("400") * Decimal("1.0001") ** index
              for index, day in enumerate(dates)}
    return MarketSeries(
        qqq_levels=levels if qqq else {day: None for day in dates},
        cash_factors={day: Decimal("1.0001") if cash else None for day in dates},
        sources={"qqq_distributions": "fixture", "cash_proxy": "fixture"},
    )


def _block(length: int, p_values: dict[str, Fraction], bounds: dict[str, float]) -> (
    es.BlockFamilyResult
):
    return es.BlockFamilyResult(
        block_length=length,
        comparisons=tuple(
            es.ComparisonResult(
                label=label, block_length=length, observed=0.1, exceedances=0,
                p_value=p_values[label], basic_lower_bound=bounds[label],
                resampled_upper_quantile=0.0,
            )
            for label in es.VARIANT_ORDER
        ),
        holm=es.holm_step_down([(label, p_values[label]) for label in es.VARIANT_ORDER]),
    )


class _Family:
    """Records the one family call; by default V1 and V2 pass Holm, V1 has the larger bound."""

    def __init__(self, passing: tuple[str, ...] = ("V1", "V2")) -> None:
        self.passing = passing
        self.calls: list[tuple[Sequence[date], es.WealthCurve, list[str]]] = []

    def __call__(
        self,
        calendar: Sequence[date],
        baseline: es.WealthCurve,
        variants: Sequence[tuple[str, es.WealthCurve]],
    ) -> es.FamilyAssessment:
        self.calls.append((tuple(calendar), baseline, [label for label, _ in variants]))
        p = {label: Fraction(1, 10_001) if label in self.passing else Fraction(1)
             for label in es.VARIANT_ORDER}
        bounds = {"V1": 0.30, "V2": 0.20, "V3": 0.10}
        primary = _block(21, p, bounds)
        sensitivity = _block(63, p, bounds)
        return es.FamilyAssessment(
            status=es.AVAILABLE, observations=len(calendar) - 1, missing_dates={},
            primary=primary, sensitivity=sensitivity,
            passed=es.both_block_rule(primary.holm, sensitivity.holm),
        )


def _never(*args: object) -> es.FamilyAssessment:
    raise AssertionError("No significance look may happen here.")


def _complete_programs(**overrides: ProgramEvidence) -> dict[str, ProgramEvidence]:
    programs = {
        "B0": _evidence("B0", exit_price=Decimal("99.5")),
        "V1": _evidence("V1"),
        "V2": _evidence("V2", exit_price=Decimal("102.5")),
        "V3": _evidence("V3", exit_price=Decimal("98")),
    }
    programs.update(overrides)
    return programs


def _terminal(programs: dict[str, ProgramEvidence], *, family: Any = None,
              market: MarketSeries | None = None):
    return build_generation_read(
        kind=TERMINAL, session_index=GENERATION_TERMINAL_SESSION_INDEX, calendar=CALENDAR,
        programs=programs, market=market or _market(), family_assessor=family or _Family(),
    )


# --- the sole terminal read --------------------------------------------------


def test_full_horizon_terminal_read_is_the_one_v3_assessment() -> None:
    family = _Family()
    read = _terminal(_complete_programs(), family=family)

    # One family call over the whole frozen 1,070-session calendar, B0 the
    # shared baseline, the variants exactly V1, V2, V3 in order.
    assert len(family.calls) == 1
    calendar, baseline, labels = family.calls[0]
    assert calendar == DATES and len(calendar) == GENERATION_TERMINAL_SESSION_INDEX
    assert labels == ["V1", "V2", "V3"]
    assert set(baseline) == set(DATES)
    assert read.status == "ELIGIBLE" and read.winner == "V1"
    decision = read.decision
    assert decision is not None
    assert dict(decision.variant_status) == {
        "V1": "ELIGIBLE", "V2": "NOT_SELECTED", "V3": "REJECTED",
    }
    report = read.report
    assert report["autopilot_policy_version"] == AUTOPILOT_POLICY_VERSION_V3
    assert report["baseline_reuse"] == "B0_SHARED_BY_V1_V2_V3_NOT_INDEPENDENT"
    programs = report["programs"]
    assert isinstance(programs, dict)
    for label in ("B0", "V1", "V2", "V3"):
        assert programs[label]["data_complete"] is True
        assert programs[label]["unresolved_outcomes"] == 0
        assert programs[label]["closed_trades"] == 300
    # Per-variant rows: only the winner is promotable, under the v3 identity.
    rows = {
        label: variant_assessment(
            program=PROGRAMS[label], manifest_hash=MANIFEST.manifest_hash,
            terminal_read_hash="a" * 64, report=read, source_outcome_hashes=(),
            cutoff=CALENDAR.sessions[-1].close_at + timedelta(hours=12),
        )
        for label in ("V1", "V2", "V3")
    }
    assert rows["V1"].status == "QUALIFIED" and rows["V1"].promotable is True
    assert rows["V1"].reason_codes == ()
    assert rows["V1"].metrics["autopilot_policy_version"] == AUTOPILOT_POLICY_VERSION_V3
    assert rows["V2"].status == "REJECTED" and rows["V2"].promotable is False
    assert rows["V3"].status == "REJECTED" and rows["V3"].promotable is False
    with pytest.raises(ValueError):
        variant_assessment(
            program=PROGRAMS["B0"], manifest_hash=MANIFEST.manifest_hash,
            terminal_read_hash="a" * 64, report=read, source_outcome_hashes=(),
            cutoff=CALENDAR.sessions[-1].close_at,
        )


def test_each_program_is_its_own_usd_100k_core_satellite_ledger() -> None:
    programs = _complete_programs()
    reads = {
        label: program_read(
            programs[label], label=label, calendar=CALENDAR,
            session_index=GENERATION_TERMINAL_SESSION_INDEX, market=_market(), terminal=True,
        )
        for label in programs
    }
    for label, read in reads.items():
        assert read.inputs is not None
        assert read.inputs.initial_equity == GENERATION_INITIAL_EQUITY
        assert read.inputs.calendar == DATES
        own = {str(plan.plan_id) for plan in programs[label].plans}
        assert {fill.position_id for fill in read.inputs.fills} == own
        # Funding is sized from the plan limit; the fill keeps its raw price.
        buys = [fill for fill in read.inputs.fills if fill.side.value == "BUY"]
        assert {fill.funding_price for fill in buys} == {Decimal("100.5")}
        assert {fill.price for fill in buys} == {Decimal("100")}
    assert len({tuple(read.curve.values()) for read in reads.values()}) == 4


@pytest.mark.parametrize("trades", [0, 40, 249])
def test_slow_cadence_is_terminal_incomplete_never_rejected(trades: int) -> None:
    programs = {
        label: _evidence(label, trades=trades) for label in ("B0", "V1", "V2", "V3")
    }
    read = _terminal(programs)
    assert read.status == "INCOMPLETE" and read.winner is None
    assert read.decision is not None
    assert set(read.decision.variant_status.values()) == {"INCOMPLETE"}
    for label in ("V1", "V2", "V3"):
        assert V3_TRADES_INSUFFICIENT in read.decision.reasons[label]
        row = variant_assessment(
            program=PROGRAMS[label], manifest_hash=MANIFEST.manifest_hash,
            terminal_read_hash="a" * 64, report=read, source_outcome_hashes=(),
            cutoff=CALENDAR.sessions[-1].close_at,
        )
        assert row.status == "INCOMPLETE" and row.complete is False
        assert row.promotable is False


def test_unresolved_outcome_at_session_1070_blocks_the_whole_family() -> None:
    read = _terminal(_complete_programs(V2=_evidence("V2", open_last=True)), family=_never)
    assert read.status == "INCOMPLETE" and read.winner is None
    assert read.decision is not None
    assert read.decision.family is None
    assert V3_UNRESOLVED_OUTCOMES in read.decision.reasons["V2"]
    for label in ("V1", "V2", "V3"):
        assert V3_STATISTIC_UNAVAILABLE in read.decision.reasons[label]
        assert read.decision.variant_status[label] == "INCOMPLETE"
    # An unresolved B0 plan blocks every comparison too.
    read = _terminal(_complete_programs(B0=_evidence("B0", open_last=True)), family=_never)
    assert read.status == "INCOMPLETE"
    assert read.decision is not None
    assert all(
        V3_BASELINE_UNRESOLVED_OUTCOMES in read.decision.reasons[label]
        for label in ("V1", "V2", "V3")
    )


def test_missing_mark_is_incomplete_valuation_not_a_rejection() -> None:
    read = _terminal(_complete_programs(V3=_evidence("V3", drop_mark=True)), family=_never)
    assert read.status == "INCOMPLETE" and read.winner is None
    programs = read.report["programs"]
    assert isinstance(programs, dict)
    assert VALUATION_UNAVAILABLE in programs["V3"]["reasons"]
    assert programs["V3"]["status"] == "UNAVAILABLE"
    assert read.decision is not None
    assert V3_DATA_INCOMPLETE in read.decision.reasons["V3"]
    assert set(read.decision.variant_status.values()) == {"INCOMPLETE"}


def test_missing_planning_session_or_incomplete_plan_is_incomplete() -> None:
    gap = _evidence("V1", planned=frozenset(DATES[:GENERATION_ADMISSION_SESSIONS]) - {DATES[500]})
    read = _terminal(_complete_programs(V1=gap), family=_never)
    assert read.status == "INCOMPLETE"
    programs = read.report["programs"]
    assert isinstance(programs, dict)
    assert PLANNING_SESSION_MISSING in programs["V1"]["reasons"]
    program = PROGRAMS["V2"]
    broken = replace(
        _trade(program, uuid.uuid4(), 999, entry_index=1000, exit_index=None,
               exit_price=Decimal("100")),
        events=(_event(program, 1, "INCOMPLETE"),),
    )
    read = _terminal(_complete_programs(V2=_evidence("V2", extra=(broken,))), family=_never)
    assert read.status == "INCOMPLETE"
    programs = read.report["programs"]
    assert isinstance(programs, dict)
    assert PLAN_INCOMPLETE in programs["V2"]["reasons"]


def test_total_return_or_cash_source_unavailable_is_incomplete_not_price_only() -> None:
    for market in (_market(qqq=False), _market(cash=False)):
        read = _terminal(_complete_programs(), family=_never, market=market)
        assert read.status == "INCOMPLETE" and read.winner is None
        programs = read.report["programs"]
        assert isinstance(programs, dict)
        assert all(VALUATION_UNAVAILABLE in programs[label]["reasons"] for label in programs)
    # The production source refuses price-only levels until W-01a/W-01b exist.
    assert total_return_levels(DATES[:3], {day: Decimal("100") for day in DATES[:3]}, None) == {
        day: None for day in DATES[:3]
    }
    assert cash_factors_from_rates(DATES[:3], None) == {day: None for day in DATES[:3]}
    source = StoredBarsMarketSource()
    assert source._sources["qqq_distributions"] == UNAVAILABLE_SOURCE
    assert source._sources["cash_proxy"] == UNAVAILABLE_SOURCE


def test_total_return_and_dtb3_factor_arithmetic() -> None:
    days = DATES[:3]
    closes = {days[0]: Decimal("100"), days[1]: Decimal("101"), days[2]: Decimal("100")}
    levels = total_return_levels(days, closes, {days[1]: Decimal("1")})
    assert levels[days[0]] == Decimal("100")
    assert levels[days[1]] == Decimal("102")  # reinvested at the ex-date close
    assert levels[days[2]] == Decimal("102") * Decimal("100") / Decimal("101")
    # A broken close chain makes that level and every later one unavailable.
    gap = total_return_levels(days, {days[0]: Decimal("100"), days[2]: Decimal("99")}, {})
    assert gap[days[1]] is None and gap[days[2]] is None
    rates = {days[0] - timedelta(days=3): Decimal("5")}
    factors = cash_factors_from_rates(days, rates)
    assert factors[days[0]] is None
    elapsed = (days[1] - days[0]).days
    assert factors[days[1]] == 1 + Decimal("5") / 100 * Decimal(elapsed) / 365


def test_missing_program_is_passed_as_incomplete_never_left_out() -> None:
    programs = _complete_programs()
    del programs["V2"]
    read = _terminal(programs, family=_never)
    assert read.status == "INCOMPLETE" and read.winner is None
    report_programs = read.report["programs"]
    assert isinstance(report_programs, dict)
    assert set(report_programs) == {"B0", "V1", "V2", "V3"}
    assert report_programs["V2"]["reasons"] == [PROGRAM_MISSING]
    assert read.decision is not None
    assert tuple(read.decision.variant_status) == ("V1", "V2", "V3")
    assert read.decision.variant_status["V2"] == "INCOMPLETE"


# --- leakage and identity ----------------------------------------------------


def test_cross_program_fill_and_capital_leakage_fails_closed() -> None:
    v1 = PROGRAMS["V1"]
    foreign = _trade(v1, uuid.uuid4(), 777, entry_index=20, exit_index=22,
                     exit_price=Decimal("150"))
    leaked = _evidence("B0", exit_price=Decimal("99.5"), extra=(foreign,))
    read = program_read(
        leaked, label="B0", calendar=CALENDAR, session_index=GENERATION_TERMINAL_SESSION_INDEX,
        market=_market(), terminal=True,
    )
    assert EVIDENCE_LEAKAGE in read.reasons and read.data_complete is False
    assert read.inputs is not None
    # The foreign fill never reaches B0's ledger.
    assert str(foreign.plan_id) not in {fill.position_id for fill in read.inputs.fills}
    whole = _terminal(_complete_programs(B0=leaked), family=_never)
    assert whole.status == "INCOMPLETE" and whole.winner is None
    # An event re-hashed to another program inside an own plan is leakage too.
    own = _evidence("V3", exit_price=Decimal("98"))
    first = own.plans[0]
    tampered = replace(first, events=(
        first.events[0], replace(first.events[1], program_hash=v1.program_hash),
    ))
    read = program_read(
        replace(own, plans=(tampered, *own.plans[1:])), label="V3", calendar=CALENDAR,
        session_index=GENERATION_TERMINAL_SESSION_INDEX, market=_market(), terminal=True,
    )
    assert EVIDENCE_LEAKAGE in read.reasons


def test_mid_run_strategy_or_data_identity_change_fails_closed() -> None:
    from swing_trading_assistant.strategy.shadow_generation import GenerationIdentityError
    from swing_trading_assistant.strategy.shadow_generation_manifest import (
        verify_generation_members,
    )

    row = {
        "generation_id": MANIFEST.generation_id,
        "manifest": MANIFEST.manifest,
        "manifest_hash": MANIFEST.manifest_hash,
        "frozen_calendar_hash": CALENDAR.calendar_hash,
        "b0_active_authority_hash": MANIFEST.b0_active_authority_hash,
        "start_session": CALENDAR.start_session,
        "admission_end_session": CALENDAR.admission_end_session,
    }
    stored = {program.id: program.program_hash for program in MANIFEST.programs}
    verify_generation_members(manifest_row=row, programs=MANIFEST.programs,
                              stored_program_hashes=stored)
    v2 = PROGRAMS["V2"]
    for changed in (
        replace(v2, universe_release_hash="7" * 64),  # data identity
        replace(v2, planning_policy_hash="6" * 64),  # planning identity
        replace(v2, risk_envelope_hash="5" * 64),  # sizing/risk identity
    ):
        members = tuple(changed if p.id == v2.id else p for p in MANIFEST.programs)
        with pytest.raises(GenerationIdentityError):
            verify_generation_members(manifest_row=row, programs=members,
                                      stored_program_hashes=stored)
    # A strategy identity change is refused when the program is built.
    with pytest.raises(ValueError):
        replace(v2, challenger_parameters={**v2.challenger_parameters, "confirmation_minimum": 3})


# --- descriptive reads -------------------------------------------------------


@pytest.mark.parametrize("index", GENERATION_DESCRIPTIVE_READ_INDEXES)
def test_descriptive_reads_never_test_never_pick_a_winner(index: int) -> None:
    read = build_generation_read(
        kind=DESCRIPTIVE, session_index=index, calendar=CALENDAR,
        programs=_complete_programs(), market=_market(), family_assessor=_never,
    )
    assert read.status == DESCRIPTIVE and read.winner is None
    assert read.decision is None and read.reason_codes == ()
    assert read.report["promotable"] is False
    for key in ("winner", "family", "variant_status", "diagnostics"):
        assert key not in read.report
    programs = read.report["programs"]
    assert isinstance(programs, dict)
    # Open positions at a descriptive read are normal, not unresolved outcomes.
    assert all(programs[label]["data_complete"] for label in programs)


def test_reads_exist_only_at_the_fixed_schedule() -> None:
    for kind, index in ((TERMINAL, 756), (TERMINAL, 1069), (DESCRIPTIVE, 1070),
                        (DESCRIPTIVE, 127), (DESCRIPTIVE, 1)):
        with pytest.raises(ValueError):
            build_generation_read(
                kind=kind, session_index=index, calendar=CALENDAR,
                programs=_complete_programs(), market=_market(), family_assessor=_never,
            )


# --- fills from the lifecycle chain ------------------------------------------


def test_half_sale_and_after_close_exit_become_dated_raw_fills() -> None:
    program = PROGRAMS["B0"]
    entry_at = _at(10, 30)
    half_at = _at(11, 200)
    exit_at = CALENDAR.session(12).close_at + timedelta(minutes=30)  # after the close
    plan = PlanEvidence(
        plan_id=uuid.uuid4(), program_id=program.id, program_hash=program.program_hash,
        instrument_id=uuid.uuid4(), symbol="AAA", signal_session=DATES[7],
        funding_price=Decimal("101"),
        events=(
            _event(program, 1, "OPEN", entry_price="100", entry_at=entry_at, quantity=100,
                   remaining_quantity=100, realized_pnl="0"),
            _event(program, 2, "REDUCED", entry_price="100", entry_at=entry_at, quantity=100,
                   remaining_quantity=50, realized_pnl="150",
                   last_evidence_cutoff_at=half_at),
            _event(program, 3, "CLOSED", entry_price="100", entry_at=entry_at, quantity=100,
                   remaining_quantity=0, realized_pnl="400", exit_at=exit_at),
        ),
    )
    fills, reasons = plan_fills(plan, CALENDAR)
    assert reasons == ()
    assert [(fill.session, fill.side.value, fill.quantity, fill.price) for fill in fills] == [
        (DATES[9], "BUY", Decimal(100), Decimal("100")),
        (DATES[10], "SELL", Decimal(50), Decimal("103")),
        (DATES[11], "SELL", Decimal(50), Decimal("105")),
    ]
    assert fills[0].funding_price == Decimal("101")
    # A fill before the generation's first open is off the frozen calendar.
    early = replace(plan, events=(
        _event(program, 1, "OPEN", entry_price="100",
               entry_at=CALENDAR.sessions[0].open_at - timedelta(days=1), quantity=100,
               remaining_quantity=100, realized_pnl="0"),
    ))
    assert plan_fills(early, CALENDAR)[1] == ("SHADOW_GENERATION_FILL_OFF_CALENDAR",)


# --- promotion gates for a generation winner ---------------------------------


def _manifest_row(manifest: GenerationManifest) -> dict[str, object]:
    return {
        "b0_is_research_reference": manifest.b0_is_research_reference,
        "b0_active_authority_hash": manifest.b0_active_authority_hash,
        "b0_active_strategy_version": manifest.authority.strategy_version,
    }


def test_b0_research_reference_blocks_automatic_replacement_of_the_incumbent() -> None:
    incumbent = {"version": AUTHORITY.strategy_version, "parameter_hash": AUTHORITY.parameter_hash}
    # B0 equals the actual authority: a conditional-hold winner (V3) is not blocked.
    assert generation_promotion_blockers(
        manifest_row=_manifest_row(MANIFEST), program=PROGRAMS["V3"], active=incumbent,
    ) == ()
    # trailing-dead-money-v2 is executable but not Champion-activatable (W-04).
    assert generation_promotion_blockers(
        manifest_row=_manifest_row(MANIFEST), program=PROGRAMS["V1"], active=incumbent,
    ) == ("SHADOW_GENERATION_EXIT_NOT_CHAMPION_ACTIVATABLE",)
    # The documented B0 differs from the actual authority: B0 is a research
    # reference and no winner automatically replaces that different incumbent.
    other = ActiveAuthority(AUTHORITY.strategy_id, "paper-incumbent", "8" * 64)
    reference = build_generation_manifest(registration(), authority=other)
    assert reference.b0_is_research_reference
    blockers = generation_promotion_blockers(
        manifest_row=_manifest_row(reference), program=reference.program("V3"),
        active={"version": "paper-incumbent", "parameter_hash": "8" * 64},
    )
    assert blockers == ("SHADOW_GENERATION_B0_RESEARCH_REFERENCE",)
    # An incumbent that changed since registration is never replaced either.
    moved = generation_promotion_blockers(
        manifest_row=_manifest_row(MANIFEST), program=PROGRAMS["V3"],
        active={"version": "paper-later", "parameter_hash": "9" * 64},
    )
    assert moved == ("SHADOW_GENERATION_INCUMBENT_CHANGED",)


# --- admission only via the manifest -----------------------------------------


class _GovernanceRepository:
    def __init__(self) -> None:
        self.nominations = 0

    def next_nomination(self, *, now: datetime) -> None:
        self.nominations += 1
        raise AssertionError("The legacy 15-session nomination path must not run.")

    def nominate_program(self, nomination: object) -> None:
        raise AssertionError("No legacy program may be frozen.")

    def expire_waiting_plans(self, *, now: datetime) -> int:
        return 0

    def active_program(self) -> None:
        return None


class _Registrar:
    def __init__(self, *, refuse: str | None = None) -> None:
        self.refuse = refuse
        self.stored: set[str] = set()

    def generation_registered(self, registration: GenerationRegistration) -> bool:
        return registration.registration_doc_hash in self.stored

    def register_generation(
        self, registration: GenerationRegistration, *, now: datetime
    ) -> GenerationManifest:
        if self.refuse is not None:
            raise GenerationAdmissionRefused(self.refuse, "refused")
        self.stored.add(registration.registration_doc_hash)
        return build_generation_manifest(registration, authority=AUTHORITY)


def test_governor_admits_only_through_the_manifest() -> None:
    now = CALENDAR.sessions[0].open_at - timedelta(hours=10)
    repository = _GovernanceRepository()
    # No registration: nothing is admitted and the legacy path never runs.
    idle = ShadowGovernanceRunner(repository).run(now=now)  # type: ignore[arg-type]
    assert idle.status == "IDLE" and idle.nominated is False
    assert idle.generation_admitted is False and repository.nominations == 0

    registrar = _Registrar()
    admission = ManifestGenerationAdmission(registrar, lambda: registration())
    runner = ShadowGovernanceRunner(
        repository, generation_admission=admission,  # type: ignore[arg-type]
    )
    first = runner.run(now=now)
    assert first.status == "COMPLETE" and first.generation_admitted is True
    assert first.nominated is True and repository.nominations == 0
    # An identical retry is idempotent and is not a second admission.
    again = runner.run(now=now)
    assert again.generation_admitted is False and again.status == "IDLE"

    refused = ShadowGovernanceRunner(
        repository,  # type: ignore[arg-type]
        generation_admission=ManifestGenerationAdmission(
            _Registrar(refuse=ADMISSION_ALREADY_OPEN), lambda: registration()
        ),
    ).run(now=now)
    assert refused.status == "IDLE" and refused.generation_admitted is False
    assert refused.nomination_skipped_reason == ADMISSION_ALREADY_OPEN
    assert admission.admit(now=now) == GenerationAdmissionResult()


# --- legacy programs keep v1 semantics and hashes ----------------------------


def test_legacy_program_keeps_its_15_session_semantics_and_hash() -> None:
    program = legacy_program()
    assert program.lifecycle_version == LEGACY_LIFECYCLE_VERSION
    assert program.planning_window_sessions == LEGACY_HOLDOUT_SESSIONS == 15
    assert program.program_hash == LEGACY_PROGRAM_HASH
    assert program.admission_sessions is None and program.generation_id is None
    # A generation program is never assessed by the legacy 15-session assessor.
    with pytest.raises(ValueError):
        assess_shadow_promotion(
            program=PROGRAMS["V1"], outcomes=(), context=None,  # type: ignore[arg-type]
            now=CALENDAR.sessions[-1].close_at,
        )


# --- PostgreSQL: reads are records, the terminal read is the only assessment -


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_postgres_descriptive_reads_are_records_and_terminal_is_incomplete() -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from test_shadow_generation_manifest import _far_calendar

    from swing_trading_assistant.strategy.champion_v1.identity import STRATEGY_ID
    from swing_trading_assistant.strategy.shadow_generation_manifest import B0_PARAMETERS
    from swing_trading_assistant.strategy.shadow_generation_reads import (
        PostgresShadowGenerationReadRunner,
    )
    from swing_trading_assistant.strategy.shadow_repository import (
        PostgresShadowChallengerRepository,
    )

    calendar = _far_calendar()
    request = registration(calendar)
    now = calendar.sessions[0].open_at - timedelta(hours=10)
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection, connection.begin() as transaction:
        factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        version_id = uuid.uuid4()
        connection.execute(text(
            "INSERT INTO strategy_versions (id, strategy_id, version, parameter_hash, "
            "code_hash, status, activated_at) VALUES (:id, :sid, :version, :hash, :code, "
            "'ACTIVE', :at)"
        ), {"id": version_id, "sid": STRATEGY_ID, "version": f"w05r-{version_id.hex[:12]}",
            "hash": B0_PARAMETERS.parameter_hash, "code": "a" * 64, "at": now})
        connection.execute(text(
            "INSERT INTO paper_strategy_activation_events (id, strategy_version_id, "
            "prior_strategy_version_id, trial_id, action, reason_codes, idempotency_key, "
            "paper_authority, live_authority, occurred_at) VALUES (:id, :version_id, NULL, "
            "NULL, 'BASELINE', '[\"W05_TEST\"]'::jsonb, :key, true, false, :at)"
        ), {"id": uuid.uuid4(), "version_id": version_id, "key": f"w05r:{version_id}",
            "at": now - timedelta(minutes=1)})
        for item in calendar.sessions[:5]:
            connection.execute(text(
                "INSERT INTO market_sessions (session_date, open_at, close_at, source, "
                "calendar_version, ingested_at) VALUES (:day, :open, :close, 'alpaca', "
                "'alpaca-v2', :at) ON CONFLICT (session_date) DO NOTHING"
            ), {"day": item.session_date, "open": item.open_at, "close": item.close_at,
                "at": now})
        repository = PostgresShadowChallengerRepository(factory)
        try:
            manifest = repository.register_generation(request, now=now)
            programs_before = connection.execute(text(
                "SELECT id, program_hash, state FROM paper_shadow_challenger_programs "
                "WHERE generation_id=:id ORDER BY id"), {"id": manifest.generation_id}).all()
            runner = PostgresShadowGenerationReadRunner(factory)

            def reads() -> list[tuple[str, int, str, str | None]]:
                return [tuple(row) for row in connection.execute(text(
                    "SELECT read_kind, session_index, status, winner "
                    "FROM paper_shadow_generation_reads WHERE generation_id=:id "
                    "ORDER BY session_index"), {"id": manifest.generation_id}).all()]

            def assessments() -> list[tuple[str, bool]]:
                return [tuple(row) for row in connection.execute(text(
                    "SELECT assessment.status, assessment.promotable "
                    "FROM paper_shadow_challenger_assessments assessment "
                    "JOIN paper_shadow_challenger_programs program "
                    "ON program.id = assessment.program_id "
                    "WHERE program.generation_id=:id ORDER BY program.cohort_label"),
                    {"id": manifest.generation_id}).all()]

            # Before session 126's cutoff nothing is due.
            assert runner.run(now=calendar.sessions[125].close_at) == 0
            # The first descriptive read is a record only; a retry writes nothing.
            after_126 = calendar.sessions[125].close_at + timedelta(hours=13)
            assert runner.run(now=after_126) == 1
            assert runner.run(now=after_126) == 0
            assert reads() == [("DESCRIPTIVE", 126, "DESCRIPTIVE", None)]
            assert assessments() == []
            # The terminal read (with every remaining descriptive read first).
            after_1070 = calendar.sessions[-1].close_at + timedelta(hours=13)
            assert runner.run(now=after_1070) == 4
            assert reads() == [
                ("DESCRIPTIVE", 126, "DESCRIPTIVE", None),
                ("DESCRIPTIVE", 252, "DESCRIPTIVE", None),
                ("DESCRIPTIVE", 504, "DESCRIPTIVE", None),
                ("DESCRIPTIVE", 756, "DESCRIPTIVE", None),
                ("TERMINAL", 1070, "INCOMPLETE", None),
            ]
            # No planning, no QQQ total-return source: INCOMPLETE, never REJECTED,
            # and B0 (the shared baseline) gets no row.
            assert assessments() == [("INCOMPLETE", False)] * 3
            # No second look and no extension.
            assert runner.run(now=after_1070 + timedelta(days=30)) == 0
            # Reads never changed a program.
            assert connection.execute(text(
                "SELECT id, program_hash, state FROM paper_shadow_challenger_programs "
                "WHERE generation_id=:id ORDER BY id"), {"id": manifest.generation_id}
            ).all() == programs_before
        finally:
            transaction.rollback()
    engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_postgres_eligible_terminal_read_is_rebuilt_before_any_promotion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The only promotable row is the winner of the sole terminal read, and the
    governor's qualification rebuilds that read from stored evidence first."""
    import functools

    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from test_shadow_generation_manifest import _far_calendar

    from swing_trading_assistant.strategy import shadow_generation_reads as reads_module
    from swing_trading_assistant.strategy.champion_v1.identity import STRATEGY_ID
    from swing_trading_assistant.strategy.shadow_generation_manifest import B0_PARAMETERS
    from swing_trading_assistant.strategy.shadow_qualification import ShadowEvidenceError
    from swing_trading_assistant.strategy.shadow_repository import (
        PostgresShadowChallengerRepository,
    )

    calendar = _far_calendar()
    request = registration(calendar)
    now = calendar.sessions[0].open_at - timedelta(hours=10)

    class _Market:
        def series(
            self, session: object, *, dates: tuple[date, ...], cutoff: datetime
        ) -> MarketSeries:
            return _market(dates=dates)

    market = _Market()
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection, connection.begin() as transaction:
        factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        version_id = uuid.uuid4()
        version = f"w05e-{version_id.hex[:12]}"
        connection.execute(text(
            "INSERT INTO strategy_versions (id, strategy_id, version, parameter_hash, "
            "code_hash, status, activated_at) VALUES (:id, :sid, :version, :hash, :code, "
            "'ACTIVE', :at)"
        ), {"id": version_id, "sid": STRATEGY_ID, "version": version,
            "hash": B0_PARAMETERS.parameter_hash, "code": "a" * 64, "at": now})
        connection.execute(text(
            "INSERT INTO paper_strategy_activation_events (id, strategy_version_id, "
            "prior_strategy_version_id, trial_id, action, reason_codes, idempotency_key, "
            "paper_authority, live_authority, occurred_at) VALUES (:id, :version_id, NULL, "
            "NULL, 'BASELINE', '[\"W05_TEST\"]'::jsonb, :key, true, false, :at)"
        ), {"id": uuid.uuid4(), "version_id": version_id, "key": f"w05e:{version_id}",
            "at": now - timedelta(minutes=1)})
        for item in calendar.sessions[:5]:
            connection.execute(text(
                "INSERT INTO market_sessions (session_date, open_at, close_at, source, "
                "calendar_version, ingested_at) VALUES (:day, :open, :close, 'alpaca', "
                "'alpaca-v2', :at) ON CONFLICT (session_date) DO NOTHING"
            ), {"day": item.session_date, "open": item.open_at, "close": item.close_at,
                "at": now})
        repository = PostgresShadowChallengerRepository(factory, generation_market=market)
        try:
            manifest = repository.register_generation(request, now=now)
            members = {str(program.cohort_label): program for program in manifest.programs}
            evidence = {
                "B0": _evidence("B0", exit_price=Decimal("99.5"), program=members["B0"],
                                calendar=calendar),
                "V1": _evidence("V1", program=members["V1"], calendar=calendar),
                "V2": _evidence("V2", exit_price=Decimal("102.5"), program=members["V2"],
                                calendar=calendar),
                "V3": _evidence("V3", program=members["V3"], calendar=calendar),
            }

            def stored_evidence(
                session: object, *, program: FrozenShadowProgram, calendar: object,
                session_index: int, cutoff: datetime,
            ) -> ProgramEvidence:
                return evidence[str(program.cohort_label)]

            monkeypatch.setattr(reads_module, "load_program_evidence", stored_evidence)
            original = reads_module.build_generation_read
            monkeypatch.setattr(
                reads_module, "build_generation_read",
                functools.partial(original, family_assessor=_Family(passing=("V3",))),
            )
            runner = reads_module.PostgresShadowGenerationReadRunner(factory, market=market)
            after_1070 = calendar.sessions[-1].close_at + timedelta(hours=13)
            assert runner.run(now=after_1070) == 5
            terminal = connection.execute(text(
                "SELECT status, winner FROM paper_shadow_generation_reads "
                "WHERE generation_id=:id AND read_kind='TERMINAL'"),
                {"id": manifest.generation_id}).one()
            assert tuple(terminal) == ("ELIGIBLE", "V3")
            rows = connection.execute(text(
                "SELECT program.cohort_label, assessment.status, assessment.promotable "
                "FROM paper_shadow_challenger_assessments assessment "
                "JOIN paper_shadow_challenger_programs program "
                "ON program.id = assessment.program_id "
                "WHERE program.generation_id=:id ORDER BY program.cohort_label"),
                {"id": manifest.generation_id}).all()
            assert [tuple(row) for row in rows] == [
                ("V1", "REJECTED", False), ("V2", "REJECTED", False), ("V3", "QUALIFIED", True),
            ]
            active = {
                "strategy_id": STRATEGY_ID, "version": version,
                "parameter_hash": B0_PARAMETERS.parameter_hash, "action": "BASELINE",
                "paper_authority": True, "live_authority": False,
            }
            later = after_1070 + timedelta(hours=1)
            with factory.begin() as session:
                qualified = repository.qualified_for_promotion(
                    session=session, active=active, now=later
                )
            assert qualified is not None
            assert qualified.program.cohort_label == "V3"
            assert qualified.assessment.status == "QUALIFIED"
            assert qualified.hypothesis_id is None and qualified.source_trial_id is None
            assert (
                qualified.assessment.metrics["autopilot_policy_version"]
                == AUTOPILOT_POLICY_VERSION_V3
            )
            # A changed incumbent is never replaced by this generation's winner.
            with factory.begin() as session:
                assert repository.qualified_for_promotion(
                    session=session, active={**active, "parameter_hash": "9" * 64}, now=later
                ) is None
            # Evidence that no longer reproduces the stored read fails closed.
            monkeypatch.setattr(
                reads_module, "build_generation_read",
                functools.partial(original, family_assessor=_Family(passing=("V1",))),
            )
            with pytest.raises(ShadowEvidenceError), factory.begin() as session:
                repository.qualified_for_promotion(session=session, active=active, now=later)
        finally:
            transaction.rollback()
    engine.dispose()
