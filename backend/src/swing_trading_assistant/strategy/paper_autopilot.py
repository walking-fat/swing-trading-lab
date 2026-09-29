"""Deterministic Paper-only auto-promotion envelope (docs/18 T5, owner decision 4).

Pure decision functions; the governor (strategy/promotion.py) supplies evidence
and owns locking, journaling and notifications. Nothing here grants Live
authority, and no rule lives in a prompt.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

AUTOPILOT_POLICY_VERSION = "paper-auto-promotion-v1"

# Promotion.
SHADOW_MINIMUM_TRADES = 12
SHADOW_MAXIMUM_DRAWDOWN_WORSENING = Decimal("0.02")  # 2 percentage points of equity.
MINIMUM_SESSIONS_BETWEEN_PROMOTIONS = 10
# Rollback.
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

# Weekly research runs in BOUNDED_RESEARCH_REPLAY mode before 30 Paper closes
# exist. Five-day diagnostic modes stay excluded from promotion authority.
REPLAY_ONLY_GAP = "BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE"
REPLAY_ONLY_MODE = "BOUNDED_RESEARCH_REPLAY"


def replay_qualified(status: str, reason_codes: Sequence[str]) -> bool:
    """Replay passed every gate.

    QUALIFIED, or INCOMPLETE solely because the weekly research trial ran in
    BOUNDED_RESEARCH_REPLAY mode before 30 Paper closes existed: its own
    30/8/8 trade, profit-factor and drawdown gates all passed. Research is not
    gated by the Paper close count; promotion is gated by this evidence.
    """
    codes = tuple(reason_codes)
    if status == "QUALIFIED":
        return not codes
    return status == "INCOMPLETE" and codes == (REPLAY_ONLY_GAP,)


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


@dataclass(frozen=True, slots=True)
class ShadowComparison:
    challenger_trades: int
    challenger_average_r: Decimal | None
    base_average_r: Decimal | None
    challenger_drawdown: Decimal
    base_drawdown: Decimal


def shadow_rejection_reasons(value: ShadowComparison) -> tuple[str, ...]:
    """Envelope for prospective Shadow: >=12 trades, avg R >= base, DD <= base + 2pp."""
    reasons: list[str] = []
    if value.challenger_trades < SHADOW_MINIMUM_TRADES:
        reasons.append("SHADOW_CHALLENGER_TRADES_INSUFFICIENT")
    if value.challenger_average_r is None:
        reasons.append("SHADOW_CHALLENGER_AVERAGE_R_UNAVAILABLE")
    elif value.base_average_r is None:
        # No Base trades in the same window: the Challenger must earn positive R.
        if value.challenger_average_r <= 0:
            reasons.append("SHADOW_CHALLENGER_AVERAGE_R_NOT_POSITIVE")
    elif value.challenger_average_r < value.base_average_r:
        reasons.append("SHADOW_CHALLENGER_AVERAGE_R_BELOW_BASE")
    if value.challenger_drawdown > value.base_drawdown + SHADOW_MAXIMUM_DRAWDOWN_WORSENING:
        reasons.append("SHADOW_CHALLENGER_DRAWDOWN_DEGRADED")
    return tuple(reasons)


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
