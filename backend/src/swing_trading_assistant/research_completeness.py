"""W-47 Part B (B-3, F3; 19.3, 19.9.4): the docs/27 study's session completeness path.

The study export calls this module and nothing else for completeness. It is separate from
``learning_health.COHORT_COMPLETENESS_SQL``, which stays an **operational** learning-health
metric (it selects only ``paper_universe_releases`` with Paper authority).

For one signal session and the study's registered source identity (19.9.1) it:

* selects the one release bound to that identity (``persistence.evaluation_cut``), from
  either release table; another identity's release in the same session is neither used nor
  a conflict, and no release for the registered identity means the session has none;
* rejects the identity's session when a second release of the same identity exists
  (``release_dual_source_conflict``, scoped to the registered identity);
* checks the registered release policy, the full decision hash against the stored snapshot,
  the membership (core plus dynamic, no duplicates) and ``research_population_complete``;
* checks that every required member has exactly one valid evaluation matching all four
  evaluation identity fields (strategy_id, version, parameter_hash, code_hash) and that no
  member is quarantined (quarantine leaves no evaluation row: audit-event evidence).

docs/27's all-identity evaluation population and its analysis identity-mismatch rule are
unchanged (19.9.4): a foreign evaluation is the analysis's to reject, not this module's.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.evaluation_only import SourceIdentity
from swing_trading_assistant.paper_universe_coverage import research_population_complete
from swing_trading_assistant.persistence.evaluation_cut import (
    CONFLICT,
    INVALID,
    NO_RELEASE,
    cut_provenance_demonstrated,
    resolve_bound_release,
)

RELEASE_MISSING = "RELEASE_MISSING"
RELEASE_DUAL_SOURCE_CONFLICT = "RELEASE_DUAL_SOURCE_CONFLICT"
RELEASE_BINDING_INVALID = "RELEASE_BINDING_INVALID"
RELEASE_POLICY_MISMATCH = "RELEASE_POLICY_MISMATCH"
DECISION_HASH_MISMATCH = "DECISION_HASH_MISMATCH"
MEMBERSHIP_INVALID = "MEMBERSHIP_INVALID"
POPULATION_INCOMPLETE = "POPULATION_INCOMPLETE"
EVALUATION_MISSING = "EVALUATION_MISSING"
EVALUATION_INVALID = "EVALUATION_INVALID"
MEMBER_QUARANTINED = "MEMBER_QUARANTINED"
FAILURE_CODES = (
    RELEASE_MISSING, RELEASE_DUAL_SOURCE_CONFLICT, RELEASE_BINDING_INVALID,
    RELEASE_POLICY_MISMATCH, DECISION_HASH_MISMATCH, MEMBERSHIP_INVALID,
    POPULATION_INCOMPLETE, EVALUATION_MISSING, EVALUATION_INVALID, MEMBER_QUARANTINED,
)
_VALID_STATUSES = ("ACCEPTED", "REJECTED", "CAPACITY_SKIPPED", "ENTRY_AUTHORITY_DISABLED")


@dataclass(frozen=True, slots=True)
class Member:
    symbol: str
    bucket: str  # core or dynamic, as released
    tier: str | None


@dataclass(frozen=True, slots=True)
class SessionCompleteness:
    """One session's verdict; field names follow docs27_schema sessions.jsonl."""

    signal_session: date
    cut_mode: str | None
    deployed_revision_at_signal: str | None
    cut_provenance_demonstrated: bool | None
    release_source: str | None
    release_policy_version: str | None
    release_decision_hash: str | None
    release_dual_source_conflict: bool
    release_decision_hash_verified: bool
    release_membership_verified: bool
    research_population_complete: bool
    required_member_count: int
    quarantined_member_count: int
    completeness_failures: tuple[str, ...]
    members: tuple[Member, ...] = field(default_factory=tuple)

    @property
    def study_session_complete(self) -> bool:
        return not self.completeness_failures


def _snapshot_hash(snapshot: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _members(release: Mapping[str, Any]) -> tuple[Member, ...] | None:
    snapshot = release.get("selection_snapshot")
    if not isinstance(snapshot, Mapping):
        return None
    core, dynamic = snapshot.get("core_symbols"), snapshot.get("dynamic_members")
    if not isinstance(core, list) or not isinstance(dynamic, list):
        return None
    members = [Member(str(symbol), "core", "core" if snapshot.get("origin_tier_policy") else None)
               for symbol in core if isinstance(symbol, str)]
    for item in dynamic:
        if not isinstance(item, Mapping) or not isinstance(item.get("symbol"), str):
            return None
        tier = item.get("origin_tier")
        members.append(Member(item["symbol"], "dynamic", tier if isinstance(tier, str) else None))
    symbols = [member.symbol for member in members]
    if (
        len(core) + len(dynamic) != len(members)
        or len(set(symbols)) != len(symbols)
        or len(core) != release.get("core_count")
        or len(dynamic) != release.get("dynamic_count")
        or not symbols
    ):
        return None
    return tuple(members)


def assess_session(
    session: Session,
    *,
    identity: SourceIdentity,
    registered_policy_version: str,
    signal_session: date,
) -> SessionCompleteness:
    """The study completeness verdict for one signal session (read-only)."""
    bound = resolve_bound_release(session, identity, signal_session)
    marker = bound.marker
    provenance = None if marker is None else cut_provenance_demonstrated(session, marker)
    base: dict[str, Any] = {
        "signal_session": signal_session,
        "cut_mode": None if marker is None else marker.mode,
        "deployed_revision_at_signal": None if marker is None else marker.deployed_revision,
        "cut_provenance_demonstrated": provenance,
    }
    release = bound.release
    if bound.status in (NO_RELEASE, CONFLICT, INVALID) or release is None:
        failure = {
            NO_RELEASE: RELEASE_MISSING, CONFLICT: RELEASE_DUAL_SOURCE_CONFLICT,
            INVALID: RELEASE_BINDING_INVALID,
        }.get(bound.status, RELEASE_MISSING)
        return SessionCompleteness(
            **base,
            release_source=bound.release_table if release is not None else None,
            release_policy_version=None if release is None else release["policy_version"],
            release_decision_hash=None if release is None else release["decision_hash"],
            release_dual_source_conflict=bound.status == CONFLICT,
            release_decision_hash_verified=False, release_membership_verified=False,
            research_population_complete=False, required_member_count=0,
            quarantined_member_count=0, completeness_failures=(failure,),
        )
    failures: set[str] = set()
    if release["policy_version"] != registered_policy_version:
        failures.add(RELEASE_POLICY_MISMATCH)
    snapshot = release["selection_snapshot"]
    hash_verified = _snapshot_hash(snapshot) == release["decision_hash"]
    if not hash_verified:
        failures.add(DECISION_HASH_MISMATCH)
    members = _members(release)
    if members is None:
        failures.add(MEMBERSHIP_INVALID)
    complete = research_population_complete(release)
    if not complete:
        failures.add(POPULATION_INCOMPLETE)
    required = members or ()
    quarantined = _quarantined(session, identity=identity, signal_session=signal_session,
                               symbols=[member.symbol for member in required])
    if quarantined:
        failures.add(MEMBER_QUARANTINED)
    evaluations = _evaluations(session, identity=identity, signal_session=signal_session,
                               symbols=[member.symbol for member in required])
    for member in required:
        rows = evaluations.get(member.symbol, [])
        if member.symbol in quarantined:
            continue
        if not rows:
            failures.add(EVALUATION_MISSING)
        elif len(rows) != 1 or not _evaluation_valid(rows[0], identity):
            failures.add(EVALUATION_INVALID)
    return SessionCompleteness(
        **base,
        release_source=bound.release_table,
        release_policy_version=release["policy_version"],
        release_decision_hash=release["decision_hash"],
        release_dual_source_conflict=False,
        release_decision_hash_verified=hash_verified,
        release_membership_verified=members is not None,
        research_population_complete=complete,
        required_member_count=len(required),
        quarantined_member_count=len(quarantined),
        completeness_failures=tuple(sorted(failures)),
        members=tuple(required),
    )


def _evaluations(
    session: Session, *, identity: SourceIdentity, signal_session: date, symbols: list[str],
) -> dict[str, list[Mapping[str, Any]]]:
    if not symbols:
        return {}
    rows = session.execute(text("""
        SELECT instrument.symbol, evaluation.status, evaluation.decision_hash,
               evaluation.decision_snapshot, strategy.code_hash AS version_code_hash
        FROM strategy_evaluations evaluation
        JOIN strategy_versions strategy ON strategy.id = evaluation.strategy_version_id
        JOIN instruments instrument ON instrument.id = evaluation.instrument_id
        WHERE evaluation.signal_session = :signal_session
          AND strategy.strategy_id = :strategy_id AND strategy.version = :version
          AND strategy.parameter_hash = :parameter_hash
          AND strategy.code_hash = :code_hash
          AND instrument.symbol = ANY(:symbols)
    """), {**identity.as_json(), "signal_session": signal_session,
           "symbols": symbols}).mappings().all()
    result: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        result.setdefault(str(row["symbol"]), []).append(dict(row))
    return result


def _evaluation_valid(row: Mapping[str, Any], identity: SourceIdentity) -> bool:
    snapshot = row["decision_snapshot"]
    return (
        row["status"] in _VALID_STATUSES
        and isinstance(snapshot, Mapping)
        and snapshot.get("status") == row["status"]
        and snapshot.get("strategy_id") == identity.strategy_id
        and snapshot.get("strategy_version") == identity.version
        and snapshot.get("parameter_hash") == identity.parameter_hash
        and snapshot.get("code_hash") == identity.code_hash
        and _snapshot_hash(snapshot) == row["decision_hash"]
    )


def _quarantined(
    session: Session, *, identity: SourceIdentity, signal_session: date, symbols: list[str],
) -> set[str]:
    """Members with quarantine evidence for this identity and session (no evaluation row)."""
    if not symbols:
        return set()
    keys = [f"{identity.strategy_id}:{identity.version}:{symbol}:{signal_session}"
            for symbol in symbols]
    rows = session.execute(text("""
        SELECT event_data->>'evaluation_key' AS evaluation_key, NULL AS symbol
        FROM audit_events
        WHERE action = 'EVALUATION_INPUT_CONFLICT_QUARANTINED'
          AND event_data->>'evaluation_key' = ANY(:keys)
        UNION ALL
        SELECT NULL, event_data->>'symbol'
        FROM audit_events
        WHERE action = 'DAILY_BAR_CONFLICT_QUARANTINED'
          AND event_data->>'symbol' = ANY(:symbols)
          AND occurred_at >= (SELECT market.close_at FROM market_sessions market
                              WHERE market.session_date = :signal_date)
          AND NOT EXISTS (
            SELECT 1 FROM strategy_evaluations evaluation
            JOIN strategy_versions strategy ON strategy.id = evaluation.strategy_version_id
            JOIN instruments instrument ON instrument.id = evaluation.instrument_id
            WHERE instrument.symbol = audit_events.event_data->>'symbol'
              AND evaluation.signal_session = :signal_date
              AND strategy.strategy_id = :strategy_id AND strategy.version = :version)
    """), {"keys": keys, "symbols": symbols, "signal_date": signal_session,
           "strategy_id": identity.strategy_id,
           "version": identity.version}).mappings().all()
    found: set[str] = set()
    for row in rows:
        if row["evaluation_key"]:
            found.add(str(row["evaluation_key"]).split(":")[2])
        elif row["symbol"]:
            found.add(str(row["symbol"]))
    return found & set(symbols)
