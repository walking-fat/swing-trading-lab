"""Frozen Paper research exit contract; pure functions grant no execution authority."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

FIXED_EXIT_POLICY = "fixed-10-v1"
CONDITIONAL_EXIT_POLICY = "conditional-hold-v1"
EXIT_POLICIES = frozenset((FIXED_EXIT_POLICY, CONDITIONAL_EXIT_POLICY))


def max_holding_sessions(policy: str) -> int:
    if policy not in EXIT_POLICIES:
        raise ValueError("Unsupported immutable exit policy")
    return 15 if policy == CONDITIONAL_EXIT_POLICY else 10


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
    if policy == CONDITIONAL_EXIT_POLICY and session_close_at is not None:
        if session_close_at.tzinfo is None or session_close_at.utcoffset() is None:
            raise ValueError("Session close must be timezone-aware")
        cutoff = min(cutoff, session_close_at - timedelta(minutes=15))
    at_cutoff = observed_at >= cutoff
    if holding_day < 10:
        return False
    if holding_day > maximum or holding_day == maximum and at_cutoff:
        return True
    if holding_day == 10 and not at_cutoff:
        return False
    if policy == FIXED_EXIT_POLICY:
        return True
    verified = (complete_at is not None and expected_complete_at is not None
                and complete_at.tzinfo is not None and expected_complete_at.tzinfo is not None
                and complete_at == expected_complete_at and complete_at < observed_at
                and complete_at.astimezone(ZoneInfo("America/New_York")).date()
                < observed_at.astimezone(ZoneInfo("America/New_York")).date())
    return not (verified and entry is not None and initial_risk is not None
                and extension_conditions_met(closes, entry, initial_risk))
