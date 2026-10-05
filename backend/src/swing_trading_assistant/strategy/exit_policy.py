"""Frozen Paper research exit contract; pure functions grant no execution authority."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

FIXED_EXIT_POLICY = "fixed-10-v1"
CONDITIONAL_EXIT_POLICY = "conditional-hold-v1"
# Design-only (T6): research/replay hypothesis space, never executable by default.
TRAILING_DEAD_MONEY_POLICY = "trailing-dead-money-v1"
# T9 D2 (docs/19 section 5): no half-sell, 4 x ATR14 chandelier after a +1R
# close, dead-money rule removed, hard exit at 60 sessions. Name kept per spec.
TRAILING_V2_POLICY = "trailing-dead-money-v2"
TRAILING_POLICIES = frozenset((TRAILING_DEAD_MONEY_POLICY, TRAILING_V2_POLICY))
# Policies the Paper exit engine can run for a real (or Shadow) position.
# W-04: v2 is executable (worker exit engine and Shadow lifecycle, replay
# parity); v1 stays design-only.
EXECUTABLE_EXIT_POLICIES = frozenset(
    (FIXED_EXIT_POLICY, CONDITIONAL_EXIT_POLICY, TRAILING_V2_POLICY)
)
# Policies a Paper Champion authority may carry (activation, promotion and
# Champion planning). Executable is not enough: v2 becomes a Champion exit only
# through N-03 terminal qualification plus the safety and authority gates, so
# until that path exists it runs only in Shadow programs.
CHAMPION_ACTIVATABLE_EXIT_POLICIES = frozenset((FIXED_EXIT_POLICY, CONDITIONAL_EXIT_POLICY))
# Every policy a parameter set may name (hypotheses, trials, replay).
EXIT_POLICIES = EXECUTABLE_EXIT_POLICIES | TRAILING_POLICIES

# trailing-dead-money-v1 contract.
TRAILING_MAX_SESSIONS = 20
DEAD_MONEY_CHECK_DAY = 7
DEAD_MONEY_R = Decimal("0.5")
DEAD_MONEY_SMA_SESSIONS = 10
CHANDELIER_ACTIVATION_R = Decimal("1")
CHANDELIER_ATR_MULTIPLE = Decimal("3")

# trailing-dead-money-v2 contract (immutable once plans record it).
TRAILING_V2_MAX_SESSIONS = 60
TRAILING_V2_ATR_MULTIPLE = Decimal("4")

# Policy-dependent fields of a published plan's immutable exit lifecycle
# (planning.champion.ExitLifecycle). Legacy policies keep the exact values every
# existing plan recorded; v2 binds its own contract (W-04): no first target or
# reduction, raise-only trail after the first completed close >= entry + 1 R,
# 4 x ATR14 fixed at signal, hard exit on holding day 60.
_LEGACY_PLAN_CONTRACT: dict[str, str | int] = {
    "first_target_r_multiple": "1.50",
    "first_reduction_fraction": "0.50_FLOOR",
    "runner_floor": "ACTUAL_ENTRY",
    "runner_trailing_atr_multiple": "2.00",
    "time_exit_holding_day": 10,
}
_TRAILING_V2_PLAN_CONTRACT: dict[str, str | int] = {
    "first_target_r_multiple": "NONE",
    "first_reduction_fraction": "NONE",
    "runner_floor": "RAISE_ONLY_AFTER_1R_COMPLETED_CLOSE",
    "runner_trailing_atr_multiple": "4.00",
    "time_exit_holding_day": TRAILING_V2_MAX_SESSIONS,
}


def plan_exit_contract(policy: str) -> dict[str, str | int]:
    """Lifecycle fields a plan published under an executable policy must carry."""
    if policy not in EXECUTABLE_EXIT_POLICIES:
        raise ValueError("Exit policy is not executable")
    if policy == TRAILING_V2_POLICY:
        return dict(_TRAILING_V2_PLAN_CONTRACT)
    return dict(_LEGACY_PLAN_CONTRACT)


def first_reduction_enabled(policy: str) -> bool:
    """Only the legacy executable policies sell half at +1.5 R."""
    return policy in {FIXED_EXIT_POLICY, CONDITIONAL_EXIT_POLICY}


def time_exit_cutoff_days(policy: str) -> frozenset[int]:
    """Holding days whose 15:45 ET (or early-close) cutoff can force a time exit.

    Legacy policies keep their day-10 and day-15 boundaries; v2 has only its
    hard cap. Reporting deadlines use this; it never delays an obligation.
    """
    if policy == TRAILING_V2_POLICY:
        return frozenset((TRAILING_V2_MAX_SESSIONS,))
    return frozenset((10, 15))


def chandelier_atr_multiple(policy: str) -> Decimal:
    """Per-policy trail width; v1 reads the module constant at call time."""
    if policy == TRAILING_V2_POLICY:
        return TRAILING_V2_ATR_MULTIPLE
    if policy == TRAILING_DEAD_MONEY_POLICY:
        return CHANDELIER_ATR_MULTIPLE
    raise ValueError("Policy has no chandelier trail")


def dead_money_rule_enabled(policy: str) -> bool:
    return policy == TRAILING_DEAD_MONEY_POLICY


def max_holding_sessions(policy: str) -> int:
    if policy not in EXIT_POLICIES:
        raise ValueError("Unsupported immutable exit policy")
    if policy == TRAILING_DEAD_MONEY_POLICY:
        return TRAILING_MAX_SESSIONS
    if policy == TRAILING_V2_POLICY:
        return TRAILING_V2_MAX_SESSIONS
    return 15 if policy == CONDITIONAL_EXIT_POLICY else 10


def _positive(*values: Decimal) -> bool:
    return all(value.is_finite() and value > 0 for value in values)


def dead_money_exit_due(
    closes: tuple[Decimal, ...], entry: Decimal, initial_risk: Decimal,
) -> bool:
    """Ten completed closes ending on holding day 7: weak progress and weak trend.

    Exit when the day-7 close is below entry + 0.5R and below its SMA10.
    Incomplete or invalid evidence never forces the early exit.
    """
    if len(closes) != DEAD_MONEY_SMA_SESSIONS or not _positive(*closes, entry, initial_risk):
        return False
    close = closes[-1]
    sma = sum(closes) / Decimal(DEAD_MONEY_SMA_SESSIONS)
    return close < entry + DEAD_MONEY_R * initial_risk and close < sma


def chandelier_stop(
    *, initial_stop: Decimal, previous_stop: Decimal, highest_close: Decimal,
    entry: Decimal, initial_risk: Decimal, atr14: Decimal,
    atr_multiple: Decimal | None = None,
) -> Decimal:
    """Ratcheting stop: after a +1R close, highest close - k x ATR14.

    k defaults to the v1 multiple (3); v2 passes 4. Never below the initial
    stop and never lowered.
    """
    floor = max(initial_stop, previous_stop)
    if not _positive(highest_close, entry, initial_risk, atr14):
        return floor
    if highest_close < entry + CHANDELIER_ACTIVATION_R * initial_risk:
        return floor
    multiple = CHANDELIER_ATR_MULTIPLE if atr_multiple is None else atr_multiple
    return max(floor, highest_close - multiple * atr14)


def extension_conditions_met(
    closes: tuple[Decimal, ...], entry: Decimal, initial_risk: Decimal,
) -> bool:
    """Six consecutive completed closes, rising SMA5 and at least +0.5 initial R."""
    if (len(closes) != 6 or any(not v.is_finite() or v <= 0 for v in closes)
            or not entry.is_finite() or entry <= 0
            or not initial_risk.is_finite() or initial_risk <= 0):
        return False
    previous = sum(closes[:-1]) / Decimal(5)
    current = sum(closes[1:]) / Decimal(5)
    return (closes[-1] > current > previous
            and closes[-1] >= entry + Decimal("0.5") * initial_risk)


def time_exit_due(
    *, policy: str, holding_day: int, observed_at: datetime,
    entry: Decimal | None = None, initial_risk: Decimal | None = None,
    closes: tuple[Decimal, ...] = (), complete_at: datetime | None = None,
    expected_complete_at: datetime | None = None,
    session_close_at: datetime | None = None,
) -> bool:
    """Unknown continuation evidence cannot cancel an existing time obligation.

    Day ten keeps the original 15:45 boundary. After day ten a failed condition
    exits at the next eligible observation; day fifteen has the same hard cutoff.
    The caller validates exact calendar coverage and supplies its prior close.
    """
    maximum = max_holding_sessions(policy)
    local = observed_at.astimezone(ZoneInfo("America/New_York"))
    cutoff = local.replace(hour=15, minute=45, second=0, microsecond=0)
    if policy != FIXED_EXIT_POLICY and session_close_at is not None:
        if session_close_at.tzinfo is None or session_close_at.utcoffset() is None:
            raise ValueError("Session close must be timezone-aware")
        cutoff = min(cutoff, session_close_at - timedelta(minutes=15))
    at_cutoff = observed_at >= cutoff
    verified = (complete_at is not None and expected_complete_at is not None
                and complete_at.tzinfo is not None and expected_complete_at.tzinfo is not None
                and complete_at == expected_complete_at and complete_at < observed_at
                and complete_at.astimezone(ZoneInfo("America/New_York")).date()
                < observed_at.astimezone(ZoneInfo("America/New_York")).date())
    if policy == TRAILING_V2_POLICY:
        # Stop and hard cap only: no dead-money, extension or regime exit.
        return holding_day > maximum or holding_day == maximum and at_cutoff
    if policy == TRAILING_DEAD_MONEY_POLICY:
        # Hard maximum keeps the 15:45 boundary; the dead-money check uses the
        # completed day-7 close, so it can only fire on holding day 8.
        if holding_day > maximum or holding_day == maximum and at_cutoff:
            return True
        return bool(
            holding_day == DEAD_MONEY_CHECK_DAY + 1 and verified
            and entry is not None and initial_risk is not None
            and dead_money_exit_due(closes, entry, initial_risk)
        )
    if holding_day < 10:
        return False
    if holding_day > maximum or holding_day == maximum and at_cutoff:
        return True
    if holding_day == 10 and not at_cutoff:
        return False
    if policy == FIXED_EXIT_POLICY:
        return True
    return not (verified and entry is not None and initial_risk is not None
                and extension_conditions_met(closes, entry, initial_risk))
