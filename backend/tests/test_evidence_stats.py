"""Known-answer tests for the N-03 evidence statistics (W-06)."""

import math
import random
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest

from swing_trading_assistant.strategy import evidence_stats as es


def _calendar(count: int) -> list[date]:
    start = date(2026, 1, 5)
    return [start + timedelta(days=offset) for offset in range(count)]


def _curve(calendar: list[date], values: list[str]) -> dict[date, Decimal | None]:
    return {day: Decimal(value) for day, value in zip(calendar, values, strict=True)}


def test_frozen_constants_match_n03() -> None:
    assert es.TRADING_SESSIONS_PER_YEAR == 252
    assert es.BOOTSTRAP_RESAMPLES == 10_000
    assert es.BOOTSTRAP_SEED == 61022026
    assert es.BLOCK_LENGTHS == (21, 63)
    assert str(es.FAMILY_ALPHA) == "1/20"
    assert str(es.BASIC_BOUND_LEVEL) == "19/20"
    assert es.VARIANT_ORDER == ("V1", "V2", "V3")


def test_tiny_series_is_hand_computable() -> None:
    calendar = _calendar(3)
    variant = _curve(calendar, ["100", "110", "99"])
    baseline = _curve(calendar, ["100", "100", "100"])
    paired = es.paired_log_growth_differences(calendar, variant, baseline)
    assert paired.status == es.AVAILABLE
    assert paired.differences == pytest.approx((math.log(1.1), math.log(0.9)), rel=1e-15)
    # 252 x mean(ln 1.1, ln 0.9) = 126 x ln 0.99.
    assert es.annualised_statistic(paired.differences) == pytest.approx(
        126 * math.log(0.99), rel=1e-12,
    )


def test_baseline_growth_is_subtracted() -> None:
    calendar = _calendar(2)
    paired = es.paired_log_growth_differences(
        calendar, _curve(calendar, ["100", "102"]), _curve(calendar, ["50", "50.5"]),
    )
    assert paired.differences == pytest.approx((math.log(1.02) - math.log(1.01),), rel=1e-12)


@pytest.mark.parametrize("bad", [None, "0", "-1", "NaN"])
def test_missing_or_unusable_mark_makes_the_pair_unavailable(bad: str | None) -> None:
    calendar = _calendar(4)
    variant = _curve(calendar, ["100", "101", "102", "103"])
    variant[calendar[2]] = None if bad is None else Decimal(bad)
    paired = es.paired_log_growth_differences(
        calendar, variant, _curve(calendar, ["100"] * 4),
    )
    assert paired.status == es.UNAVAILABLE
    assert paired.differences == ()
    assert paired.missing_dates == (calendar[2],)


def test_absent_baseline_day_makes_the_pair_unavailable() -> None:
    calendar = _calendar(4)
    baseline = _curve(calendar, ["100"] * 4)
    del baseline[calendar[1]]
    paired = es.paired_log_growth_differences(
        calendar, _curve(calendar, ["100"] * 4), baseline,
    )
    assert paired.status == es.UNAVAILABLE
    assert paired.missing_dates == (calendar[1],)


def test_single_day_calendar_is_unavailable_and_calendar_must_increase() -> None:
    calendar = _calendar(1)
    assert es.paired_log_growth_differences(
        calendar, _curve(calendar, ["1"]), _curve(calendar, ["1"]),
    ).status == es.UNAVAILABLE
    calendar = _calendar(2)
    with pytest.raises(ValueError, match="strictly increasing"):
        es.paired_log_growth_differences(
            [calendar[1], calendar[0]], _curve(calendar, ["1", "1"]), _curve(calendar, ["1", "1"]),
        )


def test_seeded_generator_and_first_resample_indices_are_pinned() -> None:
    # Python random.Random (MT19937), randrange via getrandbits rejection.
    generator = random.Random(61022026)
    assert [generator.randrange(100) for _ in range(8)] == [61, 12, 13, 17, 45, 35, 69, 32]
    plan = es.circular_block_plan(100, 21)
    assert plan.resamples == 10_000
    assert plan.blocks_per_resample == 5
    assert plan.last_block_length == 16
    assert plan.block_starts[0] == (61, 12, 13, 17, 45)
    assert plan.block_starts[1] == (35, 69, 32, 1, 33)
    indices = es.resample_indices(plan, 0)
    assert len(indices) == 100
    assert indices[:23] == (*range(61, 82), 12, 13)
    # The truncated fifth block starts at 45 and keeps 16 observations.
    assert indices[-16:] == tuple(range(45, 61))
    assert es.circular_block_plan(100, 63).block_starts[0] == (61, 12)


def test_small_bootstrap_matches_a_hand_enumeration() -> None:
    differences = [0.01, -0.02, 0.03, 0.0, 0.005]
    plan = es.circular_block_plan(5, 2, resamples=10)
    expected_indices = [
        (3, 4, 0, 1, 0), (1, 2, 2, 3, 2), (4, 0, 2, 3, 0), (2, 3, 1, 2, 3), (3, 4, 3, 4, 3),
        (0, 1, 2, 3, 1), (4, 0, 2, 3, 3), (0, 1, 4, 0, 2), (4, 0, 0, 1, 0), (3, 4, 4, 0, 0),
    ]
    assert [es.resample_indices(plan, b) for b in range(10)] == expected_indices
    # Resampled statistics by hand, sorted: 0, .252, .504, .756, 1.512, 1.764,
    # 2.016, 2.268, 2.772, 3.528. Nearest rank ceil(0.95 x 10) = 10th -> 3.528.
    result = es.bootstrap_comparison("V1", differences, plan)
    assert result.observed == pytest.approx(1.26, rel=1e-12)
    assert result.resampled_upper_quantile == pytest.approx(3.528, rel=1e-12)
    assert result.basic_lower_bound == pytest.approx(2 * 1.26 - 3.528, rel=1e-12)
    # Null stats = resampled - 1.26 >= 1.26 only for 3.528 and 2.772.
    assert result.exceedances == 2
    assert result.p_value == Fraction(3, 11)


def test_full_size_bootstrap_quantile_and_p_value_are_pinned() -> None:
    differences = [((i * 7919) % 101 - 50) / 10000 for i in range(100)]
    primary = es.bootstrap_comparison("V1", differences, es.circular_block_plan(100, 21))
    assert primary.observed == pytest.approx(-0.00252, rel=1e-12)
    assert primary.exceedances == 5325
    assert primary.p_value == Fraction(5326, 10001)
    assert primary.resampled_upper_quantile == pytest.approx(0.051156, rel=1e-9)
    assert primary.basic_lower_bound == pytest.approx(-0.056196, rel=1e-9)
    sensitivity = es.bootstrap_comparison("V1", differences, es.circular_block_plan(100, 63))
    assert sensitivity.exceedances == 5585
    assert sensitivity.p_value == Fraction(5586, 10001)
    assert sensitivity.resampled_upper_quantile == pytest.approx(0.022428, rel=1e-9)
    assert sensitivity.basic_lower_bound == pytest.approx(-0.027468, rel=1e-9)


def test_constant_excess_has_the_minimum_p_value() -> None:
    result = es.bootstrap_comparison("V1", [0.001] * 40, es.circular_block_plan(40, 21))
    assert result.exceedances == 0
    assert result.p_value == Fraction(1, 10_001)
    assert result.basic_lower_bound == pytest.approx(0.252, rel=1e-9)


def test_zero_excess_has_p_value_one() -> None:
    result = es.bootstrap_comparison("V1", [0.0] * 40, es.circular_block_plan(40, 21))
    assert result.p_value == Fraction(1)


def test_holm_stops_at_first_failure() -> None:
    # Sorted: V2 0.01 <= 0.05/3; V3 0.03 > 0.05/2 stops; V1 0.04 <= 0.05 but not reached.
    result = es.holm_step_down(
        [("V1", Fraction(4, 100)), ("V2", Fraction(1, 100)), ("V3", Fraction(3, 100))],
    )
    assert [(step.label, step.cutoff, step.rejected) for step in result.steps] == [
        ("V2", Fraction(1, 60), True),
        ("V3", Fraction(1, 40), False),
        ("V1", Fraction(1, 20), False),
    ]
    assert result.rejected == ("V2",)


def test_holm_cutoffs_are_inclusive_and_ties_keep_variant_order() -> None:
    result = es.holm_step_down(
        [("V1", Fraction(1, 40)), ("V2", Fraction(1, 60)), ("V3", Fraction(1, 40))],
    )
    assert [step.label for step in result.steps] == ["V2", "V1", "V3"]
    assert result.rejected == ("V2", "V1", "V3")
    assert es.holm_step_down([("V1", Fraction(1, 59))]).rejected == ("V1",)
    assert es.holm_step_down(
        [("V1", Fraction(2, 100)), ("V2", Fraction(1, 100)), ("V3", Fraction(1, 100))],
    ).rejected == ("V2", "V3", "V1")
    assert es.holm_step_down(
        [("V1", Fraction(1, 50)), ("V2", Fraction(1, 50)), ("V3", Fraction(1, 50))],
    ).rejected == ()


def _holm(passing: tuple[str, ...]) -> es.HolmResult:
    return es.holm_step_down(
        [(label, Fraction(1, 10_001) if label in passing else Fraction(1))
         for label in es.VARIANT_ORDER],
    )


@pytest.mark.parametrize(
    ("primary", "sensitivity", "expected"),
    [
        (("V1",), (), ()),  # pass / fail
        ((), ("V1",), ()),  # fail / pass
        (("V1",), ("V1",), ("V1",)),  # pass / pass
        (("V1", "V2"), ("V2", "V3"), ("V2",)),
    ],
)
def test_both_block_lengths_must_pass(
    primary: tuple[str, ...], sensitivity: tuple[str, ...], expected: tuple[str, ...],
) -> None:
    assert es.both_block_rule(_holm(primary), _holm(sensitivity)) == expected


def _family_curves(count: int) -> tuple[list[date], dict[date, Decimal | None], list[
    tuple[str, dict[date, Decimal | None]]
]]:
    calendar = _calendar(count)
    baseline = {day: Decimal("100") for day in calendar}
    variants = []
    for label, growth in (("V1", "1.001"), ("V2", "1"), ("V3", "1.002")):
        level = Decimal("100")
        curve: dict[date, Decimal | None] = {}
        for index, day in enumerate(calendar):
            # Alternating noise keeps the series non-constant.
            curve[day] = level * (Decimal("1.0005") if index % 2 else Decimal("1"))
            level *= Decimal(growth)
        variants.append((label, curve))
    return calendar, baseline, variants


def test_family_passes_strong_variants_and_rejects_the_null_variant() -> None:
    calendar, baseline, variants = _family_curves(130)
    family = es.assess_family(calendar, baseline, variants)
    assert family.status == es.AVAILABLE
    assert family.observations == 129
    assert family.primary is not None and family.sensitivity is not None
    assert family.primary.block_length == 21 and family.sensitivity.block_length == 63
    assert family.passed == ("V1", "V3")
    assert family.primary.comparison("V2").p_value > Fraction(1, 20)


def test_family_resampling_is_synchronized_across_variants() -> None:
    calendar, baseline, variants = _family_curves(130)
    plan = es.circular_block_plan(129, 21)
    assert es.circular_block_plan(129, 21) is plan  # one plan per family and block length
    family = es.assess_family(calendar, baseline, variants)
    assert family.primary is not None
    # Every comparison reproduces exactly when run against the one shared plan.
    for label, curve in variants:
        series = es.paired_log_growth_differences(calendar, curve, baseline)
        assert es.bootstrap_comparison(label, series.differences, plan) == (
            family.primary.comparison(label)
        )


def test_family_is_unavailable_when_any_pair_is_unavailable() -> None:
    calendar, baseline, variants = _family_curves(30)
    variants[1][1][calendar[5]] = None
    family = es.assess_family(calendar, baseline, variants)
    assert family.status == es.UNAVAILABLE
    assert family.passed == ()
    assert family.primary is None and family.sensitivity is None
    assert family.missing_dates == {"V2": (calendar[5],)}


def test_winner_is_largest_63_session_bound_with_variant_order_ties() -> None:
    bounds = {"V1": 0.01, "V2": 0.03, "V3": 0.03}
    assert es.select_winner(("V1", "V2", "V3"), bounds) == "V2"
    assert es.select_winner(("V3", "V2"), bounds) == "V2"
    assert es.select_winner(iter(("V3", "V1")), bounds) == "V3"
    assert es.select_winner((), bounds) is None
