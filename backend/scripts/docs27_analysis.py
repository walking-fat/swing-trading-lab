"""docs/27 stop-distance learning study: the registered analysis, synthetic-tested before export.

Specification: ``docs/27-stop-distance-learning-study.md`` sections 1 (items 1-9), 2, 3.1, 3.3
(analysis fixtures 1, 2, 6, 7, 8 and the release half of 9), 3.5, 4, 4.1 and 5; the W-47 design
note's appendix, B-3/F3, B-4, 12.3, 13.3 item 3 and 14.1 items 3 and 6. Input: the export
described in ``scripts.docs27_schema`` plus a registration (pins) JSON. Any manifest, hash,
schema, duplicate-row or cross-file fault stops the run before any output exists (nonzero exit).

    python -m scripts.docs27_analysis --export DIR --registration PINS --out DIR
    python -m scripts.docs27_analysis --coverage-only --export DIR --registration PINS --out DIR

The full (terminal) read refuses to run unless the manifest's data cut is marked terminal, equals
the registration's declared terminal cut, and lies at or after the tenth scheduled session after
the 126th signal session. ``--coverage-only`` writes only the counts that docs/27 section 5
permits; it never opens the QQQ or plan files, never reads an outcome value, and its output has
no return, difference, mean, bound or classification.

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
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Any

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


class RefusedError(ExportError):
    """The requested read is not permitted on this export (nothing is written)."""


# ======================================================================== session reasons
# One fixed order: the first reason present is the session's deterministic primary reason.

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
INVALID = "INVALID"  # contradictory or non-matching evidence (wrong date, basis, ...)
OBSERVATION_STATES = (PRESENT, UNAVAILABLE, IMMATURE, NO_STATE, INVALID)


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
    sha256: str


def _pin(data: Mapping[str, Any], key: str, where: str = "registration") -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or value.strip().lower() == PENDING:
        raise ExportError(f"{where}: {key} must be a registered non-empty value")
    return value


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
    if not ds._is_commit(commit):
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
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


# ================================================================================ calendar


class Calendar:
    """The fixed 126-session study calendar plus the following sessions the export supplies."""

    def __init__(self, rows: Sequence[Row], registration: Registration, cut: date) -> None:
        self.dates = tuple(row["session_date"] for row in rows)
        self.index = {value: position for position, value in enumerate(self.dates)}
        positions = [row["position"] for row in rows]
        if len(rows) < WINDOW_SESSIONS:
            raise ExportError(f"calendar.jsonl: fewer than {WINDOW_SESSIONS} sessions")
        if self.dates[0] != registration.window_first_signal_session:
            raise ExportError("calendar.jsonl: does not start at the registered first session")
        expected = list(range(1, WINDOW_SESSIONS + 1)) + [None] * (len(rows) - WINDOW_SESSIONS)
        if positions != expected:
            raise ExportError("calendar.jsonl: positions must be 1..126 then null")
        if cut not in self.index:
            raise ExportError("calendar.jsonl: the data cut session is not a calendar session")
        self.window = self.dates[:WINDOW_SESSIONS]
        self.cut = cut

    def after(self, session: date, steps: int) -> date | None:
        position = self.index.get(session)
        if position is None or position + steps >= len(self.dates):
            return None
        return self.dates[position + steps]

    def maturity_session(self) -> date | None:
        return self.after(self.window[-1], MATURITY_SESSIONS)


# ============================================================================= observations


@dataclass(frozen=True, slots=True)
class Observation:
    state: str
    reason: str | None = None
    value: Fraction | None = None


def observe(
    evaluation: Row,
    horizon: int,
    outcome: Row | None,
    state: Row | None,
    calendar: Calendar,
    registration: Registration,
    *,
    with_values: bool,
) -> Observation:
    """One candidate's outcome at one horizon (docs/27 3.1 (e); W-47 B-4, Q13).

    A mature horizon with neither a state row nor an outcome row is NO_STATE with reason
    UNKNOWN: the reason for an absent row is never inferred (12.3). An UNAVAILABLE state keeps
    its stored reason and stays apart from IMMATURE. Only an outcome on the exact registered
    maturity session counts: an outcome observed through any other session (the eleventh, say)
    is INVALID and never substitutes.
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
        # Q13/F4: the stored reason is kept whatever the basis (it may be unverified or null).
        if outcome is not None:
            return Observation(INVALID, "OUTCOME_WITH_UNAVAILABLE_STATE")
        if state["reason"] is None:
            return Observation(INVALID, "UNAVAILABLE_WITHOUT_REASON")
        return Observation(UNAVAILABLE, state["reason"])
    if state["adjustment_basis"] != registration.adjustment_basis:  # MATURED: null or wrong
        return Observation(INVALID, "ADJUSTMENT_BASIS_MISMATCH")
    if state["reason"] is not None:
        return Observation(INVALID, "MATURED_WITH_REASON")
    if outcome is None:
        return Observation(INVALID, "MATURED_WITHOUT_OUTCOME")
    if outcome["basis"] != OUTCOME_BASIS:
        return Observation(INVALID, "WRONG_BASIS")
    if outcome["signal_session"] != signal:
        return Observation(INVALID, "WRONG_SIGNAL_SESSION")
    if outcome["observed_through_session"] != expected:
        return Observation(INVALID, "WRONG_MATURITY_SESSION")
    value = Fraction(outcome["close_return"]) if with_values else None
    return Observation(PRESENT, None, value)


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
    signal_session: date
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
    if session["deployed_revision_at_signal"] is None:
        reasons.add(R_CUT_MARKER)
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


def build_sessions(
    calendar: Calendar,
    files: Mapping[str, list[Row]],
    registration: Registration,
    *,
    with_values: bool,
) -> list[SessionResult]:
    sessions = {row["signal_session"]: row for row in files["sessions.jsonl"]}
    members: dict[date, list[Row]] = defaultdict(list)
    for row in files["members.jsonl"]:
        members[row["signal_session"]].append(row)
    evaluations: dict[date, list[Row]] = defaultdict(list)
    for row in files["evaluations.jsonl"]:
        evaluations[row["signal_session"]].append(row)
    outcomes = {(r["evaluation_id"], r["horizon_sessions"]): r for r in files["outcomes.jsonl"]}
    states = {(r["evaluation_id"], r["horizon_sessions"]): r for r in files["outcome_states.jsonl"]}

    results: list[SessionResult] = []
    for position, day in enumerate(calendar.window, start=1):
        session = sessions.get(day)
        if session is None:  # after the data cut (checked in validate_export)
            results.append(
                SessionResult(
                    position,
                    day,
                    "UNKNOWN",
                    None,
                    [R_AFTER_CUT],
                    0,
                    0,
                    [],
                    False,
                    False,
                    None,
                    False,
                )
            )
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
                        with_values=with_values,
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


def validate_export(
    manifest: Mapping[str, Any],
    files: Mapping[str, list[Row]],
    registration: Registration,
    *,
    full: bool,
) -> Calendar:
    """Cross-file consistency. Every failure is a data fault and stops the run."""
    cut = manifest["data_cut"]["cut_session"]
    calendar = Calendar(files["calendar.jsonl"], registration, cut)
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
    evaluation_ids = {row["evaluation_id"] for row in files["evaluations.jsonl"]}
    for name in ("outcomes.jsonl", "outcome_states.jsonl"):
        for row in files[name]:
            if row["evaluation_id"] not in evaluation_ids:
                raise ExportError(f"{name}: row for an evaluation not in evaluations.jsonl")
            if row["horizon_sessions"] not in HORIZONS:
                raise ExportError(f"{name}: unregistered horizon {row['horizon_sessions']}")
    if full:
        maturity = calendar.maturity_session()
        if maturity is None or cut < maturity:
            raise RefusedError(
                "the data cut is before the tenth session after the 126th signal session"
            )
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
    return calendar


def require_terminal(manifest: Mapping[str, Any], registration: Registration) -> None:
    """No return-bearing output unless this export is the registered terminal cut."""
    cut = manifest["data_cut"]
    if not cut["terminal"]:
        raise RefusedError("the manifest's data cut is not the terminal cut; use --coverage-only")
    if registration.terminal_cut is None:
        raise RefusedError("the registration declares no terminal data cut")
    if registration.terminal_cut != (cut["cut_id"], cut["cut_session"]):
        raise RefusedError("the manifest's data cut is not the registered terminal cut")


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
    upper = nearest_rank_quantile(defined, BASIC_BOUND_LEVEL)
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
    weeks = sorted({iso_week(s.signal_session) for s in usable})
    rows: list[tuple[Fraction, str, int]] = []
    empty: list[str] = []
    for week in weeks:
        remaining = [s.difference for s in usable if iso_week(s.signal_session) != week]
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
        value = qqq_forward_return(s.signal_session, calendar, closes)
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
            members = Counter()
            for s in usable:
                for c in s.candidates:
                    if key(c.row) == category:
                        members[c.group] += 1
                d = _paired_difference(
                    s.candidates,
                    PRIMARY_HORIZON,
                    lambda c, k=category, f=key: f(c.row) == k,
                )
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
        "distinct_signal_weeks": len({iso_week(s.signal_session) for s in usable}),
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
                "iso_week": iso_week(s.signal_session),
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
        "sessions_in_export": sum(1 for s in results if s.in_export),
        "complete_release_sessions": sum(
            1
            for s in results
            if s.in_export and R_RESEARCH not in s.reasons and R_NO_RELEASE not in s.reasons
        ),
        "grouped_sessions": sum(1 for s in results if s.grouped),
        "usable_sessions": sum(1 for s in results if s.usable),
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
        "deployed_revisions_at_signal": dict(
            sorted(
                Counter(
                    s.deployed_revision_at_signal or "UNKNOWN" for s in results if s.in_export
                ).items()
            )
        ),
        "sessions": sessions_table,
    }


def _materialisation_revisions(
    results: Sequence[SessionResult], states: Sequence[Row]
) -> dict[str, int]:
    wanted = {(c.row["evaluation_id"], PRIMARY_HORIZON) for s in results for c in s.candidates}
    counter = Counter(
        row["deployed_revision_at_materialisation"] or "UNKNOWN"
        for row in states
        if (row["evaluation_id"], row["horizon_sessions"]) in wanted
    )
    return dict(sorted(counter.items()))


# ================================================================================ results


def full_read(
    manifest: Mapping[str, Any], files: Mapping[str, list[Row]], registration: Registration
) -> dict[str, Any]:
    require_terminal(manifest, registration)
    calendar = validate_export(manifest, files, registration, full=True)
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
    cov["deployed_revisions_at_materialisation"] = _materialisation_revisions(
        results, files["outcome_states.jsonl"]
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
    calendar = validate_export(manifest, files, registration, full=False)
    results = build_sessions(calendar, files, registration, with_values=False)
    cov = coverage(results)
    cov["deployed_revisions_at_materialisation"] = _materialisation_revisions(
        results, files["outcome_states.jsonl"]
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


CODE_FILES = ("docs27_schema.py", "docs27_analysis.py", "cp13_schema.py")


def _provenance(
    manifest: Mapping[str, Any], registration: Registration, names: Sequence[str]
) -> dict[str, Any]:
    here = Path(__file__).resolve().parent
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
        "data_cut": manifest["data_cut"],
        "files_opened": {name: manifest["files"][name] for name in names},
        "analysis_code_sha256": {name: sha256_file(here / name) for name in CODE_FILES},
        "evidence_stats_sha256": sha256_file(Path(evidence_stats.__file__)),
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
    if coverage_only:
        names = ds.COVERAGE_FILES
        manifest, files = ds.load_export(export_dir, names)
        result = coverage_read(manifest, files, registration)
        stem = f"docs27_coverage_{manifest['data_cut']['cut_session'].isoformat()}"
    else:
        names = ds.ALL_FILES
        manifest = ds.load_manifest(export_dir)
        require_terminal(manifest, registration)  # refuse before any file is parsed
        manifest, files = ds.load_export(export_dir, names)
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
