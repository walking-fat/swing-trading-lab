"""Daily entry boundaries, intersected with authoritative exchange sessions."""

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")


def entry_clock_open(now: datetime) -> bool:
    """Clock gate only; callers must also verify the exchange session and plan."""
    local = now.astimezone(NEW_YORK)
    return time(9, 45) <= local.time() < time(15, 45)


def entry_session_window(
    *, valid_from: datetime, expires_at: datetime, session_date: date,
    open_at: datetime, close_at: datetime,
) -> tuple[datetime, datetime]:
    """Return a half-open interval; an empty intersection grants no coverage."""
    return (
        max(valid_from, open_at, datetime.combine(session_date, time(9, 45), NEW_YORK)
            .astimezone(UTC)),
        min(expires_at, close_at, datetime.combine(session_date, time(15, 45), NEW_YORK)
            .astimezone(UTC)),
    )
