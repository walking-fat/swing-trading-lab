"""W-47 Part B (migration 0053): cut markers, release bindings and evidence releases.

Design: docs/reviews/2026-12-14-w47-kill-record-design.md B-2 (cadence, Q11), B-3 (Q8)
and section 19, where 19.9 governs:

* A cut marker is reserved, immutable, per full source identity and signal session, with
  the mode and the deployed revision, before any cut work. It holds no release reference.
* A release is bound to a marker in a separate append-only binding, unique on the marker
  and on (release_table, release_id), inserted in the release's own transaction under the
  serialized publication ownership of the signal session. A retry may reuse only its own
  verified binding; an unbound publication row is never claimed retrospectively.
* Readers resolve a release only through their own identity's marker and binding, verify
  mode, identity, session, release reference, actual policy and full decision hash
  together, and reject the identity's session when a second release of the same identity
  and session exists in either table. They never fall back to another identity.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.evaluation_only import (
    CUT_MODE_EVALUATION_ONLY,
    CUT_MODE_PUBLICATION,
    CUT_MODES,
    CUT_REVISION_CHANGED,
    RELEASE_TABLE_EVIDENCE,
    RELEASE_TABLE_PUBLICATION,
    SourceIdentity,
)

_NAMESPACE = uuid.UUID("06d27229-0cf0-4fd0-8b02-04482d849c76")  # persistence.champion

RESOLVED = "RESOLVED"
NO_RELEASE = "NO_RELEASE"  # no marker, no binding: the identity has no release
CONFLICT = "CONFLICT"  # two releases bound to one identity and session
INVALID = "INVALID"  # the binding does not reproduce (missing row, identity, hash ...)


class CutModeConflict(RuntimeError):
    """The session's cut is reserved in the other mode (Q11): nothing is evaluated."""


class ReleaseBindingRefused(RuntimeError):
    """A publication cut may not use the session's stored release (19.9.2; 20.8.2 item 3).

    The marker is not this publisher's, or the stored row is unbound or bound to another
    identity. Immutable rows decide it, so a retry of the same session cannot succeed.
    """


def _id(name: str) -> uuid.UUID:
    return uuid.uuid5(_NAMESPACE, name)


def _hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def publication_lock(session: Session, signal_session: date) -> None:
    """Serialized publication ownership of one signal session (19.9.2)."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"paper-universe-publication:{signal_session.isoformat()}"},
    )


@dataclass(frozen=True, slots=True)
class CutMarker:
    id: uuid.UUID
    identity: SourceIdentity
    signal_session: date
    mode: str
    deployed_revision: str | None
    activation_event_id: uuid.UUID | None
    reserved_at: datetime


def marker_id(identity: SourceIdentity, signal_session: date) -> uuid.UUID:
    return _id(f"evaluation-cut-marker:{identity.key}:{signal_session.isoformat()}")


def _marker_from_row(row: Mapping[Any, Any]) -> CutMarker:
    return CutMarker(
        id=row["id"],
        identity=SourceIdentity(
            strategy_id=row["strategy_id"], version=row["strategy_version"],
            parameter_hash=row["parameter_hash"], code_hash=row["code_hash"],
            source_universe_policy_version=row["source_universe_policy_version"],
        ),
        signal_session=row["signal_session"],
        mode=row["mode"],
        deployed_revision=row["deployed_revision"],
        activation_event_id=row["activation_event_id"],
        reserved_at=row["reserved_at"],
    )


_MARKER_COLUMNS = """
    id, strategy_id, strategy_version, parameter_hash, code_hash,
    source_universe_policy_version, signal_session, mode, deployed_revision,
    activation_event_id, reserved_at
"""


def read_marker(
    session: Session, identity: SourceIdentity, signal_session: date,
) -> CutMarker | None:
    row = session.execute(text(f"""
        SELECT {_MARKER_COLUMNS} FROM evaluation_cut_markers
        WHERE strategy_id = :strategy_id AND strategy_version = :version
          AND parameter_hash = :parameter_hash AND code_hash = :code_hash
          AND source_universe_policy_version = :source_universe_policy_version
          AND signal_session = :signal_session
    """), {**identity.as_json(), "signal_session": signal_session}).mappings().one_or_none()
    return None if row is None else _marker_from_row(row)


def reserve_marker(
    session: Session,
    *,
    identity: SourceIdentity,
    signal_session: date,
    mode: str,
    deployed_revision: str | None,
    activation_event_id: uuid.UUID | None,
    reserved_at: datetime,
) -> CutMarker:
    """Reserve (or re-read) the session's one marker; raise if it holds the other mode.

    The first reservation is never replaced: a later cycle of the same cut keeps the
    original deployed revision (14.1 item 6). A cycle that then does cut work on the
    incomplete cut under another revision is recorded by ``record_cut_work_revision``.
    """
    if mode not in CUT_MODES:
        raise ValueError("Unknown evaluation cut mode.")
    if mode == CUT_MODE_EVALUATION_ONLY and activation_event_id is None:
        raise ValueError("An evaluation-only cut needs its FROZEN activation row.")
    if reserved_at.tzinfo is None:
        raise ValueError("reserved_at must be timezone-aware.")
    identifier = marker_id(identity, signal_session)
    session.execute(text("""
        INSERT INTO evaluation_cut_markers
          (id, strategy_id, strategy_version, parameter_hash, code_hash,
           source_universe_policy_version, signal_session, mode, deployed_revision,
           activation_event_id, reserved_at)
        VALUES (:id, :strategy_id, :version, :parameter_hash, :code_hash,
                :source_universe_policy_version, :signal_session, :mode,
                :deployed_revision, :activation_event_id, :reserved_at)
        ON CONFLICT DO NOTHING
    """), {
        "id": identifier, **identity.as_json(), "signal_session": signal_session,
        "mode": mode, "deployed_revision": deployed_revision,
        "activation_event_id": activation_event_id,
        "reserved_at": reserved_at.astimezone(UTC),
    })
    marker = read_marker(session, identity, signal_session)
    if marker is None or marker.id != identifier:
        raise RuntimeError("Evaluation cut marker could not be reserved.")
    if marker.mode != mode:
        raise CutModeConflict(
            f"Signal session {signal_session.isoformat()} is reserved as {marker.mode}."
        )
    return marker


def record_cut_work_revision(
    session: Session, *, marker: CutMarker, deployed_revision: str | None, at: datetime,
) -> bool:
    """Record a cycle doing cut work on a not yet complete cut under another revision.

    14.1 item 6: only a partly completed cut that spans two deployments needs its
    provenance demonstrated. The caller calls this only when the cycle does cut work on a
    cut whose output is not yet complete (fix round 1, item 2); a later cycle of a
    completed cut under another revision records nothing. Returns True when written.
    """
    if marker.deployed_revision == deployed_revision:
        return False
    key = f"evaluation-cut-revision:{marker.id}:{deployed_revision or 'unknown'}"
    session.execute(text("""
        INSERT INTO audit_events
          (id, actor, action, entity_type, entity_id, event_data, occurred_at,
           idempotency_key)
        VALUES (:id, 'system:champion-v1-worker', :action, 'evaluation_cut_marker',
                :entity_id, CAST(:data AS jsonb), :occurred_at, :key)
        ON CONFLICT (idempotency_key) DO NOTHING
    """), {
        "id": _id(f"audit:{key}"), "action": CUT_REVISION_CHANGED, "entity_id": marker.id,
        "data": json.dumps({
            "signal_session": marker.signal_session.isoformat(), "mode": marker.mode,
            "marker_revision": marker.deployed_revision, "cycle_revision": deployed_revision,
        }, sort_keys=True),
        "occurred_at": at.astimezone(UTC), "key": key,
    })
    return True


def record_new_release_write(
    session: Session, *, marker: CutMarker, release_table: str, release_id: uuid.UUID,
    deployed_revision: str | None, at: datetime,
) -> bool:
    """Record the cycle's revision before it writes a new release (20.8.2 item 1).

    Runs in the release's transaction, under the session's publication ownership and
    before the insert, so a committed release never lacks the record. A reread of a
    stored release is not cut work and records nothing.
    """
    if release_table not in (RELEASE_TABLE_PUBLICATION, RELEASE_TABLE_EVIDENCE):
        raise ValueError("Unknown release table.")
    if session.execute(
        text(f"SELECT EXISTS (SELECT 1 FROM {release_table} WHERE id = :id)"),
        {"id": release_id},
    ).scalar_one():
        return False
    return record_cut_work_revision(
        session, marker=marker, deployed_revision=deployed_revision, at=at,
    )


def cut_provenance_demonstrated(session: Session, marker: CutMarker) -> bool:
    """False when any later cycle of this cut ran under another revision (14.1 item 6)."""
    return not session.execute(text("""
        SELECT EXISTS (SELECT 1 FROM audit_events
                       WHERE action = :action AND entity_type = 'evaluation_cut_marker'
                         AND entity_id = :marker)
    """), {"action": CUT_REVISION_CHANGED, "marker": marker.id}).scalar_one()


def bind_release(
    session: Session,
    *,
    marker: CutMarker,
    release_table: str,
    release_id: uuid.UUID,
    policy_version: str,
    decision_hash: str,
    bound_at: datetime,
) -> bool:
    """Bind a release to its marker inside the release's transaction.

    Returns False (binds nothing) when the release is already bound to another marker,
    so a second identity never binds or reuses that row. Raises when this marker is
    already bound to a different release: a retry may reuse only its own binding.
    """
    if release_table not in (RELEASE_TABLE_PUBLICATION, RELEASE_TABLE_EVIDENCE):
        raise ValueError("Unknown release table.")
    if (release_table == RELEASE_TABLE_PUBLICATION) != (marker.mode == CUT_MODE_PUBLICATION):
        raise ValueError("A release binds only to a marker of its own mode.")
    if not marker.identity.admits_policy(policy_version):
        raise ValueError("The release policy is outside the identity's policy family.")
    session.execute(text("""
        INSERT INTO universe_release_bindings
          (id, marker_id, release_table, release_id, signal_session, policy_version,
           decision_hash, bound_at)
        VALUES (:id, :marker_id, :release_table, :release_id, :signal_session,
                :policy_version, :decision_hash, :bound_at)
        ON CONFLICT DO NOTHING
    """), {
        "id": _id(f"universe-release-binding:{marker.id}"), "marker_id": marker.id,
        "release_table": release_table, "release_id": release_id,
        "signal_session": marker.signal_session, "policy_version": policy_version,
        "decision_hash": decision_hash, "bound_at": bound_at.astimezone(UTC),
    })
    own = session.execute(text("""
        SELECT release_table, release_id, signal_session, policy_version, decision_hash
        FROM universe_release_bindings WHERE marker_id = :marker_id
    """), {"marker_id": marker.id}).mappings().one_or_none()
    if own is None:
        # The release is already bound by another marker: this identity binds nothing.
        return False
    if (
        own["release_table"] != release_table
        or own["release_id"] != release_id
        or own["signal_session"] != marker.signal_session
        or own["policy_version"] != policy_version
        or own["decision_hash"] != decision_hash
    ):
        raise RuntimeError("The cut marker is already bound to another release.")
    return True


@dataclass(frozen=True, slots=True)
class BoundRelease:
    """One reader's resolution of its own identity's release for one session."""

    status: str
    marker: CutMarker | None = None
    release_table: str | None = None
    release: Mapping[str, Any] | None = None
    reason: str | None = None

    @property
    def resolved(self) -> bool:
        return self.status == RESOLVED and self.release is not None


_RELEASE_COLUMNS = """
    id, policy_version, signal_session, base_universe_version, target_size, core_count,
    dynamic_count, decision_hash, selection_snapshot, complete, operational_usable,
    created_at
"""


def resolve_bound_release(
    session: Session, identity: SourceIdentity, signal_session: date,
) -> BoundRelease:
    """The one release bound to ``identity`` for ``signal_session`` (19.3, 19.9.2)."""
    marker = read_marker(session, identity, signal_session)
    if marker is None:
        return BoundRelease(NO_RELEASE, reason="CUT_MARKER_MISSING")
    binding = session.execute(text("""
        SELECT release_table, release_id, signal_session, policy_version, decision_hash
        FROM universe_release_bindings WHERE marker_id = :marker_id
    """), {"marker_id": marker.id}).mappings().one_or_none()
    others = session.execute(text("""
        SELECT id FROM paper_research_universe_evidence
        WHERE strategy_id = :strategy_id AND strategy_version = :version
          AND parameter_hash = :parameter_hash AND code_hash = :code_hash
          AND source_universe_policy_version = :source_universe_policy_version
          AND signal_session = :signal_session
    """), {**identity.as_json(), "signal_session": signal_session}).scalars().all()
    if binding is None:
        # An evidence row carries its identity: two of them are a conflict even unbound.
        if len(others) > 1:
            return BoundRelease(CONFLICT, marker=marker, reason="DUPLICATE_EVIDENCE_RELEASE")
        return BoundRelease(NO_RELEASE, marker=marker, reason="RELEASE_BINDING_MISSING")
    table = binding["release_table"]
    if table == RELEASE_TABLE_PUBLICATION:
        row = session.execute(text(f"""
            SELECT {_RELEASE_COLUMNS}, paper_authority, live_authority
            FROM paper_universe_releases WHERE id = :id
        """), {"id": binding["release_id"]}).mappings().one_or_none()
    else:
        row = session.execute(text(f"""
            SELECT {_RELEASE_COLUMNS}, entry_authority_state, activation_event_id,
                   strategy_id, strategy_version, parameter_hash, code_hash,
                   source_universe_policy_version
            FROM paper_research_universe_evidence WHERE id = :id
        """), {"id": binding["release_id"]}).mappings().one_or_none()
    if row is None:
        return BoundRelease(INVALID, marker=marker, release_table=table,
                            reason="BOUND_RELEASE_MISSING")
    release = dict(row)
    conflicting = [other for other in others if other != release["id"]]
    if conflicting:
        return BoundRelease(CONFLICT, marker=marker, release_table=table, release=release,
                            reason="DUAL_SOURCE_RELEASE")
    snapshot = release.get("selection_snapshot")
    checks = (
        (table == RELEASE_TABLE_PUBLICATION) == (marker.mode == CUT_MODE_PUBLICATION),
        release["signal_session"] == signal_session == binding["signal_session"],
        release["policy_version"] == binding["policy_version"],
        identity.admits_policy(release["policy_version"]),
        release["decision_hash"] == binding["decision_hash"],
        isinstance(snapshot, dict),
    )
    if not all(checks):
        return BoundRelease(INVALID, marker=marker, release_table=table, release=release,
                            reason="RELEASE_BINDING_INCONSISTENT")
    if table == RELEASE_TABLE_PUBLICATION:
        if release["paper_authority"] is not True or release["live_authority"] is not False:
            return BoundRelease(INVALID, marker=marker, release_table=table, release=release,
                                reason="RELEASE_AUTHORITY_INVALID")
    elif (
        release["entry_authority_state"] != "DISABLED"
        or release["activation_event_id"] != marker.activation_event_id
        or SourceIdentity(
            strategy_id=release["strategy_id"], version=release["strategy_version"],
            parameter_hash=release["parameter_hash"], code_hash=release["code_hash"],
            source_universe_policy_version=release["source_universe_policy_version"],
        ) != identity
        or not isinstance(snapshot, dict)
        or snapshot.get("entry_authority_state") != "DISABLED"
        or "paper_authority" in snapshot
    ):
        return BoundRelease(INVALID, marker=marker, release_table=table, release=release,
                            reason="EVIDENCE_IDENTITY_INVALID")
    return BoundRelease(RESOLVED, marker=marker, release_table=table, release=release)


def require_publication_marker(
    marker: CutMarker | None, *, identity: SourceIdentity, signal_session: date,
) -> CutMarker:
    """The marker of this publisher's own publication cut, or a refusal."""
    if marker is None:
        raise ReleaseBindingRefused("A publication cut needs its own cut marker.")
    if (
        marker.mode != CUT_MODE_PUBLICATION
        or marker.signal_session != signal_session
        or marker.identity != identity
    ):
        raise ReleaseBindingRefused("The cut marker is not this publisher's.")
    return marker


def verify_own_publication(session: Session, marker: CutMarker) -> None:
    """Refuse a stored publication row this marker's own binding does not resolve to.

    The caller holds ``publication_lock``. The session's rows of every policy version count:
    a second identity never reads, reuses or replaces another identity's release.
    """
    stored = session.execute(text(
        "SELECT id FROM paper_universe_releases WHERE signal_session = :session"
    ), {"session": marker.signal_session}).scalars().all()
    if not stored:
        return
    bound = resolve_bound_release(session, marker.identity, marker.signal_session)
    if not bound.resolved or bound.marker != marker or bound.release is None or (
        [bound.release["id"]] != list(stored)
    ):
        raise ReleaseBindingRefused(
            f"The stored release is not bound to this cut: {bound.reason or 'OTHER_RELEASE'}."
        )


def evidence_release_id(
    identity: SourceIdentity, policy_version: str, signal_session: date,
) -> uuid.UUID:
    return _id(
        f"paper-research-universe-evidence:{identity.key}:{policy_version}:"
        f"{signal_session.isoformat()}"
    )


def write_evidence_release(
    session: Session,
    *,
    marker: CutMarker,
    policy_version: str,
    base_universe_version: str,
    target_size: int,
    core_count: int,
    dynamic_count: int,
    decision_hash: str,
    selection_snapshot: Mapping[str, Any],
    complete: bool,
    recorded_at: datetime,
) -> uuid.UUID:
    """Insert (or re-read and verify) the evidence release, then bind it (same transaction).

    The caller holds ``publication_lock`` for the session. The evidence row's id is a
    function of identity, actual policy and session, so a retry finds its own row.
    """
    if marker.mode != CUT_MODE_EVALUATION_ONLY or marker.activation_event_id is None:
        raise ValueError("Evidence releases belong to evaluation-only markers.")
    if hashlib.sha256(
        json.dumps(selection_snapshot, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest() != decision_hash:
        raise ValueError("Evidence decision hash does not match its snapshot.")
    identity = marker.identity
    release_id = evidence_release_id(identity, policy_version, marker.signal_session)
    values = {
        "id": release_id, "policy_version": policy_version,
        "signal_session": marker.signal_session,
        "base_universe_version": base_universe_version, "target_size": target_size,
        "core_count": core_count, "dynamic_count": dynamic_count,
        "decision_hash": decision_hash,
        "selection_snapshot": json.dumps(selection_snapshot, sort_keys=True),
        "complete": complete, "activation_event_id": marker.activation_event_id,
        **identity.as_json(), "created_at": recorded_at.astimezone(UTC),
    }
    session.execute(text("""
        INSERT INTO paper_research_universe_evidence
          (id, policy_version, signal_session, base_universe_version, target_size,
           core_count, dynamic_count, decision_hash, selection_snapshot, complete,
           operational_usable, entry_authority_state, activation_event_id, strategy_id,
           strategy_version, parameter_hash, code_hash, source_universe_policy_version,
           created_at)
        VALUES (:id, :policy_version, :signal_session, :base_universe_version, :target_size,
                :core_count, :dynamic_count, :decision_hash,
                CAST(:selection_snapshot AS jsonb), :complete, true, 'DISABLED',
                :activation_event_id, :strategy_id, :version, :parameter_hash, :code_hash,
                :source_universe_policy_version, :created_at)
        ON CONFLICT (id) DO NOTHING
    """), values)
    stored = session.execute(text(f"""
        SELECT {_RELEASE_COLUMNS}, activation_event_id FROM paper_research_universe_evidence
        WHERE id = :id
    """), {"id": release_id}).mappings().one()
    if (
        stored["decision_hash"] != decision_hash
        or stored["selection_snapshot"] != dict(selection_snapshot)
        or stored["core_count"] != core_count
        or stored["dynamic_count"] != dynamic_count
        or stored["activation_event_id"] != marker.activation_event_id
    ):
        raise RuntimeError("Evidence release conflicted with the stored row.")
    if not bind_release(
        session, marker=marker, release_table=RELEASE_TABLE_EVIDENCE, release_id=release_id,
        policy_version=policy_version, decision_hash=decision_hash, bound_at=recorded_at,
    ):
        raise RuntimeError("Evidence release is bound to another marker.")
    return release_id


# --- evaluation-only cadence state (B-2 Q11; keyed by the five fields) ----------------


@dataclass(frozen=True, slots=True)
class EvaluationOnlyState:
    outcome: str
    updated_at: datetime
    retry_after: datetime
    signal_session: date | None


def read_evaluation_only_state(
    session: Session, identity: SourceIdentity,
) -> EvaluationOnlyState | None:
    row = session.execute(text("""
        SELECT outcome, updated_at, retry_after, signal_session
        FROM evaluation_only_runtime_state WHERE identity_key = :key
    """), {"key": identity.key}).mappings().one_or_none()
    return None if row is None else EvaluationOnlyState(**row)


def write_evaluation_only_state(
    session: Session, identity: SourceIdentity, state: EvaluationOnlyState,
) -> None:
    updated = session.execute(text("""
        INSERT INTO evaluation_only_runtime_state
          (identity_key, outcome, updated_at, retry_after, signal_session)
        VALUES (:key, :outcome, :updated_at, :retry_after, :signal_session)
        ON CONFLICT (identity_key) DO UPDATE SET
          outcome = EXCLUDED.outcome, updated_at = EXCLUDED.updated_at,
          retry_after = EXCLUDED.retry_after, signal_session = EXCLUDED.signal_session
        WHERE evaluation_only_runtime_state.updated_at <= EXCLUDED.updated_at
        RETURNING identity_key
    """), {
        "key": identity.key, "outcome": state.outcome, "updated_at": state.updated_at,
        "retry_after": state.retry_after, "signal_session": state.signal_session,
    }).scalar_one_or_none()
    if updated is None:
        raise ValueError("Evaluation-only cadence state cannot move backward in time.")


__all__ = [
    "CONFLICT",
    "INVALID",
    "NO_RELEASE",
    "RESOLVED",
    "BoundRelease",
    "CutMarker",
    "CutModeConflict",
    "EvaluationOnlyState",
    "ReleaseBindingRefused",
    "bind_release",
    "cut_provenance_demonstrated",
    "evidence_release_id",
    "marker_id",
    "publication_lock",
    "read_evaluation_only_state",
    "read_marker",
    "record_cut_work_revision",
    "record_new_release_write",
    "require_publication_marker",
    "reserve_marker",
    "resolve_bound_release",
    "verify_own_publication",
    "write_evaluation_only_state",
    "write_evidence_release",
    "_hash",
]
