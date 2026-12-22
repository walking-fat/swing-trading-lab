"""W-47 Part B: the terminal state of one candidate outcome (B-4, 14.1 item 3, 18.4-18.6).

Pure functions; persistence is in ``persistence.champion`` (maturation) and
``persistence.split_reference`` (dated split evidence). For every evaluation and horizon
the stored bars on the registered basis decide, from the signal session through the horizon
session inclusive, in New York dates (14.1 item 3, GPT's text):

1. signal_session < execution_date <= horizon_session: UNAVAILABLE, SPLIT_IN_WINDOW.
2. Otherwise, earliest first-stored date < execution_date <= latest first-stored date:
   UNAVAILABLE, ADJUSTMENT_BASIS_UNVERIFIED.
3. Verified split coverage is required through the later of the horizon session and the
   latest first-stored date; failed or incomplete coverage gives its own reason.

The first condition takes precedence. A split is never inferred from a price change, an
ordinary correction never removes an outcome, and nothing is recomputed (Q13).

Retry policy (B-4): SPLIT_IN_WINDOW and ADJUSTMENT_BASIS_UNVERIFIED are terminal at once; a
failed or incomplete lookup stays immature (no row) and is retried on each maturation pass
for ``COVERAGE_RETRY_SESSIONS`` completed sessions after the horizon, then is terminal; a
missing horizon bar stays immature until the study's predeclared export cut
(``DOCS27_EXPORT_CUT_SESSION``, None until registration declares it), then is terminal.
Both retry endings are taken only by a post-refresh pass (20.8.2 item 2): the pass before
the forward refresh, or one whose split-lookup retry was not made for the symbol, leaves
the horizon pending.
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


def decide_state(
    *,
    signal_session: date,
    horizon_session: date,
    bars_first_stored_from: date,
    bars_first_stored_through: date,
    covering_lookup: SplitLookupEvidence | None,
    latest_lookup: SplitLookupEvidence | None,
    completed_sessions_after_horizon: int,
    lookup_retried: bool,
) -> StateDecision:
    """The 14.1 item 3 rule for a window whose bars are all stored.

    ``covering_lookup`` is the earliest verified lookup whose coverage reaches the
    required date (18.3); ``latest_lookup`` the most recent lookup of any outcome. Split
    events of an OK lookup are evidence even when its coverage is not verified, so the
    two split conditions are checked first, then coverage. ``lookup_retried``: this pass
    made the symbol's required lookup; without it, failed coverage is never exhausted.
    """
    required = required_coverage_through(horizon_session, bars_first_stored_through)
    lookup = covering_lookup if covering_lookup is not None else latest_lookup
    if lookup is None:
        return StateDecision(None, None, None, None)
    dates = lookup.execution_dates if lookup.outcome == "OK" else ()
    if any(signal_session < day <= horizon_session for day in dates):
        return StateDecision(UNAVAILABLE, SPLIT_IN_WINDOW, False, lookup)
    if any(bars_first_stored_from < day <= bars_first_stored_through for day in dates):
        return StateDecision(UNAVAILABLE, ADJUSTMENT_BASIS_UNVERIFIED, False, lookup)
    if (
        covering_lookup is not None
        and covering_lookup.verified
        and covering_lookup.coverage_through is not None
        and covering_lookup.coverage_through >= required
    ):
        return StateDecision(MATURED, None, True, covering_lookup)
    if not lookup_retried or completed_sessions_after_horizon < COVERAGE_RETRY_SESSIONS:
        return StateDecision(None, None, None, lookup)
    reason = SPLIT_COVERAGE_FAILED if lookup.outcome != "OK" else SPLIT_COVERAGE_INCOMPLETE
    return StateDecision(UNAVAILABLE, reason, None, lookup)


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
