"""W-47 Part B: the terminal state of one candidate outcome (B-4, 14.1 item 3, 18.4-18.6).

Pure functions; persistence is in ``persistence.champion`` (maturation) and
``persistence.split_reference`` (dated split evidence). For every evaluation and horizon
the stored bars on the registered basis decide, from the signal session through the horizon
session inclusive, in New York dates (14.1 item 3, GPT's text):

1. signal_session < execution_date <= horizon_session: UNAVAILABLE, SPLIT_IN_WINDOW.
2. Otherwise, earliest first-stored date < execution_date <= latest first-stored date:
   UNAVAILABLE, ADJUSTMENT_BASIS_UNVERIFIED.
3. Verified split coverage is required through the later of the horizon session and the
   latest first-stored date; failed or incomplete coverage gives its own reason. The lookup
   must also have been retrieved at or after both the horizon session's close and the latest
   first-stored time of the window's bars (section 23.2): an answer older than the evidence
   it vouches for verifies nothing, however its New York date reads.

Conditions 1 and 2 read every verified lookup retrieved by the evidence cutoff that lists a
split, whatever its coverage date: a later empty answer never cancels it (section 23.7).

The first condition takes precedence. A split is never inferred from a price change, an
ordinary correction never removes an outcome, and nothing is recomputed (Q13).

Retry policy (B-4): SPLIT_IN_WINDOW and ADJUSTMENT_BASIS_UNVERIFIED are terminal at once; a
failed or incomplete lookup stays immature (no row) and is retried on each maturation pass
for ``COVERAGE_RETRY_SESSIONS`` completed sessions after the horizon, then is terminal; a
missing horizon bar stays immature until the study's predeclared export cut
(``DOCS27_EXPORT_CUT_SESSION``, None until registration declares it), then is terminal.
Both retry endings are taken only by a post-refresh pass (20.8.2 item 2): the pass before
the forward refresh, or one whose split-lookup retry was not made for the symbol, leaves
the horizon pending. A lookup retrieved too early to verify the horizon never exhausts it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
REGISTERED_ADJUSTMENT_BASIS = "split-adjusted-dividend-unadjusted"
MATURATION_CRITERION = "w47b-post-refresh-maturation-v1"
PASS_KINDS = ("CUT_SECOND_PASS", "UPKEEP")
COVERAGE_RETRY_SESSIONS = 3
# The study's predeclared export cut (docs/27 section 3.5); set by the reviewed change that
# records the registration. Until then a missing horizon bar is never terminal.
DOCS27_EXPORT_CUT_SESSION: date | None = None

MATURED = "MATURED"
UNAVAILABLE = "UNAVAILABLE"
SPLIT_IN_WINDOW = "SPLIT_IN_WINDOW"
ADJUSTMENT_BASIS_UNVERIFIED = "ADJUSTMENT_BASIS_UNVERIFIED"
SPLIT_COVERAGE_FAILED = "SPLIT_COVERAGE_FAILED"
SPLIT_COVERAGE_INCOMPLETE = "SPLIT_COVERAGE_INCOMPLETE"
MISSING_HORIZON_BAR = "MISSING_HORIZON_BAR"


def new_york_date(value: datetime) -> date:
    if value.tzinfo is None:
        raise ValueError("A timezone-aware timestamp is required.")
    return value.astimezone(NEW_YORK).date()


@dataclass(frozen=True, slots=True)
class SplitLookupEvidence:
    """One stored lookup (split_reference_lookups) and its dated events."""

    id: object
    outcome: str  # OK | FAILED
    verified: bool  # OK and all pages read and the empty-response contract established
    coverage_scope: str | None
    coverage_through: date | None
    execution_dates: tuple[date, ...]
    retrieved_at: datetime


@dataclass(frozen=True, slots=True)
class PostRefreshEvidence:
    """What a completed forward refresh and its lookup retries allow a pass to end.

    ``completed_session`` is the last session closed when the refresh began: a later
    session's bar may never have been asked for. ``lookups_retried`` holds the instruments
    whose split lookup was made in this pass; no other lookup counts as exhausted.
    """

    completed_session: date
    lookups_retried: frozenset[object] = frozenset()


@dataclass(frozen=True, slots=True)
class StateDecision:
    """``state`` None: no row (immature, retried later)."""

    state: str | None
    reason: str | None
    adjustment_vintage_verified: bool | None
    lookup: SplitLookupEvidence | None


def first_stored_dates(ingested_at: Sequence[datetime]) -> tuple[date, date]:
    """(earliest, latest) New York date of ``daily_bars.ingested_at`` over the window."""
    if not ingested_at:
        raise ValueError("A window needs at least one stored bar.")
    dates = [new_york_date(value) for value in ingested_at]
    return min(dates), max(dates)


def required_coverage_through(horizon_session: date, bars_first_stored_through: date) -> date:
    return max(horizon_session, bars_first_stored_through)


def required_retrieval_from(horizon_close_at: datetime, bars_last_stored_at: datetime) -> datetime:
    """The earliest retrieval that can verify the window (section 23.2)."""
    if horizon_close_at.tzinfo is None or bars_last_stored_at.tzinfo is None:
        raise ValueError("Timezone-aware timestamps are required.")
    return max(horizon_close_at, bars_last_stored_at)


def decide_state(
    *,
    signal_session: date,
    horizon_session: date,
    bars_first_stored_from: date,
    bars_first_stored_through: date,
    horizon_close_at: datetime,
    bars_last_stored_at: datetime,
    covering_lookup: SplitLookupEvidence | None,
    latest_lookup: SplitLookupEvidence | None,
    listing_lookups: Sequence[SplitLookupEvidence] = (),
    completed_sessions_after_horizon: int,
    lookup_retried: bool,
) -> StateDecision:
    """The 14.1 item 3 rule for a window whose bars are all stored.

    ``covering_lookup`` is the earliest verified lookup whose coverage reaches the
    required date (18.3) and that was retrieved late enough (section 23.2; checked again
    here, so no caller can bypass it); ``latest_lookup`` the most recent lookup of any
    outcome. ``listing_lookups`` are the verified lookups retrieved by the evidence cutoff
    that list a split, however early they were retrieved (section 23.7). Split events of an OK
    lookup are evidence even when it verifies nothing, so the two split conditions are
    checked first, then coverage. ``lookup_retried``: this pass made the symbol's required
    lookup; without it, failed coverage is never exhausted.
    """
    required = required_coverage_through(horizon_session, bars_first_stored_through)
    retrieval_from = required_retrieval_from(horizon_close_at, bars_last_stored_at)
    covers = (
        covering_lookup is not None
        and covering_lookup.verified
        and covering_lookup.coverage_through is not None
        and covering_lookup.coverage_through >= required
        and covering_lookup.retrieved_at >= retrieval_from
    )
    evidence = [
        lookup
        for lookup in (*listing_lookups, covering_lookup, None if covers else latest_lookup)
        if lookup is not None and lookup.outcome == "OK"
    ]
    for lookup in evidence:
        if any(signal_session < day <= horizon_session for day in lookup.execution_dates):
            return StateDecision(UNAVAILABLE, SPLIT_IN_WINDOW, False, lookup)
    for lookup in evidence:
        if any(bars_first_stored_from < day <= bars_first_stored_through
               for day in lookup.execution_dates):
            return StateDecision(UNAVAILABLE, ADJUSTMENT_BASIS_UNVERIFIED, False, lookup)
    if covers:
        return StateDecision(MATURED, None, True, covering_lookup)
    if (
        latest_lookup is None
        or not lookup_retried
        or latest_lookup.retrieved_at < retrieval_from  # too early to verify: no attempt yet
        or completed_sessions_after_horizon < COVERAGE_RETRY_SESSIONS
    ):
        return StateDecision(None, None, None, latest_lookup)
    reason = (
        SPLIT_COVERAGE_FAILED if latest_lookup.outcome != "OK" else SPLIT_COVERAGE_INCOMPLETE
    )
    return StateDecision(UNAVAILABLE, reason, None, latest_lookup)


def missing_horizon_bar_terminal(
    *, horizon_session: date, completed_session: date,
    export_cut: date | None = None,
) -> bool:
    """A missing horizon bar is terminal only at the predeclared export cut (B-4)."""
    cut = DOCS27_EXPORT_CUT_SESSION if export_cut is None else export_cut
    return cut is not None and horizon_session <= cut <= completed_session


@dataclass(frozen=True, slots=True)
class BarVersion:
    """One version of a stored bar: the daily_bars original or a revision row."""

    close: Decimal
    raw_content_hash: str
    observed_at: datetime | None  # None for the daily_bars original
    order_id: str = ""


def close_revision_count(
    originals: Sequence[BarVersion], revisions: Sequence[Sequence[BarVersion]],
    *, evidence_cutoff: datetime,
) -> int:
    """Later versions changing the close, per bar from its ``daily_bars`` original (F4).

    Revisions are walked in ``(observed_at, id)`` order up to the evidence cutoff; each is
    compared with the version before it. The count never changes the outcome.
    """
    if len(originals) != len(revisions):
        raise ValueError("Every window bar needs its revision list.")
    count = 0
    for original, later in zip(originals, revisions, strict=True):
        previous = original.close
        for version in sorted(
            (item for item in later
             if item.observed_at is not None and item.observed_at <= evidence_cutoff),
            key=lambda item: (item.observed_at, item.order_id),
        ):
            if version.close != previous:
                count += 1
            previous = version.close
    return count


def signal_bar_lineage(
    original: BarVersion, revisions: Sequence[BarVersion], *, evidence_cutoff: datetime,
) -> tuple[tuple[str, ...], int]:
    """(lineage hashes, repeats skipped): the original first, then recorded revisions (P5)."""
    lineage = [original.raw_content_hash]
    skipped = 0
    for version in sorted(
        (item for item in revisions
         if item.observed_at is not None and item.observed_at <= evidence_cutoff),
        key=lambda item: (item.observed_at, item.order_id),
    ):
        if version.raw_content_hash in lineage:
            skipped += 1
            continue
        lineage.append(version.raw_content_hash)
    return tuple(lineage), skipped
