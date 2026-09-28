"""Frozen Paper research exit contract; pure functions grant no execution authority."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

FIXED_EXIT_POLICY = "fixed-10-v1"
CONDITIONAL_EXIT_POLICY = "conditional-hold-v1"
# Design-only (T6): research/replay hypothesis space, never executable by default.
TRAILING_DEAD_MONEY_POLICY = "trailing-dead-money-v1"
# Policies the Paper exit engine can run for a real (or Shadow) position.
EXECUTABLE_EXIT_POLICIES = frozenset((FIXED_EXIT_POLICY, CONDITIONAL_EXIT_POLICY))
# Every policy a parameter set may name (hypotheses, trials, replay).
EXIT_POLICIES = EXECUTABLE_EXIT_POLICIES | {TRAILING_DEAD_MONEY_POLICY}

# trailing-dead-money-v1 contract.
TRAILING_MAX_SESSIONS = 20
DEAD_MONEY_CHECK_DAY = 7
DEAD_MONEY_R = Decimal("0.5")
DEAD_MONEY_SMA_SESSIONS = 10
CHANDELIER_ACTIVATION_R = Decimal("1")
CHANDELIER_ATR_MULTIPLE = Decimal("3")


def max_holding_sessions(policy: str) -> int:
    if policy not in EXIT_POLICIES:
        raise ValueError("Unsupported immutable exit policy")
    if policy == TRAILING_DEAD_MONEY_POLICY:
        return TRAILING_MAX_SESSIONS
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
) -> Decimal:
    """Ratcheting stop: after a +1R close, highest close - 3 x ATR14.

    Never below the initial stop and never lowered.
    """
    floor = max(initial_stop, previous_stop)
    if not _positive(highest_close, entry, initial_risk, atr14):
        return floor
    if highest_close < entry + CHANDELIER_ACTIVATION_R * initial_risk:
        return floor
    return max(floor, highest_close - CHANDELIER_ATR_MULTIPLE * atr14)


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
