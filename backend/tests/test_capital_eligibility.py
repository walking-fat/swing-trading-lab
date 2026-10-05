"""Fixture tests for the N-06 capital eligibility gates (W-10; ledger N-06, P-05, M-07).

Hand-computed values are written out in the comments next to each assertion.
Bootstrap bounds are hand-computable where every resample is a rotation of the
series (n <= block length: the one block of a resample covers all n values, so
the resampled statistic equals the observed one and the basic lower bound
2 x observed - quantile equals the observed statistic). The two bounds that need
the seeded resampler are pinned and cross-checked against a brute-force
recomputation from ``evidence_stats.resample_indices``.
"""

import math
import statistics
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest

from swing_trading_assistant.strategy import capital_eligibility as ce
from swing_trading_assistant.strategy import evidence_stats as es

START = date(2025, 1, 1)
END = date(2025, 12, 31)  # 364 days after START; one tax year, tax paid at the terminal read
DEPOSIT = Decimal("100000")
CASH_FACTOR = Decimal("1.0002")
SPAN_YEARS = 364 / 365

# A volatile QQQ path: +20.6 % over 20 sessions, 15.8 % drawdown.
QQQ_20 = [Decimal(value) for value in (
    "1.08", "0.90", "1.07", "0.92", "0.95", "1.10", "1.06", "0.93", "1.05", "1.04",
    "0.90", "1.02", "1.09", "1.03", "0.97", "1.05", "1.06", "0.94", "1.03", "1.04",
)]


# --------------------------------------------------------------------------- builders


def _calendar(sessions: int) -> tuple[date, ...]:
    """sessions + 1 dates from 2025-01-01 to 2025-12-31."""
    return tuple(
        START + timedelta(days=round(index * 364 / sessions)) for index in range(sessions + 1)
    )


def _curve(
    calendar: tuple[date, ...], factors: list[Decimal], terminal: Decimal | None = None,
) -> dict[date, Decimal | None]:
    level = DEPOSIT
    curve: dict[date, Decimal | None] = {calendar[0]: level}
    for day, factor in zip(calendar[1:], factors, strict=True):
        level *= factor
        curve[day] = level
    if terminal is not None:
        curve[calendar[-1]] = terminal
    return curve


def _tilted(
    calendar: tuple[date, ...], base: dict[date, Decimal | None], terminal: Decimal,
) -> dict[date, Decimal | None]:
    """base x (terminal / base_T)^(t/n): a constant daily log advantage, ending at terminal."""
    sessions = len(calendar) - 1
    base_terminal = base[calendar[-1]]
    assert base_terminal is not None
    ratio = terminal / base_terminal
    curve: dict[date, Decimal | None] = {}
    for index, day in enumerate(calendar):
        value = base[day]
        assert value is not None
        curve[day] = value * ratio ** (Decimal(index) / Decimal(sessions))
    curve[calendar[-1]] = terminal
    return curve


def _all_in_lot(curve: dict[date, Decimal | None], calendar: tuple[date, ...]) -> ce.TaxLedger:
    terminal = curve[calendar[-1]]
    assert terminal is not None
    return ce.TaxLedger(open_lots=(ce.OpenLot(START, DEPOSIT, terminal),))


def _portfolio(
    curve: dict[date, Decimal | None],
    ledger: ce.TaxLedger,
    *,
    trading: Decimal | None = Decimal("25"),
) -> ce.PortfolioEvidence:
    return ce.PortfolioEvidence(
        wealth=curve, tax_ledger=ledger, trading_costs=trading, funding_costs=Decimal("5"),
    )


def _evidence(
    calendar: tuple[date, ...],
    strategy: dict[date, Decimal | None],
    comparator: dict[date, Decimal | None],
    *,
    strategy_ledger: ce.TaxLedger | None = None,
    comparator_ledger: ce.TaxLedger | None = None,
    running_costs: tuple[ce.RunningCost, ...] = (),
    running_cost_status: ce.EvidenceStatus = ce.EvidenceStatus.KNOWN,
    executions_confirmed: bool | None = True,
    registration_hash: str = "hash-C1",
) -> ce.TerminalEvidence:
    return ce.TerminalEvidence(
        registration_hash=registration_hash,
        calendar=calendar,
        strategy=_portfolio(strategy, strategy_ledger or _all_in_lot(strategy, calendar)),
        comparator=_portfolio(comparator, comparator_ledger or _all_in_lot(comparator, calendar)),
        external_flows=(ce.ExternalFlow(calendar[0], DEPOSIT),),
        cash_factors={day: CASH_FACTOR for day in calendar[1:]},
        running_costs=running_costs,
        running_cost_status=running_cost_status,
        executions_confirmed=executions_confirmed,
    )


def _registration(
    route: ce.Route,
    *,
    candidate: str = "C1",
    slot: int = 1,
    family: ce.CandidateFamily = ce.CandidateFamily.PULLBACK,
    terminal: date = END,
) -> ce.CandidateRegistration:
    return ce.CandidateRegistration(
        candidate_id=candidate,
        family=family,
        route=route,
        alpha_slot=slot,
        evidence_start=START,
        terminal_date=terminal,
        registration_hash=f"hash-{candidate}",
    )


def _budget(*registrations: ce.CandidateRegistration) -> ce.AlphaBudget:
    budget = ce.AlphaBudget(wave_id="wave-2026-10")
    for registration in registrations:
        budget = budget.register(registration)
    return budget


def _evaluate(
    route: ce.Route, evidence: ce.TerminalEvidence, **kwargs: Decimal,
) -> ce.CapitalEvaluation:
    return ce.evaluate_candidate(
        _budget(_registration(route)), "C1", evidence, route=route, **kwargs,
    )


def _after_tax_single_lot(terminal: Decimal, rate: Decimal) -> Decimal:
    """Terminal wealth, all in one lot of basis 100,000, liquidated at 0.10 % and taxed."""
    proceeds = terminal * Decimal("0.999")
    return proceeds - rate * max(proceeds - DEPOSIT, Decimal("0"))


def _irr_one_year(after_tax: Decimal) -> float:
    """-100,000 on 2025-01-01 and +after_tax on 2025-12-31: (TV / C)^(365/364) - 1."""
    return float(after_tax / DEPOSIT) ** (1 / SPAN_YEARS) - 1


def _return_route_fixture(
    strategy_terminal: Decimal, qqq_terminal: Decimal = Decimal("110000"),
) -> tuple[tuple[date, ...], dict[date, Decimal | None], dict[date, Decimal | None]]:
    calendar = _calendar(20)
    comparator = _curve(calendar, QQQ_20, terminal=qqq_terminal)
    return calendar, _tilted(calendar, comparator, strategy_terminal), comparator


# --------------------------------------------------------------------------- constants


def test_frozen_constants_match_n06() -> None:
    assert str(ce.TEST_ALPHA) == "1/120"
    assert float(ce.TEST_ALPHA) == pytest.approx(0.008333333, abs=1e-9)
    assert str(ce.BOUND_LEVEL) == "119/120"
    assert float(ce.BOUND_LEVEL) == pytest.approx(0.991666667, abs=1e-9)
    # Nearest rank: the ceil(119/120 x 10,000) = 9,917th smallest resampled statistic.
    assert math.ceil(ce.BOUND_LEVEL * es.BOOTSTRAP_RESAMPLES) == 9917
    assert es.BOOTSTRAP_SEED == 61022026
    assert es.BLOCK_LENGTHS == (21, 63)
    caps = (ce.INITIAL_SHARE_CAP, ce.STRATEGY_SHARE_CAP, ce.AGGREGATE_SHARE_CAP)
    assert [str(cap) for cap in caps] == ["0.10", "0.20", "0.25"]
    assert str(ce.RISK_ROUTE_DRAWDOWN_RATIO) == "0.6"
    assert (ce.RETURN_ROUTE_MWR_FLOOR, ce.RISK_ROUTE_MWR_FLOOR) == (0.01, -0.01)


# --------------------------------------------------------------------------- taxes


def _lot_ledger() -> ce.TaxLedger:
    """Two tax years; terminal read 2026-06-30."""
    return ce.TaxLedger(
        realised=(
            # 2025: A short-term loss -1,000; B short-term gain +400.
            ce.RealisedLot(date(2025, 2, 3), date(2025, 8, 1), Decimal("10000"), Decimal("9000")),
            ce.RealisedLot(date(2025, 3, 3), date(2025, 11, 3), Decimal("5000"), Decimal("5400")),
            # 2026: C crosses one year (2025-05-01 -> 2026-05-04): long-term +1,000.
            ce.RealisedLot(date(2025, 5, 1), date(2026, 5, 4), Decimal("4000"), Decimal("5000")),
            # 2026: D crosses the calendar year but is held < 1 year: short-term +300.
            ce.RealisedLot(date(2025, 9, 15), date(2026, 3, 16), Decimal("2000"), Decimal("2300")),
        ),
        open_lots=(
            # E: held exactly one year at the terminal date -> still short-term.
            ce.OpenLot(date(2025, 6, 30), Decimal("3000"), Decimal("3500")),
            # F: long-term.
            ce.OpenLot(date(2024, 1, 10), Decimal("6000"), Decimal("8000")),
        ),
        distributions=(
            ce.Distribution(date(2025, 6, 20), Decimal("100"), qualified=True),
            ce.Distribution(date(2026, 3, 20), Decimal("80"), qualified=False),
        ),
        cash_interest=(
            ce.CashInterest(date(2025, 12, 31), Decimal("50")),
            ce.CashInterest(date(2026, 6, 30), Decimal("20")),
        ),
    )


def test_flat_schedule_on_a_lot_ledger() -> None:
    terminal = date(2026, 6, 30)
    result = ce.simulate_taxes(_lot_ledger(), ce.FLAT_23_8, terminal)
    first, second = result.years
    # 2025: ST net -1,000 + 400 = -600 -> no gain tax, 600 short-term loss carried.
    # Income is never offset by losses: (100 + 50) x 23.8 % = 35.70, paid 2025-12-31.
    assert (first.year, first.short_term_taxable, first.long_term_taxable) == (2025, 0, 0)
    assert first.short_term_carryforward == Decimal("600")
    assert first.tax == Decimal("35.700")
    assert first.paid_on == date(2025, 12, 31)
    # 2026: liquidation E 3,500 x 0.999 = 3,496.50 -> ST +496.50; F 8,000 x 0.999 = 7,992
    # -> LT +1,992. ST = 300 + 496.50 - 600 carried = 196.50; LT = 1,000 + 1,992 = 2,992.
    # Gains (196.50 + 2,992) x 23.8 % = 758.863; income (80 + 20) x 23.8 % = 23.80.
    assert second.short_term_taxable == Decimal("196.500")
    assert second.long_term_taxable == Decimal("2992.000")
    assert second.tax == Decimal("782.663")
    assert second.paid_on == terminal
    assert result.total_tax == Decimal("818.363")
    assert result.liquidation_value == Decimal("11500")
    assert result.liquidation_cost == Decimal("11.500")
    assert result.unused_loss_carryforward == 0
    assert result.payments() == (
        (date(2025, 12, 31), Decimal("35.700")), (terminal, Decimal("782.663")),
    )
    assert result.notice == ce.TAX_STRESS_NOTICE
    assert "not an estimate" in result.notice


def test_split_schedule_on_the_same_ledger() -> None:
    terminal = date(2026, 6, 30)
    result = ce.simulate_taxes(_lot_ledger(), ce.ST37_LT23_8, terminal)
    first, second = result.years
    # 2025: qualified dividend 100 x 23.8 % = 23.80; cash interest 50 x 37 % = 18.50.
    assert first.tax == Decimal("42.300")
    assert first.short_term_carryforward == Decimal("600")
    # 2026: ST 196.50 x 37 % = 72.705; LT 2,992 x 23.8 % = 712.096;
    # non-qualified 80 x 37 % = 29.60; interest 20 x 37 % = 7.40. Total 821.801.
    assert second.tax == Decimal("821.801")
    assert result.total_tax == Decimal("864.101")
    assert result.schedule == "ST37_LT23_8"


def test_after_tax_terminal_value_on_the_lot_ledger() -> None:
    # Terminal wealth 12,000 = open lots 11,500 + cash 500.
    # Flat: 12,000 - 11.50 - 782.663 = 11,205.837; split: 12,000 - 11.50 - 821.801 = 11,166.699.
    terminal = date(2026, 6, 30)
    for schedule, expected in ((ce.FLAT_23_8, "11205.837"), (ce.ST37_LT23_8, "11166.699")):
        taxes = ce.simulate_taxes(_lot_ledger(), schedule, terminal)
        after = Decimal("12000") - taxes.liquidation_cost - taxes.tax_paid_on(terminal)
        assert after == Decimal(expected)


def test_losses_net_across_character_carry_forward_and_never_refund() -> None:
    ledger = ce.TaxLedger(
        realised=(
            # 2025: LT loss -2,000 against ST gain +500 -> net -1,500 carried as LT.
            ce.RealisedLot(date(2023, 1, 3), date(2025, 3, 3), Decimal("5000"), Decimal("3000")),
            ce.RealisedLot(date(2025, 1, 6), date(2025, 4, 1), Decimal("1000"), Decimal("1500")),
            # 2026: ST gain +1,000 absorbs 1,000 of the carried LT loss; 500 remains.
            ce.RealisedLot(date(2026, 1, 5), date(2026, 2, 2), Decimal("1000"), Decimal("2000")),
        ),
        cash_interest=(ce.CashInterest(date(2025, 6, 30), Decimal("100")),),
    )
    result = ce.simulate_taxes(ledger, ce.ST37_LT23_8, date(2026, 6, 30))
    first, second = result.years
    # No refund for the net loss; the interest is still taxed: 100 x 37 % = 37.
    assert first.tax == Decimal("37.00")
    assert (first.short_term_carryforward, first.long_term_carryforward) == (0, Decimal("1500"))
    assert second.tax == 0
    assert (second.short_term_taxable, second.long_term_taxable) == (0, 0)
    assert second.long_term_carryforward == Decimal("500")
    assert result.unused_loss_carryforward == Decimal("500")


def test_long_term_needs_more_than_one_year() -> None:
    assert not ce.is_long_term(date(2025, 6, 30), date(2026, 6, 30))
    assert ce.is_long_term(date(2025, 6, 30), date(2026, 7, 1))
    assert not ce.is_long_term(date(2024, 2, 29), date(2025, 2, 28))
    assert ce.is_long_term(date(2024, 2, 29), date(2025, 3, 1))


def test_terminal_liquidation_parity() -> None:
    """Identical paths and ledgers give identical after-tax value and a zero gap."""
    calendar = _calendar(20)
    curve = _curve(calendar, QQQ_20, terminal=Decimal("110000"))
    evaluation = _evaluate(ce.Route.RETURN, _evidence(calendar, dict(curve), dict(curve)))
    for outcome in evaluation.result.schedules:
        assert outcome.strategy_after_tax_terminal == outcome.comparator_after_tax_terminal
        assert outcome.strategy_tax.liquidation_cost == Decimal("110.000")
        assert outcome.mwr_gap == 0
    assert evaluation.result.status is ce.Decision.FAIL
    assert "MWR_GAP_BELOW_FLOOR_FLAT_23_8" in evaluation.result.reasons
    # Zero log-growth difference: the bound is 0, which is not > 0.
    assert [bound.lower_bound for bound in evaluation.result.log_growth_bounds] == [0, 0]


# --------------------------------------------------------------------------- IRR


def test_irr_on_a_clean_flow() -> None:
    # -100, -100 one year later, +231 two years later: 100 x 1.1^2 + 100 x 1.1 = 231 -> 10 %.
    flows = [
        (date(2025, 1, 2), Decimal("-100")),
        (date(2026, 1, 2), Decimal("-100")),
        (date(2027, 1, 2), Decimal("231")),
    ]
    mwr = ce.money_weighted_return(flows)
    assert mwr.status is ce.IrrStatus.DEFINED
    assert mwr.rate == pytest.approx(0.10, abs=1e-12)
    # Same-date flows are summed; 364 days: (110 / 100)^(365/364) - 1.
    single = ce.money_weighted_return([
        (START, Decimal("-60")), (START, Decimal("-40")), (END, Decimal("110")),
    ])
    assert single.rate == pytest.approx(1.1 ** (365 / 364) - 1, abs=1e-12)


def test_irr_grid_is_frozen() -> None:
    assert ce.IRR_GRID[0] == ce.IRR_BRACKET[0] == -0.99
    assert ce.IRR_GRID[-1] == ce.IRR_BRACKET[1] == 10.0
    assert len(ce.IRR_GRID) == 2891
    pairs = zip(ce.IRR_GRID, ce.IRR_GRID[1:], strict=False)
    assert all(later > earlier for earlier, later in pairs)


def test_irr_with_two_roots_is_ambiguous() -> None:
    # -100, +230, -132: -100x^2 + 230x - 132 = 0 has roots x = 1.1 and 1.2 (10 % and 20 %).
    flows = [
        (date(2025, 1, 2), Decimal("-100")),
        (date(2026, 1, 2), Decimal("230")),
        (date(2027, 1, 2), Decimal("-132")),
    ]
    mwr = ce.money_weighted_return(flows)
    assert (mwr.status, mwr.rate, mwr.reason) == (ce.IrrStatus.AMBIGUOUS, None, "MULTIPLE_ROOTS")
    assert mwr.roots == pytest.approx((0.10, 0.20), abs=1e-12)
    assert mwr.sign_changes == 2


def test_irr_with_deposit_then_withdrawal_has_one_root() -> None:
    # -100 (deposit), +20 (withdrawal), -10 (deposit), +119.90 at yearly steps (365 days).
    # x = 1 + r: -100x^3 + 20x^2 - 10x + 119.9 = 0. Its derivative -300x^2 + 40x - 10 < 0
    # everywhere (discriminant 1,600 - 12,000 < 0), so the only root is x = 1.1:
    # 100 x 1.331 - 20 x 1.21 + 10 x 1.1 = 133.1 - 24.2 + 11 = 119.9. MWR = 10 %.
    flows = [
        (date(2025, 1, 2), Decimal("-100")),
        (date(2026, 1, 2), Decimal("20")),
        (date(2027, 1, 2), Decimal("-10")),
        (date(2028, 1, 2), Decimal("119.9")),
    ]
    mwr = ce.money_weighted_return(flows)
    assert mwr.status is ce.IrrStatus.DEFINED
    assert mwr.rate == pytest.approx(0.10, abs=1e-12)
    assert mwr.roots == (mwr.rate,)
    assert mwr.sign_changes == 3  # diagnostic only


def test_irr_without_a_root_is_ambiguous() -> None:
    no_change = ce.money_weighted_return([(START, Decimal("-100")), (END, Decimal("-5"))])
    assert (no_change.status, no_change.reason) == (ce.IrrStatus.AMBIGUOUS, "NO_ROOT_IN_BRACKET")
    assert (no_change.roots, no_change.sign_changes) == ((), 0)
    # One sign change, but the root (about -99.9999 %) lies outside -99 % .. +1,000 %.
    outside = ce.money_weighted_return([(START, Decimal("-100")), (END, Decimal("0.0001"))])
    assert (outside.status, outside.reason) == (ce.IrrStatus.AMBIGUOUS, "NO_ROOT_IN_BRACKET")


def test_ambiguous_irr_is_incomplete_never_a_pass() -> None:
    outcome = ce.ScheduleOutcome(
        schedule="FLAT_23_8",
        strategy_tax=ce.simulate_taxes(ce.TaxLedger(), ce.FLAT_23_8, END),
        comparator_tax=ce.simulate_taxes(ce.TaxLedger(), ce.FLAT_23_8, END),
        strategy_after_tax_terminal=Decimal("1"),
        comparator_after_tax_terminal=Decimal("1"),
        strategy_mwr=ce.MoneyWeightedReturn(
            ce.IrrStatus.AMBIGUOUS, None, "MULTIPLE_ROOTS", roots=(0.1, 0.2),
        ),
        comparator_mwr=ce.MoneyWeightedReturn(ce.IrrStatus.DEFINED, 0.05),
        mwr_gap=None,
    )
    reasons = ce._mwr_reasons([outcome], ce.RISK_ROUTE_MWR_FLOOR)
    assert reasons == ["MWR_AMBIGUOUS_FLAT_23_8_STRATEGY"]
    # Ambiguity alone: INCOMPLETE (zero share, slot consumed), not a strategy failure.
    assert ce.decision_from_reasons(reasons) is ce.Decision.INCOMPLETE
    assert ce.earned_share(ce.Route.RETURN, ce.Decision.INCOMPLETE) == (0, 0)
    # A gate that failed outright still makes the decision FAIL.
    assert ce.decision_from_reasons(
        [*reasons, "LOG_GROWTH_BOUND_NOT_POSITIVE_21"],
    ) is ce.Decision.FAIL
    assert ce.decision_from_reasons([]) is ce.Decision.PASS


def _flow_curve(
    calendar: tuple[date, ...], factors: list[Decimal], flows: dict[date, Decimal],
) -> dict[date, Decimal | None]:
    """V_t = V_t-1 x g_t + F_t: each flow enters or leaves at the close."""
    level = flows[calendar[0]]
    curve: dict[date, Decimal | None] = {calendar[0]: level}
    for day, factor in zip(calendar[1:], factors, strict=True):
        level = level * factor + flows.get(day, Decimal("0"))
        curve[day] = level
    return curve


def test_deposit_then_withdrawal_evaluates_to_a_plain_mwr() -> None:
    """Deposit 100,000, withdraw 20,000 at session 8, deposit 10,000 at session 15: the
    account holder's flows change sign three times but have one NPV root each."""
    calendar = _calendar(20)
    flows = {calendar[0]: DEPOSIT, calendar[8]: Decimal("-20000"), calendar[15]: Decimal("10000")}
    comparator = _flow_curve(calendar, QQQ_20, flows)
    strategy = _flow_curve(calendar, [factor * Decimal("1.002") for factor in QQQ_20], flows)
    ledgers = {
        name: ce.TaxLedger(
            realised=(ce.RealisedLot(START, calendar[8], Decimal("20000"), Decimal("20000")),),
            open_lots=(ce.OpenLot(START, Decimal("90000"), curve[calendar[-1]]),),  # type: ignore[arg-type]
        )
        for name, curve in (("strategy", strategy), ("qqq", comparator))
    }
    evidence = replace(
        _evidence(
            calendar, strategy, comparator,
            strategy_ledger=ledgers["strategy"], comparator_ledger=ledgers["qqq"],
        ),
        external_flows=tuple(ce.ExternalFlow(day, amount) for day, amount in flows.items()),
    )
    result = _evaluate(ce.Route.RETURN, evidence).result
    assert result.status is ce.Decision.PASS, result.reasons
    for outcome in result.schedules:
        for mwr, after_tax in (
            (outcome.strategy_mwr, outcome.strategy_after_tax_terminal),
            (outcome.comparator_mwr, outcome.comparator_after_tax_terminal),
        ):
            assert mwr.status is ce.IrrStatus.DEFINED
            assert mwr.sign_changes == 3
            assert len(mwr.roots) == 1
            rate = mwr.rate
            assert rate is not None
            # Hand check: the NPV of the account holder's flows is zero at the MWR.
            npv = sum(
                -float(amount) * (1 + rate) ** -((day - START).days / 365)
                for day, amount in flows.items()
            ) + float(after_tax) * (1 + rate) ** -SPAN_YEARS
            assert npv == pytest.approx(0, abs=1e-6)
        assert outcome.mwr_gap is not None and outcome.mwr_gap >= 0.01
    # Pinned: strategy 18.2361 % vs QQQ 14.5123 % flat (gap 3.7238 pp);
    # 15.0832 % vs 12.0024 % in the split schedule (gap 3.0809 pp).
    flat, split = result.schedules
    assert flat.strategy_mwr.rate == pytest.approx(0.1823605598, abs=1e-9)
    assert flat.comparator_mwr.rate == pytest.approx(0.1451230176, abs=1e-9)
    assert flat.mwr_gap == pytest.approx(0.0372375423, abs=1e-9)
    assert split.strategy_mwr.rate == pytest.approx(0.1508323292, abs=1e-9)
    assert split.comparator_mwr.rate == pytest.approx(0.1200237262, abs=1e-9)
    assert split.mwr_gap == pytest.approx(0.0308086031, abs=1e-9)


# --------------------------------------------------------------------------- return route


def test_return_route_pass() -> None:
    calendar, strategy, comparator = _return_route_fixture(Decimal("115000"))
    evaluation = _evaluate(ce.Route.RETURN, _evidence(calendar, strategy, comparator))
    result = evaluation.result
    assert result.status is ce.Decision.PASS
    assert result.reasons == ()
    # Constant daily log advantage ln(115,000 / 110,000) / 20; n = 20 <= 21, so every
    # resample is a rotation and the lower bound equals 252 / 20 x ln(115/110) = 0.56013.
    expected = 252 / 20 * math.log(115000 / 110000)
    assert [bound.block_length for bound in result.log_growth_bounds] == [21, 63]
    for bound in result.log_growth_bounds:
        assert bound.observed == pytest.approx(expected, abs=1e-12)
        assert bound.lower_bound == pytest.approx(expected, abs=1e-12)
    # Flat: strategy 114,885 - 23.8 % x 14,885 = 111,342.37; QQQ 109,890 - 23.8 % x 9,890
    # = 107,536.18. Split (37 % short-term): 109,377.55 versus 106,230.70.
    flat, split = result.schedules
    assert flat.strategy_after_tax_terminal == Decimal("111342.370")
    assert flat.comparator_after_tax_terminal == Decimal("107536.180")
    assert split.strategy_after_tax_terminal == Decimal("109377.550")
    assert split.comparator_after_tax_terminal == Decimal("106230.700")
    for outcome in (flat, split):
        assert outcome.strategy_mwr.rate == pytest.approx(
            _irr_one_year(outcome.strategy_after_tax_terminal), abs=1e-10,
        )
        assert outcome.mwr_gap == pytest.approx(
            _irr_one_year(outcome.strategy_after_tax_terminal)
            - _irr_one_year(outcome.comparator_after_tax_terminal), abs=1e-10,
        )
    assert flat.mwr_gap == pytest.approx(0.0381759192562, abs=1e-9)
    assert split.mwr_gap == pytest.approx(0.0315614638664, abs=1e-9)
    # Same-flow terminal wealth is reported separately.
    assert result.strategy_terminal_wealth == Decimal("115000")
    assert result.comparator_terminal_wealth == Decimal("110000")
    assert result.sharpe_bounds == ()
    assert result.earned_share == Decimal("0.10")
    assert result.share_ceiling == Decimal("0.20")
    assert result.alpha == Fraction(1, 120)
    assert ce.CAPITAL_APPROVAL_NOTICE in result.notices
    assert ce.TAX_STRESS_NOTICE in result.notices
    assert "not capital approval" in ce.CAPITAL_APPROVAL_NOTICE
    assert "written, version-specific owner approval" in ce.CAPITAL_APPROVAL_NOTICE
    assert evaluation.budget.consumed_slots == (1,)


def test_return_route_fails_the_split_schedule_floor_only() -> None:
    calendar, strategy, comparator = _return_route_fixture(Decimal("111450"))
    result = _evaluate(ce.Route.RETURN, _evidence(calendar, strategy, comparator)).result
    flat, split = result.schedules
    # MWR = (TV / 100,000)^(365/364) - 1.
    # Flat: 108,639.9751 vs 107,536.18 -> gap 1.1071 pp >= 1 pp.
    # Split: 107,143.2865 vs 106,230.70 -> gap 0.9153 pp < 1 pp.
    assert flat.strategy_after_tax_terminal == _after_tax_single_lot(
        Decimal("111450"), Decimal("0.238"),
    ) == Decimal("108639.97510")
    assert split.strategy_after_tax_terminal == Decimal("107143.28650")
    assert flat.mwr_gap == pytest.approx(0.0110706401314, abs=1e-9)
    assert split.mwr_gap == pytest.approx(0.0091525634104, abs=1e-9)
    assert result.status is ce.Decision.FAIL
    assert result.reasons == ("MWR_GAP_BELOW_FLOOR_ST37_LT23_8",)
    assert all(bound.passed for bound in result.log_growth_bounds)
    assert result.earned_share == 0


def test_return_route_fails_the_flat_schedule_floor_only() -> None:
    """Strategy return arrives as a qualified dividend (23.8 % in both schedules),
    QQQ's as a short-term gain (37 % in the split schedule), so only flat fails."""
    calendar, strategy, comparator = _return_route_fixture(Decimal("110600"))
    ledger = ce.TaxLedger(
        open_lots=(ce.OpenLot(START, DEPOSIT, DEPOSIT),),
        distributions=(ce.Distribution(date(2025, 6, 30), Decimal("10600"), qualified=True),),
    )
    result = _evaluate(
        ce.Route.RETURN, _evidence(calendar, strategy, comparator, strategy_ledger=ledger),
    ).result
    flat, split = result.schedules
    # Strategy: 110,600 - 100 liquidation - 23.8 % x 10,600 = 107,977.20 in both schedules
    # (the 100 liquidation loss cannot offset the dividend; it is carried).
    assert flat.strategy_after_tax_terminal == split.strategy_after_tax_terminal
    assert flat.strategy_after_tax_terminal == Decimal("107977.2000")
    assert flat.strategy_tax.unused_loss_carryforward == Decimal("100.000")
    # QQQ: 107,536.18 flat, 106,230.70 split -> gaps 0.4423 pp and 1.7516 pp.
    assert flat.mwr_gap == pytest.approx(0.0044232236338, abs=1e-9)
    assert split.mwr_gap == pytest.approx(0.0175162824997, abs=1e-9)
    assert result.reasons == ("MWR_GAP_BELOW_FLOOR_FLAT_23_8",)


def _square_wave_fixture(
    sessions: int, segment: int, drift: float, amplitude: float, qqq: list[Decimal],
) -> tuple[tuple[date, ...], dict[date, Decimal | None], dict[date, Decimal | None], list[float]]:
    calendar = _calendar(sessions)
    differences = [
        drift + (amplitude if (index // segment) % 2 == 0 else -amplitude)
        for index in range(sessions)
    ]
    strategy_factors = [
        factor * Decimal(math.exp(value)) for factor, value in zip(qqq, differences, strict=True)
    ]
    return calendar, _curve(calendar, strategy_factors), _curve(calendar, qqq), differences


def test_return_route_fails_on_the_21_session_bound() -> None:
    # n = 60: 63-session resamples are rotations, so that bound is the observed
    # 252 x 0.0006 = 0.1512 > 0; the 21-session bound is -0.2016 (seeded resampler).
    calendar, strategy, comparator, differences = _square_wave_fixture(
        60, 15, 0.0006, 0.003, QQQ_20 * 3,
    )
    result = _evaluate(ce.Route.RETURN, _evidence(calendar, strategy, comparator)).result
    short, long = result.log_growth_bounds
    assert short.observed == pytest.approx(0.1512, abs=1e-9)
    assert short.lower_bound == pytest.approx(-0.2016, abs=1e-9)
    assert long.lower_bound == pytest.approx(0.1512, abs=1e-9)
    assert result.reasons == ("LOG_GROWTH_BOUND_NOT_POSITIVE_21",)
    assert result.status is ce.Decision.FAIL
    # Brute force from the resample indices reproduces the 21-session bound.
    plan = es.circular_block_plan(60, 21)
    resampled = [
        252 * math.fsum(differences[i] for i in es.resample_indices(plan, b)) / 60
        for b in range(plan.resamples)
    ]
    upper = sorted(resampled)[9916]
    assert 2 * 0.1512 - upper == pytest.approx(-0.2016, abs=1e-9)


def test_return_route_fails_on_the_63_session_bound() -> None:
    # n = 252, two 126-session halves: +0.0018 then -0.0002 a day (mean 0.0008).
    # Pinned: 21-session bound 0.0396 > 0, 63-session bound -0.0344.
    qqq = [Decimal(("1.004", "0.997", "1.001")[index % 3]) for index in range(252)]
    calendar, strategy, comparator, _ = _square_wave_fixture(252, 126, 0.0008, 0.001, qqq)
    result = _evaluate(ce.Route.RETURN, _evidence(calendar, strategy, comparator)).result
    short, long = result.log_growth_bounds
    assert short.observed == pytest.approx(0.2016, abs=1e-9)
    assert short.lower_bound == pytest.approx(0.0396, abs=1e-9)
    assert long.lower_bound == pytest.approx(-0.0344, abs=1e-9)
    assert result.reasons == ("LOG_GROWTH_BOUND_NOT_POSITIVE_63",)


def test_block_sums_match_brute_force_resamples() -> None:
    values = [math.sin(index) / 100 for index in range(50)]
    plan = es.circular_block_plan(50, 21, resamples=200)
    sums = ce._block_sums(values, plan)
    for b in range(plan.resamples):
        expected = math.fsum(values[i] for i in es.resample_indices(plan, b))
        assert sums[b] == pytest.approx(expected, abs=1e-15)


# --------------------------------------------------------------------------- risk route


def _risk_fixture(
    exposure: str, alpha: str,
) -> tuple[tuple[date, ...], dict[date, Decimal | None], dict[date, Decimal | None]]:
    calendar = _calendar(20)
    strategy_factors = [
        1 + Decimal(exposure) * (factor - 1) + Decimal(alpha) for factor in QQQ_20
    ]
    return calendar, _curve(calendar, strategy_factors), _curve(calendar, QQQ_20)


def _hand_sharpe(factors: list[Decimal]) -> float:
    excess = [float(factor - CASH_FACTOR) for factor in factors]
    return statistics.mean(excess) / statistics.stdev(excess) * math.sqrt(252)


def _hand_drawdown(factors: list[Decimal]) -> float:
    level, peak, worst = 1.0, 1.0, 0.0
    for factor in factors:
        level *= float(factor)
        peak = max(peak, level)
        worst = max(worst, 1 - level / peak)
    return worst


def test_risk_route_pass() -> None:
    calendar, strategy, comparator = _risk_fixture("0.5", "0.004")
    strategy_factors = [1 + Decimal("0.5") * (f - 1) + Decimal("0.004") for f in QQQ_20]
    evaluation = _evaluate(ce.Route.RISK, _evidence(calendar, strategy, comparator))
    result = evaluation.result
    assert result.status is ce.Decision.PASS, result.reasons
    # Drawdowns on the flow-adjusted index: QQQ 15.83 %, strategy 6.45 % (<= 0.6 x 15.83 %).
    assert float(result.comparator_drawdown) == pytest.approx(_hand_drawdown(QQQ_20), abs=1e-12)
    assert float(result.comparator_drawdown) == pytest.approx(0.158338, abs=1e-6)
    assert float(result.strategy_drawdown) == pytest.approx(
        _hand_drawdown(strategy_factors), abs=1e-12,
    )
    assert result.strategy_drawdown <= Decimal("0.6") * result.comparator_drawdown
    # n = 20: the Sharpe-difference bound equals the observed difference at both blocks.
    expected = _hand_sharpe(strategy_factors) - _hand_sharpe(QQQ_20)
    assert expected == pytest.approx(1.8773148194, abs=1e-9)
    for bound in result.sharpe_bounds:
        assert bound.observed == pytest.approx(expected, abs=1e-9)
        assert bound.lower_bound == pytest.approx(expected, abs=1e-9)
    # Terminal 120,178 versus 120,597: the gap is negative but within -1 pp.
    for outcome in result.schedules:
        assert outcome.mwr_gap is not None
        assert -0.01 <= outcome.mwr_gap < 0
    # The return route's log-growth test is not run, let alone required.
    assert result.log_growth_bounds == ()
    assert result.earned_share == Decimal("0.10")
    assert result.share_ceiling == Decimal("0.10")
    assert result.label == "lower-risk qualification (not 'beats QQQ')"
    assert ce.RISK_ROUTE_NOTICE in result.notices


def test_risk_route_fails_on_sharpe_although_log_growth_would_pass() -> None:
    """Strategy = QQQ x 1.01 every session: log growth beats QQQ on every day, the
    drawdown is a fifth of QQQ's, but two +15 % QQQ days dominate the variance, so
    21-session resamples that miss them make the Sharpe-difference bound negative."""
    calendar = _calendar(60)
    qqq = (
        [Decimal("1.005")] * 10 + [Decimal("1.15")] * 2 + [Decimal("0.988")] * 15
        + [Decimal(("1.006", "0.998")[index % 2]) for index in range(33)]
    )
    strategy_factors = [factor * Decimal("1.01") for factor in qqq]
    evidence = _evidence(calendar, _curve(calendar, strategy_factors), _curve(calendar, qqq))
    result = _evaluate(ce.Route.RISK, evidence).result
    assert result.status is ce.Decision.FAIL
    assert result.reasons == ("SHARPE_DIFFERENCE_BOUND_NOT_POSITIVE_21",)
    short, long = result.sharpe_bounds
    observed = _hand_sharpe(strategy_factors) - _hand_sharpe(qqq)
    assert short.observed == pytest.approx(observed, abs=1e-9)
    # Pinned (seed 61022026): observed 5.56239, 21-session upper quantile 42.15961,
    # lower bound 2 x 5.56239 - 42.15961 = -31.03483.
    assert short.observed == pytest.approx(5.5623903532, abs=1e-8)
    assert short.lower_bound == pytest.approx(-31.0348281669, abs=1e-8)
    assert long.lower_bound == pytest.approx(observed, abs=1e-9)  # n <= 63: rotation
    # 1 - 0.988^15 = 16.59 % for QQQ; 1 - (0.988 x 1.01)^15 = 3.13 % for the strategy.
    assert float(result.comparator_drawdown) == pytest.approx(1 - 0.988 ** 15, abs=1e-12)
    assert float(result.strategy_drawdown) == pytest.approx(1 - (0.988 * 1.01) ** 15, abs=1e-12)
    # The same evidence would pass the return route's log-growth test: 252 x ln 1.01.
    paired = es.paired_log_growth_differences(
        calendar, _curve(calendar, strategy_factors), _curve(calendar, qqq),
    )
    log_bounds = ce.log_growth_lower_bounds(paired.differences)
    assert all(bound.passed for bound in log_bounds)
    assert log_bounds[0].lower_bound == pytest.approx(252 * math.log(1.01), abs=1e-9)
    assert result.earned_share == 0


def test_risk_route_fails_on_the_minus_one_point_floor() -> None:
    calendar, strategy, comparator = _risk_fixture("0.4", "0.001")
    result = _evaluate(ce.Route.RISK, _evidence(calendar, strategy, comparator)).result
    # Better Sharpe and a smaller drawdown, but 111,081 versus 120,597 at the end.
    assert all(bound.passed for bound in result.sharpe_bounds)
    assert result.strategy_drawdown <= Decimal("0.6") * result.comparator_drawdown
    flat, split = result.schedules
    assert flat.mwr_gap is not None and flat.mwr_gap < -0.01
    assert split.mwr_gap is not None and split.mwr_gap < -0.01
    assert result.reasons == (
        "MWR_GAP_BELOW_FLOOR_FLAT_23_8", "MWR_GAP_BELOW_FLOOR_ST37_LT23_8",
    )
    assert result.status is ce.Decision.FAIL


def test_risk_route_fails_on_drawdown() -> None:
    calendar = _calendar(20)
    curve = _curve(calendar, QQQ_20)
    result = _evaluate(ce.Route.RISK, _evidence(calendar, dict(curve), dict(curve))).result
    assert "DRAWDOWN_ABOVE_0_6_QQQ" in result.reasons
    assert "SHARPE_DIFFERENCE_BOUND_NOT_POSITIVE_21" in result.reasons
    assert result.status is ce.Decision.FAIL


# --------------------------------------------------------------------------- routes and alpha


def test_post_hoc_route_switch_is_refused_and_consumes_nothing() -> None:
    calendar, strategy, comparator = _return_route_fixture(Decimal("115000"))
    evidence = _evidence(calendar, strategy, comparator)
    budget = _budget(_registration(ce.Route.RISK))
    with pytest.raises(ce.RouteMismatchError) as refused:
        ce.evaluate_candidate(budget, "C1", evidence, route=ce.Route.RETURN)
    assert refused.value.code == "ROUTE_MISMATCH"
    assert budget.consumed_slots == ()
    # Registering the same candidate again under the other route is refused too.
    with pytest.raises(ce.CapitalEligibilityError):
        budget.register(_registration(ce.Route.RETURN, slot=2))
    # The registered route still evaluates once.
    evaluation = ce.evaluate_candidate(budget, "C1", evidence, route=ce.Route.RISK)
    assert evaluation.result.route is ce.Route.RISK
    assert evaluation.result.log_growth_bounds == ()


def test_alpha_slots_are_consumed_and_never_recycled() -> None:
    registrations = [
        _registration(ce.Route.RETURN, candidate=f"P{slot}", slot=slot)
        for slot in (1, 2, 3)
    ] + [
        _registration(
            ce.Route.RISK, candidate=f"O{slot}", slot=slot, family=ce.CandidateFamily.OVERLAY,
        )
        for slot in (4, 5, 6)
    ]
    budget = _budget(*registrations[:1])
    # One registered candidate still tests at 0.05/6: unused slots do not recycle.
    assert budget.per_test_alpha == Fraction(1, 120)
    full = _budget(*registrations)
    with pytest.raises(ce.SlotUnavailableError):
        ce.CandidateRegistration(
            "X", ce.CandidateFamily.PULLBACK, ce.Route.RETURN, 7, START, END, "h",
        )
    with pytest.raises(ce.SlotUnavailableError):
        _budget(*registrations[:3]).register(_registration(ce.Route.RETURN, candidate="P4", slot=4))
    with pytest.raises(ce.SlotUnavailableError):
        budget.register(_registration(ce.Route.RETURN, candidate="P9", slot=1))

    calendar, strategy, comparator = _return_route_fixture(Decimal("111450"))
    evidence = _evidence(calendar, strategy, comparator, registration_hash="hash-P1")
    decided = ce.evaluate_candidate(full, "P1", evidence, route=ce.Route.RETURN)
    assert decided.result.status is ce.Decision.FAIL
    assert decided.budget.consumed_slots == (1,)
    assert decided.budget.per_test_alpha == Fraction(1, 120)
    # A failed decision keeps its slot: no second look, no reuse by another candidate.
    with pytest.raises(ce.SlotUnavailableError):
        ce.evaluate_candidate(decided.budget, "P1", evidence, route=ce.Route.RETURN)
    with pytest.raises(ce.CapitalEligibilityError):
        decided.budget.register(_registration(ce.Route.RETURN, candidate="P1b", slot=1))


def test_only_the_registered_terminal_read_is_judged() -> None:
    calendar, strategy, comparator = _return_route_fixture(Decimal("115000"))
    early = _registration(ce.Route.RETURN, terminal=date(2026, 3, 31))
    with pytest.raises(ce.ReadRefusedError):
        ce.evaluate_candidate(
            _budget(early), "C1", _evidence(calendar, strategy, comparator), route=ce.Route.RETURN,
        )
    with pytest.raises(ce.ReadRefusedError):
        _evaluate(
            ce.Route.RETURN,
            _evidence(calendar, strategy, comparator, registration_hash="hash-other"),
        )


# --------------------------------------------------------------------------- UNKNOWN inputs


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"running_cost_status": ce.EvidenceStatus.UNKNOWN}, "RUNNING_COST_UNKNOWN"),
        ({"running_cost_status": ce.EvidenceStatus.PARTIAL}, "RUNNING_COST_PARTIAL"),
        ({"executions_confirmed": None}, "EXECUTIONS_NOT_CONFIRMED"),
        ({"executions_confirmed": False}, "EXECUTIONS_NOT_CONFIRMED"),
    ],
)
def test_unknown_inputs_give_incomplete_and_zero_share(
    changes: dict[str, object], reason: str,
) -> None:
    calendar, strategy, comparator = _return_route_fixture(Decimal("115000"))
    evidence = _evidence(calendar, strategy, comparator, **changes)  # type: ignore[arg-type]
    for route in ce.Route:
        budget = _budget(_registration(route))
        evaluation = ce.evaluate_candidate(budget, "C1", evidence, route=route)
        assert evaluation.result.status is ce.Decision.INCOMPLETE
        assert evaluation.result.reasons == (reason,)
        assert evaluation.result.earned_share == 0
        assert evaluation.budget.consumed_slots == (1,)
        assert ce.CAPITAL_APPROVAL_NOTICE in evaluation.result.notices


def test_missing_mark_or_cost_total_is_incomplete() -> None:
    calendar, strategy, comparator = _return_route_fixture(Decimal("115000"))
    strategy[calendar[5]] = None
    evidence = replace(
        _evidence(calendar, strategy, comparator),
        comparator=_portfolio(comparator, _all_in_lot(comparator, calendar), trading=None),
    )
    result = _evaluate(ce.Route.RETURN, evidence).result
    assert result.status is ce.Decision.INCOMPLETE
    assert result.reasons == ("STRATEGY_WEALTH_MARK_MISSING", "QQQ_TRADING_COST_UNKNOWN")
    assert result.earned_share == 0


def test_running_costs_are_deducted() -> None:
    calendar, strategy, comparator = _return_route_fixture(Decimal("115000"))
    cost_day = calendar[10]
    with_cost = _evaluate(
        ce.Route.RETURN,
        _evidence(
            calendar, strategy, comparator,
            running_costs=(ce.RunningCost(cost_day, Decimal("2000")),),
        ),
    ).result
    without = _evaluate(ce.Route.RETURN, _evidence(calendar, strategy, comparator)).result
    assert with_cost.running_costs == Decimal("2000")
    # The cost-day growth factor is (V_10 - 2,000) / V_9 instead of V_10 / V_9, so the
    # annual log-growth statistic drops by 252 / 20 x (ln V_10 - ln(V_10 - 2,000)).
    v_cost = strategy[cost_day]
    assert v_cost is not None
    drop = 252 / 20 * (math.log(float(v_cost)) - math.log(float(v_cost - 2000)))
    assert with_cost.log_growth_bounds[0].observed == pytest.approx(
        without.log_growth_bounds[0].observed - drop, abs=1e-12,
    )
    # The MWR solves -100,000 - 2,000 x (1 + r)^-(t/365) + TV x (1 + r)^-(364/365) = 0.
    flat = with_cost.schedules[0]
    rate = flat.strategy_mwr.rate
    assert rate is not None
    years = (cost_day - START).days / 365
    npv = -100000 - 2000 * (1 + rate) ** -years + float(
        flat.strategy_after_tax_terminal,
    ) * (1 + rate) ** -SPAN_YEARS
    assert npv == pytest.approx(0, abs=1e-6)
    baseline_gap = without.schedules[0].mwr_gap
    assert flat.mwr_gap is not None and baseline_gap is not None
    assert flat.mwr_gap < baseline_gap


# --------------------------------------------------------------------------- shares and caps


def test_shares_and_caps() -> None:
    passed, failed = ce.Decision.PASS, ce.Decision.FAIL
    assert ce.earned_share(ce.Route.RETURN, passed) == (Decimal("0.10"), Decimal("0.20"))
    assert ce.earned_share(ce.Route.RISK, passed) == (Decimal("0.10"), Decimal("0.10"))
    # Aggregate 25 %: with 20 % held elsewhere only 5 % is left.
    assert ce.earned_share(ce.Route.RETURN, passed, Decimal("0.20")) == (
        Decimal("0.05"), Decimal("0.20"),
    )
    assert ce.earned_share(ce.Route.RETURN, passed, Decimal("0.25"))[0] == 0
    assert ce.earned_share(ce.Route.RETURN, failed) == (0, 0)
    assert ce.earned_share(ce.Route.RISK, ce.Decision.INCOMPLETE) == (0, 0)

    calendar, strategy, comparator = _return_route_fixture(Decimal("115000"))
    full = _evaluate(
        ce.Route.RETURN,
        _evidence(calendar, strategy, comparator),
        other_allocations=Decimal("0.25"),
    ).result
    assert full.status is ce.Decision.PASS
    assert full.earned_share == 0
    assert full.reasons == ("AGGREGATE_CAP_REACHED",)


def test_risk_pass_grows_only_through_a_fresh_return_registration() -> None:
    calendar, strategy, comparator = _risk_fixture("0.5", "0.004")
    prior = _evaluate(ce.Route.RISK, _evidence(calendar, strategy, comparator)).result
    assert prior.status is ce.Decision.PASS
    fresh = ce.CandidateRegistration(
        "C1", ce.CandidateFamily.PULLBACK, ce.Route.RETURN, 1,
        date(2026, 1, 2), date(2028, 12, 29), "hash-C1-v2",
    )
    new_wave = ce.AlphaBudget(wave_id="wave-2027-01")
    registered = ce.register_share_increase(new_wave, fresh, prior)
    assert registered.registration("C1").route is ce.Route.RETURN
    with pytest.raises(ce.SlotUnavailableError):  # same wave: no new alpha budget
        ce.register_share_increase(ce.AlphaBudget(wave_id=prior.wave_id), fresh, prior)
    touched = ce.CandidateRegistration(
        "C1", ce.CandidateFamily.PULLBACK, ce.Route.RETURN, 1, START, date(2028, 12, 29), "h2",
    )
    with pytest.raises(ce.ReadRefusedError):  # evidence must start after the prior read
        ce.register_share_increase(new_wave, touched, prior)
    risk_again = ce.CandidateRegistration(
        "C1", ce.CandidateFamily.PULLBACK, ce.Route.RISK, 1,
        date(2026, 1, 2), date(2028, 12, 29), "h3",
    )
    with pytest.raises(ce.RouteMismatchError):
        ce.register_share_increase(new_wave, risk_again, prior)


# --------------------------------------------------------------------------- scorecard hook


def test_capital_eligibility_summary_rows() -> None:
    (empty,) = ce.capital_eligibility_summary(None)
    assert (empty.status, empty.candidate_id, empty.earned_share) == ("UNREGISTERED", None, 0)
    assert empty.line() == (
        "Capital eligibility (N-06): no candidate registered; QQQ remains the default."
    )
    budget = _budget(
        _registration(ce.Route.RISK, candidate="O4", slot=4, family=ce.CandidateFamily.OVERLAY),
        _registration(ce.Route.RISK, candidate="C1", slot=1),
    )
    pending = ce.capital_eligibility_summary(budget)
    assert [(row.candidate_id, row.status) for row in pending] == [
        ("C1", "UNKNOWN"), ("O4", "UNKNOWN"),
    ]
    assert pending[0].terminal_date == END
    calendar, strategy, comparator = _risk_fixture("0.5", "0.004")
    decided = ce.evaluate_candidate(
        budget, "C1", _evidence(calendar, strategy, comparator), route=ce.Route.RISK,
    ).budget
    first, second = ce.capital_eligibility_summary(decided)
    assert (first.route, first.alpha_slot, first.status, first.earned_share) == (
        ce.Route.RISK, 1, "PASS", Decimal("0.10"),
    )
    assert first.line() == (
        "Capital eligibility (N-06): C1, RISK route, slot 1/6: PASS, share 10 % "
        "(lower-risk qualification (not 'beats QQQ'); written owner approval still required)."
    )
    assert second.status == "UNKNOWN"
    assert {row.status for row in (empty, first, second)} <= set(ce.CAPITAL_ELIGIBILITY_STATUSES)
