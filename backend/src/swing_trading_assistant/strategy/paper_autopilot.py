"""Deterministic Paper-only auto-promotion envelope (docs/18 T5; bar from docs/19 section 6).

Pure decision functions; the governor (strategy/promotion.py) supplies evidence
and owns locking, journaling and notifications. Nothing here grants Live
authority, and no rule lives in a prompt.

v2 (T14): a Challenger is promoted only on the docs/19 section 6 evidence bar:
average R >= +0.15 over >= 250 closed trades, >= incumbent + 0.10 R, profit
factor >= 1.0, drawdown no worse than the incumbent by > 2 pp, and it must beat
the standing challenger "hold the core ETF only" over the same window. A
historical replay additionally needs the section 6 gate on both clean
universes (etf, largecap); the in-loop replay runs on the Paper universe and
cannot produce that record, so replay evidence alone never promotes.

v3 (W-06, ledger N-03, M-04, M-05; "paper-auto-promotion-v3"): the Shadow
terminal assessment of one frozen generation (B0 + V1/V2/V3, read once under
N-01). The primary evidence is each program's self-financing core+satellite
wealth curve (strategy/core_satellite.py); the statistic, Holm family rule at
21 and 63 sessions, basic bounds and winner rule live in
strategy/evidence_stats.py. Paper eligibility additionally needs >= 250
closes, net PF >= 1, drawdown <= B0 + 2 pp and terminal primary wealth >= the
same-flow QQQ comparator. Missing data or unresolved outcomes block (terminal
INCOMPLETE). Average R is a diagnostic only. Safety, zero-open-position,
authority-identity and checkpoint gates stay with the governor
(strategy/promotion.py); rollback and hard-freeze below are unchanged. v2
constants and functions are kept for the running system and frozen programs.
Paper eligibility earns no live allocation (N-06 is the capital test).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from swing_trading_assistant.strategy import evidence_stats

AUTOPILOT_POLICY_VERSION = "paper-auto-promotion-v2"
# N-03 Shadow terminal assessment; v2 stays the running system's version until
# W-05 switches new generations to it.
AUTOPILOT_POLICY_VERSION_V3 = "paper-auto-promotion-v3"

# Promotion evidence bar (docs/19 section 6, "minimum improvement to call the
# sleeve real"). 250 trades is about 2 sigma at SD 1.2 R and 1 sigma at the
# SD 2.5-3.9 R observed for v2 exits; until then the verdict is UNDETERMINED.
PROMOTION_MINIMUM_TRADES = 250
PROMOTION_MINIMUM_AVERAGE_R = Decimal("0.15")
PROMOTION_MINIMUM_AVERAGE_R_IMPROVEMENT = Decimal("0.10")  # over the incumbent.
PROMOTION_MINIMUM_PROFIT_FACTOR = Decimal("1.0")
SHADOW_MINIMUM_TRADES = PROMOTION_MINIMUM_TRADES
SHADOW_MAXIMUM_DRAWDOWN_WORSENING = Decimal("0.02")  # 2 percentage points of equity.
MINIMUM_SESSIONS_BETWEEN_PROMOTIONS = 10
# Standing challenger: hold the core ETF only (owner decision 2026-09-28: QQQ).
CORE_SYMBOL = "QQQ"
# Historical replays are scored on the clean universes; a promotion needs the
# section 6 gate to pass on each of them.
CLEAN_UNIVERSES = ("etf", "largecap")
CLEAN_UNIVERSE_GATE_SCHEMA_VERSION = "clean-universe-gate-v1"
# Rollback (safety valve; tighter than the section 6 kill rules, kept as is).
ROLLBACK_MINIMUM_TRADES = 20
ROLLBACK_AVERAGE_R_MARGIN = Decimal("0.20")
ROLLBACK_EQUITY_DRAWDOWN = Decimal("0.08")
# Account-level hard freeze of new entries.
HARD_FREEZE_ACCOUNT_DRAWDOWN = Decimal("0.15")

HARD_FREEZE_REASON = "PAPER_ACCOUNT_DRAWDOWN_HARD_FREEZE"
# No complete account observation: the hard freeze cannot be ruled out, so a
# rollback or promotion (which resumes entries) waits. Exits are unaffected.
ACCOUNT_DRAWDOWN_UNKNOWN_REASON = "PAPER_ACCOUNT_DRAWDOWN_UNKNOWN"
ROLLBACK_AVERAGE_R_REASON = "PROMOTED_AVERAGE_R_BELOW_BASE"
ROLLBACK_EQUITY_REASON = "PROMOTED_EQUITY_DRAWDOWN_LIMIT_BREACHED"
PROMOTION_COOLDOWN_REASON = "PAPER_PROMOTION_COOLDOWN_ACTIVE"
CLEAN_UNIVERSE_GATE_MISSING_REASON = "CLEAN_UNIVERSE_GATE_EVIDENCE_MISSING"
CLEAN_UNIVERSE_GATE_FAILED_REASON = "CLEAN_UNIVERSE_GATE_FAILED"

# Weekly research runs in BOUNDED_RESEARCH_REPLAY mode before 30 Paper closes
# exist. v1 promoted on that evidence alone; v2 does not (it never reaches the
# bar above), so the codes are kept only to name the retired envelope.
REPLAY_ONLY_GAP = "BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE"
REPLAY_ONLY_MODE = "BOUNDED_RESEARCH_REPLAY"


def replay_qualified(status: str, reason_codes: Sequence[str]) -> bool:
    """Replay passed every gate: QUALIFIED with no reason codes.

    The v1 exception for BOUNDED_RESEARCH_REPLAY (INCOMPLETE solely because
    fewer than 30 Paper closes existed) is retired: replay evidence must also
    meet the section 6 bar, which that mode cannot.
    """
    return status == "QUALIFIED" and not tuple(reason_codes)


def maximum_drawdown_fraction(equity: Iterable[Decimal]) -> Decimal:
    """Peak-to-trough drawdown as a fraction of the running peak."""
    peak: Decimal | None = None
    worst = Decimal("0")
    for value in equity:
        if not value.is_finite() or value <= 0:
            raise ValueError("Equity values must be finite and positive.")
        peak = value if peak is None else max(peak, value)
        worst = max(worst, (peak - value) / peak)
    return worst


def core_only_return(start_close: Decimal, end_close: Decimal) -> Decimal:
    """Buy-and-hold return of the core ETF between two completed closes."""
    if not all(value.is_finite() and value > 0 for value in (start_close, end_close)):
        raise ValueError("Core closes must be finite and positive.")
    return (end_close - start_close) / start_close


@dataclass(frozen=True, slots=True)
class EvidenceBar:
    """Closed-trade evidence for one Challenger over one window."""

    trades: int
    average_r: Decimal | None
    base_average_r: Decimal | None
    profit_factor: Decimal | None
    # wins > 0 and losses == 0: the profit factor is unbounded, not missing.
    profit_factor_unbounded: bool = False


def evidence_bar_reasons(value: EvidenceBar, *, prefix: str) -> tuple[str, ...]:
    """Section 6 bar: >= 250 trades, avg R >= +0.15 and >= base + 0.10, PF >= 1.0.

    Codes are prefixed per evidence source (SHADOW_CHALLENGER, REPLAY_CHALLENGER)
    so callers can classify "not yet" (trades, unavailable metrics) apart from
    "failed" (a complete metric below the bar).
    """
    reasons: list[str] = []
    if value.trades < PROMOTION_MINIMUM_TRADES:
        reasons.append(f"{prefix}_TRADES_INSUFFICIENT")
    if value.average_r is None:
        reasons.append(f"{prefix}_AVERAGE_R_UNAVAILABLE")
    else:
        if value.average_r < PROMOTION_MINIMUM_AVERAGE_R:
            reasons.append(f"{prefix}_AVERAGE_R_BELOW_MINIMUM")
        if (
            value.base_average_r is not None
            and value.average_r < value.base_average_r + PROMOTION_MINIMUM_AVERAGE_R_IMPROVEMENT
        ):
            reasons.append(f"{prefix}_AVERAGE_R_IMPROVEMENT_INSUFFICIENT")
    if value.profit_factor is None:
        if not (value.profit_factor_unbounded and value.trades > 0):
            reasons.append(f"{prefix}_PROFIT_FACTOR_UNAVAILABLE")
    elif value.profit_factor < PROMOTION_MINIMUM_PROFIT_FACTOR:
        reasons.append(f"{prefix}_PROFIT_FACTOR_BELOW_MINIMUM")
    return tuple(reasons)


def core_only_reasons(
    challenger_return: Decimal | None, core_return: Decimal | None, *, prefix: str,
) -> tuple[str, ...]:
    """Standing challenger: the Challenger must not lose to holding the core ETF.

    Section 6 forward Win definition: total return >= the core ETF's over the
    same window. Missing evidence fails closed as "unavailable", never as a pass.

    Deprecated for paper-auto-promotion-v3 (ledger M-04: raw sleeve return
    versus 100 % QQQ confounds skill with exposure). v3 uses
    terminal_wealth_reasons on the self-financing core+satellite curve instead;
    this function stays for v2 callers only.
    """
    if challenger_return is None or core_return is None:
        return (f"{prefix}_CORE_ONLY_BENCHMARK_UNAVAILABLE",)
    if challenger_return < core_return:
        return (f"{prefix}_BELOW_CORE_ONLY",)
    return ()


def clean_universe_gate_reasons(record: Mapping[str, object] | None) -> tuple[str, ...]:
    """Section 6 historical gate must have passed on every clean universe.

    Record shape: {"schema_version": "clean-universe-gate-v1",
    "universes": {"etf": {"passed": true, ...}, "largecap": {...}}}. The loop
    has no producer for it today (the governor sees only Paper-universe bars),
    so a missing record blocks replay promotion deterministically.
    """
    if not isinstance(record, Mapping):
        return (CLEAN_UNIVERSE_GATE_MISSING_REASON,)
    universes = record.get("universes")
    if (
        record.get("schema_version") != CLEAN_UNIVERSE_GATE_SCHEMA_VERSION
        or not isinstance(universes, Mapping)
        or any(not isinstance(universes.get(name), Mapping) for name in CLEAN_UNIVERSES)
    ):
        return (CLEAN_UNIVERSE_GATE_MISSING_REASON,)
    if any(universes[name].get("passed") is not True for name in CLEAN_UNIVERSES):
        return (CLEAN_UNIVERSE_GATE_FAILED_REASON,)
    return ()


@dataclass(frozen=True, slots=True)
class ShadowComparison:
    challenger_trades: int
    challenger_average_r: Decimal | None
    base_average_r: Decimal | None
    challenger_drawdown: Decimal
    base_drawdown: Decimal
    challenger_profit_factor: Decimal | None = None
    challenger_profit_factor_unbounded: bool = False
    challenger_return: Decimal | None = None
    core_only_return: Decimal | None = None


def shadow_rejection_reasons(value: ShadowComparison) -> tuple[str, ...]:
    """Envelope for prospective Shadow: section 6 bar, DD <= base + 2pp, beats core only."""
    reasons = list(
        evidence_bar_reasons(
            EvidenceBar(
                trades=value.challenger_trades,
                average_r=value.challenger_average_r,
                base_average_r=value.base_average_r,
                profit_factor=value.challenger_profit_factor,
                profit_factor_unbounded=value.challenger_profit_factor_unbounded,
            ),
            prefix="SHADOW_CHALLENGER",
        )
    )
    if value.challenger_drawdown > value.base_drawdown + SHADOW_MAXIMUM_DRAWDOWN_WORSENING:
        reasons.append("SHADOW_CHALLENGER_DRAWDOWN_DEGRADED")
    reasons.extend(
        core_only_reasons(
            value.challenger_return, value.core_only_return, prefix="SHADOW_CHALLENGER",
        )
    )
    return tuple(reasons)


def replay_promotion_reasons(
    *,
    status: str,
    reason_codes: Sequence[str],
    challenger: Mapping[str, object],
    base: Mapping[str, object],
    clean_universe_gate: Mapping[str, object] | None,
) -> tuple[str, ...]:
    """Historical replay promotion bar over the all-periods cohort metrics.

    `challenger` and `base` are the persisted `all_periods` ReplayMetrics
    (trades, average_r, profit_factor, winning_trades, losing_trades).
    """
    if not replay_qualified(status, reason_codes):
        return ("REPLAY_NOT_QUALIFIED",)
    reasons = list(
        evidence_bar_reasons(
            EvidenceBar(
                trades=_int_metric(challenger, "trades"),
                average_r=_decimal_metric(challenger, "average_r"),
                base_average_r=_decimal_metric(base, "average_r"),
                profit_factor=_decimal_metric(challenger, "profit_factor"),
                profit_factor_unbounded=(
                    _int_metric(challenger, "winning_trades") > 0
                    and _int_metric(challenger, "losing_trades") == 0
                ),
            ),
            prefix="REPLAY_CHALLENGER",
        )
    )
    reasons.extend(clean_universe_gate_reasons(clean_universe_gate))
    return tuple(reasons)


def _int_metric(metrics: Mapping[str, object], key: str) -> int:
    value = metrics.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(f"Replay metric {key} must be a non-negative integer.")
    return value


def _decimal_metric(metrics: Mapping[str, object], key: str) -> Decimal | None:
    value = metrics.get(key)
    if value is None:
        return None
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError(f"Replay metric {key} must be finite.")
    return result


def promotion_cooldown_reasons(sessions_since_last_promotion: int | None) -> tuple[str, ...]:
    """One promotion at a time: at least 10 closed sessions between promotions."""
    if (
        sessions_since_last_promotion is not None
        and sessions_since_last_promotion < MINIMUM_SESSIONS_BETWEEN_PROMOTIONS
    ):
        return (PROMOTION_COOLDOWN_REASON,)
    return ()


def rollback_reasons(
    *,
    closed_trades: int,
    average_r: Decimal | None,
    base_average_r: Decimal | None,
    equity_drawdown_since_promotion: Decimal | None,
) -> tuple[str, ...]:
    reasons: list[str] = []
    if (
        closed_trades >= ROLLBACK_MINIMUM_TRADES
        and average_r is not None
        and base_average_r is not None
        and average_r < base_average_r - ROLLBACK_AVERAGE_R_MARGIN
    ):
        reasons.append(ROLLBACK_AVERAGE_R_REASON)
    if (
        equity_drawdown_since_promotion is not None
        and equity_drawdown_since_promotion > ROLLBACK_EQUITY_DRAWDOWN
    ):
        reasons.append(ROLLBACK_EQUITY_REASON)
    return tuple(reasons)


def hard_freeze_required(account_drawdown_from_peak: Decimal | None) -> bool:
    return (
        account_drawdown_from_peak is not None
        and account_drawdown_from_peak > HARD_FREEZE_ACCOUNT_DRAWDOWN
    )


# --- paper-auto-promotion-v3 (ledger N-03) ----------------------------------

SHADOW_V3_MINIMUM_CLOSES = 250
SHADOW_V3_MINIMUM_PROFIT_FACTOR = Decimal("1")
SHADOW_V3_MAXIMUM_DRAWDOWN_WORSENING = Decimal("0.02")  # 2 percentage points.

V3_ELIGIBLE = "ELIGIBLE"
V3_NOT_SELECTED = "NOT_SELECTED"
V3_REJECTED = "REJECTED"
V3_INCOMPLETE = "INCOMPLETE"

V3_PREFIX = "SHADOW_CHALLENGER"
V3_DATA_INCOMPLETE = f"{V3_PREFIX}_DATA_INCOMPLETE"
V3_UNRESOLVED_OUTCOMES = f"{V3_PREFIX}_UNRESOLVED_OUTCOMES"
V3_BASELINE_DATA_INCOMPLETE = "SHADOW_BASELINE_DATA_INCOMPLETE"
V3_BASELINE_UNRESOLVED_OUTCOMES = "SHADOW_BASELINE_UNRESOLVED_OUTCOMES"
V3_STATISTIC_UNAVAILABLE = f"{V3_PREFIX}_STATISTIC_UNAVAILABLE"
V3_HOLM_PRIMARY_FAILED = f"{V3_PREFIX}_HOLM_21_FAILED"
V3_HOLM_SENSITIVITY_FAILED = f"{V3_PREFIX}_HOLM_63_FAILED"
V3_TRADES_INSUFFICIENT = f"{V3_PREFIX}_TRADES_INSUFFICIENT"
V3_PROFIT_FACTOR_UNAVAILABLE = f"{V3_PREFIX}_PROFIT_FACTOR_UNAVAILABLE"
V3_PROFIT_FACTOR_BELOW_MINIMUM = f"{V3_PREFIX}_PROFIT_FACTOR_BELOW_MINIMUM"
V3_DRAWDOWN_UNAVAILABLE = f"{V3_PREFIX}_DRAWDOWN_UNAVAILABLE"
V3_DRAWDOWN_DEGRADED = f"{V3_PREFIX}_DRAWDOWN_DEGRADED"
V3_TERMINAL_WEALTH_UNAVAILABLE = f"{V3_PREFIX}_TERMINAL_WEALTH_UNAVAILABLE"
V3_TERMINAL_WEALTH_BELOW_QQQ = f"{V3_PREFIX}_TERMINAL_WEALTH_BELOW_QQQ"
V3_NOT_SELECTED_REASON = f"{V3_PREFIX}_NOT_SELECTED"

# Missing or unfinished evidence: terminal INCOMPLETE (N-01), never REJECTED.
V3_INCOMPLETE_REASONS = frozenset((
    V3_DATA_INCOMPLETE,
    V3_UNRESOLVED_OUTCOMES,
    V3_BASELINE_DATA_INCOMPLETE,
    V3_BASELINE_UNRESOLVED_OUTCOMES,
    V3_STATISTIC_UNAVAILABLE,
    V3_TRADES_INSUFFICIENT,
    V3_PROFIT_FACTOR_UNAVAILABLE,
    V3_DRAWDOWN_UNAVAILABLE,
    V3_TERMINAL_WEALTH_UNAVAILABLE,
))


@dataclass(frozen=True, slots=True)
class ShadowVariantEvidenceV3:
    """One variant program's terminal evidence (supplied by W-05)."""

    label: str  # "V1", "V2" or "V3"
    # Self-financing core+satellite wealth per calendar session (core_satellite).
    primary_curve: Mapping[date, Decimal | None]
    closed_trades: int
    profit_factor: Decimal | None
    profit_factor_unbounded: bool = False
    # Positive peak-to-trough magnitude of the primary curve (fraction).
    drawdown: Decimal | None = None
    data_complete: bool = False
    unresolved_outcomes: int = 0
    average_r: Decimal | None = None  # diagnostic only under v3


@dataclass(frozen=True, slots=True)
class ShadowAssessmentV3:
    """The generation's sole terminal read: B0, the QQQ comparator and V1/V2/V3."""

    calendar: tuple[date, ...]
    baseline_curve: Mapping[date, Decimal | None]
    baseline_drawdown: Decimal | None
    # Same-flow total-return QQQ comparator (core_satellite.qqq_comparator_curve).
    qqq_curve: Mapping[date, Decimal | None]
    variants: tuple[ShadowVariantEvidenceV3, ...]
    baseline_data_complete: bool = False
    baseline_unresolved_outcomes: int = 0
    baseline_average_r: Decimal | None = None  # diagnostic only


@dataclass(frozen=True, slots=True)
class ShadowDecisionV3:
    status: str  # ELIGIBLE (a winner exists), INCOMPLETE or REJECTED
    winner: str | None
    variant_status: Mapping[str, str]
    reasons: Mapping[str, tuple[str, ...]]
    family: evidence_stats.FamilyAssessment | None
    diagnostics: Mapping[str, Mapping[str, object]] = field(default_factory=dict)


FamilyAssessor = Callable[
    [
        Sequence[date],
        evidence_stats.WealthCurve,
        Sequence[tuple[str, evidence_stats.WealthCurve]],
    ],
    evidence_stats.FamilyAssessment,
]


def terminal_wealth_reasons(
    calendar: Sequence[date],
    primary_curve: Mapping[date, Decimal | None],
    qqq_curve: Mapping[date, Decimal | None],
) -> tuple[str, ...]:
    """N-03 (replaces core_only_reasons under v3): terminal primary wealth >= QQQ.

    Both curves are read at the last calendar session; a missing or unusable
    value fails closed as UNAVAILABLE.
    """
    if not calendar:
        return (V3_TERMINAL_WEALTH_UNAVAILABLE,)
    last = calendar[-1]
    primary, qqq = primary_curve.get(last), qqq_curve.get(last)
    if (
        primary is None or qqq is None
        or not (primary.is_finite() and qqq.is_finite())
        or primary <= 0 or qqq <= 0
    ):
        return (V3_TERMINAL_WEALTH_UNAVAILABLE,)
    if primary < qqq:
        return (V3_TERMINAL_WEALTH_BELOW_QQQ,)
    return ()


def _v3_eligibility_reasons(
    value: ShadowAssessmentV3, variant: ShadowVariantEvidenceV3,
) -> list[str]:
    reasons: list[str] = []
    if variant.closed_trades < SHADOW_V3_MINIMUM_CLOSES:
        reasons.append(V3_TRADES_INSUFFICIENT)
    if variant.profit_factor is None:
        if not (variant.profit_factor_unbounded and variant.closed_trades > 0):
            reasons.append(V3_PROFIT_FACTOR_UNAVAILABLE)
    elif variant.profit_factor < SHADOW_V3_MINIMUM_PROFIT_FACTOR:
        reasons.append(V3_PROFIT_FACTOR_BELOW_MINIMUM)
    if variant.drawdown is None or value.baseline_drawdown is None:
        reasons.append(V3_DRAWDOWN_UNAVAILABLE)
    elif variant.drawdown > value.baseline_drawdown + SHADOW_V3_MAXIMUM_DRAWDOWN_WORSENING:
        reasons.append(V3_DRAWDOWN_DEGRADED)
    reasons.extend(terminal_wealth_reasons(value.calendar, variant.primary_curve, value.qqq_curve))
    return reasons


def shadow_assessment_v3(
    value: ShadowAssessmentV3,
    *,
    family_assessor: FamilyAssessor = evidence_stats.assess_family,
) -> ShadowDecisionV3:
    """Apply the N-03 rule once to a complete generation and pick at most one winner.

    Holm needs every comparison, so incomplete evidence anywhere in the family
    (B0 or any variant: completeness flag, unresolved outcomes, missing curve
    marks) makes the statistic UNAVAILABLE for all three variants.
    """
    labels = tuple(variant.label for variant in value.variants)
    if labels != evidence_stats.VARIANT_ORDER:
        raise ValueError("v3 assesses exactly V1, V2 and V3 in that order (N-02 budget).")
    reasons: dict[str, list[str]] = {label: [] for label in labels}
    for variant in value.variants:
        if not value.baseline_data_complete:
            reasons[variant.label].append(V3_BASELINE_DATA_INCOMPLETE)
        if value.baseline_unresolved_outcomes:
            reasons[variant.label].append(V3_BASELINE_UNRESOLVED_OUTCOMES)
        if not variant.data_complete:
            reasons[variant.label].append(V3_DATA_INCOMPLETE)
        if variant.unresolved_outcomes:
            reasons[variant.label].append(V3_UNRESOLVED_OUTCOMES)

    family: evidence_stats.FamilyAssessment | None = None
    if not any(reasons.values()):
        family = family_assessor(
            value.calendar,
            value.baseline_curve,
            [(variant.label, variant.primary_curve) for variant in value.variants],
        )
    lower_bounds: dict[str, float] = {}
    if family is None or family.primary is None or family.sensitivity is None:
        for label in labels:
            reasons[label].append(V3_STATISTIC_UNAVAILABLE)
    else:
        for label in labels:
            if label not in family.primary.holm.rejected:
                reasons[label].append(V3_HOLM_PRIMARY_FAILED)
            if label not in family.sensitivity.holm.rejected:
                reasons[label].append(V3_HOLM_SENSITIVITY_FAILED)
        lower_bounds = {
            item.label: item.basic_lower_bound for item in family.sensitivity.comparisons
        }

    for variant in value.variants:
        reasons[variant.label].extend(_v3_eligibility_reasons(value, variant))

    winner = evidence_stats.select_winner(
        [label for label in labels if not reasons[label]], lower_bounds,
    )
    variant_status: dict[str, str] = {}
    for label in labels:
        if label == winner:
            variant_status[label] = V3_ELIGIBLE
        elif not reasons[label]:
            reasons[label].append(V3_NOT_SELECTED_REASON)
            variant_status[label] = V3_NOT_SELECTED
        elif V3_INCOMPLETE_REASONS.intersection(reasons[label]):
            variant_status[label] = V3_INCOMPLETE
        else:
            variant_status[label] = V3_REJECTED
    if winner is not None:
        status = V3_ELIGIBLE
    elif V3_INCOMPLETE in variant_status.values():
        status = V3_INCOMPLETE
    else:
        status = V3_REJECTED
    return ShadowDecisionV3(
        status=status,
        winner=winner,
        variant_status=variant_status,
        reasons={label: tuple(codes) for label, codes in reasons.items()},
        family=family,
        diagnostics=_v3_diagnostics(value, family),
    )


def shadow_rejection_reasons_v3(
    value: ShadowAssessmentV3,
    *,
    family_assessor: FamilyAssessor = evidence_stats.assess_family,
) -> Mapping[str, tuple[str, ...]]:
    """Reason codes per variant; only the winner (if any) has an empty tuple."""
    return shadow_assessment_v3(value, family_assessor=family_assessor).reasons


def _v3_diagnostics(
    value: ShadowAssessmentV3, family: evidence_stats.FamilyAssessment | None,
) -> dict[str, Mapping[str, object]]:
    """Average R and the unadjusted statistics: reported, never a v3 criterion."""
    diagnostics: dict[str, Mapping[str, object]] = {
        "B0": {"average_r": value.baseline_average_r, "drawdown": value.baseline_drawdown},
    }
    for variant in value.variants:
        entry: dict[str, object] = {
            "average_r": variant.average_r,
            "closed_trades": variant.closed_trades,
            "profit_factor": variant.profit_factor,
            "drawdown": variant.drawdown,
        }
        if family is not None:
            for name, block in (("primary", family.primary), ("sensitivity", family.sensitivity)):
                if block is None:
                    continue
                comparison = block.comparison(variant.label)
                entry[f"{name}_block_length"] = block.block_length
                entry[f"{name}_observed"] = comparison.observed
                entry[f"{name}_p_value"] = comparison.p_value
                entry[f"{name}_basic_lower_bound"] = comparison.basic_lower_bound
        diagnostics[variant.label] = entry
    return diagnostics
