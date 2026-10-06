"""Long frozen Shadow generation lifecycle (W-05; ledger N-01, N-02, A-03).

Pure rules, no database. A generation is B0 plus V1/V2/V3, registered by one
manifest and admitted on one start session. Each program:

- admits plans from daily signal sessions 1..1,008 of the calendar frozen at
  registration (daily planning and the 15-slot/risk envelope are unchanged);
- then allows 62 maturation sessions (two entry-activation sessions plus the
  60-session maximum hold), so the sole eligibility read is at session 1,070;
- reads at sessions 126, 252, 504 and 756 are descriptive only (never a winner,
  never a significance test, never a promotion);
- has no extension and no second look: at 1,070 fewer than 250 closes,
  unresolved plans or incomplete valuation is terminal INCOMPLETE;
- may be stopped early by a safety or spending review, always as INCOMPLETE.

Pending entries expire under their own plan contract; nothing here forces a
fill or a liquidation, and nothing resets positions or outcomes between reads.

N-09 (W-05b): a frozen date with a confirmed full-exchange closure
(``shadow_generation_closures``) is exempt from planning and consumes no
activation, hold or settlement session. Indexes stay ORIGINAL: admission is
still sessions 1..1,008 of the signed calendar (no makeup admission), the reads
stay at 126/252/504/756/1,070 with the same cutoffs, and the 62-session tail
is never extended. An added session or a changed open/close is still drift.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from swing_trading_assistant.strategy.shadow_challenger import (
    GENERATION_ADMISSION_SESSIONS,
    GENERATION_DESCRIPTIVE_READ_INDEXES,
    GENERATION_TERMINAL_SESSION_INDEX,
    FrozenShadowProgram,
)

# A read is due this long after its session's close, so the nightly daily bars
# (marks, QQQ level) are stored first. The evidence cutoff is the due time
# itself, never the wall clock of the cycle that runs it: a late governor
# reproduces exactly the same read.
READ_EVIDENCE_DELAY = timedelta(hours=12)

DESCRIPTIVE = "DESCRIPTIVE"
TERMINAL = "TERMINAL"
EARLY_STOP = "EARLY_STOP"

# Reason codes (stable; persisted).
GENERATION_SAFETY_STOP = "SHADOW_GENERATION_SAFETY_STOP"
GENERATION_SPENDING_STOP = "SHADOW_GENERATION_SPENDING_STOP"
EARLY_STOP_REASONS = frozenset((GENERATION_SAFETY_STOP, GENERATION_SPENDING_STOP))
CALENDAR_DRIFT = "SHADOW_GENERATION_CALENDAR_DRIFT"
AUTHORITY_IDENTITY_CHANGED = "SHADOW_GENERATION_AUTHORITY_IDENTITY_CHANGED"


class GenerationIdentityError(ValueError):
    """A generation's frozen identity (manifest, calendar, program) does not hold."""


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware.")
    return value.astimezone(UTC)


def _json_default(item: object) -> str:
    if isinstance(item, Decimal):
        return format(item.normalize(), "f")
    if isinstance(item, datetime):
        return _aware(item, "hashed datetime").isoformat()
    if isinstance(item, date):
        return item.isoformat()
    return str(item)


def canonical_json(value: object) -> str:
    """Stable encoding: sorted keys, UTC datetimes, normalized decimals."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=_json_default)


def canonical_hash(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class GenerationSession:
    session_date: date
    open_at: datetime
    close_at: datetime

    def __post_init__(self) -> None:
        opened = _aware(self.open_at, "open_at")
        closed = _aware(self.close_at, "close_at")
        if not opened < closed or opened.date() > self.session_date + timedelta(days=1):
            raise ValueError("Generation calendar session is malformed.")

    def as_json(self) -> dict[str, str]:
        return {
            "session_date": self.session_date.isoformat(),
            "open_at": _aware(self.open_at, "open_at").isoformat(),
            "close_at": _aware(self.close_at, "close_at").isoformat(),
        }

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> GenerationSession:
        return cls(
            session_date=date.fromisoformat(str(value["session_date"])),
            open_at=datetime.fromisoformat(str(value["open_at"])),
            close_at=datetime.fromisoformat(str(value["close_at"])),
        )


@dataclass(frozen=True, slots=True)
class GenerationCalendar:
    """The whole 1,070-session calendar, frozen at registration (N-01)."""

    sessions: tuple[GenerationSession, ...]

    def __post_init__(self) -> None:
        if len(self.sessions) != GENERATION_TERMINAL_SESSION_INDEX:
            raise GenerationIdentityError(
                "A generation calendar must hold exactly the 1,070 frozen sessions."
            )
        for earlier, later in zip(self.sessions, self.sessions[1:], strict=False):
            if not (
                earlier.session_date < later.session_date
                and _aware(earlier.close_at, "close_at") < _aware(later.open_at, "open_at")
            ):
                raise GenerationIdentityError("Generation calendar is not strictly ordered.")

    def as_json(self) -> list[dict[str, str]]:
        return [item.as_json() for item in self.sessions]

    @classmethod
    def from_json(cls, value: Sequence[Mapping[str, object]]) -> GenerationCalendar:
        return cls(tuple(GenerationSession.from_json(item) for item in value))

    @property
    def calendar_hash(self) -> str:
        return canonical_hash(self.as_json())

    @property
    def dates(self) -> tuple[date, ...]:
        return tuple(item.session_date for item in self.sessions)

    @property
    def start_session(self) -> date:
        return self.sessions[0].session_date

    @property
    def admission_end_session(self) -> date:
        return self.sessions[GENERATION_ADMISSION_SESSIONS - 1].session_date

    @property
    def terminal_session(self) -> date:
        return self.sessions[-1].session_date

    def session(self, index: int) -> GenerationSession:
        """1-based session index (session 1 is the start session)."""
        if not 1 <= index <= len(self.sessions):
            raise IndexError("Generation session index is outside the frozen calendar.")
        return self.sessions[index - 1]

    def index_of(self, session_date: date) -> int | None:
        for position, item in enumerate(self.sessions, start=1):
            if item.session_date == session_date:
                return position
        return None

    def prefix(self, index: int) -> tuple[date, ...]:
        """Sessions 1..index: the common calendar of a read at ``index``."""
        return self.dates[:index]


def verify_program_calendar(program: FrozenShadowProgram, calendar: GenerationCalendar) -> None:
    """A generation program carries the frozen calendar and its own window length."""
    if (
        not program.is_generation
        or program.frozen_calendar_hash != calendar.calendar_hash
        or program.market_calendar_hash != calendar.calendar_hash
        or program.holdout_started_on != calendar.start_session
        or program.holdout_planning_ends_on != calendar.admission_end_session
        or program.planning_window_sessions != GENERATION_ADMISSION_SESSIONS
        or program.terminal_session_index != len(calendar.sessions)
        or program.frozen_at >= _aware(calendar.sessions[0].open_at, "open_at")
    ):
        raise GenerationIdentityError(
            "Generation program does not carry its frozen calendar and window."
        )


def admission_open(
    calendar: GenerationCalendar, signal_session: date, closed: Collection[date] = ()
) -> bool:
    """Plans are admitted only from signal sessions 1..1,008 of the frozen calendar.

    The bound is the ORIGINAL index: a confirmed closure inside the window is
    simply not planned, and session 1,009 never becomes a makeup admission.
    """
    index = calendar.index_of(signal_session)
    return (
        index is not None
        and index <= GENERATION_ADMISSION_SESSIONS
        and signal_session not in closed
    )


def actual_sessions_after(
    calendar: GenerationCalendar, index: int, count: int, closed: Collection[date] = ()
) -> tuple[GenerationSession, ...]:
    """The next ``count`` frozen sessions after ``index`` that are not confirmed closed."""
    following = (
        item for item in calendar.sessions[index:] if item.session_date not in closed
    )
    return tuple(item for _, item in zip(range(count), following, strict=False))


def planning_calendar_reasons(
    calendar: GenerationCalendar,
    *,
    signal: GenerationSession,
    activation: Sequence[GenerationSession],
    closed: Collection[date] = (),
) -> tuple[str, ...]:
    """A planning day must match the frozen calendar exactly (no drift).

    The signal session and both entry-activation sessions are compared on date,
    open and close. Drift fails closed; it never re-dates the frozen window.
    The activation sessions are the next two ACTUAL sessions: a frozen date
    with a confirmed closure (``closed``) is skipped and consumes none (N-09);
    any other missing, added or moved session is drift.
    """
    index = calendar.index_of(signal.session_date)
    if index is None or len(activation) != 2 or signal.session_date in closed:
        return (CALENDAR_DRIFT,)
    expected = (calendar.sessions[index - 1], *actual_sessions_after(calendar, index, 2, closed))
    observed = (signal, *activation)
    if len(expected) != 3 or any(
        left.session_date != right.session_date
        or _aware(left.open_at, "open_at") != _aware(right.open_at, "open_at")
        or _aware(left.close_at, "close_at") != _aware(right.close_at, "close_at")
        for left, right in zip(expected, observed, strict=True)
    ):
        return (CALENDAR_DRIFT,)
    return ()


def read_due_at(calendar: GenerationCalendar, index: int) -> datetime:
    """Evidence cutoff (and earliest run time) of the read at session ``index``."""
    return _aware(calendar.session(index).close_at, "close_at") + READ_EVIDENCE_DELAY


def read_schedule() -> tuple[tuple[str, int], ...]:
    """Four descriptive reads, then the sole terminal read."""
    return (
        *((DESCRIPTIVE, index) for index in GENERATION_DESCRIPTIVE_READ_INDEXES),
        (TERMINAL, GENERATION_TERMINAL_SESSION_INDEX),
    )


@dataclass(frozen=True, slots=True)
class RecordedRead:
    kind: str
    session_index: int


def due_reads(
    calendar: GenerationCalendar,
    *,
    now: datetime,
    recorded: Sequence[RecordedRead],
) -> tuple[tuple[str, int, datetime], ...]:
    """Reads whose cutoff has passed and that are not recorded yet, in order.

    Nothing is due once a closing read (terminal or early stop) exists: there is
    no extension and no second look.
    """
    current = _aware(now, "now")
    if any(item.kind in {TERMINAL, EARLY_STOP} for item in recorded):
        return ()
    done = {(item.kind, item.session_index) for item in recorded}
    due: list[tuple[str, int, datetime]] = []
    for kind, index in read_schedule():
        cutoff = read_due_at(calendar, index)
        if cutoff <= current and (kind, index) not in done:
            due.append((kind, index, cutoff))
    return tuple(due)


def completed_sessions(calendar: GenerationCalendar, *, now: datetime) -> int:
    """Number of frozen sessions whose close is at or before ``now``."""
    current = _aware(now, "now")
    return sum(1 for item in calendar.sessions if _aware(item.close_at, "close_at") <= current)


def early_stop_index(calendar: GenerationCalendar, *, now: datetime) -> int:
    """Session index recorded with an early stop (the last closed session, >= 1)."""
    return max(1, min(len(calendar.sessions), completed_sessions(calendar, now=now)))


def validate_early_stop(reason_codes: Sequence[str]) -> tuple[str, ...]:
    """Only a safety or spending review may stop a generation; it never promotes."""
    codes = tuple(sorted(set(reason_codes)))
    if not codes or not set(codes) <= EARLY_STOP_REASONS:
        raise ValueError("An early stop needs a safety or spending review reason.")
    return codes
