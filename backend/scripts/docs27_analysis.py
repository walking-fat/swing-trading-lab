"""docs/27 stop-distance learning study: the registered analysis, synthetic-tested before export.

Specification: ``docs/27-stop-distance-learning-study.md`` sections 1 (items 1-9), 2, 3.1, 3.3
(analysis fixtures 1, 2, 6, 7, 8 and the release half of 9), 3.5, 4, 4.1 and 5; the W-47 design
note's appendix, B-3/F3, B-4, 12.3, 13.2, 13.3 item 3 and 14.1 items 3, 4 and 6; GPT's
implementation review round 1 (``docs/reviews/2026-12-15-docs27-analysis-build.md`` section 6,
B1 to B4) and round 2 (the B3 chronology correction; Part B rulings P3 and P5). Input: the
export described in ``scripts.docs27_schema`` plus a registration (pins) JSON. Any manifest,
hash, schema, duplicate-row or cross-file fault stops the run before any output exists (nonzero
exit).

    python -m scripts.docs27_analysis --export DIR --registration PINS --out DIR
    python -m scripts.docs27_analysis --coverage-only --export DIR --registration PINS --out DIR

The full (terminal) read runs its gates in this order and refuses at the first that fails:

1. before any data file is opened: the manifest's data cut is marked terminal, equals the
   registration's declared terminal cut and carries completion evidence under the registered
   completion criterion; the export query blob equals its pin; the git blobs of the files this
   run imports (this module, the schema, ``cp13_schema``, ``evidence_stats``) equal their pins;
2. on the metadata files only (``COVERAGE_FILES``): the calendar is complete, the cut lies at or
   after the tenth scheduled session after the 126th signal session,
   ``close_at(cut) <= maturation_completed_utc <= snapshot_utc``, and every session row names
   the pinned completeness module;
3. only then are the return-bearing files (``RETURN_BEARING_FILES``) opened, and the metadata
   projection ``outcome_meta.jsonl`` is cross-checked row for row against ``outcomes.jsonl``.

``--coverage-only`` writes only the counts that docs/27 section 5 permits. It never opens,
hashes or parses a return-bearing file, never reads an outcome value, and its output has no
return, difference, mean, bound or classification. It accepts an interim calendar prefix and
reports implementation-pin mismatches as flags, but still requires this module, the schema and
``cp13_schema`` to match their pins.

Arithmetic is exact (``fractions.Fraction`` from the stored decimal strings): ordering by
distance, group means, the statistic, every bootstrap resample and the bound. Decimal strings in
the output are rendered from those exact values (15 decimal places, half-even); the
classification always uses the unrounded values. Imported, not reimplemented:
``circular_block_plan``, ``resample_indices``, ``nearest_rank_quantile`` and
``BASIC_BOUND_LEVEL`` from ``strategy/evidence_stats.py`` (``bootstrap_comparison`` is not used).
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

from scripts import cp13_schema
from scripts import docs27_schema as ds
from scripts.cp13_schema import parse_date, sha256_file
from scripts.docs27_schema import (
    BLOCK_LENGTH,
    ELIGIBLE_STATUSES,
    HORIZONS,
    MATURITY_SESSIONS,
    MIN_CANDIDATES,
    MIN_USABLE_SESSIONS,
    OTHER_HORIZONS,
    OUTCOME_BASIS,
    PENDING,
    PRIMARY_HORIZON,
    QUARANTINED,
    REGISTRATION_VERSION,
    REJECTED,
    RESAMPLES,
    SEED,
    WINDOW_SESSIONS,
    ExportError,
    Row,
)
from swing_trading_assistant.strategy import evidence_stats
from swing_trading_assistant.strategy.evidence_stats import (
    BASIC_BOUND_LEVEL,
    circular_block_plan,
    nearest_rank_quantile,
    resample_indices,
)

DESCRIPTIVE = "descriptive, no decision attached"
INCOMPLETE = "INCOMPLETE"
LEARNING_SIGNAL = "LEARNING SIGNAL"
NO_LEARNING_SIGNAL = "NO LEARNING SIGNAL"
NEW_YORK = ZoneInfo("America/New_York")
# The earliest scheduled regular close (13:00 New York on early-close days). A close_at before
# it cannot be a session's close: it would make a snapshot taken before the real close look
# complete (B1).
EARLIEST_CLOSE_HOUR = 13


class RefusedError(ExportError):
    """The requested read is not permitted on this export (nothing is written)."""


# ======================================================================== session reasons
# One fixed order: the first reason present is the session's deterministic primary reason.

R_NOT_SCHEDULED = "NOT_YET_SCHEDULED"
R_AFTER_CUT = "AFTER_DATA_CUT"
R_NO_RELEASE = "NO_RELEASE"
R_RELEASE_CONFLICT = "RELEASE_DUAL_SOURCE_CONFLICT"
R_POLICY = "RELEASE_POLICY_MISMATCH"
R_HASH = "RELEASE_DECISION_HASH_UNVERIFIED"
R_MEMBERSHIP = "RELEASE_MEMBERSHIP_UNVERIFIED"
R_RESEARCH = "RESEARCH_POPULATION_INCOMPLETE"
R_MODULE = "STUDY_COMPLETENESS_FAILED"
R_COMPLETENESS_EVIDENCE = "COMPLETENESS_EVIDENCE_INCONSISTENT"
R_CUT_MARKER = "CUT_MARKER_MISSING"
R_CUT_PROVENANCE = "CUT_PROVENANCE_UNDEMONSTRATED"
R_SIGNAL_REVISION = "SIGNAL_REVISION_UNVERIFIED"
R_QUARANTINED = "QUARANTINED_MEMBER"
R_IDENTITY = "IDENTITY_MISMATCH"
R_MISSING_EVALUATION = "MEMBER_EVALUATION_MISSING"
R_DUPLICATE = "DUPLICATE_EVALUATION"
R_NONMEMBER = "NONMEMBER_EVALUATION"
R_STATUS = "EVALUATION_STATUS_INCONSISTENT"
R_UNIVERSE_VERSION = "UNIVERSE_VERSION_MISMATCH"
R_ORIGIN = "ORIGIN_MISMATCH"
R_EXCLUSION = "CANDIDATE_EXCLUSION_MISMATCH"
R_PRICES = "INVALID_CANDIDATE_PRICES"
R_FEW = "FEWER_THAN_SIX_CANDIDATES"
R_OUTCOME = "PRIMARY_GROUP_OUTCOME_MISSING"

REASON_ORDER = (
    R_NOT_SCHEDULED,
    R_AFTER_CUT,
    R_NO_RELEASE,
    R_RELEASE_CONFLICT,
    R_POLICY,
    R_HASH,
    R_MEMBERSHIP,
    R_RESEARCH,
    R_MODULE,
    R_COMPLETENESS_EVIDENCE,
    R_CUT_MARKER,
    R_CUT_PROVENANCE,
    R_SIGNAL_REVISION,
    R_QUARANTINED,
    R_IDENTITY,
    R_MISSING_EVALUATION,
    R_DUPLICATE,
    R_NONMEMBER,
    R_STATUS,
    R_UNIVERSE_VERSION,
    R_ORIGIN,
    R_EXCLUSION,
    R_PRICES,
    R_FEW,
    R_OUTCOME,
)
STRUCTURAL_REASONS = REASON_ORDER[:-1]  # conditions (a) to (d); (e) is R_OUTCOME

# Outcome observation states (per candidate and horizon).
PRESENT = "PRESENT"
UNAVAILABLE = "UNAVAILABLE"  # a stored UNAVAILABLE state row, with its stored reason
IMMATURE = "IMMATURE"  # horizon session after the data cut
NO_STATE = "NO_STATE"  # mature, no state row and no outcome row: reason UNKNOWN, never inferred
INVALID = "INVALID"  # contradictory, unverified or non-matching evidence, with its reason
OBSERVATION_STATES = (PRESENT, UNAVAILABLE, IMMATURE, NO_STATE, INVALID)

# INVALID reasons of a MATURED state row (B2, B3), in the order they are checked.
O_BASIS = "ADJUSTMENT_BASIS_MISMATCH"
O_MATURED_WITH_REASON = "MATURED_WITH_REASON"
O_REVISION = "MATERIALISATION_REVISION_UNVERIFIED"
O_LOOKUP_MISSING = "SPLIT_LOOKUP_MISSING"
O_LOOKUP_UNVERIFIED = "SPLIT_LOOKUP_UNVERIFIED"
O_VINTAGE_UNVERIFIED = "ADJUSTMENT_VINTAGE_UNVERIFIED"
O_EVIDENCE_MISSING = "VERIFICATION_EVIDENCE_MISSING"
O_REVISION_COUNT = "CLOSE_REVISION_COUNT_INVALID"
O_BAR_EVIDENCE_INCOMPLETE = "SOURCE_BAR_EVIDENCE_INCOMPLETE"
O_FIRST_STORED = "FIRST_STORED_DATES_INCONSISTENT"
O_REQUIRED_UNDERSTATED = "REQUIRED_COVERAGE_UNDERSTATED"
O_COVERAGE_START = "SPLIT_COVERAGE_STARTS_AFTER_SIGNAL"
O_COVERAGE_SHORT = "SPLIT_COVERAGE_INSUFFICIENT"
O_RECORDED_EARLY = "RECORDED_BEFORE_HORIZON_CLOSE"
O_NO_OUTCOME = "MATURED_WITHOUT_OUTCOME"
O_WRONG_BASIS = "WRONG_BASIS"
O_WRONG_SIGNAL = "WRONG_SIGNAL_SESSION"
O_WRONG_MATURITY = "WRONG_MATURITY_SESSION"
O_BAR_MISMATCH = "SOURCE_BAR_EVIDENCE_MISMATCH"
O_SIGNAL_BAR_MISMATCH = "SIGNAL_BAR_MISMATCH"
# P5: the signal-bar lineage is null or empty; repeats a hash; or its element 0 is not the
# outcome's original signal-bar hash.
O_SIGNAL_LINEAGE_MISSING = "SIGNAL_LINEAGE_MISSING"
O_SIGNAL_LINEAGE_DUPLICATE = "SIGNAL_LINEAGE_DUPLICATE"
O_SIGNAL_LINEAGE_NOT_ORIGINAL = "SIGNAL_LINEAGE_NOT_ORIGINAL"


# ============================================================================ registration


@dataclass(frozen=True, slots=True)
class Registration:
    registration_commit: str
    identity: tuple[str, str, str, str]
    universe_policy_version: str
    origin_tier_policy_version: str | None
    exclusion_policy_version: str
    exclusion_reason_code: str
    exclusion_effective_session: date
    excluded_symbols: frozenset[str]
    adjustment_basis: str
    window_first_signal_session: date
    terminal_cut: tuple[str, date] | None
    cut_completion_criterion: str
    signal_revisions: Mapping[str, str]
    materialisation_revisions: Mapping[str, str]
    implementation_pins: Mapping[str, str]
    sha256: str


def _pin(data: Mapping[str, Any], key: str, where: str = "registration") -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or value.strip().lower() == PENDING:
        raise ExportError(f"{where}: {key} must be a registered non-empty value")
    return value


def _revision_map(value: Any, side: str) -> dict[str, str]:
    """One side of ``equivalent_revisions``: revision -> documented assessment reference."""
    if not isinstance(value, dict):
        raise ExportError(f"registration: equivalent_revisions.{side} must be an object")
    out: dict[str, str] = {}
    for revision, reference in value.items():
        if (
            not isinstance(revision, str)
            or not revision.strip()
            or revision.strip().upper() == "UNKNOWN"
            or revision.strip().lower() == PENDING
        ):
            raise ExportError(
                f"registration: equivalent_revisions.{side}: {revision!r} is not a revision"
            )
        if (
            not isinstance(reference, str)
            or not reference.strip()
            or reference.strip().lower() == PENDING
        ):
            raise ExportError(
                f"registration: equivalent_revisions.{side}.{revision} needs the reference of"
                " its documented equivalence assessment"
            )
        out[revision] = reference
    return out


def load_registration(path: Path) -> Registration:
    try:
        raw_bytes = path.read_bytes()
        data = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise ExportError(f"registration: unreadable ({error})") from error
    if not isinstance(data, dict) or set(data) != set(ds.REGISTRATION_KEYS):
        raise ExportError(f"registration: keys must be exactly {sorted(ds.REGISTRATION_KEYS)}")
    if data["registration_version"] != REGISTRATION_VERSION:
        raise ExportError(f"registration: registration_version must be {REGISTRATION_VERSION}")
    commit = _pin(data, "registration_commit")
    if not ds.is_commit(commit):
        raise ExportError("registration: registration_commit must be 40 lowercase hex")
    origin = data["origin_tier_policy_version"]
    if origin is not None:
        origin = _pin(data, "origin_tier_policy_version")
    exclusion = data["candidate_exclusion"]
    keys = {"policy_version", "reason_code", "effective_signal_session", "excluded_symbols"}
    if not isinstance(exclusion, dict) or set(exclusion) != keys:
        raise ExportError(f"registration: candidate_exclusion keys must be {sorted(keys)}")
    symbols = exclusion["excluded_symbols"]
    if not isinstance(symbols, list) or any(not isinstance(s, str) or not s for s in symbols):
        raise ExportError("registration: excluded_symbols must be a list of symbols")
    try:
        effective = parse_date(exclusion["effective_signal_session"])
        first = parse_date(data["window_first_signal_session"])
    except ValueError as error:
        raise ExportError(f"registration: {error}") from error
    cut = data["terminal_data_cut"]
    terminal: tuple[str, date] | None = None
    if cut is not None:
        if not isinstance(cut, dict) or set(cut) != {"cut_id", "cut_session"}:
            raise ExportError("registration: terminal_data_cut must be {cut_id, cut_session}")
        try:
            terminal = (_pin(cut, "cut_id", "terminal_data_cut"), parse_date(cut["cut_session"]))
        except ValueError as error:
            raise ExportError(f"registration: terminal_data_cut: {error}") from error
    revisions = data["equivalent_revisions"]
    if not isinstance(revisions, dict) or set(revisions) != {"signal", "materialisation"}:
        raise ExportError("registration: equivalent_revisions must be {signal, materialisation}")
    pins = data["implementation_pins"]
    if not isinstance(pins, dict) or set(pins) != set(ds.IMPLEMENTATION_PIN_KEYS):
        raise ExportError(
            f"registration: implementation_pins keys must be {sorted(ds.IMPLEMENTATION_PIN_KEYS)}"
        )
    for name, blob in pins.items():
        if not ds.is_commit(blob):
            raise ExportError(f"registration: implementation_pins.{name} must be a 40-hex blob")
    return Registration(
        registration_commit=commit,
        identity=(
            _pin(data, "strategy_id"),
            _pin(data, "strategy_version"),
            _pin(data, "parameter_hash"),
            _pin(data, "code_hash"),
        ),
        universe_policy_version=_pin(data, "universe_policy_version"),
        origin_tier_policy_version=origin,
        exclusion_policy_version=_pin(exclusion, "policy_version", "candidate_exclusion"),
        exclusion_reason_code=_pin(exclusion, "reason_code", "candidate_exclusion"),
        exclusion_effective_session=effective,
        excluded_symbols=frozenset(symbols),
        adjustment_basis=_pin(data, "adjustment_basis"),
        window_first_signal_session=first,
        terminal_cut=terminal,
        cut_completion_criterion=_pin(data, "cut_completion_criterion"),
        signal_revisions=_revision_map(revisions["signal"], "signal"),
        materialisation_revisions=_revision_map(revisions["materialisation"], "materialisation"),
        implementation_pins=dict(sorted(pins.items())),
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


# ================================================================== implementation identity


def git_blob_id(path: Path) -> str:
    """The git blob id of a file's bytes: sha1 of ``b"blob <len>\\0" + content``."""
    data = path.read_bytes()
    header = b"blob " + str(len(data)).encode("ascii") + b"\0"
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def implementation_files() -> dict[str, Path]:
    """The files this run imports and executes, by implementation-pin name (B2)."""
    return {
        "docs27_analysis": Path(__file__).resolve(),
        "docs27_schema": Path(ds.__file__).resolve(),
        "cp13_schema": Path(cp13_schema.__file__).resolve(),
        "evidence_stats": Path(evidence_stats.__file__).resolve(),
    }


# A coverage-only run executes no bootstrap: it still requires these three to match.
COVERAGE_SELF_CHECK = ("docs27_analysis", "docs27_schema", "cp13_schema")


def self_check(registration: Registration) -> dict[str, dict[str, Any]]:
    """Pinned versus actual git blob of every file this run imports."""
    out: dict[str, dict[str, Any]] = {}
    for name, path in implementation_files().items():
        actual = git_blob_id(path)
        pinned = registration.implementation_pins[name]
        out[name] = {"pinned": pinned, "actual": actual, "match": actual == pinned}
    return out


def _require_self_check(registration: Registration, names: Sequence[str]) -> None:
    checks = self_check(registration)
    failed = [name for name in names if not checks[name]["match"]]
    if failed:
        raise RefusedError(
            f"implementation pins do not match the files this run executes: {failed}"
        )


def implementation_report(
    manifest: Mapping[str, Any], sessions: Sequence[Row], registration: Registration
) -> dict[str, Any]:
    """Every implementation pin against what this run executes or the export reports."""
    pins = registration.implementation_pins
    blobs = Counter(row["completeness_module_blob"] for row in sessions)
    matching = blobs[pins["completeness_module"]]
    return {
        "executed": self_check(registration),
        "export_query": {
            "pinned": pins["export_query"],
            "manifest": manifest["export_query_blob"],
            "match": manifest["export_query_blob"] == pins["export_query"],
        },
        "completeness_module": {
            "pinned": pins["completeness_module"],
            "sessions_matching": matching,
            "sessions_not_matching": sum(blobs.values()) - matching,
        },
    }


# ================================================================================ calendar


class Calendar:
    """The fixed 126-session study calendar plus the following sessions the export supplies.

    An interim export may supply only a verified prefix (positions 1..k, k < 126) while
    market_sessions does not yet hold the whole window; positions after k are then not yet
    scheduled. The terminal read requires the complete calendar (``complete``).
    """

    def __init__(self, rows: Sequence[Row], registration: Registration, cut: date) -> None:
        if not rows:
            raise ExportError("calendar.jsonl: empty")
        self.dates: tuple[date, ...] = tuple(row["session_date"] for row in rows)
        self.index = {value: position for position, value in enumerate(self.dates)}
        self.close_at: dict[date, datetime] = {row["session_date"]: row["close_at"] for row in rows}
        if self.dates[0] != registration.window_first_signal_session:
            raise ExportError("calendar.jsonl: does not start at the registered first session")
        positions = [row["position"] for row in rows]
        if len(rows) >= WINDOW_SESSIONS:
            expected: list[int | None] = list(range(1, WINDOW_SESSIONS + 1))
            expected += [None] * (len(rows) - WINDOW_SESSIONS)
        else:
            expected = list(range(1, len(rows) + 1))
        if positions != expected:
            raise ExportError(
                "calendar.jsonl: positions must be 1..126 then null, or an interim prefix 1..k"
            )
        previous: datetime | None = None
        for row in rows:
            close = row["close_at"]
            local = close.astimezone(NEW_YORK)
            if local.date() != row["session_date"] or local.hour < EARLIEST_CLOSE_HOUR:
                raise ExportError(
                    f"calendar.jsonl: close_at of {row['session_date']} is not a close on that"
                    " New York date"
                )
            if previous is not None and close <= previous:
                raise ExportError("calendar.jsonl: close_at must increase strictly")
            previous = close
        if cut not in self.index:
            raise ExportError("calendar.jsonl: the data cut session is not a calendar session")
        self.window = self.dates[:WINDOW_SESSIONS]
        self.complete = len(self.window) == WINDOW_SESSIONS
        self.cut = cut

    def after(self, session: date, steps: int) -> date | None:
        position = self.index.get(session)
        if position is None or position + steps >= len(self.dates):
            return None
        return self.dates[position + steps]

    def maturity_session(self) -> date | None:
        if not self.complete:
            return None
        return self.after(self.window[-1], MATURITY_SESSIONS)


# ============================================================================= observations


@dataclass(frozen=True, slots=True)
class Observation:
    state: str
    reason: str | None = None
    value: Fraction | None = None
    # P5: PRESENT on an evaluation that hashed a recorded revision of the original signal bar
    # (its signal_bar_hash is in the lineage but is not element 0). Counted, never valued.
    revised_signal_payload: bool = False


def _verification_fault(
    state: Row, signal: date, horizon_session: date, horizon: int, calendar: Calendar
) -> str | None:
    """B3: the adjustment and coverage evidence of a MATURED state, checked as far as the
    export lets the analysis check it (the provider lookup itself is not repeated).

    PRESENT needs: a split-lookup identity; affirmative lookup and vintage verification;
    first-stored dates consistent with the window; ``required_coverage_through`` on or after
    both the horizon session and the latest first-stored date; split coverage from on or before
    the signal session (or, with a null start, the explicit ``FULL_SYMBOL_HISTORY`` scope of an
    unfiltered lookup, P3) through at least that requirement; horizon + 1 source-bar hashes; and
    a state recorded no earlier than the horizon session's close.
    """
    if state["split_lookup_id"] is None:
        return O_LOOKUP_MISSING
    if state["split_lookup_verified"] is not True:
        return O_LOOKUP_UNVERIFIED
    if state["adjustment_vintage_verified"] is not True:
        return O_VINTAGE_UNVERIFIED
    # P3: a null coverage start is evidence only under the explicit full-history scope; with a
    # null scope it is missing evidence, never a pass.
    full_history = state["split_coverage_scope"] == ds.FULL_SYMBOL_HISTORY
    if state["split_coverage_from"] is None and not full_history:
        return O_EVIDENCE_MISSING
    needed = (
        "split_coverage_through",
        "bars_first_stored_from",
        "bars_first_stored_through",
        "required_coverage_through",
        "source_bar_hashes",
        "close_revision_count",
        "evidence_cutoff",
    )
    if any(state[name] is None for name in needed):
        return O_EVIDENCE_MISSING
    if state["close_revision_count"] < 0:
        return O_REVISION_COUNT
    if len(state["source_bar_hashes"]) != horizon + 1:
        return O_BAR_EVIDENCE_INCOMPLETE
    first_from, first_through = state["bars_first_stored_from"], state["bars_first_stored_through"]
    # A bar is first stored on or after its own session: the earliest no sooner than the signal
    # session, the latest no sooner than the horizon session.
    if first_from < signal or first_from > first_through or first_through < horizon_session:
        return O_FIRST_STORED
    required = state["required_coverage_through"]
    if required < horizon_session or required < first_through:
        return O_REQUIRED_UNDERSTATED
    # A start date is checked whatever the scope: FULL_SYMBOL_HISTORY with a start after the
    # signal session is a contradiction.
    if state["split_coverage_from"] is not None and state["split_coverage_from"] > signal:
        return O_COVERAGE_START
    if state["split_coverage_through"] < required:
        return O_COVERAGE_SHORT
    if state["recorded_at"] < calendar.close_at[horizon_session]:
        return O_RECORDED_EARLY
    return None


def observe(
    evaluation: Row,
    horizon: int,
    outcome: Row | None,
    state: Row | None,
    calendar: Calendar,
    registration: Registration,
    value: Fraction | None = None,
) -> Observation:
    """One candidate's outcome at one horizon (docs/27 3.1 (e); W-47 B-4, Q13; B2, B3).

    ``outcome`` is the ``outcome_meta.jsonl`` row (no price or return); ``value`` is the stored
    close_return, given only by the terminal read. A mature horizon with neither a state row nor
    an outcome row is NO_STATE with reason UNKNOWN: the reason for an absent row is never
    inferred (12.3). An UNAVAILABLE state keeps its stored reason and stays apart from IMMATURE.
    Only an outcome on the exact registered maturity session counts: an outcome observed through
    any other session (the eleventh, say) is INVALID and never substitutes. A MATURED state is
    PRESENT only with a verified materialisation revision (B2) and affirmative, consistent
    adjustment evidence (B3); otherwise INVALID with its reason. Round 2: neither the state nor
    the outcome may predate the latest first-stored date of a source bar, and an evaluation's
    signal-bar hash must be non-null and lie in the state's signal-bar lineage, whose element 0
    is the outcome's original signal-bar hash (P5).
    """
    signal = evaluation["signal_session"]
    expected = calendar.after(signal, horizon)
    if expected is None or expected > calendar.cut:
        if outcome is not None or state is not None:
            return Observation(INVALID, "ROW_FOR_IMMATURE_HORIZON")
        return Observation(IMMATURE)
    if state is None:
        if outcome is None:
            return Observation(NO_STATE, "UNKNOWN")
        return Observation(INVALID, "OUTCOME_WITHOUT_STATE")
    if state["state"] == "UNAVAILABLE":
        # Q13/F4: the stored reason is kept whatever the basis or other evidence columns hold.
        if outcome is not None:
            return Observation(INVALID, "OUTCOME_WITH_UNAVAILABLE_STATE")
        if state["reason"] is None:
            return Observation(INVALID, "UNAVAILABLE_WITHOUT_REASON")
        return Observation(UNAVAILABLE, state["reason"])
    if state["adjustment_basis"] != registration.adjustment_basis:  # MATURED: null or wrong
        return Observation(INVALID, O_BASIS)
    if state["reason"] is not None:
        return Observation(INVALID, O_MATURED_WITH_REASON)
    revision = state["deployed_revision_at_materialisation"]
    if revision is None or revision not in registration.materialisation_revisions:
        return Observation(INVALID, O_REVISION)
    fault = _verification_fault(state, signal, expected, horizon, calendar)
    if fault is not None:
        return Observation(INVALID, fault)
    if outcome is None:
        return Observation(INVALID, O_NO_OUTCOME)
    # B3 chronology (round 2): an outcome and its verification state cannot have been recorded
    # before the New York date on which one of its source bars was first stored.
    if (
        state["bars_first_stored_through"]
        > min(state["recorded_at"], outcome["created_at"]).astimezone(NEW_YORK).date()
    ):
        return Observation(INVALID, O_FIRST_STORED)
    if outcome["basis"] != OUTCOME_BASIS:
        return Observation(INVALID, O_WRONG_BASIS)
    if outcome["signal_session"] != signal:
        return Observation(INVALID, O_WRONG_SIGNAL)
    if outcome["observed_through_session"] != expected:
        return Observation(INVALID, O_WRONG_MATURITY)
    if outcome["source_bar_hashes"] != state["source_bar_hashes"]:
        return Observation(INVALID, O_BAR_MISMATCH)
    signal_bar = evaluation["signal_bar_hash"]
    # P5: the outcome rests on the original stored signal bar (lineage element 0); the
    # evaluation may have hashed that bar or one of its recorded revisions. A null evaluation
    # hash is not exempt: the lineage is still checked, and the null is never a member of it
    # (lineage elements are sha256 strings), so it is SIGNAL_BAR_MISMATCH.
    lineage = state["signal_bar_lineage_hashes"]
    if not lineage:
        return Observation(INVALID, O_SIGNAL_LINEAGE_MISSING)
    if len(set(lineage)) != len(lineage):
        return Observation(INVALID, O_SIGNAL_LINEAGE_DUPLICATE)
    if lineage[0] != state["source_bar_hashes"][0]:
        return Observation(INVALID, O_SIGNAL_LINEAGE_NOT_ORIGINAL)
    if signal_bar not in lineage:
        return Observation(INVALID, O_SIGNAL_BAR_MISMATCH)
    return Observation(PRESENT, None, value, revised_signal_payload=signal_bar != lineage[0])


# ================================================================================= sessions


def planned_distance(entry_trigger: Decimal, initial_stop: Decimal) -> Fraction:
    """docs/27 section 1 item 2: (entry_trigger - initial_stop) / entry_trigger, exactly.

    Never the stored priority ``stop_distance_fraction`` (which uses maximum_entry).
    """
    trigger = Fraction(entry_trigger)
    return (trigger - Fraction(initial_stop)) / trigger


def group_of(rank: int, count: int) -> int:
    """docs/27 section 1 item 3: floor(3 x (r - 1) / n) for one-based rank r of n."""
    if not 1 <= rank <= count:
        raise ValueError("rank out of range")
    return (3 * (rank - 1)) // count


@dataclass(slots=True)
class Candidate:
    row: Row
    distance: Fraction
    rank: int
    group: int
    observations: dict[int, Observation] = field(default_factory=dict)

    @property
    def symbol(self) -> str:
        return str(self.row["symbol"])


@dataclass(slots=True)
class SessionResult:
    position: int
    signal_session: date | None  # None: a position not yet scheduled (interim calendar prefix)
    operating_state: str
    deployed_revision_at_signal: str | None
    reasons: list[str]
    candidate_count: int
    identity_mismatches: int
    candidates: list[Candidate]  # grouped candidates (empty when the session is not grouped)
    grouped: bool
    usable: bool
    difference: Fraction | None
    in_export: bool
    module_failures: tuple[str, ...] = ()

    @property
    def primary_reason(self) -> str | None:
        return self.reasons[0] if self.reasons else None

    @property
    def day(self) -> date:
        if self.signal_session is None:
            raise ValueError(f"position {self.position} is not scheduled")
        return self.signal_session

    def group(self, number: int) -> list[Candidate]:
        return [c for c in self.candidates if c.group == number]


def _identity(row: Row) -> tuple[str, str, str, str]:
    return (row["strategy_id"], row["strategy_version"], row["parameter_hash"], row["code_hash"])


def _mean(values: Sequence[Fraction]) -> Fraction:
    total = Fraction(0)
    for value in values:
        total += value
    return total / len(values)


def _session_reasons(
    session: Row,
    members: Sequence[Row],
    evaluations: Sequence[Row],
    registration: Registration,
) -> tuple[set[str], list[Row], int]:
    """Conditions (a) to (c) and the section 4/4.1 identity checks for one session.

    Returns the reasons found, the setup-qualified candidates under the registered identity,
    and the number of evaluations under any other identity.
    """
    reasons: set[str] = set()
    if session["release_source"] is None:
        reasons.add(R_NO_RELEASE)
    if session["release_dual_source_conflict"]:
        reasons.add(R_RELEASE_CONFLICT)
    policy = session["release_policy_version"]
    decision_hash = session["release_decision_hash"]
    if session["release_source"] is not None and policy != registration.universe_policy_version:
        reasons.add(R_POLICY)
    if session["release_source"] is not None and (
        decision_hash is None or not session["release_decision_hash_verified"]
    ):
        reasons.add(R_HASH)
    if session["release_source"] is not None and not session["release_membership_verified"]:
        reasons.add(R_MEMBERSHIP)
    if not session["research_population_complete"]:
        reasons.add(R_RESEARCH)
    if not session["study_session_complete"]:
        reasons.add(R_MODULE)
    if (
        session["required_member_count"] != len(members)
        or session["study_session_complete"] == bool(session["completeness_failures"])
        or (session["release_source"] is None and members)
    ):
        reasons.add(R_COMPLETENESS_EVIDENCE)
    # docs/27 sections 4 and 4.1, W-47 14.1 item 6: the deployed revision at signal must be on
    # the immutable cut marker and the cut's provenance demonstrated; otherwise unavailable.
    revision = session["deployed_revision_at_signal"]
    if revision is None or session["cut_mode"] is None:  # no (or a partial) cut marker
        reasons.add(R_CUT_MARKER)
    if revision is not None and revision not in registration.signal_revisions:
        # B2: the revision must be demonstrated equivalent to the registered evaluator and
        # population rules (a documented assessment in the registration); else unavailable.
        reasons.add(R_SIGNAL_REVISION)
    if session["cut_provenance_demonstrated"] is not True:
        reasons.add(R_CUT_PROVENANCE)
    if session["quarantined_member_count"] > 0:
        reasons.add(R_QUARANTINED)

    registered = [e for e in evaluations if _identity(e) == registration.identity]
    foreign = len(evaluations) - len(registered)
    if foreign:
        reasons.add(R_IDENTITY)
    by_symbol: dict[str, int] = Counter(e["symbol"] for e in registered)
    by_instrument: dict[str, int] = Counter(e["instrument_id"] for e in registered)
    if any(n > 1 for n in by_symbol.values()) or any(n > 1 for n in by_instrument.values()):
        reasons.add(R_DUPLICATE)
    member_symbols = {m["symbol"] for m in members}
    if member_symbols - set(by_symbol):
        reasons.add(R_MISSING_EVALUATION)
    if set(by_symbol) - member_symbols:
        reasons.add(R_NONMEMBER)
    expected_version = (
        None if policy is None or decision_hash is None else f"{policy}:{decision_hash[:12]}"
    )
    candidates: list[Row] = []
    for e in registered:
        status = e["status"]
        if status == QUARANTINED:
            reasons.add(R_QUARANTINED)
        elif status in ELIGIBLE_STATUSES:
            if not e["candidate_present"]:
                reasons.add(R_STATUS)
        elif status == REJECTED:
            if e["candidate_present"]:
                reasons.add(R_STATUS)
        else:
            reasons.add(R_STATUS)
        if expected_version is not None and e["universe_version"] != expected_version:
            reasons.add(R_UNIVERSE_VERSION)
        if registration.origin_tier_policy_version is not None and policy is not None:
            origin = e["universe_origin"]
            if not isinstance(origin, dict) or (
                origin.get("universe_policy_version") != policy
                or origin.get("universe_decision_hash") != decision_hash
                or origin.get("tier_policy_version") != registration.origin_tier_policy_version
            ):
                reasons.add(R_ORIGIN)
        excluded = (
            e["symbol"] in registration.excluded_symbols
            and e["signal_session"] >= registration.exclusion_effective_session
        )
        if excluded:
            expected_exclusion = {
                "policy_version": registration.exclusion_policy_version,
                "reason_code": registration.exclusion_reason_code,
                "effective_signal_session": registration.exclusion_effective_session.isoformat(),
            }
            if e["candidate_exclusion"] != expected_exclusion or e["candidate_present"]:
                reasons.add(R_EXCLUSION)
        elif e["candidate_exclusion"] is not None:
            reasons.add(R_EXCLUSION)
        if status in ELIGIBLE_STATUSES and e["candidate_present"] and not excluded:
            candidates.append(e)
    for c in candidates:
        trigger, stop = c["entry_trigger"], c["initial_stop"]
        if trigger is None or stop is None or not (0 < stop < trigger):
            reasons.add(R_PRICES)
    if len(candidates) < MIN_CANDIDATES:
        reasons.add(R_FEW)
    return reasons, candidates, foreign


def _ordered(reasons: Iterable[str]) -> list[str]:
    found = set(reasons)
    return [reason for reason in REASON_ORDER if reason in found]


def outcome_values(files: Mapping[str, list[Row]]) -> dict[tuple[str, int], Fraction]:
    """The stored close_return of each outcome row, exactly (terminal read only)."""
    return {
        (r["evaluation_id"], r["horizon_sessions"]): Fraction(r["close_return"])
        for r in files["outcomes.jsonl"]
    }


def _not_in_export(position: int, day: date | None, reason: str) -> SessionResult:
    return SessionResult(
        position, day, "UNKNOWN", None, [reason], 0, 0, [], False, False, None, False
    )


def build_sessions(
    calendar: Calendar,
    files: Mapping[str, list[Row]],
    registration: Registration,
    *,
    with_values: bool,
) -> list[SessionResult]:
    """Every calendar position, grouped and observed. ``with_values`` (terminal read only)
    reads the stored returns from ``outcomes.jsonl``; without it that file is never touched."""
    values = outcome_values(files) if with_values else {}
    sessions = {row["signal_session"]: row for row in files["sessions.jsonl"]}
    members: dict[date, list[Row]] = defaultdict(list)
    for row in files["members.jsonl"]:
        members[row["signal_session"]].append(row)
    evaluations: dict[date, list[Row]] = defaultdict(list)
    for row in files["evaluations.jsonl"]:
        evaluations[row["signal_session"]].append(row)
    outcomes = {(r["evaluation_id"], r["horizon_sessions"]): r for r in files["outcome_meta.jsonl"]}
    states = {(r["evaluation_id"], r["horizon_sessions"]): r for r in files["outcome_states.jsonl"]}

    results: list[SessionResult] = []
    for position in range(1, WINDOW_SESSIONS + 1):
        if position > len(calendar.window):  # interim prefix: not yet in market_sessions
            results.append(_not_in_export(position, None, R_NOT_SCHEDULED))
            continue
        day = calendar.window[position - 1]
        session = sessions.get(day)
        if session is None:  # after the data cut (checked in validate_export)
            results.append(_not_in_export(position, day, R_AFTER_CUT))
            continue
        reasons, raw_candidates, foreign = _session_reasons(
            session, members[day], evaluations[day], registration
        )
        grouped = not (reasons & set(STRUCTURAL_REASONS))
        candidates: list[Candidate] = []
        if grouped:
            # (c)/(d): every candidate has a valid distance; groups are frozen here, from the
            # complete signal-time population, before any outcome is looked at.
            keyed = sorted(
                raw_candidates,
                key=lambda e: (
                    planned_distance(e["entry_trigger"], e["initial_stop"]),
                    e["symbol"],
                ),
            )
            n = len(keyed)
            candidates = [
                Candidate(
                    e, planned_distance(e["entry_trigger"], e["initial_stop"]), r, group_of(r, n)
                )
                for r, e in enumerate(keyed, start=1)
            ]
            for c in candidates:
                eid = c.row["evaluation_id"]
                for horizon in HORIZONS:
                    c.observations[horizon] = observe(
                        c.row,
                        horizon,
                        outcomes.get((eid, horizon)),
                        states.get((eid, horizon)),
                        calendar,
                        registration,
                        values.get((eid, horizon)),
                    )
            primary = [c for c in candidates if c.group in (0, 2)]
            if any(c.observations[PRIMARY_HORIZON].state != PRESENT for c in primary):
                reasons.add(R_OUTCOME)
        ordered = _ordered(reasons)
        usable = grouped and not ordered
        difference = None
        if usable and with_values:
            difference = _paired_difference(candidates, PRIMARY_HORIZON)
        results.append(
            SessionResult(
                position=position,
                signal_session=day,
                operating_state=session["operating_state"],
                deployed_revision_at_signal=session["deployed_revision_at_signal"],
                reasons=ordered,
                candidate_count=len(raw_candidates),
                identity_mismatches=foreign,
                candidates=candidates,
                grouped=grouped,
                usable=usable,
                difference=difference,
                in_export=True,
                module_failures=tuple(session["completeness_failures"]),
            )
        )
    return results


def _paired_difference(
    candidates: Sequence[Candidate],
    horizon: int,
    member: Callable[[Candidate], bool] = lambda c: True,
) -> Fraction | None:
    """Mean outcome of group 0 minus mean outcome of group 2 (original groups only)."""
    sides: list[list[Fraction]] = [[], []]
    for c in candidates:
        if c.group == 1 or not member(c):
            continue
        observation = c.observations[horizon]
        if observation.state != PRESENT or observation.value is None:
            return None
        sides[0 if c.group == 0 else 1].append(observation.value)
    if not sides[0] or not sides[1]:
        return None
    return _mean(sides[0]) - _mean(sides[1])


# ============================================================================ validation


def cut_completion(
    manifest: Mapping[str, Any], calendar: Calendar, registration: Registration
) -> str:
    """B1: is the declared cut complete at the snapshot under the registered criterion?

    COMPLETE needs completion evidence whose criterion equals the registration pin and
    ``close_at(cut) <= maturation_completed_utc <= snapshot_utc``. Missing outcomes never enter.
    """
    completion = manifest["data_cut"]["completion"]
    if completion is None:
        return "NO_COMPLETION_EVIDENCE"
    if completion["criterion"] != registration.cut_completion_criterion:
        return "CRITERION_MISMATCH"
    close = calendar.close_at[calendar.cut]
    completed = completion["maturation_completed_utc"]
    snapshot = manifest["snapshot_utc"]
    if snapshot < close:
        return "SNAPSHOT_BEFORE_CUT_CLOSE"
    if completed < close:
        return "MATURATION_COMPLETED_BEFORE_CUT_CLOSE"
    if completed > snapshot:
        return "SNAPSHOT_BEFORE_MATURATION_COMPLETED"
    return "COMPLETE"


def validate_export(
    manifest: Mapping[str, Any],
    files: Mapping[str, list[Row]],
    registration: Registration,
    *,
    full: bool,
) -> Calendar:
    """Cross-file consistency of the metadata files (``COVERAGE_FILES``) and, for the terminal
    read (``full``), the calendar and cut-completion gates (B1) and the completeness-module pin
    (B2). Reads no return-bearing file. A data fault stops the run; a failed gate refuses it."""
    cut = manifest["data_cut"]["cut_session"]
    snapshot = manifest["snapshot_utc"]
    calendar = Calendar(files["calendar.jsonl"], registration, cut)
    # Terminal gates first (B1, B2): nothing else of the export is examined before them.
    if full:
        maturity = calendar.maturity_session()
        if not calendar.complete or maturity is None or cut < maturity:
            raise RefusedError(
                "the data cut is before the tenth session after the 126th signal session, or"
                " the calendar does not yet reach it"
            )
        completion = cut_completion(manifest, calendar, registration)
        if completion != "COMPLETE":
            raise RefusedError(f"the registered terminal cut is not complete: {completion}")
        pinned = registration.implementation_pins["completeness_module"]
        if any(row["completeness_module_blob"] != pinned for row in files["sessions.jsonl"]):
            raise RefusedError("a session's completeness verdict is not from the pinned module")
    in_cut = [d for d in calendar.window if d <= cut]
    sessions = files["sessions.jsonl"]
    if [r["signal_session"] for r in sessions] != in_cut:
        raise ExportError(
            "sessions.jsonl: must hold exactly one row per window session on or before the cut"
        )
    for row in sessions:
        if row["position"] != calendar.window.index(row["signal_session"]) + 1:
            raise ExportError(f"sessions.jsonl: wrong position for {row['signal_session']}")
    in_cut_set = set(in_cut)
    for name in ("members.jsonl", "evaluations.jsonl"):
        for row in files[name]:
            if row["signal_session"] not in in_cut_set:
                raise ExportError(f"{name}: row for a session outside the window or the cut")
    for row in files["evaluations.jsonl"]:
        if row["created_at"] > snapshot:
            raise ExportError("evaluations.jsonl: created after the snapshot")
    evaluation_ids = {row["evaluation_id"] for row in files["evaluations.jsonl"]}
    for name, stamp in (
        ("outcome_meta.jsonl", "created_at"),
        ("outcome_states.jsonl", "recorded_at"),
    ):
        for row in files[name]:
            if row["evaluation_id"] not in evaluation_ids:
                raise ExportError(f"{name}: row for an evaluation not in evaluations.jsonl")
            if row["horizon_sessions"] not in HORIZONS:
                raise ExportError(f"{name}: unregistered horizon {row['horizon_sessions']}")
            if row[stamp] > snapshot:
                raise ExportError(f"{name}: {stamp} after the snapshot")
    return calendar


def validate_values(files: Mapping[str, list[Row]], calendar: Calendar) -> None:
    """Terminal read only, after every gate: the return-bearing files against the metadata."""
    meta_columns = ds.FILES["outcome_meta.jsonl"].column_names
    projected = [{name: row[name] for name in meta_columns} for row in files["outcomes.jsonl"]]
    if projected != files["outcome_meta.jsonl"]:
        raise ExportError("outcome_meta.jsonl: does not equal the projection of outcomes.jsonl")
    if [r["session_date"] for r in files["qqq_closes.jsonl"]] != list(calendar.dates):
        raise ExportError("qqq_closes.jsonl: must hold one row per calendar session")
    candidates = {
        row["evaluation_id"] for row in files["evaluations.jsonl"] if row["candidate_present"]
    }
    plans = files["plans.jsonl"]
    if {row["evaluation_id"] for row in plans} != candidates:
        raise ExportError("plans.jsonl: must hold exactly one row per candidate evaluation")
    for row in plans:
        if (row["plan_state"] == "NOT_PUBLISHED") != (row["plan_id"] is None):
            raise ExportError("plans.jsonl: plan_id must be null exactly when NOT_PUBLISHED")
        if row["realized_r"] is not None and row["plan_state"] != "FILLED_CLOSED":
            raise ExportError("plans.jsonl: realized_r only on FILLED_CLOSED")


def require_terminal(manifest: Mapping[str, Any], registration: Registration) -> None:
    """No return-bearing output unless this export is the registered terminal cut, carries
    completion evidence under the registered criterion, names the pinned export query, and this
    run executes the pinned analysis, schema and bootstrap code. Opens no data file."""
    cut = manifest["data_cut"]
    if not cut["terminal"]:
        raise RefusedError("the manifest's data cut is not the terminal cut; use --coverage-only")
    if registration.terminal_cut is None:
        raise RefusedError("the registration declares no terminal data cut")
    if registration.terminal_cut != (cut["cut_id"], cut["cut_session"]):
        raise RefusedError("the manifest's data cut is not the registered terminal cut")
    if cut["completion"] is None:
        raise RefusedError("the terminal cut carries no completion evidence")
    if cut["completion"]["criterion"] != registration.cut_completion_criterion:
        raise RefusedError("the completion evidence is not under the registered criterion")
    if manifest["export_query_blob"] != registration.implementation_pins["export_query"]:
        raise RefusedError("the export query blob does not match its pin")
    _require_self_check(registration, ds.SELF_CHECKED_PINS)


# ============================================================================== bootstrap


def _block_plan() -> Any:
    plan = circular_block_plan(WINDOW_SESSIONS, BLOCK_LENGTH, resamples=RESAMPLES, seed=SEED)
    if plan.blocks_per_resample != 6 or plan.last_block_length != BLOCK_LENGTH:
        raise AssertionError("126 = 6 x 21: no block may be truncated")
    if len(resample_indices(plan, 0)) != WINDOW_SESSIONS:
        raise AssertionError("resample length")
    return plan


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    resamples: int
    defined: int
    undefined: int
    upper_quantile: Fraction | None
    lower_bound: Fraction | None


def masked_bootstrap(
    calendar_values: Sequence[Fraction | None], observed: Fraction | None
) -> BootstrapResult:
    """docs/27 section 1 item 8: circular moving-block bootstrap of the masked mean.

    ``calendar_values`` has one entry per calendar position: the paired difference when the
    session is usable, else None. Usability and difference are resampled together; an
    unavailable session adds neither a value nor a count. A resample with no usable session is
    undefined (counted, never redrawn). The bound is 2 x observed - the nearest-rank 95th
    percentile of the defined resamples. Each resample is the six full circular blocks of
    ``resample_indices`` (126 = 6 x 21), summed per block.
    """
    if len(calendar_values) != WINDOW_SESSIONS:
        raise ValueError(f"the calendar must have exactly {WINDOW_SESSIONS} sessions")
    plan = _block_plan()
    n, length = WINDOW_SESSIONS, BLOCK_LENGTH
    block_sum: list[Fraction] = []
    block_count: list[int] = []
    for start in range(n):
        total, count = Fraction(0), 0
        for offset in range(length):
            value = calendar_values[(start + offset) % n]
            if value is not None:
                total += value
                count += 1
        block_sum.append(total)
        block_count.append(count)
    defined: list[Fraction] = []
    undefined = 0
    for starts in plan.block_starts:
        count = sum(block_count[s] for s in starts)
        if count == 0:
            undefined += 1
            continue
        total = Fraction(0)
        for s in starts:
            total += block_sum[s]
        defined.append(total / count)
    if not defined or observed is None:
        return BootstrapResult(plan.resamples, len(defined), undefined, None, None)
    # nearest_rank_quantile is annotated for floats; it returns one of the given values, here an
    # exact Fraction (Fraction(x) of a Fraction is x itself).
    upper = Fraction(nearest_rank_quantile(cast("Sequence[float]", defined), BASIC_BOUND_LEVEL))
    return BootstrapResult(plan.resamples, len(defined), undefined, upper, 2 * observed - upper)


def classify(usable: int, statistic: Fraction | None, bound: Fraction | None) -> str:
    """docs/27 section 1 item 9, on unrounded values."""
    if usable < MIN_USABLE_SESSIONS or statistic is None or bound is None:
        return INCOMPLETE
    if statistic > 0 and bound > 0:
        return LEARNING_SIGNAL
    return NO_LEARNING_SIGNAL


# ============================================================================ descriptive


def _num(value: Fraction | None) -> str | None:
    if value is None:
        return None
    with localcontext() as context:
        context.prec = 60
        exact = Decimal(value.numerator) / Decimal(value.denominator)
        return str(exact.quantize(Decimal("1e-15"), rounding=ROUND_HALF_EVEN))


def _exact(value: Fraction | None) -> str | None:
    return None if value is None else f"{value.numerator}/{value.denominator}"


def iso_week(day: date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


def strongest_week_removal(usable: Sequence[SessionResult]) -> dict[str, Any]:
    """docs/27 section 2 (GPT, round 1, A): the smallest leave-one-week-out statistic."""
    weeks = sorted({iso_week(s.day) for s in usable})
    rows: list[tuple[Fraction, str, int]] = []
    empty: list[str] = []
    for week in weeks:
        remaining = [s.difference for s in usable if iso_week(s.day) != week]
        values = [v for v in remaining if v is not None]
        if not values:
            empty.append(week)
            continue
        rows.append((_mean(values), week, len(values)))
    if not rows:
        return {
            "label": DESCRIPTIVE,
            "weeks": len(weeks),
            "statistic": None,
            "removed_week": None,
            "weeks_leaving_no_session": empty,
        }
    value, week, sessions = min(rows)  # ties: the earliest ISO week (lexicographic = chronological)
    return {
        "label": DESCRIPTIVE,
        "weeks": len(weeks),
        "statistic": _num(value),
        "removed_week": week,
        "remaining_sessions": sessions,
        "weeks_leaving_no_session": empty,
    }


def _as_fraction(value: Any) -> Fraction | None:
    if value is None:
        return None
    try:
        parsed = Decimal(value) if isinstance(value, str) else None
    except InvalidOperation:
        return None
    if parsed is None or not parsed.is_finite():
        return None
    return Fraction(parsed)


def _atr_over_close(row: Row) -> Fraction | None:
    if row["atr14"] is None or row["signal_close"] is None or row["signal_close"] <= 0:
        return None
    return Fraction(row["atr14"]) / Fraction(row["signal_close"])


def _excess_return(row: Row) -> Fraction | None:
    priority = row["priority"]
    if not isinstance(priority, dict):
        return None
    return _as_fraction(priority.get("excess_return_vs_qqq_20"))


def _geometry(row: Row) -> Fraction | None:
    if row["pullback_low"] is None:
        return None
    trigger = Fraction(row["entry_trigger"])
    return (trigger - Fraction(row["pullback_low"])) / trigger


CHARACTERISTICS: dict[str, Callable[[Row], Fraction | None]] = {
    "atr14_over_signal_close": _atr_over_close,
    "excess_return_vs_qqq_20": _excess_return,
    "trigger_minus_pullback_low_over_trigger": _geometry,
}


def characteristics(usable: Sequence[SessionResult]) -> dict[str, Any]:
    """Group means within each original session group, then averaged across sessions."""
    out: dict[str, Any] = {"label": DESCRIPTIVE}
    for name, measure in CHARACTERISTICS.items():
        per_group: dict[str, Any] = {}
        for group in (0, 1, 2):
            session_means: list[Fraction] = []
            missing = 0
            for s in usable:
                values = []
                for c in s.group(group):
                    value = measure(c.row)
                    if value is None:
                        missing += 1
                    else:
                        values.append(value)
                if values:
                    session_means.append(_mean(values))
            per_group[f"group_{group}"] = {
                "mean_of_session_means": _num(_mean(session_means)) if session_means else None,
                "sessions": len(session_means),
                "members_without_value": missing,
            }
        out[name] = per_group
    return out


def qqq_forward_return(
    session: date, calendar: Calendar, closes: Mapping[date, Decimal | None]
) -> Fraction | None:
    end = calendar.after(session, PRIMARY_HORIZON)
    start_close = closes.get(session)
    end_close = None if end is None else closes.get(end)
    if start_close is None or end_close is None or start_close <= 0:
        return None
    return Fraction(end_close) / Fraction(start_close) - 1


def qqq_split(
    usable: Sequence[SessionResult], calendar: Calendar, closes: Mapping[date, Decimal | None]
) -> dict[str, Any]:
    """Primary difference by the sign of QQQ's forward ten-session return (zero: nonnegative)."""
    buckets: dict[str, list[Fraction]] = {"NEGATIVE": [], "NONNEGATIVE": [], "UNKNOWN": []}
    for s in usable:
        value = qqq_forward_return(s.day, calendar, closes)
        label = "UNKNOWN" if value is None else "NEGATIVE" if value < 0 else "NONNEGATIVE"
        assert s.difference is not None
        buckets[label].append(s.difference)
    return {
        "label": DESCRIPTIVE + "; QQQ's forward return is ex-post and never used elsewhere",
        **{
            label: {
                "sessions": len(values),
                "mean_difference": _num(_mean(values)) if values else None,
            }
            for label, values in buckets.items()
        },
    }


def other_horizons(results: Sequence[SessionResult]) -> dict[str, Any]:
    """The same difference at 1, 3 and 5 sessions, on the original groups (never 20)."""
    out: dict[str, Any] = {"label": DESCRIPTIVE}
    for horizon in OTHER_HORIZONS:
        diffs = [
            d
            for s in results
            if s.grouped
            for d in [_paired_difference(s.candidates, horizon)]
            if d is not None
        ]
        out[f"horizon_{horizon}"] = {
            "sessions": len(diffs),
            "mean_difference": _num(_mean(diffs)) if diffs else None,
        }
    return out


def _sector(row: Row) -> str:
    sector = row["sector"]
    if isinstance(sector, dict):
        value = sector.get("canonical_sector")
        if isinstance(value, str) and value:
            return value
    return "UNKNOWN"


def _tier(row: Row) -> str:
    origin = row["universe_origin"]
    if isinstance(origin, dict) and isinstance(origin.get("tier"), str) and origin["tier"]:
        return str(origin["tier"])
    if isinstance(row["universe_bucket"], str) and row["universe_bucket"]:
        return str(row["universe_bucket"])
    return "UNKNOWN"


def _status(row: Row) -> str:
    return str(row["status"])


DIMENSIONS: dict[str, Callable[[Row], str]] = {
    "sector": _sector,
    "origin_tier": _tier,
    "admission_status": _status,
}


def by_category(usable: Sequence[SessionResult]) -> dict[str, Any]:
    """Within each usable session and original group: members of one category only."""
    out: dict[str, Any] = {"label": DESCRIPTIVE}
    for name, key in DIMENSIONS.items():
        categories = sorted({key(c.row) for s in usable for c in s.candidates})
        table = []
        for category in categories:
            diffs = []
            members: Counter[int] = Counter()

            def in_category(c: Candidate, k: str = category, f: Callable[[Row], str] = key) -> bool:
                return f(c.row) == k

            for s in usable:
                for c in s.candidates:
                    if key(c.row) == category:
                        members[c.group] += 1
                d = _paired_difference(s.candidates, PRIMARY_HORIZON, in_category)
                if d is not None:
                    diffs.append(d)
            table.append(
                {
                    "category": category,
                    "members_group_0": members[0],
                    "members_group_1": members[1],
                    "members_group_2": members[2],
                    "paired_sessions": len(diffs),
                    "mean_difference": _num(_mean(diffs)) if diffs else None,
                }
            )
        out[name] = table
    return out


def _share(numerator: int, denominator: int) -> dict[str, Any]:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "share": _num(Fraction(numerator, denominator)) if denominator else None,
    }


def filled_trades(results: Sequence[SessionResult], plans: Mapping[str, Row]) -> dict[str, Any]:
    """Per original group over grouped sessions; realized R from closed plans only."""
    out: dict[str, Any] = {
        "label": DESCRIPTIVE + "; carries selection and execution effects",
        "sessions": sum(1 for s in results if s.grouped),
    }
    for group in (0, 1, 2):
        states: Counter[str] = Counter()
        published = filled = 0
        r_values: list[Fraction] = []
        closed_without_r = 0
        members = [c for s in results if s.grouped for c in s.group(group)]
        for c in members:
            plan = plans[c.row["evaluation_id"]]
            states[plan["plan_state"]] += 1
            if plan["plan_id"] is not None:
                published += 1
            if plan["plan_state"] in ("FILLED_OPEN", "FILLED_CLOSED"):
                filled += 1
            if plan["plan_state"] == "FILLED_CLOSED":
                if plan["realized_r"] is None:
                    closed_without_r += 1
                else:
                    r_values.append(Fraction(plan["realized_r"]))
        out[f"group_{group}"] = {
            "candidates": len(members),
            "published_plans": published,
            "filled_plans": filled,
            "closed_with_valid_r": len(r_values),
            "closed_without_valid_r": closed_without_r,
            "open": states["FILLED_OPEN"],
            "unresolved": states["UNRESOLVED"],
            "unavailable": states["UNAVAILABLE"],
            "published_unfilled": states["PUBLISHED_UNFILLED"],
            "candidate_to_publication": _share(published, len(members)),
            "candidate_to_fill": _share(filled, len(members)),
            "publication_to_fill": _share(filled, published),
            "mean_realized_r_closed_only": _num(_mean(r_values)) if r_values else None,
        }
    return out


def diversity(usable: Sequence[SessionResult]) -> dict[str, Any]:
    counts = Counter(c.symbol for s in usable for c in s.candidates)
    total = sum(counts.values())
    repeat = Counter(counts.values())
    largest = max(counts.values()) if counts else 0
    return {
        "label": DESCRIPTIVE,
        "candidates": total,
        "distinct_symbols": len(counts),
        "symbols_by_appearances": {str(k): repeat[k] for k in sorted(repeat)},
        "distinct_signal_weeks": len({iso_week(s.day) for s in usable}),
        "largest_single_symbol_candidates": largest,
        "largest_single_symbol_share": _share(largest, total),
    }


# ============================================================================== coverage


def coverage(results: Sequence[SessionResult]) -> dict[str, Any]:
    """Counts only (docs/27 section 5 'permitted'): never a return, mean, difference or bound."""
    sessions_table = []
    by_group: dict[str, Counter[str]] = {f"group_{g}": Counter() for g in (0, 1, 2)}
    by_tier: dict[str, Counter[str]] = defaultdict(Counter)
    by_state: dict[str, Counter[str]] = defaultdict(Counter)
    for s in results:
        by_state[s.operating_state]["sessions"] += 1
        by_state[s.operating_state]["in_export"] += int(s.in_export)
        by_state[s.operating_state]["grouped"] += int(s.grouped)
        by_state[s.operating_state]["usable"] += int(s.usable)
        group_sizes = [len(s.group(g)) for g in (0, 1, 2)] if s.grouped else None
        outcome_counts: dict[str, dict[str, int]] = {}
        if s.grouped:
            for g in (0, 1, 2):
                counter: Counter[str] = Counter()
                for c in s.group(g):
                    o = c.observations[PRIMARY_HORIZON]
                    label = o.state if o.reason is None else f"{o.state}:{o.reason}"
                    counter[label] += 1
                    if o.state != PRESENT:
                        by_group[f"group_{g}"][label] += 1
                        by_tier[_tier(c.row)][label] += 1
                outcome_counts[f"group_{g}"] = dict(sorted(counter.items()))
        sessions_table.append(
            {
                "position": s.position,
                "signal_session": s.signal_session,
                "iso_week": None if s.signal_session is None else iso_week(s.signal_session),
                "operating_state": s.operating_state,
                "deployed_revision_at_signal": s.deployed_revision_at_signal or "UNKNOWN",
                "usable": s.usable,
                "primary_reason": s.primary_reason,
                "reasons": list(s.reasons),
                "completeness_failures": list(s.module_failures),
                "setup_qualified_candidates": s.candidate_count,
                "identity_mismatched_evaluations": s.identity_mismatches,
                "group_sizes": group_sizes,
                "ten_session_outcome_states_by_group": outcome_counts,
                "middle_group_missing_outcomes": (
                    sum(1 for c in s.group(1) if c.observations[PRIMARY_HORIZON].state != PRESENT)
                    if s.grouped
                    else None
                ),
            }
        )
    return {
        "scheduled_sessions": len(results),
        "sessions_not_yet_scheduled": sum(1 for s in results if s.signal_session is None),
        "sessions_in_export": sum(1 for s in results if s.in_export),
        "complete_release_sessions": sum(
            1
            for s in results
            if s.in_export and R_RESEARCH not in s.reasons and R_NO_RELEASE not in s.reasons
        ),
        "grouped_sessions": sum(1 for s in results if s.grouped),
        "usable_sessions": sum(1 for s in results if s.usable),
        # P5: grouped evaluations with at least one PRESENT outcome on a revised signal payload
        # (a recorded revision of the signal bar); each evaluation once, however many horizons.
        "evaluations_with_revised_signal_payload": sum(
            1
            for s in results
            for c in s.candidates
            if any(o.revised_signal_payload for o in c.observations.values())
        ),
        "sessions_by_primary_reason": dict(
            sorted(Counter(s.primary_reason or "USABLE" for s in results).items())
        ),
        "sessions_with_reason": dict(
            sorted(Counter(r for s in results for r in s.reasons).items())
        ),
        "coverage_by_operating_state": {k: dict(v) for k, v in sorted(by_state.items())},
        "missing_ten_session_outcomes_by_group": {
            k: dict(sorted(v.items())) for k, v in by_group.items()
        },
        "missing_ten_session_outcomes_by_origin_tier": {
            k: dict(sorted(v.items())) for k, v in sorted(by_tier.items())
        },
        "sessions": sessions_table,
    }


def revision_report(
    results: Sequence[SessionResult], states: Sequence[Row], registration: Registration
) -> dict[str, Any]:
    """B2: the deployed revisions at signal and at materialisation, kept apart, each with
    whether the registration documents its equivalence (counts only)."""
    signal = Counter(s.deployed_revision_at_signal or "UNKNOWN" for s in results if s.in_export)
    wanted = {(c.row["evaluation_id"], PRIMARY_HORIZON) for s in results for c in s.candidates}
    materialised = Counter(
        row["deployed_revision_at_materialisation"] or "UNKNOWN"
        for row in states
        if (row["evaluation_id"], row["horizon_sessions"]) in wanted
    )
    return {
        "deployed_revisions_at_signal": {
            revision: {
                "sessions": count,
                "equivalence_documented": revision in registration.signal_revisions,
            }
            for revision, count in sorted(signal.items())
        },
        "deployed_revisions_at_materialisation": {
            revision: {
                "ten_session_states": count,
                "equivalence_documented": revision in registration.materialisation_revisions,
            }
            for revision, count in sorted(materialised.items())
        },
    }


# ================================================================================ results


def full_read(
    manifest: Mapping[str, Any], files: Mapping[str, list[Row]], registration: Registration
) -> dict[str, Any]:
    """The terminal read. ``run`` applies the same gates before it opens a return-bearing file;
    they are repeated here so that no caller reaches a return without them."""
    require_terminal(manifest, registration)
    calendar = validate_export(manifest, files, registration, full=True)
    validate_values(files, calendar)
    results = build_sessions(calendar, files, registration, with_values=True)
    usable = [s for s in results if s.usable]
    statistic = (
        _mean([s.difference for s in usable if s.difference is not None]) if usable else None
    )
    calendar_values = [s.difference if s.usable else None for s in results]
    boot = masked_bootstrap(calendar_values, statistic)
    classification = classify(len(usable), statistic, boot.lower_bound)
    closes = {row["session_date"]: row["close"] for row in files["qqq_closes.jsonl"]}
    plans = {row["evaluation_id"]: row for row in files["plans.jsonl"]}
    cov = coverage(results)
    cov.update(revision_report(results, files["outcome_states.jsonl"], registration))
    cov["cut_completion"] = cut_completion(manifest, calendar, registration)
    cov["implementation_checks"] = implementation_report(
        manifest, files["sessions.jsonl"], registration
    )
    for row, s in zip(cov["sessions"], results, strict=True):
        row["paired_difference"] = _num(s.difference)
    return {
        "mode": "terminal read",
        "primary": {
            "usable_sessions": len(usable),
            "statistic": _num(statistic),
            "statistic_exact": _exact(statistic),
            "bootstrap": {
                "resamples": boot.resamples,
                "block_length": BLOCK_LENGTH,
                "seed": SEED,
                "defined_resamples": boot.defined,
                "undefined_resamples": boot.undefined,
                "nearest_rank_95th_percentile": _num(boot.upper_quantile),
                "nearest_rank_95th_percentile_exact": _exact(boot.upper_quantile),
            },
            "lower_bound": _num(boot.lower_bound),
            "lower_bound_exact": _exact(boot.lower_bound),
            "classification": classification,
        },
        "coverage": cov,
        "descriptive": {
            "label": DESCRIPTIVE,
            "other_horizons": other_horizons(results),
            "strongest_week_removal": strongest_week_removal(usable),
            "characteristics": characteristics(usable),
            "qqq_forward_sign": qqq_split(usable, calendar, closes),
            "filled_trades": filled_trades(results, plans),
            "by_category": by_category(usable),
            "diversity": diversity(usable),
        },
    }


def coverage_read(
    manifest: Mapping[str, Any], files: Mapping[str, list[Row]], registration: Registration
) -> dict[str, Any]:
    """docs/27 section 5 counts from the metadata files only (never a return-bearing file).

    Requires this module, the schema and cp13_schema to match their pins; reports the other
    implementation pins, the cut-completion status and the revision provenance as flags."""
    _require_self_check(registration, COVERAGE_SELF_CHECK)
    calendar = validate_export(manifest, files, registration, full=False)
    results = build_sessions(calendar, files, registration, with_values=False)
    cov = coverage(results)
    cov.update(revision_report(results, files["outcome_states.jsonl"], registration))
    cov["calendar_sessions_supplied"] = len(calendar.dates)
    cov["cut_completion"] = cut_completion(manifest, calendar, registration)
    cov["implementation_checks"] = implementation_report(
        manifest, files["sessions.jsonl"], registration
    )
    return {"mode": "coverage only (docs/27 section 5: permitted counts)", "coverage": cov}


# ================================================================================= output


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Fraction):
        return _num(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def _provenance(
    manifest: Mapping[str, Any], registration: Registration, names: Sequence[str]
) -> dict[str, Any]:
    return {
        "registration": "docs/27-stop-distance-learning-study.md",
        "registration_commit": registration.registration_commit,
        "registration_file_sha256": registration.sha256,
        "registered_identity": list(registration.identity),
        "schema_version": manifest["schema_version"],
        "snapshot_utc": manifest["snapshot_utc"].isoformat(),
        "planned_extraction_utc": (
            None
            if manifest["planned_extraction_utc"] is None
            else manifest["planned_extraction_utc"].isoformat()
        ),
        "query_commit": manifest["query_commit"],
        "export_query_blob": manifest["export_query_blob"],
        "data_cut": manifest["data_cut"],
        "files_opened": {name: manifest["files"][name] for name in names},
        "executed_code": {
            name: {"git_blob": git_blob_id(path), "sha256": sha256_file(path)}
            for name, path in implementation_files().items()
        },
        "implementation_pins": dict(registration.implementation_pins),
        "cut_completion_criterion": registration.cut_completion_criterion,
        "equivalent_revisions": {
            "signal": dict(registration.signal_revisions),
            "materialisation": dict(registration.materialisation_revisions),
        },
        "constants": {
            "window_sessions": WINDOW_SESSIONS,
            "maturity_sessions": MATURITY_SESSIONS,
            "primary_horizon": PRIMARY_HORIZON,
            "other_horizons": list(OTHER_HORIZONS),
            "min_candidates": MIN_CANDIDATES,
            "min_usable_sessions": MIN_USABLE_SESSIONS,
            "block_length": BLOCK_LENGTH,
            "resamples": RESAMPLES,
            "seed": SEED,
            "bound_level": str(BASIC_BOUND_LEVEL),
        },
    }


def render_text(result: Mapping[str, Any]) -> str:
    lines = ["docs/27 stop-distance learning study", f"mode: {result['mode']}", ""]
    prov = result["provenance"]
    lines += [
        f"registration commit: {prov['registration_commit']}",
        f"export query commit: {prov['query_commit']}",
        f"data cut: {json.dumps(prov['data_cut'], sort_keys=True)}",
        "",
    ]
    cov = result["coverage"]
    lines += [
        "Coverage",
        f"  scheduled sessions: {cov['scheduled_sessions']}",
        f"  sessions in export: {cov['sessions_in_export']}",
        f"  grouped sessions: {cov['grouped_sessions']}",
        f"  usable sessions: {cov['usable_sessions']}",
        "  grouped evaluations with at least one PRESENT outcome on a revised signal payload:"
        f" {cov['evaluations_with_revised_signal_payload']}",
        f"  sessions by primary reason: {json.dumps(cov['sessions_by_primary_reason'])}",
        f"  by operating state: {json.dumps(cov['coverage_by_operating_state'], sort_keys=True)}",
        "",
    ]
    if "primary" in result:
        primary = result["primary"]
        boot = primary["bootstrap"]
        lines += [
            "Primary (registered)",
            f"  usable sessions: {primary['usable_sessions']}",
            f"  statistic: {primary['statistic']}",
            f"  bootstrap: {boot['resamples']} resamples, {boot['defined_resamples']} defined,"
            f" {boot['undefined_resamples']} undefined",
            f"  one-sided 95% basic lower bound: {primary['lower_bound']}",
            f"  CLASSIFICATION: {primary['classification']}",
            "",
            f"Descriptive readouts ({DESCRIPTIVE}): see the JSON file, key 'descriptive'.",
        ]
    return "\n".join(lines)


def _write(out_dir: Path, stem: str, result: dict[str, Any]) -> tuple[Path, Path]:
    json_path = out_dir / f"{stem}.json"
    text_path = out_dir / f"{stem}.txt"
    if json_path.exists() or text_path.exists():
        raise ExportError(f"{stem} already exists in {out_dir}; never overwritten")
    data = _jsonable(result)
    rendered = json.dumps(data, sort_keys=True, indent=2) + "\n"
    text = render_text(data) + "\n"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path.write_text(rendered, encoding="utf-8")
    text_path.write_text(text, encoding="utf-8")
    return json_path, text_path


def run(
    export_dir: Path, registration_path: Path, out_dir: Path, *, coverage_only: bool
) -> tuple[Path, Path]:
    registration = load_registration(registration_path)
    manifest = ds.load_manifest(export_dir)
    names: tuple[str, ...]
    if coverage_only:
        # B4: only the metadata files are opened; a return-bearing file is never opened,
        # hashed or parsed, whether it is present, absent or garbage.
        _require_self_check(registration, COVERAGE_SELF_CHECK)
        names = ds.COVERAGE_FILES
        files = ds.load_files(export_dir, manifest, names)
        result = coverage_read(manifest, files, registration)
        stem = f"docs27_coverage_{manifest['data_cut']['cut_session'].isoformat()}"
    else:
        # Gate 1 (manifest and executed code), before any data file is opened.
        require_terminal(manifest, registration)
        # Gate 2 (calendar, cut completion, completeness pin), on the metadata files only.
        meta = ds.load_files(export_dir, manifest, ds.COVERAGE_FILES)
        validate_export(manifest, meta, registration, full=True)
        # Only now the return-bearing files.
        names = ds.ALL_FILES
        files = {**meta, **ds.load_files(export_dir, manifest, ds.RETURN_BEARING_FILES)}
        result = full_read(manifest, files, registration)
        stem = "docs27_result"
    result["provenance"] = _provenance(manifest, registration, names)
    return _write(out_dir, stem, result)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--export", type=Path, required=True)
    parser.add_argument("--registration", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--coverage-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        paths = run(args.export, args.registration, args.out, coverage_only=args.coverage_only)
    except RefusedError as error:
        raise SystemExit(f"docs/27 read refused, nothing written: {error}") from None
    except ExportError as error:
        raise SystemExit(f"docs/27 read stopped before any output: {error}") from None
    print("\n".join(str(path) for path in paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
