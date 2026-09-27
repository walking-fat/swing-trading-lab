"""Bounded post-stop structure study. Findings carry no execution authority."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from swing_trading_assistant.strategy.champion_v1.models import DailyBar

VERSION = "post-stop-new-structure-v1"
MIN_POST_STOP_SESSIONS = 4
MAX_POST_STOP_SESSIONS = 10


@dataclass(frozen=True, slots=True)
class ReentryStudyResult:
    version: str
    eligible_for_research: bool
    reason: str
    confirmation_session: date | None
    execution_authority: bool = False


def evaluate_stop_reentry(
    *,
    stop_session: date,
    post_stop_bars: Sequence[DailyBar],
    expected_sessions: tuple[date, ...] | None = None,
    prior_reentry_count: int = 0,
) -> ReentryStudyResult:
    """At most one research attempt in sessions 4–10 after a confirmed stop.

    expected_sessions must come from the exchange calendar for every completed
    session strictly after the stop through the evaluation cutoff; absent or
    mismatched calendar evidence is ineligible.
    New structure: the last two lows exceed all preceding post-stop lows, the
    current close clears every preceding post-stop high, and closes rise twice.
    This is a label for replay/Shadow, never an entry or a stop modification.
    """
    reason = "NEW_STRUCTURE_CONFIRMED"
    sessions = [bar.session for bar in post_stop_bars]
    if (
        sessions != sorted(set(sessions))
        or any(day <= stop_session for day in sessions)
        or any(
            not all(
                value.is_finite() and value > 0
                for value in (b.open, b.high, b.low, b.close, b.volume)
            )
            or not b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high
            for b in post_stop_bars
        )
    ):
        reason = "INVALID_POST_STOP_EVIDENCE"
    elif expected_sessions is None or tuple(sessions) != expected_sessions:
        reason = "INSUFFICIENT_CALENDAR_EVIDENCE"
    elif type(prior_reentry_count) is not int or prior_reentry_count < 0:
        reason = "INVALID_REENTRY_COUNT"
    elif prior_reentry_count != 0:
        reason = "REENTRY_ATTEMPT_LIMIT"
    elif len(post_stop_bars) < MIN_POST_STOP_SESSIONS:
        reason = "COOLDOWN"
    elif len(post_stop_bars) > MAX_POST_STOP_SESSIONS:
        reason = "WINDOW_EXPIRED"
    else:
        old, previous, current = post_stop_bars[:-2], post_stop_bars[-2], post_stop_bars[-1]
        floor = max(bar.low for bar in old)
        if not (
            previous.low > floor
            and current.low > previous.low
            and current.close > max(bar.high for bar in post_stop_bars[:-1])
            and current.close > previous.close > old[-1].close
        ):
            reason = "NO_NEW_STRUCTURE"
    eligible = reason == "NEW_STRUCTURE_CONFIRMED"
    return ReentryStudyResult(VERSION, eligible, reason, sessions[-1] if eligible else None)
