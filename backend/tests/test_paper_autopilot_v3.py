"""paper-auto-promotion-v3: the N-03 Shadow terminal assessment (W-06)."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest

from swing_trading_assistant.strategy import evidence_stats as es
from swing_trading_assistant.strategy import paper_autopilot as autopilot
from swing_trading_assistant.strategy.paper_autopilot import (
    ShadowAssessmentV3,
    ShadowVariantEvidenceV3,
)

CALENDAR = tuple(date(2026, 1, 5) + timedelta(days=offset) for offset in range(130))


def _curve(growth: str) -> dict[date, Decimal | None]:
    level, curve = Decimal("100"), {}
    for index, day in enumerate(CALENDAR):
        curve[day] = level * (Decimal("1.0005") if index % 2 else Decimal("1"))
        level *= Decimal(growth)
    return curve


FLAT = {day: Decimal("100") for day in CALENDAR}
CURVES = {"V1": _curve("1.001"), "V2": _curve("1"), "V3": _curve("1.002")}


def _variant(label: str, **overrides: object) -> ShadowVariantEvidenceV3:
    values: dict[str, object] = {
        "label": label,
        "primary_curve": CURVES[label],
        "closed_trades": 300,
        "profit_factor": Decimal("1.2"),
        "drawdown": Decimal("0.05"),
        "data_complete": True,
        "unresolved_outcomes": 0,
        "average_r": Decimal("-0.05"),  # diagnostic only: never blocks under v3
    }
    values.update(overrides)
    return ShadowVariantEvidenceV3(**values)  # type: ignore[arg-type]


def _assessment(**overrides: object) -> ShadowAssessmentV3:
    variants = {label: _variant(label) for label in es.VARIANT_ORDER}
    for label in es.VARIANT_ORDER:
        if label in overrides:
            variants[label] = overrides.pop(label)  # type: ignore[assignment]
    values: dict[str, object] = {
        "calendar": CALENDAR,
        "baseline_curve": FLAT,
        "baseline_drawdown": Decimal("0.05"),
        "qqq_curve": FLAT,
        "variants": tuple(variants[label] for label in es.VARIANT_ORDER),
        "baseline_data_complete": True,
        "baseline_unresolved_outcomes": 0,
        "baseline_average_r": Decimal("0.1"),
    }
    values.update(overrides)
    return ShadowAssessmentV3(**values)  # type: ignore[arg-type]


def _block(length: int, p_values: dict[str, Fraction], bounds: dict[str, float]) -> (
    es.BlockFamilyResult
):
    comparisons = tuple(
        es.ComparisonResult(
            label=label, block_length=length, observed=0.1, exceedances=0,
            p_value=p_values[label], basic_lower_bound=bounds[label],
            resampled_upper_quantile=0.0,
        )
        for label in es.VARIANT_ORDER
    )
    return es.BlockFamilyResult(
        block_length=length,
        comparisons=comparisons,
        holm=es.holm_step_down([(label, p_values[label]) for label in es.VARIANT_ORDER]),
    )


PASS, FAIL = Fraction(1, 10_001), Fraction(1)


def _fake(
    primary: dict[str, Fraction],
    sensitivity: dict[str, Fraction],
    bounds: dict[str, float] | None = None,
) -> autopilot.FamilyAssessor:
    bounds = bounds or {"V1": 0.01, "V2": 0.02, "V3": 0.03}

    def assessor(
        calendar: Sequence[date],
        baseline: es.WealthCurve,
        variants: Sequence[tuple[str, es.WealthCurve]],
    ) -> es.FamilyAssessment:
        assert [label for label, _ in variants] == list(es.VARIANT_ORDER)
        first = _block(21, primary, bounds)
        second = _block(63, sensitivity, bounds)
        return es.FamilyAssessment(
            status=es.AVAILABLE, observations=len(calendar) - 1, missing_dates={},
            primary=first, sensitivity=second,
            passed=es.both_block_rule(first.holm, second.holm),
        )

    return assessor


ALL_PASS = {"V1": PASS, "V2": PASS, "V3": PASS}


def _never_called(*_args: object) -> es.FamilyAssessment:
    raise AssertionError("The statistic must not run on incomplete evidence.")


def test_v3_version_is_added_alongside_v2() -> None:
    assert autopilot.AUTOPILOT_POLICY_VERSION == "paper-auto-promotion-v2"
    assert autopilot.AUTOPILOT_POLICY_VERSION_V3 == "paper-auto-promotion-v3"
    assert autopilot.SHADOW_V3_MINIMUM_CLOSES == 250
    assert str(autopilot.SHADOW_V3_MINIMUM_PROFIT_FACTOR) == "1"
    assert str(autopilot.SHADOW_V3_MAXIMUM_DRAWDOWN_WORSENING) == "0.02"
    # Rollback and freeze are unchanged by v3.
    assert str(autopilot.ROLLBACK_EQUITY_DRAWDOWN) == "0.08"
    assert str(autopilot.HARD_FREEZE_ACCOUNT_DRAWDOWN) == "0.15"


def test_real_statistics_select_the_strongest_variant() -> None:
    decision = autopilot.shadow_assessment_v3(_assessment())
    assert decision.status == autopilot.V3_ELIGIBLE
    assert decision.winner == "V3"
    assert decision.variant_status == {
        "V1": autopilot.V3_NOT_SELECTED, "V2": autopilot.V3_REJECTED, "V3": autopilot.V3_ELIGIBLE,
    }
    assert decision.reasons["V3"] == ()
    assert decision.reasons["V1"] == (autopilot.V3_NOT_SELECTED_REASON,)
    assert decision.reasons["V2"] == (
        autopilot.V3_HOLM_PRIMARY_FAILED, autopilot.V3_HOLM_SENSITIVITY_FAILED,
    )
    assert decision.family is not None and decision.family.passed == ("V1", "V3")
    # Average R is reported, not used: -0.05 R did not block anything.
    assert decision.diagnostics["V3"]["average_r"] == Decimal("-0.05")
    assert decision.diagnostics["V3"]["sensitivity_block_length"] == 63
    assert decision.diagnostics["B0"]["average_r"] == Decimal("0.1")
    assert autopilot.shadow_rejection_reasons_v3(_assessment()) == decision.reasons


@pytest.mark.parametrize(
    ("primary", "sensitivity", "expected"),
    [
        ({**ALL_PASS, "V3": FAIL}, ALL_PASS, (autopilot.V3_HOLM_PRIMARY_FAILED,)),
        (ALL_PASS, {**ALL_PASS, "V3": FAIL}, (autopilot.V3_HOLM_SENSITIVITY_FAILED,)),
        ({**ALL_PASS, "V3": FAIL}, {**ALL_PASS, "V3": FAIL},
         (autopilot.V3_HOLM_PRIMARY_FAILED, autopilot.V3_HOLM_SENSITIVITY_FAILED)),
    ],
)
def test_both_block_lengths_must_pass(
    primary: dict[str, Fraction], sensitivity: dict[str, Fraction], expected: tuple[str, ...],
) -> None:
    decision = autopilot.shadow_assessment_v3(
        _assessment(), family_assessor=_fake(primary, sensitivity),
    )
    assert decision.reasons["V3"] == expected
    assert decision.variant_status["V3"] == autopilot.V3_REJECTED
    # V3 had the largest bound but failed; V2 is next.
    assert decision.winner == "V2"


def test_winner_ties_go_to_variant_order() -> None:
    decision = autopilot.shadow_assessment_v3(
        _assessment(),
        family_assessor=_fake(ALL_PASS, ALL_PASS, {"V1": 0.01, "V2": 0.03, "V3": 0.03}),
    )
    assert decision.winner == "V2"
    assert decision.variant_status["V3"] == autopilot.V3_NOT_SELECTED


def test_no_passing_variant_is_rejected_not_incomplete() -> None:
    fail = {"V1": FAIL, "V2": FAIL, "V3": FAIL}
    decision = autopilot.shadow_assessment_v3(_assessment(), family_assessor=_fake(fail, fail))
    assert decision.status == autopilot.V3_REJECTED
    assert decision.winner is None


@pytest.mark.parametrize(
    ("override", "reason", "status"),
    [
        ({"closed_trades": 249}, autopilot.V3_TRADES_INSUFFICIENT, autopilot.V3_INCOMPLETE),
        ({"profit_factor": None}, autopilot.V3_PROFIT_FACTOR_UNAVAILABLE,
         autopilot.V3_INCOMPLETE),
        ({"profit_factor": Decimal("0.99")}, autopilot.V3_PROFIT_FACTOR_BELOW_MINIMUM,
         autopilot.V3_REJECTED),
        ({"drawdown": Decimal("0.0701")}, autopilot.V3_DRAWDOWN_DEGRADED, autopilot.V3_REJECTED),
        ({"drawdown": None}, autopilot.V3_DRAWDOWN_UNAVAILABLE, autopilot.V3_INCOMPLETE),
        ({"primary_curve": {**CURVES["V3"], CALENDAR[-1]: Decimal("99.99")}},
         autopilot.V3_TERMINAL_WEALTH_BELOW_QQQ, autopilot.V3_REJECTED),
    ],
)
def test_eligibility_reasons(override: dict[str, object], reason: str, status: str) -> None:
    decision = autopilot.shadow_assessment_v3(
        _assessment(V3=_variant("V3", **override)), family_assessor=_fake(ALL_PASS, ALL_PASS),
    )
    assert decision.reasons["V3"] == (reason,)
    assert decision.variant_status["V3"] == status
    assert decision.winner == "V2"


def test_boundaries_pass() -> None:
    decision = autopilot.shadow_assessment_v3(
        _assessment(V3=_variant(
            "V3", closed_trades=250, profit_factor=Decimal("1"), drawdown=Decimal("0.07"),
            primary_curve={**CURVES["V3"], CALENDAR[-1]: Decimal("100")},
        )),
        family_assessor=_fake(ALL_PASS, ALL_PASS),
    )
    assert decision.winner == "V3"


def test_unbounded_profit_factor_counts_when_trades_exist() -> None:
    decision = autopilot.shadow_assessment_v3(
        _assessment(V3=_variant("V3", profit_factor=None, profit_factor_unbounded=True)),
        family_assessor=_fake(ALL_PASS, ALL_PASS),
    )
    assert decision.winner == "V3"


def test_baseline_drawdown_unavailable_blocks_every_variant() -> None:
    decision = autopilot.shadow_assessment_v3(
        _assessment(baseline_drawdown=None), family_assessor=_fake(ALL_PASS, ALL_PASS),
    )
    assert all(
        codes == (autopilot.V3_DRAWDOWN_UNAVAILABLE,) for codes in decision.reasons.values()
    )
    assert decision.status == autopilot.V3_INCOMPLETE


def test_terminal_qqq_missing_is_unavailable() -> None:
    qqq = {**FLAT, CALENDAR[-1]: None}
    decision = autopilot.shadow_assessment_v3(
        _assessment(qqq_curve=qqq), family_assessor=_fake(ALL_PASS, ALL_PASS),
    )
    assert decision.reasons["V1"] == (autopilot.V3_TERMINAL_WEALTH_UNAVAILABLE,)
    assert decision.status == autopilot.V3_INCOMPLETE
    assert autopilot.terminal_wealth_reasons((), FLAT, FLAT) == (
        autopilot.V3_TERMINAL_WEALTH_UNAVAILABLE,
    )
    assert autopilot.terminal_wealth_reasons(CALENDAR, FLAT, FLAT) == ()


@pytest.mark.parametrize(
    ("overrides", "v1_codes"),
    [
        ({"V2": _variant("V2", data_complete=False)},
         (autopilot.V3_STATISTIC_UNAVAILABLE,)),
        ({"V2": _variant("V2", unresolved_outcomes=1)},
         (autopilot.V3_STATISTIC_UNAVAILABLE,)),
        ({"baseline_data_complete": False},
         (autopilot.V3_BASELINE_DATA_INCOMPLETE, autopilot.V3_STATISTIC_UNAVAILABLE)),
        ({"baseline_unresolved_outcomes": 2},
         (autopilot.V3_BASELINE_UNRESOLVED_OUTCOMES, autopilot.V3_STATISTIC_UNAVAILABLE)),
    ],
)
def test_incomplete_evidence_blocks_the_whole_family(
    overrides: dict[str, object], v1_codes: tuple[str, ...],
) -> None:
    decision = autopilot.shadow_assessment_v3(
        _assessment(**overrides), family_assessor=_never_called,
    )
    assert decision.status == autopilot.V3_INCOMPLETE
    assert decision.winner is None
    assert decision.family is None
    assert decision.reasons["V1"] == v1_codes
    assert set(decision.variant_status.values()) == {autopilot.V3_INCOMPLETE}


def test_variant_incompleteness_codes_are_named() -> None:
    decision = autopilot.shadow_assessment_v3(
        _assessment(V2=_variant("V2", data_complete=False, unresolved_outcomes=3)),
        family_assessor=_never_called,
    )
    assert decision.reasons["V2"] == (
        autopilot.V3_DATA_INCOMPLETE, autopilot.V3_UNRESOLVED_OUTCOMES,
        autopilot.V3_STATISTIC_UNAVAILABLE,
    )


def test_missing_curve_mark_makes_the_statistic_unavailable() -> None:
    curve = {**CURVES["V1"], CALENDAR[40]: None}
    decision = autopilot.shadow_assessment_v3(_assessment(V1=_variant("V1", primary_curve=curve)))
    assert decision.family is not None and decision.family.status == es.UNAVAILABLE
    assert all(
        autopilot.V3_STATISTIC_UNAVAILABLE in codes for codes in decision.reasons.values()
    )
    assert decision.status == autopilot.V3_INCOMPLETE


def test_v3_requires_exactly_the_three_registered_variants() -> None:
    value = _assessment()
    with pytest.raises(ValueError, match="V1, V2 and V3"):
        autopilot.shadow_assessment_v3(replace(value, variants=value.variants[:2]))
    with pytest.raises(ValueError, match="V1, V2 and V3"):
        autopilot.shadow_assessment_v3(replace(value, variants=value.variants[::-1]))
