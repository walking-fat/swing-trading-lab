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
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

AUTOPILOT_POLICY_VERSION = "paper-auto-promotion-v2"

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
