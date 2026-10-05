"""N-06 capital eligibility: the QQQ-relative capital test (ledger N-06, P-05, M-07; W-10).

Pure functions, no database, no broker. This module decides whether one
registered candidate has earned a real-money share at its single registered
terminal read. It never grants one: a PASS only makes the candidate eligible to
be proposed, and written, version-specific owner approval (N-07) plus every
existing Stage-2/T11 execution, reconciliation, freeze and cap rule still apply.
Paper eligibility (N-03, ``paper_autopilot``) is not capital approval.

Registration and alpha (N-06):

- Six primary candidates per wave, three PULLBACK and three OVERLAY. Each holds
  one alpha slot 1..6 and is tested at alpha = 0.05/6 = 1/120. A slot is
  consumed by the candidate's one decision (PASS, FAIL or INCOMPLETE) and is
  never reused or recycled; unused slots do not raise anyone else's alpha.
- The route (RETURN or RISK) is frozen at registration. Evaluating a candidate
  under the other route raises ``RouteMismatchError`` (code ROUTE_MISMATCH)
  before anything is computed or consumed. One test per candidate, never both.

Evidence (one funded portfolio, one comparator, every metric):

- ``TerminalEvidence`` holds the realistically funded strategy portfolio and
  the same-flow QQQ comparator on one common calendar, the shared dated
  external cash flows, the P-01 cash-proxy factors, measured attributable
  running costs, both tax ledgers and the confirmed-execution flag.
- Wealth curves are net of trading and funding costs (``core_satellite``
  charges 0.10 % per side, core churn included); the cost totals are reported,
  never deducted twice. Running costs are paid by the account holder outside
  the portfolio: they are investor outflows in the money-weighted return and
  are deducted from the strategy's daily growth on the session they fall due.
- Daily growth is flow-adjusted: g_t = (V_t - F_t - C_t) / V_t-1, where F_t is
  the net external deposit invested at the close of t and C_t the strategy's
  running cost on t (zero for QQQ). The log-growth statistic, the cash-excess
  Sharpe ratios and the drawdowns all use these same growth factors.
- Any UNKNOWN input (unconfirmed executions, UNKNOWN or PARTIAL running costs,
  missing cost totals, an UNKNOWN tax ledger, a missing wealth mark or cash
  factor) gives INCOMPLETE and zero share. The slot is still consumed: the
  registered terminal read is the one decision.

Statistics (synchronized basic bootstrap, ``evidence_stats``):

- 10,000 circular-block resamples, seed 61022026, 21- and 63-session blocks.
  The block starts come from ``evidence_stats.circular_block_plan`` and are
  shared by every series and metric of the same length (synchronized).
- One-sided level 1 - 1/120 = 119/120 (0.991666667): lower bound =
  2 x observed - the nearest-rank 119/120 quantile of the resampled statistics
  (the 9,917th smallest of 10,000). Both block lengths must give a bound > 0.
- RETURN route statistic: 252 x mean paired daily log-growth difference.
- RISK route statistic: paired daily cash-excess Sharpe difference,
  sqrt(252) x (mean / sample sd) of (g_t - 1) - (cash factor_t - 1), strategy
  minus QQQ, recomputed on each resample from the same indices for both sides.
  A Sharpe ratio with zero variance on the observed or any resampled series is
  undefined, and an undefined bound never passes.

Money-weighted return and taxes:

- MWR is the annual IRR, Actual/365, of the account holder's dated flows:
  deposits (-), withdrawals (+), running costs (-), stress-schedule tax paid
  for each earlier tax year on 31 December (-) and, at the terminal date,
  terminal wealth less identical liquidation cost (0.10 % of the open lots)
  less the terminal year's tax (+). Ambiguity is decided by the actual NPV
  roots in the frozen bracket -99 % .. +1,000 % (grid scan plus bisection):
  exactly one root is the MWR; none or several is AMBIGUOUS. The flows' sign
  changes are reported as a diagnostic only. AMBIGUOUS never passes: it makes
  the decision INCOMPLETE (slot consumed, zero share) unless another gate has
  already failed outright, in which case the decision is FAIL.
- Two hypothetical tax schedules, each reported separately and both required:
  FLAT_23_8 taxes every gain, distribution and cash interest at 23.8 %;
  ST37_LT23_8 taxes short-term gains, cash interest and non-qualified
  distributions at 37 %, long-term gains and qualified dividends at 23.8 %.
  A lot is long-term only when disposed after the first anniversary of its
  acquisition. Losses offset gains only (never income), same character first,
  then across, and carry forward with their character; no refund is assumed.
  Open lots are liquidated at the terminal date identically for strategy and
  comparator. These are stress assumptions, not an estimate of the account
  holder's tax liability.

Routes (both mutually exclusive, judged once):

- RETURN: MWR gap (strategy - QQQ) >= +1 pp under both schedules AND
  log-growth lower bound > 0 at 21 and at 63 sessions.
- RISK: drawdown magnitude <= 0.6 x QQQ's AND Sharpe-difference lower bound > 0
  at 21 and 63 sessions AND MWR gap >= -1 pp under both schedules. The
  log-growth test is not required. A RISK pass is a "lower-risk qualification",
  not "beats QQQ"; it earns at most the initial 10 % share and grows only by a
  later RETURN pass under fresh registration, future untouched evidence and a
  new alpha budget (``register_share_increase``).

Shares: a RETURN pass earns the initial <= 10 % share within the per-strategy
20 % and aggregate 25 % caps; a RISK pass earns the initial <= 10 % only.
FAIL and INCOMPLETE earn zero; QQQ remains the default.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction

from swing_trading_assistant.strategy import evidence_stats as es
from swing_trading_assistant.strategy.core_satellite import COST_PER_SIDE

WAVE_SLOTS = 6
CANDIDATES_PER_FAMILY = 3
WAVE_ALPHA = Fraction(1, 20)
TEST_ALPHA = WAVE_ALPHA / WAVE_SLOTS  # 1/120 = 0.008333333
BOUND_LEVEL = 1 - TEST_ALPHA  # 119/120 = 0.991666667
RETURN_ROUTE_MWR_FLOOR = 0.01
RISK_ROUTE_MWR_FLOOR = -0.01
RISK_ROUTE_DRAWDOWN_RATIO = Decimal("0.6")
INITIAL_SHARE_CAP = Decimal("0.10")
STRATEGY_SHARE_CAP = Decimal("0.20")
AGGREGATE_SHARE_CAP = Decimal("0.25")
LIQUIDATION_COST_RATE = COST_PER_SIDE
DAYS_PER_YEAR = 365
IRR_BRACKET = (-0.99, 10.0)
# Frozen root-scan grid (annual rate): steps of 0.001 from -0.99 to 1.00, then
# steps of 0.01 from 1.01 to 10.00 (2,891 points). Built from integers, no drift.
IRR_GRID_FINE_STEP = 0.001
IRR_GRID_COARSE_STEP = 0.01
IRR_GRID = tuple(
    [step / 1000 for step in range(-990, 1001)] + [step / 100 for step in range(101, 1001)]
)
IRR_TOLERANCE = 1e-13  # bisection stops when the bracket is narrower than this
IRR_MAX_BISECTIONS = 200
MINIMUM_SESSIONS = 3  # two daily returns: the least a sample sd needs

ZERO = Decimal("0")
ONE = Decimal("1")

CAPITAL_APPROVAL_NOTICE = (
    "Paper eligibility is not capital approval. A pass here earns no money by itself: "
    "written, version-specific owner approval (N-07, acknowledging the route) and every "
    "Stage-2/T11 execution, reconciliation, freeze and cap rule (aggregate <= 25 %, "
    "strategy <= 20 %, initial <= 10 %) remain required. QQQ remains the default."
)
TAX_STRESS_NOTICE = (
    "Both tax schedules are hypothetical stress assumptions, not an estimate of the "
    "account holder's tax liability."
)
RISK_ROUTE_NOTICE = (
    "Lower-risk qualification, not 'beats QQQ': the -1 pp guard does not prove "
    "non-inferior expected return. The share stays at the initial <= 10 % and can rise "
    "only through a later RETURN pass under fresh registration, future untouched evidence "
    "and a new alpha budget."
)


class CandidateFamily(StrEnum):
    PULLBACK = "PULLBACK"
    OVERLAY = "OVERLAY"


class Route(StrEnum):
    RETURN = "RETURN"
    RISK = "RISK"


class EvidenceStatus(StrEnum):
    KNOWN = "KNOWN"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"


class Decision(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCOMPLETE = "INCOMPLETE"


class IrrStatus(StrEnum):
    DEFINED = "DEFINED"
    AMBIGUOUS = "AMBIGUOUS"


class CapitalEligibilityError(ValueError):
    """A refused request: nothing was evaluated and no slot was consumed."""

    code = "REFUSED"


class RouteMismatchError(CapitalEligibilityError):
    code = "ROUTE_MISMATCH"


class SlotUnavailableError(CapitalEligibilityError):
    code = "SLOT_UNAVAILABLE"


class ReadRefusedError(CapitalEligibilityError):
    code = "READ_REFUSED"


# --------------------------------------------------------------------------- registration


@dataclass(frozen=True, slots=True)
class CandidateRegistration:
    """Frozen before any prospective evidence is read (route and slot included)."""

    candidate_id: str
    family: CandidateFamily
    route: Route
    alpha_slot: int
    # First session of the prospective evidence window and the registered terminal read.
    evidence_start: date
    terminal_date: date
    registration_hash: str

    def __post_init__(self) -> None:
        if not self.candidate_id or not self.registration_hash:
            raise CapitalEligibilityError("Candidate id and registration hash are required.")
        if not 1 <= self.alpha_slot <= WAVE_SLOTS:
            raise SlotUnavailableError(f"Alpha slot must be 1..{WAVE_SLOTS}.")
        if self.terminal_date <= self.evidence_start:
            raise CapitalEligibilityError("Terminal date must follow the evidence start.")


# --------------------------------------------------------------------------- tax ledger


@dataclass(frozen=True, slots=True)
class RealisedLot:
    """A lot sold before the terminal date; proceeds are net of trading costs."""

    acquired: date
    disposed: date
    cost_basis: Decimal
    proceeds: Decimal


@dataclass(frozen=True, slots=True)
class OpenLot:
    """A lot still held at the terminal date, marked at its terminal value."""

    acquired: date
    cost_basis: Decimal
    terminal_value: Decimal


@dataclass(frozen=True, slots=True)
class Distribution:
    day: date
    amount: Decimal
    qualified: bool


@dataclass(frozen=True, slots=True)
class CashInterest:
    day: date
    amount: Decimal


@dataclass(frozen=True, slots=True)
class TaxLedger:
    realised: tuple[RealisedLot, ...] = ()
    open_lots: tuple[OpenLot, ...] = ()
    distributions: tuple[Distribution, ...] = ()
    cash_interest: tuple[CashInterest, ...] = ()
    status: EvidenceStatus = EvidenceStatus.KNOWN


@dataclass(frozen=True, slots=True)
class TaxSchedule:
    name: str
    short_term_gain_rate: Decimal
    long_term_gain_rate: Decimal
    qualified_dividend_rate: Decimal
    ordinary_distribution_rate: Decimal
    cash_interest_rate: Decimal


FLAT_23_8 = TaxSchedule(
    name="FLAT_23_8",
    short_term_gain_rate=Decimal("0.238"),
    long_term_gain_rate=Decimal("0.238"),
    qualified_dividend_rate=Decimal("0.238"),
    ordinary_distribution_rate=Decimal("0.238"),
    cash_interest_rate=Decimal("0.238"),
)
ST37_LT23_8 = TaxSchedule(
    name="ST37_LT23_8",
    short_term_gain_rate=Decimal("0.37"),
    long_term_gain_rate=Decimal("0.238"),
    qualified_dividend_rate=Decimal("0.238"),
    ordinary_distribution_rate=Decimal("0.37"),
    cash_interest_rate=Decimal("0.37"),
)
TAX_SCHEDULES = (FLAT_23_8, ST37_LT23_8)


def _anniversary(day: date) -> date:
    try:
        return day.replace(year=day.year + 1)
    except ValueError:  # 29 February
        return date(day.year + 1, 2, 28)


def is_long_term(acquired: date, disposed: date) -> bool:
    """Long-term only when disposed after the first anniversary of acquisition."""
    if disposed < acquired:
        raise ValueError("A lot cannot be disposed before it is acquired.")
    return disposed > _anniversary(acquired)


@dataclass(frozen=True, slots=True)
class TaxYear:
    year: int
    # Taxable gains after same-character netting, cross netting and carryforwards.
    short_term_taxable: Decimal
    long_term_taxable: Decimal
    qualified_distributions: Decimal
    ordinary_distributions: Decimal
    cash_interest: Decimal
    tax: Decimal
    # Losses carried out of this year, by character (never negative).
    short_term_carryforward: Decimal
    long_term_carryforward: Decimal
    paid_on: date


@dataclass(frozen=True, slots=True)
class TaxSimulation:
    schedule: str
    years: tuple[TaxYear, ...]
    liquidation_value: Decimal
    liquidation_cost: Decimal
    total_tax: Decimal
    notice: str = TAX_STRESS_NOTICE

    @property
    def unused_loss_carryforward(self) -> Decimal:
        last = self.years[-1] if self.years else None
        if last is None:
            return ZERO
        return last.short_term_carryforward + last.long_term_carryforward

    def payments(self) -> tuple[tuple[date, Decimal], ...]:
        return tuple((item.paid_on, item.tax) for item in self.years if item.tax)

    def tax_paid_on(self, day: date) -> Decimal:
        return sum((item.tax for item in self.years if item.paid_on == day), ZERO)


def _net_gains(
    short: Decimal, long: Decimal, short_carry: Decimal, long_carry: Decimal,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """(taxable ST, taxable LT, ST loss carried out, LT loss carried out).

    Carried losses keep their character and join the same-character net first;
    a net loss in one character then offsets a net gain in the other.
    """
    short -= short_carry
    long -= long_carry
    if short < 0 < long:
        long += short
        short = ZERO
        if long < 0:  # the short-term loss was larger: the remainder stays short-term
            short, long = long, ZERO
    elif long < 0 < short:
        short += long
        long = ZERO
        if short < 0:
            long, short = short, ZERO
    return max(short, ZERO), max(long, ZERO), max(-short, ZERO), max(-long, ZERO)


def simulate_taxes(
    ledger: TaxLedger,
    schedule: TaxSchedule,
    terminal_date: date,
    *,
    liquidation_cost_rate: Decimal = LIQUIDATION_COST_RATE,
) -> TaxSimulation:
    """Year-by-year stress tax with identical terminal liquidation of the open lots.

    Tax for each earlier calendar year is paid on 31 December; the terminal
    year's tax (including liquidation gains) is paid at the terminal date.
    """
    short: dict[int, Decimal] = defaultdict(lambda: ZERO)
    long: dict[int, Decimal] = defaultdict(lambda: ZERO)
    qualified: dict[int, Decimal] = defaultdict(lambda: ZERO)
    ordinary: dict[int, Decimal] = defaultdict(lambda: ZERO)
    interest: dict[int, Decimal] = defaultdict(lambda: ZERO)

    def gain(acquired: date, disposed: date, proceeds: Decimal, basis: Decimal) -> None:
        if disposed > terminal_date:
            raise ValueError("A lot is disposed after the terminal date.")
        bucket = long if is_long_term(acquired, disposed) else short
        bucket[disposed.year] += proceeds - basis

    for lot in ledger.realised:
        gain(lot.acquired, lot.disposed, lot.proceeds, lot.cost_basis)
    liquidation_value = sum((lot.terminal_value for lot in ledger.open_lots), ZERO)
    liquidation_cost = ZERO
    for open_lot in ledger.open_lots:
        cost = open_lot.terminal_value * liquidation_cost_rate
        liquidation_cost += cost
        gain(open_lot.acquired, terminal_date, open_lot.terminal_value - cost, open_lot.cost_basis)
    for item in ledger.distributions:
        if item.day > terminal_date:
            raise ValueError("A distribution is dated after the terminal date.")
        (qualified if item.qualified else ordinary)[item.day.year] += item.amount
    for paid in ledger.cash_interest:
        if paid.day > terminal_date:
            raise ValueError("Cash interest is dated after the terminal date.")
        interest[paid.day.year] += paid.amount

    active = set(short) | set(long) | set(qualified) | set(ordinary) | set(interest)
    first = min(active, default=terminal_date.year)
    years: list[TaxYear] = []
    short_carry = long_carry = ZERO
    for year in range(first, terminal_date.year + 1):
        st, lt, short_carry, long_carry = _net_gains(
            short[year], long[year], short_carry, long_carry,
        )
        tax = (
            st * schedule.short_term_gain_rate
            + lt * schedule.long_term_gain_rate
            + qualified[year] * schedule.qualified_dividend_rate
            + ordinary[year] * schedule.ordinary_distribution_rate
            + interest[year] * schedule.cash_interest_rate
        )
        years.append(TaxYear(
            year=year,
            short_term_taxable=st,
            long_term_taxable=lt,
            qualified_distributions=qualified[year],
            ordinary_distributions=ordinary[year],
            cash_interest=interest[year],
            tax=tax,
            short_term_carryforward=short_carry,
            long_term_carryforward=long_carry,
            paid_on=terminal_date if year == terminal_date.year else date(year, 12, 31),
        ))
    return TaxSimulation(
        schedule=schedule.name,
        years=tuple(years),
        liquidation_value=liquidation_value,
        liquidation_cost=liquidation_cost,
        total_tax=sum((item.tax for item in years), ZERO),
    )


# --------------------------------------------------------------------------- money-weighted


@dataclass(frozen=True, slots=True)
class MoneyWeightedReturn:
    status: IrrStatus
    rate: float | None
    reason: str | None = None
    # Every NPV root found in the bracket (one when DEFINED).
    roots: tuple[float, ...] = ()
    # Sign changes of the date-ordered net flows: a reported diagnostic only
    # (Descartes bounds the number of roots; it does not decide ambiguity).
    sign_changes: int = 0


def _npv(flows: Sequence[tuple[float, float]], rate: float) -> float:
    return math.fsum(amount * (1.0 + rate) ** (-years) for years, amount in flows)


def _bisect(flows: Sequence[tuple[float, float]], low: float, high: float) -> float:
    f_low = _npv(flows, low)
    for _ in range(IRR_MAX_BISECTIONS):
        middle = (low + high) / 2
        f_middle = _npv(flows, middle)
        if f_middle == 0 or high - low < IRR_TOLERANCE:
            return middle
        if (f_middle > 0) == (f_low > 0):
            low, f_low = middle, f_middle
        else:
            high = middle
    return (low + high) / 2


def money_weighted_return(flows: Sequence[tuple[date, Decimal]]) -> MoneyWeightedReturn:
    """Annual IRR (Actual/365) of the account holder's flows; AMBIGUOUS unless unique.

    Flows are from the account holder's side: money in is negative, money out
    (withdrawals, terminal value) positive. Same-date flows are summed first.
    NPV is evaluated on the frozen grid ``IRR_GRID`` over -99 % .. +1,000 %; a
    grid point with NPV exactly 0 or a sign change between neighbouring points
    is a root, refined by bisection to ``IRR_TOLERANCE``. Exactly one root is
    the MWR; none is AMBIGUOUS (NO_ROOT_IN_BRACKET); several are AMBIGUOUS
    (MULTIPLE_ROOTS, all listed). Two roots inside one grid interval, or a root
    that touches zero without crossing, are not resolved by the grid.
    """
    by_day: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for day, amount in flows:
        by_day[day] += amount
    ordered = [(day, by_day[day]) for day in sorted(by_day) if by_day[day] != 0]
    changes = sum(
        1 for (_, before), (_, after) in zip(ordered, ordered[1:], strict=False)
        if (before > 0) != (after > 0)
    )
    if not ordered:
        return MoneyWeightedReturn(
            IrrStatus.AMBIGUOUS, None, "NO_ROOT_IN_BRACKET", sign_changes=changes,
        )
    start = ordered[0][0]
    timed = [((day - start).days / DAYS_PER_YEAR, float(amount)) for day, amount in ordered]
    values = [_npv(timed, rate) for rate in IRR_GRID]
    roots: list[float] = []
    for index, (rate, value) in enumerate(zip(IRR_GRID, values, strict=True)):
        if value == 0:
            roots.append(rate)
        elif index + 1 < len(IRR_GRID):
            following = values[index + 1]
            if following != 0 and (value > 0) != (following > 0):
                roots.append(_bisect(timed, rate, IRR_GRID[index + 1]))
    if len(roots) == 1:
        return MoneyWeightedReturn(
            IrrStatus.DEFINED, roots[0], roots=(roots[0],), sign_changes=changes,
        )
    reason = "MULTIPLE_ROOTS" if roots else "NO_ROOT_IN_BRACKET"
    return MoneyWeightedReturn(
        IrrStatus.AMBIGUOUS, None, reason, roots=tuple(roots), sign_changes=changes,
    )


# --------------------------------------------------------------------------- bootstrap bounds


@dataclass(frozen=True, slots=True)
class BoundResult:
    metric: str
    block_length: int
    observed: float | None
    resampled_upper_quantile: float | None
    lower_bound: float | None

    @property
    def passed(self) -> bool:
        return self.lower_bound is not None and self.lower_bound > 0


LOG_GROWTH = "LOG_GROWTH"
SHARPE_DIFFERENCE = "SHARPE_DIFFERENCE"


def _block_sums(values: Sequence[float], plan: es.BootstrapPlan) -> list[float]:
    """Sum of each resample of ``values`` (same indices as ``es.resample_indices``)."""
    n = len(values)
    if n != plan.observations:
        raise ValueError("Bootstrap plan does not match the series length.")
    length, last = plan.block_length, plan.last_block_length
    full = [math.fsum(values[(s + j) % n] for j in range(length)) for s in range(n)]
    tail = full if last == length else [
        math.fsum(values[(s + j) % n] for j in range(last)) for s in range(n)
    ]
    return [
        math.fsum([*(full[s] for s in starts[:-1]), tail[starts[-1]]])
        for starts in plan.block_starts
    ]


def _basic_bound(
    metric: str, block_length: int, observed: float, resampled: Sequence[float],
) -> BoundResult:
    upper = es.nearest_rank_quantile(resampled, BOUND_LEVEL)
    return BoundResult(metric, block_length, observed, upper, 2 * observed - upper)


def log_growth_lower_bounds(
    differences: Sequence[float],
    *,
    block_lengths: tuple[int, ...] = es.BLOCK_LENGTHS,
    resamples: int = es.BOOTSTRAP_RESAMPLES,
    seed: int = es.BOOTSTRAP_SEED,
) -> tuple[BoundResult, ...]:
    """119/120 basic lower bounds of 252 x mean daily log-growth difference."""
    n = len(differences)
    observed = es.annualised_statistic(differences)
    bounds = []
    for length in block_lengths:
        plan = es.circular_block_plan(n, length, resamples=resamples, seed=seed)
        statistics = [
            es.TRADING_SESSIONS_PER_YEAR * total / n for total in _block_sums(differences, plan)
        ]
        bounds.append(_basic_bound(LOG_GROWTH, length, observed, statistics))
    return tuple(bounds)


def _sharpe_from_sums(total: float, squares: float, n: int) -> float | None:
    if n < 2:
        return None
    mean = total / n
    variance = (squares - total * total / n) / (n - 1)
    # Zero variance (allowing for rounding in the sums) leaves the ratio undefined.
    if variance <= 1e-12 * squares / n:
        return None
    return math.sqrt(es.TRADING_SESSIONS_PER_YEAR) * mean / math.sqrt(variance)


def sharpe_ratio(excess: Sequence[float]) -> float | None:
    """sqrt(252) x mean / sample sd (ddof = 1) of daily cash-excess returns."""
    return _sharpe_from_sums(math.fsum(excess), math.fsum(x * x for x in excess), len(excess))


def sharpe_difference_lower_bounds(
    strategy_excess: Sequence[float],
    comparator_excess: Sequence[float],
    *,
    block_lengths: tuple[int, ...] = es.BLOCK_LENGTHS,
    resamples: int = es.BOOTSTRAP_RESAMPLES,
    seed: int = es.BOOTSTRAP_SEED,
) -> tuple[BoundResult, ...]:
    """119/120 basic lower bounds of the paired cash-excess Sharpe difference.

    Both sides are resampled with the same block starts. If the observed or any
    resampled Sharpe ratio is undefined, the bound is undefined (never passes).
    """
    n = len(strategy_excess)
    if len(comparator_excess) != n:
        raise ValueError("Paired series must have the same length.")
    s_ratio, q_ratio = sharpe_ratio(strategy_excess), sharpe_ratio(comparator_excess)
    observed = None if s_ratio is None or q_ratio is None else s_ratio - q_ratio
    s_squares = [x * x for x in strategy_excess]
    q_squares = [x * x for x in comparator_excess]
    bounds = []
    for length in block_lengths:
        if observed is None:
            bounds.append(BoundResult(SHARPE_DIFFERENCE, length, None, None, None))
            continue
        plan = es.circular_block_plan(n, length, resamples=resamples, seed=seed)
        columns = zip(
            _block_sums(strategy_excess, plan), _block_sums(s_squares, plan),
            _block_sums(comparator_excess, plan), _block_sums(q_squares, plan),
            strict=True,
        )
        statistics: list[float] = []
        for s_total, s_square, q_total, q_square in columns:
            s_value = _sharpe_from_sums(s_total, s_square, n)
            q_value = _sharpe_from_sums(q_total, q_square, n)
            if s_value is None or q_value is None:
                break
            statistics.append(s_value - q_value)
        if len(statistics) != plan.resamples:
            bounds.append(BoundResult(SHARPE_DIFFERENCE, length, observed, None, None))
            continue
        bounds.append(_basic_bound(SHARPE_DIFFERENCE, length, observed, statistics))
    return tuple(bounds)


def max_drawdown(values: Sequence[Decimal]) -> Decimal:
    """Largest peak-to-trough decline as a positive fraction of the peak."""
    peak, worst = ZERO, ZERO
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            worst = max(worst, (peak - value) / peak)
    return worst


# --------------------------------------------------------------------------- evidence


@dataclass(frozen=True, slots=True)
class ExternalFlow:
    """Same-flow deposit (+) into or withdrawal (-) from both portfolios at the close."""

    day: date
    amount: Decimal


@dataclass(frozen=True, slots=True)
class RunningCost:
    """Measured attributable hosting, token or data cost, paid by the account holder."""

    day: date
    amount: Decimal


@dataclass(frozen=True, slots=True)
class PortfolioEvidence:
    # Close wealth per calendar session, net of trading and funding costs.
    wealth: Mapping[date, Decimal | None]
    tax_ledger: TaxLedger
    # Reported totals already inside ``wealth`` (never deducted twice); None = UNKNOWN.
    trading_costs: Decimal | None
    funding_costs: Decimal | None


@dataclass(frozen=True, slots=True)
class TerminalEvidence:
    registration_hash: str
    calendar: tuple[date, ...]
    strategy: PortfolioEvidence
    # Same-flow total-return QQQ comparator on the same calendar and flows.
    comparator: PortfolioEvidence
    external_flows: tuple[ExternalFlow, ...]
    # Cash-proxy factor per session after the first (P-01), for the cash-excess Sharpe.
    cash_factors: Mapping[date, Decimal | None]
    running_costs: tuple[RunningCost, ...]
    running_cost_status: EvidenceStatus
    # Confirmed executions (T10); None until supplied, which reads UNKNOWN.
    executions_confirmed: bool | None


@dataclass(frozen=True, slots=True)
class ScheduleOutcome:
    schedule: str
    strategy_tax: TaxSimulation
    comparator_tax: TaxSimulation
    strategy_after_tax_terminal: Decimal
    comparator_after_tax_terminal: Decimal
    strategy_mwr: MoneyWeightedReturn
    comparator_mwr: MoneyWeightedReturn
    # Strategy minus QQQ annual MWR (0.01 = 1 pp); None when either is AMBIGUOUS.
    mwr_gap: float | None
    notice: str = TAX_STRESS_NOTICE


@dataclass(frozen=True, slots=True)
class CapitalEligibilityResult:
    candidate_id: str
    family: CandidateFamily
    route: Route
    alpha_slot: int
    wave_id: str
    terminal_date: date
    registration_hash: str
    status: Decision
    reasons: tuple[str, ...]
    label: str
    alpha: Fraction
    bound_level: Fraction
    earned_share: Decimal
    share_ceiling: Decimal
    log_growth_bounds: tuple[BoundResult, ...] = ()
    sharpe_bounds: tuple[BoundResult, ...] = ()
    strategy_drawdown: Decimal | None = None
    comparator_drawdown: Decimal | None = None
    # Same-flow terminal wealth, before liquidation and tax (reported separately).
    strategy_terminal_wealth: Decimal | None = None
    comparator_terminal_wealth: Decimal | None = None
    schedules: tuple[ScheduleOutcome, ...] = ()
    trading_costs: Decimal | None = None
    funding_costs: Decimal | None = None
    running_costs: Decimal | None = None
    notices: tuple[str, ...] = (CAPITAL_APPROVAL_NOTICE, TAX_STRESS_NOTICE)


# --------------------------------------------------------------------------- alpha budget


@dataclass(frozen=True, slots=True)
class AlphaBudget:
    """One wave's six slots. Immutable: ``register`` and decisions return a new budget."""

    wave_id: str
    registrations: tuple[CandidateRegistration, ...] = ()
    decisions: tuple[CapitalEligibilityResult, ...] = ()

    @property
    def per_test_alpha(self) -> Fraction:
        """Always 0.05/6, however many slots are used: unused slots never recycle."""
        return TEST_ALPHA

    @property
    def consumed_slots(self) -> tuple[int, ...]:
        return tuple(sorted(result.alpha_slot for result in self.decisions))

    def registration(self, candidate_id: str) -> CandidateRegistration:
        for item in self.registrations:
            if item.candidate_id == candidate_id:
                return item
        raise CapitalEligibilityError(f"Candidate {candidate_id} is not registered.")

    def decision(self, candidate_id: str) -> CapitalEligibilityResult | None:
        return next(
            (item for item in self.decisions if item.candidate_id == candidate_id), None,
        )

    def register(self, registration: CandidateRegistration) -> AlphaBudget:
        if any(item.candidate_id == registration.candidate_id for item in self.registrations):
            raise CapitalEligibilityError(
                f"Candidate {registration.candidate_id} already holds a registration in "
                "this wave: one test per candidate, never both routes.",
            )
        if any(item.alpha_slot == registration.alpha_slot for item in self.registrations):
            raise SlotUnavailableError(
                f"Alpha slot {registration.alpha_slot} is already used in this wave; "
                "slots are never reused or recycled.",
            )
        same_family = sum(1 for item in self.registrations if item.family == registration.family)
        if same_family >= CANDIDATES_PER_FAMILY:
            raise SlotUnavailableError(
                f"The wave budgets {CANDIDATES_PER_FAMILY} {registration.family} candidates.",
            )
        return AlphaBudget(
            wave_id=self.wave_id,
            registrations=(*self.registrations, registration),
            decisions=self.decisions,
        )


def register_share_increase(
    new_budget: AlphaBudget,
    registration: CandidateRegistration,
    prior: CapitalEligibilityResult,
) -> AlphaBudget:
    """A RISK-route pass may grow only through a fresh RETURN registration.

    Needs a different wave (new alpha budget) and an evidence window that starts
    after the prior terminal read (future untouched evidence).
    """
    if prior.route is not Route.RISK or prior.status is not Decision.PASS:
        raise CapitalEligibilityError("Only a RISK-route pass needs a share-increase test.")
    if registration.route is not Route.RETURN:
        raise RouteMismatchError("A share increase needs a RETURN-route registration.")
    if new_budget.wave_id == prior.wave_id:
        raise SlotUnavailableError("A share increase needs a new alpha budget (a new wave).")
    if registration.evidence_start <= prior.terminal_date:
        raise ReadRefusedError(
            "A share increase needs evidence that starts after the prior terminal read.",
        )
    return new_budget.register(registration)


# --------------------------------------------------------------------------- evaluation


@dataclass(frozen=True, slots=True)
class CapitalEvaluation:
    result: CapitalEligibilityResult
    budget: AlphaBudget


def _usable(value: Decimal | None) -> bool:
    return value is not None and value.is_finite() and value > 0


def _unknown_reasons(evidence: TerminalEvidence) -> list[str]:
    reasons: list[str] = []
    if evidence.executions_confirmed is not True:
        reasons.append("EXECUTIONS_NOT_CONFIRMED")
    if evidence.running_cost_status is not EvidenceStatus.KNOWN:
        reasons.append(f"RUNNING_COST_{evidence.running_cost_status}")
    if len(evidence.calendar) < MINIMUM_SESSIONS:
        reasons.append("INSUFFICIENT_SESSIONS")
    for side, portfolio in (("STRATEGY", evidence.strategy), ("QQQ", evidence.comparator)):
        if portfolio.trading_costs is None:
            reasons.append(f"{side}_TRADING_COST_UNKNOWN")
        if portfolio.funding_costs is None:
            reasons.append(f"{side}_FUNDING_COST_UNKNOWN")
        if portfolio.tax_ledger.status is not EvidenceStatus.KNOWN:
            reasons.append(f"{side}_TAX_RECORDS_{portfolio.tax_ledger.status}")
        if not all(_usable(portfolio.wealth.get(day)) for day in evidence.calendar):
            reasons.append(f"{side}_WEALTH_MARK_MISSING")
    factors = [evidence.cash_factors.get(day) for day in evidence.calendar[1:]]
    if not all(_usable(value) for value in factors):
        reasons.append("CASH_FACTOR_MISSING")
    return reasons


def _validate_evidence(evidence: TerminalEvidence) -> None:
    calendar = evidence.calendar
    if any(later <= earlier for earlier, later in zip(calendar, calendar[1:], strict=False)):
        raise ValueError("Calendar must be strictly increasing.")
    sessions = set(calendar)
    if any(flow.day not in sessions for flow in evidence.external_flows):
        raise ValueError("Every external flow must fall on a calendar session.")
    if any(cost.day not in sessions or cost.day == calendar[0] for cost in evidence.running_costs):
        raise ValueError("Running costs must fall on a calendar session after the first.")
    if any(cost.amount < 0 for cost in evidence.running_costs):
        raise ValueError("Running costs cannot be negative.")
    for portfolio in (evidence.strategy, evidence.comparator):
        ledger = portfolio.tax_ledger
        dated = [
            *(lot.disposed for lot in ledger.realised),
            *(item.day for item in ledger.distributions),
            *(item.day for item in ledger.cash_interest),
        ]
        if any(day < calendar[0] or day > calendar[-1] for day in dated):
            raise ValueError("Tax events must fall inside the evidence window.")


def _growth_factors(
    calendar: Sequence[date],
    wealth: Mapping[date, Decimal | None],
    flows: Mapping[date, Decimal],
    costs: Mapping[date, Decimal],
) -> list[Decimal]:
    factors: list[Decimal] = []
    for previous, current in zip(calendar, calendar[1:], strict=False):
        before, after = wealth[previous], wealth[current]
        assert before is not None and after is not None  # checked by _unknown_reasons
        factors.append((after - flows.get(current, ZERO) - costs.get(current, ZERO)) / before)
    return factors


def _index(calendar: Sequence[date], factors: Sequence[Decimal]) -> dict[date, Decimal | None]:
    level = ONE
    curve: dict[date, Decimal | None] = {calendar[0]: level}
    for day, factor in zip(calendar[1:], factors, strict=True):
        level *= factor
        curve[day] = level
    return curve


def _investor_flows(
    evidence: TerminalEvidence,
    terminal_wealth: Decimal,
    taxes: TaxSimulation,
    running_costs: Sequence[RunningCost],
) -> tuple[list[tuple[date, Decimal]], Decimal]:
    terminal = evidence.calendar[-1]
    after_tax = terminal_wealth - taxes.liquidation_cost - taxes.tax_paid_on(terminal)
    flows = [(flow.day, -flow.amount) for flow in evidence.external_flows]
    flows += [(cost.day, -cost.amount) for cost in running_costs]
    flows += [(day, -tax) for day, tax in taxes.payments() if day != terminal]
    flows.append((terminal, after_tax))
    return flows, after_tax


def _schedule_outcome(
    evidence: TerminalEvidence, schedule: TaxSchedule, terminal: date,
) -> ScheduleOutcome:
    strategy_wealth = evidence.strategy.wealth[terminal]
    comparator_wealth = evidence.comparator.wealth[terminal]
    assert strategy_wealth is not None and comparator_wealth is not None
    strategy_tax = simulate_taxes(evidence.strategy.tax_ledger, schedule, terminal)
    comparator_tax = simulate_taxes(evidence.comparator.tax_ledger, schedule, terminal)
    for wealth, taxes in ((strategy_wealth, strategy_tax), (comparator_wealth, comparator_tax)):
        if taxes.liquidation_value > wealth:
            raise ValueError("Open lots are worth more than the terminal wealth.")
    strategy_flows, strategy_after = _investor_flows(
        evidence, strategy_wealth, strategy_tax, evidence.running_costs,
    )
    comparator_flows, comparator_after = _investor_flows(
        evidence, comparator_wealth, comparator_tax, (),
    )
    strategy_mwr = money_weighted_return(strategy_flows)
    comparator_mwr = money_weighted_return(comparator_flows)
    gap = (
        strategy_mwr.rate - comparator_mwr.rate
        if strategy_mwr.rate is not None and comparator_mwr.rate is not None
        else None
    )
    return ScheduleOutcome(
        schedule=schedule.name,
        strategy_tax=strategy_tax,
        comparator_tax=comparator_tax,
        strategy_after_tax_terminal=strategy_after,
        comparator_after_tax_terminal=comparator_after,
        strategy_mwr=strategy_mwr,
        comparator_mwr=comparator_mwr,
        mwr_gap=gap,
    )


def _mwr_reasons(outcomes: Sequence[ScheduleOutcome], floor: float) -> list[str]:
    reasons: list[str] = []
    for outcome in outcomes:
        for side, mwr in (("STRATEGY", outcome.strategy_mwr), ("QQQ", outcome.comparator_mwr)):
            if mwr.status is IrrStatus.AMBIGUOUS:
                reasons.append(f"{MWR_AMBIGUOUS_PREFIX}{outcome.schedule}_{side}")
        if outcome.mwr_gap is not None and outcome.mwr_gap < floor:
            reasons.append(f"MWR_GAP_BELOW_FLOOR_{outcome.schedule}")
    return reasons


def _bound_reasons(bounds: Sequence[BoundResult]) -> list[str]:
    reasons: list[str] = []
    for bound in bounds:
        if bound.lower_bound is None:
            reasons.append(f"{bound.metric}_BOUND_UNDEFINED_{bound.block_length}")
        elif not bound.passed:
            reasons.append(f"{bound.metric}_BOUND_NOT_POSITIVE_{bound.block_length}")
    return reasons


MWR_AMBIGUOUS_PREFIX = "MWR_AMBIGUOUS_"


def decision_from_reasons(reasons: Sequence[str]) -> Decision:
    """PASS with no reasons; FAIL if any gate failed outright; otherwise INCOMPLETE.

    An AMBIGUOUS money-weighted return alone is INCOMPLETE, not a strategy
    failure; it still earns zero share and consumes the slot.
    """
    if any(not reason.startswith(MWR_AMBIGUOUS_PREFIX) for reason in reasons):
        return Decision.FAIL
    return Decision.INCOMPLETE if reasons else Decision.PASS


def _label(route: Route, status: Decision) -> str:
    if status is Decision.PASS:
        if route is Route.RISK:
            return "lower-risk qualification (not 'beats QQQ')"
        return "QQQ-relative capital test passed"
    if status is Decision.FAIL:
        return "capital test failed; zero allocation; QQQ remains the default"
    return "capital test incomplete; zero allocation; QQQ remains the default"


def earned_share(
    route: Route, status: Decision, other_allocations: Decimal = ZERO,
) -> tuple[Decimal, Decimal]:
    """(initial share earned, ceiling) for one decision, inside the aggregate cap."""
    if status is not Decision.PASS:
        return ZERO, ZERO
    room = max(AGGREGATE_SHARE_CAP - other_allocations, ZERO)
    ceiling = STRATEGY_SHARE_CAP if route is Route.RETURN else INITIAL_SHARE_CAP
    return min(INITIAL_SHARE_CAP, ceiling, room), ceiling


def evaluate_candidate(
    budget: AlphaBudget,
    candidate_id: str,
    evidence: TerminalEvidence,
    *,
    route: Route,
    other_allocations: Decimal = ZERO,
) -> CapitalEvaluation:
    """The candidate's single N-06 decision at its registered terminal read.

    ``route`` must be the registered route; ``other_allocations`` is the share
    already held by other strategies (for the aggregate 25 % cap). Returns the
    result and the budget with the slot consumed (PASS, FAIL or INCOMPLETE).
    """
    registration = budget.registration(candidate_id)
    if route is not registration.route:
        raise RouteMismatchError(
            f"{candidate_id} is registered on the {registration.route} route; "
            f"evaluation under {route} is refused (ROUTE_MISMATCH).",
        )
    if budget.decision(candidate_id) is not None:
        raise SlotUnavailableError(
            f"{candidate_id} already had its one decision; slot "
            f"{registration.alpha_slot} stays consumed.",
        )
    if evidence.registration_hash != registration.registration_hash:
        raise ReadRefusedError("Evidence is for a different registration.")
    if (
        not evidence.calendar
        or evidence.calendar[0] != registration.evidence_start
        or evidence.calendar[-1] != registration.terminal_date
    ):
        raise ReadRefusedError(
            "Only the registered evidence window, ending at the registered terminal "
            "date, can be judged.",
        )
    _validate_evidence(evidence)

    notices: tuple[str, ...] = (CAPITAL_APPROVAL_NOTICE, TAX_STRESS_NOTICE)
    if registration.route is Route.RISK:
        notices += (RISK_ROUTE_NOTICE,)
    incomplete = CapitalEligibilityResult(
        candidate_id=candidate_id,
        family=registration.family,
        route=registration.route,
        alpha_slot=registration.alpha_slot,
        wave_id=budget.wave_id,
        terminal_date=registration.terminal_date,
        registration_hash=registration.registration_hash,
        status=Decision.INCOMPLETE,
        reasons=(),
        label=_label(registration.route, Decision.INCOMPLETE),
        alpha=TEST_ALPHA,
        bound_level=BOUND_LEVEL,
        earned_share=ZERO,
        share_ceiling=ZERO,
        trading_costs=evidence.strategy.trading_costs,
        funding_costs=evidence.strategy.funding_costs,
        notices=notices,
    )

    unknown = _unknown_reasons(evidence)
    if unknown:
        result = replace(incomplete, reasons=tuple(unknown))
        return CapitalEvaluation(result, _consume(budget, result))

    calendar = evidence.calendar
    first, terminal = calendar[0], calendar[-1]
    flows: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for flow in evidence.external_flows:
        flows[flow.day] += flow.amount
    if not (
        evidence.strategy.wealth[first] == evidence.comparator.wealth[first] == flows[first]
    ):
        raise ValueError("Same-flow: both portfolios must start at the first-session deposit.")
    costs: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for cost in evidence.running_costs:
        costs[cost.day] += cost.amount

    strategy_factors = _growth_factors(calendar, evidence.strategy.wealth, flows, costs)
    comparator_factors = _growth_factors(calendar, evidence.comparator.wealth, flows, {})
    if any(factor <= 0 for factor in (*strategy_factors, *comparator_factors)):
        result = replace(incomplete, reasons=("NON_POSITIVE_GROWTH_FACTOR",))
        return CapitalEvaluation(result, _consume(budget, result))
    strategy_index = _index(calendar, strategy_factors)
    comparator_index = _index(calendar, comparator_factors)
    strategy_drawdown = max_drawdown(_known(strategy_index.values()))
    comparator_drawdown = max_drawdown(_known(comparator_index.values()))
    outcomes = tuple(
        _schedule_outcome(evidence, schedule, terminal) for schedule in TAX_SCHEDULES
    )

    reasons: list[str] = []
    log_bounds: tuple[BoundResult, ...] = ()
    sharpe_bounds: tuple[BoundResult, ...] = ()
    if registration.route is Route.RETURN:
        paired = es.paired_log_growth_differences(calendar, strategy_index, comparator_index)
        log_bounds = log_growth_lower_bounds(paired.differences)
        reasons += _mwr_reasons(outcomes, RETURN_ROUTE_MWR_FLOOR)
        reasons += _bound_reasons(log_bounds)
    else:
        cash = _known(evidence.cash_factors.get(day) for day in calendar[1:])
        sharpe_bounds = sharpe_difference_lower_bounds(
            [float(g - c) for g, c in zip(strategy_factors, cash, strict=True)],
            [float(g - c) for g, c in zip(comparator_factors, cash, strict=True)],
        )
        if strategy_drawdown > RISK_ROUTE_DRAWDOWN_RATIO * comparator_drawdown:
            reasons.append("DRAWDOWN_ABOVE_0_6_QQQ")
        reasons += _bound_reasons(sharpe_bounds)
        reasons += _mwr_reasons(outcomes, RISK_ROUTE_MWR_FLOOR)

    status = decision_from_reasons(reasons)
    share, ceiling = earned_share(registration.route, status, other_allocations)
    if status is Decision.PASS and share == 0:
        reasons.append("AGGREGATE_CAP_REACHED")
    result = replace(
        incomplete,
        status=status,
        reasons=tuple(reasons),
        label=_label(registration.route, status),
        earned_share=share,
        share_ceiling=ceiling,
        log_growth_bounds=log_bounds,
        sharpe_bounds=sharpe_bounds,
        strategy_drawdown=strategy_drawdown,
        comparator_drawdown=comparator_drawdown,
        strategy_terminal_wealth=evidence.strategy.wealth[terminal],
        comparator_terminal_wealth=evidence.comparator.wealth[terminal],
        schedules=outcomes,
        running_costs=sum((cost.amount for cost in evidence.running_costs), ZERO),
    )
    return CapitalEvaluation(result, _consume(budget, result))


def _known(values: Iterable[Decimal | None]) -> list[Decimal]:
    listed = list(values)
    known = [value for value in listed if value is not None]
    if len(known) != len(listed):
        raise ValueError("Missing value after the UNKNOWN check.")
    return known


def _consume(budget: AlphaBudget, result: CapitalEligibilityResult) -> AlphaBudget:
    return AlphaBudget(
        wave_id=budget.wave_id,
        registrations=budget.registrations,
        decisions=(*budget.decisions, result),
    )


# --------------------------------------------------------------------------- scorecard hook

CAPITAL_UNREGISTERED = "UNREGISTERED"
CAPITAL_UNKNOWN = "UNKNOWN"
# Every status the scorecard's capital-eligibility output can show (W-01d extends
# its vocabulary with these when it wires this hook in).
CAPITAL_ELIGIBILITY_STATUSES = (
    CAPITAL_UNREGISTERED,
    CAPITAL_UNKNOWN,
    Decision.PASS.value,
    Decision.FAIL.value,
    Decision.INCOMPLETE.value,
)


@dataclass(frozen=True, slots=True)
class CapitalEligibilitySummary:
    """One scorecard row: candidate, route, slot, status and earned share."""

    candidate_id: str | None
    route: Route | None
    alpha_slot: int | None
    status: str
    earned_share: Decimal
    terminal_date: date | None
    label: str

    def line(self) -> str:
        if self.candidate_id is None:
            return f"Capital eligibility (N-06): {self.label}."
        return (
            f"Capital eligibility (N-06): {self.candidate_id}, {self.route} route, "
            f"slot {self.alpha_slot}/{WAVE_SLOTS}: {self.status}, share "
            f"{self.earned_share * 100:.0f} % ({self.label})."
        )


def capital_eligibility_summary(
    budget: AlphaBudget | None,
) -> tuple[CapitalEligibilitySummary, ...]:
    """Rows for the scorecard's capital-eligibility output, in slot order.

    No registration reads UNREGISTERED; a registered candidate before its
    terminal read is UNKNOWN with its date (never a pass); decided candidates
    show PASS / FAIL / INCOMPLETE with the earned share. A PASS row still says
    owner approval is required.
    """
    if budget is None or not budget.registrations:
        return (CapitalEligibilitySummary(
            candidate_id=None, route=None, alpha_slot=None, status=CAPITAL_UNREGISTERED,
            earned_share=ZERO, terminal_date=None,
            label="no candidate registered; QQQ remains the default",
        ),)
    rows = []
    for registration in sorted(budget.registrations, key=lambda item: item.alpha_slot):
        decided = budget.decision(registration.candidate_id)
        if decided is None:
            status, share = CAPITAL_UNKNOWN, ZERO
            label = f"no decision before the terminal read {registration.terminal_date}"
        else:
            status, share = decided.status.value, decided.earned_share
            label = decided.label
            if decided.status is Decision.PASS:
                label += "; written owner approval still required"
        rows.append(CapitalEligibilitySummary(
            candidate_id=registration.candidate_id,
            route=registration.route,
            alpha_slot=registration.alpha_slot,
            status=status,
            earned_share=share,
            terminal_date=registration.terminal_date,
            label=label,
        ))
    return tuple(rows)
