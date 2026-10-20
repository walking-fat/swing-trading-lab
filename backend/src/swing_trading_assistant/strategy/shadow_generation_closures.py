"""Confirmed full-exchange closures inside a frozen generation (W-05b; ledger N-09).

Pure rules, no database. N-09 amends N-01/N-03: the signed 1,070-entry calendar,
its hash and its ORIGINAL index boundaries never change (admission 1..1,008,
descriptive reads at 126/252/504/756, the single terminal read at the index-1,070
close + 12 h). A frozen date may be exempted only on affirmative evidence of a
full-exchange closure:

- an archived, successful (HTTP 200) provider calendar response whose request
  window strictly contains the date, which lists sessions on both sides of it,
  omits the date, and otherwise agrees exactly with the frozen calendar;
- corroborated by an archived exchange closure notice (source, content, sha256);
- with every source fetched no later than the record time, and the record made
  no later than the terminal read's fixed cutoff.

An empty, truncated or failed response, missing bars or a halted symbol is not
proof of closure: nothing here looks at bars or symbols at all. Unknown status
stays unknown (the read is INCOMPLETE). At most five closures per generation;
a sixth is refused, which leaves its date unexempted and the read INCOMPLETE.
An added session or a changed open/close is drift and is never exempted.

The effective grid of a read is the ORIGINAL prefix 1..index minus the
closures available at that read's fixed cutoff. It is the one actual-session
grid shared by B0, V1, V2, V3 and QQQ; the original-index admission prefix is
kept separately (``EffectiveGrid.original``).
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from swing_trading_assistant.strategy.shadow_generation import (
    GenerationCalendar,
    canonical_hash,
    read_due_at,
)

# N-09 (5): at most five confirmed closures anywhere in the frozen generation.
MAXIMUM_CONFIRMED_CLOSURES = 5
CALENDAR_HTTP_OK = 200
_NEW_YORK = ZoneInfo("America/New_York")

# Refusal and read reason codes (stable; persisted).
CLOSURE_NOT_FROZEN_SESSION = "SHADOW_GENERATION_CLOSURE_NOT_FROZEN_SESSION"
CLOSURE_CALENDAR_RESPONSE_FAILED = "SHADOW_GENERATION_CLOSURE_CALENDAR_RESPONSE_FAILED"
CLOSURE_CALENDAR_RESPONSE_INCOMPLETE = "SHADOW_GENERATION_CLOSURE_CALENDAR_RESPONSE_INCOMPLETE"
CLOSURE_DATE_IS_SESSION = "SHADOW_GENERATION_CLOSURE_DATE_IS_SESSION"
CLOSURE_CALENDAR_DRIFT = "SHADOW_GENERATION_CLOSURE_CALENDAR_DRIFT"
CLOSURE_NOTICE_MISSING = "SHADOW_GENERATION_CLOSURE_NOTICE_MISSING"
# W-05c / docs/24 P12: the recording tool refuses a notice whose text does not
# name the closure date (see ``require_notice_date``).
CLOSURE_NOTICE_DATE_MISSING = "SHADOW_GENERATION_CLOSURE_NOTICE_DATE_MISSING"
CLOSURE_EVIDENCE_HASH_MISMATCH = "SHADOW_GENERATION_CLOSURE_EVIDENCE_HASH_MISMATCH"
CLOSURE_EVIDENCE_AFTER_CUTOFF = "SHADOW_GENERATION_CLOSURE_EVIDENCE_AFTER_CUTOFF"
CLOSURE_LIMIT_EXCEEDED = "SHADOW_GENERATION_CLOSURE_LIMIT_EXCEEDED"
CLOSURE_CONFLICT = "SHADOW_GENERATION_CLOSURE_CONFLICT"
CLOSURE_GENERATION_CLOSED = "SHADOW_GENERATION_CLOSURE_GENERATION_CLOSED"

CLOSURE_REFUSAL_CODES = frozenset((
    CLOSURE_NOT_FROZEN_SESSION,
    CLOSURE_CALENDAR_RESPONSE_FAILED,
    CLOSURE_CALENDAR_RESPONSE_INCOMPLETE,
    CLOSURE_DATE_IS_SESSION,
    CLOSURE_CALENDAR_DRIFT,
    CLOSURE_NOTICE_MISSING,
    CLOSURE_NOTICE_DATE_MISSING,
    CLOSURE_EVIDENCE_HASH_MISMATCH,
    CLOSURE_EVIDENCE_AFTER_CUTOFF,
    CLOSURE_LIMIT_EXCEEDED,
    CLOSURE_CONFLICT,
    CLOSURE_GENERATION_CLOSED,
))


class ClosureRefused(ValueError):
    """A closure record was refused; nothing was written."""

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(f"{reason_code}: {message}")
        self.reason_code = reason_code


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware.")
    return value.astimezone(UTC)


def sha256_hex(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


@dataclass(frozen=True, slots=True)
class ClosureEvidence:
    """What an operator archives to claim a full-exchange closure (N-09 (2)).

    ``calendar_response`` is the raw body of the provider calendar request
    (Alpaca ``/v2/calendar``) exactly as received; ``notice_content`` is the
    archived exchange closure notice (or the exchange's own holiday calendar
    page). Both are hashed byte for byte.
    """

    session_date: date
    calendar_source: str
    calendar_request_start: date
    calendar_request_end: date
    calendar_http_status: int
    calendar_response: bytes
    calendar_response_sha256: str
    calendar_fetched_at: datetime
    notice_source: str
    notice_content: bytes
    notice_sha256: str
    notice_fetched_at: datetime

    @property
    def fetched_at(self) -> datetime:
        """The later of the two source fetches: when the evidence was complete."""
        return max(
            _aware(self.calendar_fetched_at, "calendar_fetched_at"),
            _aware(self.notice_fetched_at, "notice_fetched_at"),
        )


@dataclass(frozen=True, slots=True)
class GenerationClosure:
    """One confirmed closure of a frozen session, as recorded (append-only)."""

    session_date: date
    original_index: int
    calendar_response_hash: str
    notice_hash: str
    fetched_at: datetime
    calendar_source: str
    notice_source: str
    recorded_at: datetime

    def available_at(self, cutoff: datetime) -> bool:
        """Known at ``cutoff``: recorded, and every source fetched, by then."""
        moment = _aware(cutoff, "cutoff")
        return (
            _aware(self.recorded_at, "recorded_at") <= moment
            and _aware(self.fetched_at, "fetched_at") <= moment
        )

    def as_json(self) -> dict[str, object]:
        return {
            "session_date": self.session_date,
            "original_index": self.original_index,
            "calendar_response_hash": self.calendar_response_hash,
            "notice_hash": self.notice_hash,
            "fetched_at": self.fetched_at,
            "calendar_source": self.calendar_source,
            "notice_source": self.notice_source,
            "recorded_at": self.recorded_at,
        }


def _response_sessions(evidence: ClosureEvidence) -> dict[date, tuple[datetime, datetime]]:
    """Parse the archived calendar body; any defect is a failed response."""
    try:
        payload: Any = json.loads(evidence.calendar_response.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise ClosureRefused(
            CLOSURE_CALENDAR_RESPONSE_FAILED, "Archived calendar response is not JSON."
        ) from error
    if not isinstance(payload, list) or not payload:
        raise ClosureRefused(
            CLOSURE_CALENDAR_RESPONSE_FAILED, "Archived calendar response is empty."
        )
    sessions: dict[date, tuple[datetime, datetime]] = {}
    for item in payload:
        try:
            day = date.fromisoformat(str(item["date"]))
            opened = datetime.combine(day, time.fromisoformat(str(item["open"])), _NEW_YORK)
            closed = datetime.combine(day, time.fromisoformat(str(item["close"])), _NEW_YORK)
        except (KeyError, TypeError, ValueError) as error:
            raise ClosureRefused(
                CLOSURE_CALENDAR_RESPONSE_FAILED, "Archived calendar row is malformed."
            ) from error
        if day in sessions or closed <= opened:
            raise ClosureRefused(
                CLOSURE_CALENDAR_RESPONSE_FAILED, "Archived calendar rows are inconsistent."
            )
        sessions[day] = (opened.astimezone(UTC), closed.astimezone(UTC))
    return sessions


_MONTHS = (
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
)
_TAG = re.compile(r"<[^>]*>")
_SPACE = re.compile(r"\s+")


def notice_text(content: bytes) -> str:
    """The notice as searchable text: UTF-8 (lenient), HTML tags and entities removed,
    every run of whitespace (including no-break spaces) folded to one space."""
    decoded = content.decode("utf-8", errors="replace")
    return _SPACE.sub(" ", html.unescape(_TAG.sub(" ", decoded))).strip()


def notice_mentions_date(content: bytes, day: date) -> bool:
    """True when the notice text names ``day`` in one of three explicit forms.

    ISO ``YYYY-MM-DD``, ``Month D, YYYY`` or ``D Month YYYY`` (full English
    month name, any case, day with or without a leading zero). A date without
    its year, an abbreviated month or a numeric ``MM/DD/YYYY`` does not count:
    the check fails closed rather than guessing.
    """
    text = notice_text(content)
    month = _MONTHS[day.month - 1]
    patterns = (
        rf"(?<!\d){day.isoformat()}(?!\d)",
        rf"\b{month} 0?{day.day}, ?{day.year}(?!\d)",
        rf"(?<!\d)0?{day.day} {month},? {day.year}(?!\d)",
    )
    return any(re.search(pattern, text, flags=re.IGNORECASE) for pattern in patterns)


def require_notice_date(content: bytes, day: date) -> None:
    """Refuse a notice whose text does not name the closure date (P12)."""
    if not notice_mentions_date(content, day):
        raise ClosureRefused(
            CLOSURE_NOTICE_DATE_MISSING,
            f"The exchange notice does not name {day.isoformat()} "
            "(as YYYY-MM-DD, 'Month D, YYYY' or 'D Month YYYY').",
        )


def terminal_cutoff(calendar: GenerationCalendar) -> datetime:
    """The last fixed read cutoff: no closure can matter after it."""
    return read_due_at(calendar, len(calendar.sessions))


def validate_closure_evidence(
    calendar: GenerationCalendar,
    evidence: ClosureEvidence,
    *,
    recorded_at: datetime,
    prior: Sequence[GenerationClosure] = (),
) -> GenerationClosure:
    """Confirm one closure, or refuse it with a stable reason code (fail closed)."""
    moment = _aware(recorded_at, "recorded_at")
    day = evidence.session_date
    index = calendar.index_of(day)
    if index is None:
        raise ClosureRefused(
            CLOSURE_NOT_FROZEN_SESSION, "Only a frozen session can be confirmed closed."
        )
    # Timing first: evidence from after the record (or a record after the last
    # fixed cutoff) cannot exempt anything.
    if evidence.fetched_at > moment or moment > terminal_cutoff(calendar):
        raise ClosureRefused(
            CLOSURE_EVIDENCE_AFTER_CUTOFF,
            "Closure evidence must be fetched before it is recorded, and recorded by the "
            "terminal read cutoff.",
        )
    if not evidence.notice_source.strip() or not evidence.notice_content:
        raise ClosureRefused(CLOSURE_NOTICE_MISSING, "An exchange closure notice is required.")
    if sha256_hex(evidence.notice_content) != evidence.notice_sha256:
        raise ClosureRefused(
            CLOSURE_EVIDENCE_HASH_MISMATCH, "Archived notice does not match its sha256."
        )
    if not evidence.calendar_source.strip() or evidence.calendar_http_status != CALENDAR_HTTP_OK:
        raise ClosureRefused(
            CLOSURE_CALENDAR_RESPONSE_FAILED, "Calendar response was not a successful read."
        )
    if sha256_hex(evidence.calendar_response) != evidence.calendar_response_sha256:
        raise ClosureRefused(
            CLOSURE_EVIDENCE_HASH_MISMATCH, "Archived calendar response does not match its sha256."
        )
    sessions = _response_sessions(evidence)
    start, end = evidence.calendar_request_start, evidence.calendar_request_end
    if not start < day < end or any(not start <= item <= end for item in sessions):
        raise ClosureRefused(
            CLOSURE_CALENDAR_RESPONSE_INCOMPLETE,
            "The calendar request must strictly cover the date and hold only its window.",
        )
    if day in sessions:
        raise ClosureRefused(
            CLOSURE_DATE_IS_SESSION, "The archived calendar lists the date as a session."
        )
    if not any(item < day for item in sessions) or not any(item > day for item in sessions):
        raise ClosureRefused(
            CLOSURE_CALENDAR_RESPONSE_INCOMPLETE,
            "The calendar response must show the neighbouring sessions on both sides.",
        )
    first, last = min(sessions), max(sessions)
    frozen = {item.session_date: item for item in calendar.sessions}
    already = {item.session_date for item in prior}
    for item_day, (opened, closed) in sessions.items():
        expected = frozen.get(item_day)
        if expected is None:
            if calendar.start_session <= item_day <= calendar.terminal_session:
                raise ClosureRefused(
                    CLOSURE_CALENDAR_DRIFT, "The response adds a session to the frozen calendar."
                )
            continue  # a neighbour outside the frozen window (before 1 or after 1,070)
        if (
            _aware(expected.open_at, "open_at") != opened
            or _aware(expected.close_at, "close_at") != closed
        ):
            raise ClosureRefused(
                CLOSURE_CALENDAR_DRIFT, "The response changes a frozen open or close."
            )
    for frozen_day in frozen:
        if (
            first <= frozen_day <= last
            and frozen_day != day
            and frozen_day not in already
            and frozen_day not in sessions
        ):
            raise ClosureRefused(
                CLOSURE_CALENDAR_RESPONSE_INCOMPLETE,
                "The response omits another frozen session (truncated, or an unconfirmed "
                "second closure).",
            )
    if day not in already and len(already) >= MAXIMUM_CONFIRMED_CLOSURES:
        raise ClosureRefused(
            CLOSURE_LIMIT_EXCEEDED, "A generation exempts at most five confirmed closures."
        )
    return GenerationClosure(
        session_date=day,
        original_index=index,
        calendar_response_hash=evidence.calendar_response_sha256,
        notice_hash=evidence.notice_sha256,
        fetched_at=evidence.fetched_at,
        calendar_source=evidence.calendar_source,
        notice_source=evidence.notice_source,
        recorded_at=moment,
    )


@dataclass(frozen=True, slots=True)
class EffectiveGrid:
    """One read's calendars: the ORIGINAL prefix and the actual-session grid."""

    original: tuple[date, ...]  # frozen sessions 1..index (admission / scheduling)
    sessions: tuple[date, ...]  # original minus confirmed closures (valuation / returns)
    closures: tuple[GenerationClosure, ...]  # confirmed closures inside ``original``
    original_calendar_hash: str  # the signed 1,070-session calendar hash
    limit_exceeded: bool  # more than five closures known at the cutoff

    @property
    def closed(self) -> frozenset[date]:
        return frozenset(item.session_date for item in self.closures)

    @property
    def prefix_hash(self) -> str:
        return canonical_hash(list(self.original))

    @property
    def effective_calendar_hash(self) -> str:
        return canonical_hash(list(self.sessions))

    @property
    def return_count(self) -> int:
        return max(0, len(self.sessions) - 1)

    def report(self) -> dict[str, object]:
        return {
            "original_calendar_hash": self.original_calendar_hash,
            "calendar_hash": self.prefix_hash,
            "effective_calendar_hash": self.effective_calendar_hash,
            "original_sessions": len(self.original),
            "actual_sessions": len(self.sessions),
            "actual_returns": self.return_count,
            "valuation_session": self.sessions[-1] if self.sessions else None,
            "closures": [item.as_json() for item in self.closures],
            "closure_limit_exceeded": self.limit_exceeded,
        }


def available_closures(
    closures: Sequence[GenerationClosure], *, calendar: GenerationCalendar, cutoff: datetime
) -> tuple[GenerationClosure, ...]:
    """Closures known at ``cutoff`` for frozen dates, in date order (later ones ignored)."""
    frozen = set(calendar.dates)
    unique: dict[date, GenerationClosure] = {}
    for item in closures:
        if item.session_date in frozen and item.available_at(cutoff):
            unique.setdefault(item.session_date, item)
    return tuple(unique[day] for day in sorted(unique))


def effective_grid(
    calendar: GenerationCalendar,
    index: int,
    closures: Sequence[GenerationClosure],
    *,
    cutoff: datetime,
) -> EffectiveGrid:
    """The read at ORIGINAL ``index``: prefix 1..index minus closures known at ``cutoff``."""
    original = calendar.prefix(index)
    known = available_closures(closures, calendar=calendar, cutoff=cutoff)
    inside = tuple(item for item in known if item.session_date in set(original))
    closed = {item.session_date for item in inside}
    return EffectiveGrid(
        original=original,
        sessions=tuple(day for day in original if day not in closed),
        closures=inside,
        original_calendar_hash=calendar.calendar_hash,
        limit_exceeded=len(known) > MAXIMUM_CONFIRMED_CLOSURES,
    )


def closed_dates(
    closures: Collection[GenerationClosure], *, calendar: GenerationCalendar, as_of: datetime
) -> frozenset[date]:
    """Frozen dates confirmed closed as of ``as_of`` (planning and lifecycle clocks)."""
    return frozenset(
        item.session_date for item in available_closures(
            tuple(closures), calendar=calendar, cutoff=as_of
        )
    )
