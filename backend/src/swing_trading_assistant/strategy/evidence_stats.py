"""Paired evidence statistics for the Shadow terminal assessment (ledger N-03, M-05).

Pure functions, no database. Implements the adopted N-03 rule literally:

- The statistic is 252 times the mean daily log-growth difference between a
  variant's and B0's primary (self-financing core+satellite) wealth curves,
  paired on the complete common calendar. A missing, non-finite or
  non-positive mark on either side makes the pair, and therefore the whole
  statistic, UNAVAILABLE; days are never silently dropped.
- 10,000 synchronized circular-block resamples, seed 61022026, with 21-session
  primary blocks and a frozen 63-session dependence sensitivity. One set of
  resampled block starts per block length is shared by every comparison of the
  family ("synchronized").
- Differences are centred under the zero-excess null and
  p = (1 + #{resampled null statistic >= observed}) / (N + 1), N = 10,000.
- Holm step-down at family alpha 0.05 over the three comparisons, sorted
  cutoffs 0.05/3, 0.05/2, 0.05, stopping at the first failure. The same rule is
  repeated with 63-session blocks; a variant passes only if both pass.
- The ordinary one-sided 95 % basic bootstrap lower bound
  (2 x observed - 0.95 quantile of the resampled statistics) is an unadjusted
  diagnostic, and the 63-session bound picks the winner (ties V1/V2/V3).

RNG: numpy is not a dependency, so the resampler is Python's ``random.Random``
(Mersenne Twister MT19937) seeded with the integer 61022026 through
``random.Random(seed)``. Block starts are drawn with ``Random.randrange(n)``,
which for an int argument is ``_randbelow_with_getrandbits``: draw
``getrandbits(n.bit_length())`` and reject values >= n. This sequence has been
stable across CPython releases since 3.2; the known-answer test pins it. A fresh
generator with the same seed is created per block length, so the 21-session and
63-session runs are each reproducible on their own. Resample b uses
ceil(n / L) block starts in draw order; its indices are
(s + j) mod n for j in 0..L-1, concatenated and truncated to n.

Quantile: nearest rank (Hyndman-Fan type 1), the ceil(0.95 x N)-th smallest
resampled statistic, i.e. sorted index 9,499 for N = 10,000.

Statistics are float (log growth); p-values and alpha cutoffs are exact
``Fraction`` so the Holm comparisons have no rounding at the boundary.
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from functools import lru_cache

TRADING_SESSIONS_PER_YEAR = 252
BOOTSTRAP_RESAMPLES = 10_000
BOOTSTRAP_SEED = 61022026
PRIMARY_BLOCK_LENGTH = 21
SENSITIVITY_BLOCK_LENGTH = 63
BLOCK_LENGTHS = (PRIMARY_BLOCK_LENGTH, SENSITIVITY_BLOCK_LENGTH)
FAMILY_ALPHA = Fraction(1, 20)
BASIC_BOUND_LEVEL = Fraction(95, 100)
# Search budget (N-02/N-03): exactly three comparisons against B0, in this order.
VARIANT_ORDER = ("V1", "V2", "V3")

AVAILABLE = "AVAILABLE"
UNAVAILABLE = "UNAVAILABLE"

WealthCurve = Mapping[date, Decimal | None]


@dataclass(frozen=True, slots=True)
class PairedSeries:
    """Daily log-growth differences (variant minus baseline) on the common calendar."""

    status: str
    differences: tuple[float, ...]
    # Calendar dates where either curve has no usable mark.
    missing_dates: tuple[date, ...] = ()


def _usable(value: Decimal | None) -> bool:
    return value is not None and value.is_finite() and value > 0


def _validate_calendar(calendar: Sequence[date]) -> None:
    if any(later <= earlier for earlier, later in zip(calendar, calendar[1:], strict=False)):
        raise ValueError("Calendar must be strictly increasing.")


def paired_log_growth_differences(
    calendar: Sequence[date], variant: WealthCurve, baseline: WealthCurve,
) -> PairedSeries:
    """ln(V_t / V_t-1) - ln(B_t / B_t-1) for every consecutive calendar pair.

    Any missing, non-finite or non-positive mark on either side makes the series
    UNAVAILABLE. Fewer than two calendar dates (no difference) is UNAVAILABLE.
    """
    _validate_calendar(calendar)
    missing = tuple(
        day for day in calendar
        if not (_usable(variant.get(day)) and _usable(baseline.get(day)))
    )
    if missing or len(calendar) < 2:
        return PairedSeries(status=UNAVAILABLE, differences=(), missing_dates=missing)
    differences: list[float] = []
    for previous, current in zip(calendar, calendar[1:], strict=False):
        v_prev, v_cur = variant[previous], variant[current]
        b_prev, b_cur = baseline[previous], baseline[current]
        assert v_prev is not None and v_cur is not None  # checked by _usable above
        assert b_prev is not None and b_cur is not None
        differences.append(float((v_cur / v_prev).ln()) - float((b_cur / b_prev).ln()))
    return PairedSeries(status=AVAILABLE, differences=tuple(differences))


def annualised_statistic(differences: Sequence[float]) -> float:
    """252 x mean daily log-growth difference."""
    if not differences:
        raise ValueError("The statistic needs at least one daily difference.")
    return TRADING_SESSIONS_PER_YEAR * math.fsum(differences) / len(differences)


@dataclass(frozen=True, slots=True)
class BootstrapPlan:
    """Resampled block starts shared by every comparison of one family."""

    observations: int
    block_length: int
    resamples: int
    seed: int
    # One tuple of ceil(n / L) block starts per resample, in draw order.
    block_starts: tuple[tuple[int, ...], ...]

    @property
    def blocks_per_resample(self) -> int:
        return len(self.block_starts[0]) if self.block_starts else 0

    @property
    def last_block_length(self) -> int:
        """Length of the truncated final block: n - (k - 1) x L, in 1..L."""
        return self.observations - (self.blocks_per_resample - 1) * self.block_length


@lru_cache(maxsize=16)
def circular_block_plan(
    observations: int,
    block_length: int,
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> BootstrapPlan:
    """Draw every resample's block starts from a fresh Random(seed)."""
    if observations < 1 or block_length < 1 or resamples < 1:
        raise ValueError("Observations, block length and resamples must be positive.")
    blocks = -(-observations // block_length)
    generator = random.Random(seed)
    starts = tuple(
        tuple(generator.randrange(observations) for _ in range(blocks))
        for _ in range(resamples)
    )
    return BootstrapPlan(
        observations=observations,
        block_length=block_length,
        resamples=resamples,
        seed=seed,
        block_starts=starts,
    )


def resample_indices(plan: BootstrapPlan, resample: int) -> tuple[int, ...]:
    """Observation indices of one resample (for audit and tests)."""
    n, length = plan.observations, plan.block_length
    indices = [
        (start + offset) % n
        for start in plan.block_starts[resample]
        for offset in range(length)
    ]
    return tuple(indices[:n])


def _resampled_statistics(values: Sequence[float], plan: BootstrapPlan) -> list[float]:
    """252 x mean of each resample, from per-start circular block sums."""
    n = len(values)
    if n != plan.observations:
        raise ValueError("Bootstrap plan does not match the series length.")
    length, last = plan.block_length, plan.last_block_length
    full = [math.fsum(values[(s + j) % n] for j in range(length)) for s in range(n)]
    tail = full if last == length else [
        math.fsum(values[(s + j) % n] for j in range(last)) for s in range(n)
    ]
    statistics: list[float] = []
    for starts in plan.block_starts:
        parts = [full[s] for s in starts[:-1]]
        parts.append(tail[starts[-1]])
        statistics.append(TRADING_SESSIONS_PER_YEAR * math.fsum(parts) / n)
    return statistics


def nearest_rank_quantile(values: Sequence[float], level: Fraction) -> float:
    """The ceil(level x N)-th smallest value (Hyndman-Fan type 1)."""
    if not values or not 0 < level <= 1:
        raise ValueError("Quantile needs values and a level in (0, 1].")
    rank = math.ceil(level * len(values))
    return sorted(values)[rank - 1]


@dataclass(frozen=True, slots=True)
class ComparisonResult:
    """One variant versus B0 at one block length."""

    label: str
    block_length: int
    observed: float
    exceedances: int
    p_value: Fraction
    # Unadjusted diagnostic: 2 x observed - 0.95 quantile of resampled statistics.
    basic_lower_bound: float
    resampled_upper_quantile: float


def bootstrap_comparison(
    label: str, differences: Sequence[float], plan: BootstrapPlan,
) -> ComparisonResult:
    """Null-centred p-value and the one-sided 95 % basic lower bound."""
    observed = annualised_statistic(differences)
    mean = math.fsum(differences) / len(differences)
    centred = [value - mean for value in differences]
    null_statistics = _resampled_statistics(centred, plan)
    exceedances = sum(1 for value in null_statistics if value >= observed)
    upper = nearest_rank_quantile(_resampled_statistics(differences, plan), BASIC_BOUND_LEVEL)
    return ComparisonResult(
        label=label,
        block_length=plan.block_length,
        observed=observed,
        exceedances=exceedances,
        p_value=Fraction(1 + exceedances, plan.resamples + 1),
        basic_lower_bound=2 * observed - upper,
        resampled_upper_quantile=upper,
    )


@dataclass(frozen=True, slots=True)
class HolmStep:
    label: str
    p_value: Fraction
    cutoff: Fraction
    rejected: bool


@dataclass(frozen=True, slots=True)
class HolmResult:
    steps: tuple[HolmStep, ...]

    @property
    def rejected(self) -> tuple[str, ...]:
        """Labels whose null was rejected (the variant passes this block length)."""
        return tuple(step.label for step in self.steps if step.rejected)


def holm_step_down(
    p_values: Sequence[tuple[str, Fraction]], *, alpha: Fraction = FAMILY_ALPHA,
) -> HolmResult:
    """Holm: sort ascending (ties keep input order), cutoff alpha/(k - i), stop at first failure."""
    k = len(p_values)
    if k == 0:
        raise ValueError("Holm needs at least one p-value.")
    ordered = sorted(enumerate(p_values), key=lambda item: (Fraction(item[1][1]), item[0]))
    steps: list[HolmStep] = []
    still_rejecting = True
    for position, (_, (label, p_value)) in enumerate(ordered):
        cutoff = alpha / (k - position)
        exact = Fraction(p_value)
        still_rejecting = still_rejecting and exact <= cutoff
        steps.append(HolmStep(label=label, p_value=exact, cutoff=cutoff, rejected=still_rejecting))
    return HolmResult(steps=tuple(steps))


def both_block_rule(primary: HolmResult, sensitivity: HolmResult) -> tuple[str, ...]:
    """A variant passes only if Holm rejects at 21 and at 63 sessions (no better-of-two)."""
    sensitive = set(sensitivity.rejected)
    return tuple(label for label in primary.rejected if label in sensitive)


@dataclass(frozen=True, slots=True)
class BlockFamilyResult:
    block_length: int
    comparisons: tuple[ComparisonResult, ...]
    holm: HolmResult

    def comparison(self, label: str) -> ComparisonResult:
        return next(item for item in self.comparisons if item.label == label)


@dataclass(frozen=True, slots=True)
class FamilyAssessment:
    """The N-03 family decision over all variants versus B0."""

    status: str
    observations: int
    # Per variant label: calendar dates that made its pair UNAVAILABLE.
    missing_dates: Mapping[str, tuple[date, ...]]
    primary: BlockFamilyResult | None
    sensitivity: BlockFamilyResult | None
    # Variants passing Holm at both block lengths, in VARIANT_ORDER.
    passed: tuple[str, ...]


def _block_family(
    series: Sequence[tuple[str, PairedSeries]], plan: BootstrapPlan,
) -> BlockFamilyResult:
    comparisons = tuple(
        bootstrap_comparison(label, paired.differences, plan) for label, paired in series
    )
    holm = holm_step_down([(item.label, item.p_value) for item in comparisons])
    return BlockFamilyResult(block_length=plan.block_length, comparisons=comparisons, holm=holm)


def assess_family(
    calendar: Sequence[date],
    baseline: WealthCurve,
    variants: Sequence[tuple[str, WealthCurve]],
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
    block_lengths: tuple[int, int] = BLOCK_LENGTHS,
) -> FamilyAssessment:
    """Pair every variant with B0, then apply Holm at 21 and 63 sessions; both must pass.

    Any UNAVAILABLE pair makes the family UNAVAILABLE: Holm needs every p-value,
    so no variant can pass on a partial family.
    """
    labels = [label for label, _ in variants]
    if len(set(labels)) != len(labels) or not labels:
        raise ValueError("Variant labels must be unique and non-empty.")
    paired = [
        (label, paired_log_growth_differences(calendar, curve, baseline))
        for label, curve in variants
    ]
    missing = {label: item.missing_dates for label, item in paired if item.missing_dates}
    if any(item.status != AVAILABLE for _, item in paired):
        return FamilyAssessment(
            status=UNAVAILABLE, observations=0, missing_dates=missing,
            primary=None, sensitivity=None, passed=(),
        )
    observations = len(paired[0][1].differences)
    primary_length, sensitivity_length = block_lengths
    primary = _block_family(
        paired,
        circular_block_plan(observations, primary_length, resamples=resamples, seed=seed),
    )
    sensitivity = _block_family(
        paired,
        circular_block_plan(observations, sensitivity_length, resamples=resamples, seed=seed),
    )
    return FamilyAssessment(
        status=AVAILABLE,
        observations=observations,
        missing_dates=missing,
        primary=primary,
        sensitivity=sensitivity,
        passed=both_block_rule(primary.holm, sensitivity.holm),
    )


def select_winner(
    candidates: Iterable[str],
    lower_bounds: Mapping[str, float],
    *,
    order: Sequence[str] = VARIANT_ORDER,
) -> str | None:
    """Largest 63-session basic lower bound versus B0; ties by V1/V2/V3 order."""
    candidate_set = set(candidates)
    eligible = [label for label in order if label in candidate_set]
    if not eligible:
        return None
    best = max(lower_bounds[label] for label in eligible)
    return next(label for label in eligible if lower_bounds[label] == best)
