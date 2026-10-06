"""PostgreSQL reads, locks and appends for Shadow generations (W-05; migrations 0044, 0046).

Plain functions over a caller's session, so the planner, the governor and the
legacy nomination path share one strategy-wide lock and one notion of "open".
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.strategy.shadow_challenger import FrozenShadowProgram
from swing_trading_assistant.strategy.shadow_generation import (
    EARLY_STOP,
    TERMINAL,
    GenerationCalendar,
    GenerationIdentityError,
    RecordedRead,
    canonical_hash,
    canonical_json,
    early_stop_index,
    validate_early_stop,
)
from swing_trading_assistant.strategy.shadow_generation_closures import (
    CLOSURE_CONFLICT,
    CLOSURE_GENERATION_CLOSED,
    ClosureEvidence,
    ClosureRefused,
    GenerationClosure,
    validate_closure_evidence,
)
from swing_trading_assistant.strategy.shadow_generation_manifest import (
    ADMISSION_ALREADY_OPEN,
    ADMISSION_AUTHORITY_UNAVAILABLE,
    ADMISSION_CALENDAR_MISMATCH,
    ADMISSION_IDENTITY_CONFLICT,
    ADMISSION_LEGACY_PROGRAM_OPEN,
    ADMISSION_NOT_PROSPECTIVE,
    ActiveAuthority,
    GenerationAdmissionRefused,
    GenerationManifest,
    GenerationRegistration,
    build_generation_manifest,
    verify_generation_members,
)

OPEN_GENERATIONS_SQL = """
SELECT manifest.generation_id
FROM paper_shadow_generation_manifests manifest
WHERE manifest.strategy_id = :strategy_id
  AND NOT EXISTS (
    SELECT 1 FROM paper_shadow_generation_reads closing
    WHERE closing.generation_id = manifest.generation_id
      AND closing.read_kind IN ('TERMINAL', 'EARLY_STOP')
  )
ORDER BY manifest.frozen_at, manifest.generation_id
"""


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Generation times must be timezone-aware.")
    return value.astimezone(UTC)


def lock_strategy_generations(session: Session, *, strategy_id: str) -> None:
    """Serialize generation registration with legacy nomination for one strategy."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"shadow-generation-strategy:{strategy_id}"},
    )


def open_generation_ids(session: Session, *, strategy_id: str) -> tuple[uuid.UUID, ...]:
    return tuple(
        session.execute(text(OPEN_GENERATIONS_SQL), {"strategy_id": strategy_id}).scalars()
    )


def load_open_generation_programs(session: Session) -> tuple[FrozenShadowProgram, ...]:
    """Verified members of every open generation, B0 first, then V1, V2, V3."""
    generation_ids: tuple[uuid.UUID, ...] = tuple(
        session.execute(
            text(
                """
                SELECT manifest.generation_id
                FROM paper_shadow_generation_manifests manifest
                WHERE NOT EXISTS (
                  SELECT 1 FROM paper_shadow_generation_reads closing
                  WHERE closing.generation_id = manifest.generation_id
                    AND closing.read_kind IN ('TERMINAL', 'EARLY_STOP')
                )
                ORDER BY manifest.frozen_at, manifest.generation_id
                """
            )
        ).scalars()
    )
    return tuple(
        program
        for generation_id in generation_ids
        for program in load_generation_programs(session, generation_id=generation_id)
    )


def load_generation_programs(
    session: Session, *, generation_id: uuid.UUID
) -> tuple[FrozenShadowProgram, ...]:
    """The four members, verified against the manifest (identity fails closed)."""
    from swing_trading_assistant.strategy.shadow_repository import _program_from_row

    rows = tuple(
        dict(row)
        for row in session.execute(
            text(
                "SELECT * FROM paper_shadow_challenger_programs "
                "WHERE generation_id = :generation_id ORDER BY cohort_label"
            ),
            {"generation_id": generation_id},
        ).mappings()
    )
    programs = tuple(_program_from_row(row) for row in rows)
    verify_generation_members(
        manifest_row=load_generation_manifest_row(session, generation_id=generation_id),
        programs=programs,
        stored_program_hashes={row["id"]: str(row["program_hash"]) for row in rows},
    )
    return programs


def load_generation_manifest_row(
    session: Session, *, generation_id: uuid.UUID
) -> dict[str, Any]:
    row = (
        session.execute(
            text(
                "SELECT * FROM paper_shadow_generation_manifests "
                "WHERE generation_id = :generation_id"
            ),
            {"generation_id": generation_id},
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise GenerationIdentityError("Shadow generation manifest is missing.")
    return dict(row)


def load_generation_calendar(session: Session, *, generation_id: uuid.UUID) -> GenerationCalendar:
    """The frozen calendar, verified against its stored hash."""
    row = load_generation_manifest_row(session, generation_id=generation_id)
    calendar = GenerationCalendar.from_json(row["frozen_calendar"])
    if calendar.calendar_hash != row["frozen_calendar_hash"]:
        raise GenerationIdentityError("Frozen generation calendar does not match its hash.")
    return calendar


def recorded_reads(session: Session, *, generation_id: uuid.UUID) -> tuple[RecordedRead, ...]:
    return tuple(
        RecordedRead(kind=str(row["read_kind"]), session_index=int(row["session_index"]))
        for row in session.execute(
            text(
                "SELECT read_kind, session_index FROM paper_shadow_generation_reads "
                "WHERE generation_id = :generation_id ORDER BY session_index, read_kind"
            ),
            {"generation_id": generation_id},
        ).mappings()
    )


def generation_read_hash(
    *,
    generation_id: uuid.UUID,
    manifest_hash: str,
    kind: str,
    session_index: int,
    read_session: date,
    evidence_cutoff: datetime,
    status: str,
    winner: str | None,
    reason_codes: tuple[str, ...],
    report: Mapping[str, object],
) -> str:
    return canonical_hash(
        {
            "generation_id": str(generation_id),
            "manifest_hash": manifest_hash,
            "kind": kind,
            "session_index": session_index,
            "read_session": read_session,
            "evidence_cutoff": evidence_cutoff,
            "status": status,
            "winner": winner,
            "reason_codes": list(reason_codes),
            "report": report,
        }
    )


def append_generation_read(
    session: Session,
    *,
    generation_id: uuid.UUID,
    manifest_hash: str,
    kind: str,
    session_index: int,
    read_session: date,
    evidence_cutoff: datetime,
    status: str,
    winner: str | None,
    reason_codes: tuple[str, ...],
    report: Mapping[str, object],
    created_at: datetime,
) -> str:
    """Append one read; an identical retry is a no-op, a different one fails closed.

    The partial unique index refuses a second closing read (terminal or early
    stop), so there is never an extension or a second significance look.
    """
    report_hash = generation_read_hash(
        generation_id=generation_id, manifest_hash=manifest_hash, kind=kind,
        session_index=session_index, read_session=read_session,
        evidence_cutoff=evidence_cutoff, status=status, winner=winner,
        reason_codes=reason_codes, report=report,
    )
    stored = session.execute(
        text(
            "SELECT report_hash FROM paper_shadow_generation_reads "
            "WHERE generation_id=:generation_id AND read_kind=:kind "
            "AND session_index=:session_index"
        ),
        {"generation_id": generation_id, "kind": kind, "session_index": session_index},
    ).scalar_one_or_none()
    if stored is not None:
        if stored != report_hash:
            raise GenerationIdentityError("A different Shadow generation read already exists.")
        return report_hash
    session.execute(
        text(
            """
            INSERT INTO paper_shadow_generation_reads
              (id, generation_id, manifest_hash, read_kind, session_index, read_session,
               evidence_cutoff, status, winner, reason_codes, report, report_hash,
               created_at)
            VALUES
              (:id, :generation_id, :manifest_hash, :kind, :session_index, :read_session,
               :evidence_cutoff, :status, :winner, CAST(:reason_codes AS jsonb),
               CAST(:report AS jsonb), :report_hash, :created_at)
            """
        ),
        {
            "id": uuid.uuid5(uuid.NAMESPACE_URL, f"shadow-generation-read:{report_hash}"),
            "generation_id": generation_id,
            "manifest_hash": manifest_hash,
            "kind": kind,
            "session_index": session_index,
            "read_session": read_session,
            "evidence_cutoff": evidence_cutoff,
            "status": status,
            "winner": winner,
            "reason_codes": canonical_json(list(reason_codes)),
            "report": canonical_json(report),
            "report_hash": report_hash,
            "created_at": created_at,
        },
    )
    return report_hash


def stop_generation(
    session: Session,
    *,
    generation_id: uuid.UUID,
    reason_codes: tuple[str, ...],
    now: datetime,
) -> str:
    """Close a generation early as INCOMPLETE (safety or spending review only).

    An early stop never promotes: it writes no assessment and no winner, and the
    closing-read index then refuses the terminal read.
    """
    codes = validate_early_stop(reason_codes)
    row = load_generation_manifest_row(session, generation_id=generation_id)
    lock_strategy_generations(session, strategy_id=str(row["strategy_id"]))
    calendar = load_generation_calendar(session, generation_id=generation_id)
    closing = [
        item
        for item in recorded_reads(session, generation_id=generation_id)
        if item.kind in {TERMINAL, EARLY_STOP}
    ]
    if closing:
        raise GenerationIdentityError(
            f"Shadow generation is already closed by a {closing[0].kind} read."
        )
    index = early_stop_index(calendar, now=now)
    return append_generation_read(
        session,
        generation_id=generation_id,
        manifest_hash=str(row["manifest_hash"]),
        kind=EARLY_STOP,
        session_index=index,
        read_session=calendar.session(index).session_date,
        evidence_cutoff=now,
        status="INCOMPLETE",
        winner=None,
        reason_codes=codes,
        report={"status": "INCOMPLETE", "reason_codes": list(codes), "promotable": False},
        created_at=now,
    )


# --- confirmed exchange closures (N-09; migration 0046) ----------------------

_CLOSURE_COLUMNS = (
    "session_date, original_index, calendar_response_sha256, notice_sha256, "
    "calendar_fetched_at, notice_fetched_at, calendar_source, notice_source, recorded_at"
)


def _closure_from_row(row: Mapping[str, Any]) -> GenerationClosure:
    return GenerationClosure(
        session_date=row["session_date"],
        original_index=int(row["original_index"]),
        calendar_response_hash=str(row["calendar_response_sha256"]),
        notice_hash=str(row["notice_sha256"]),
        fetched_at=max(_aware(row["calendar_fetched_at"]), _aware(row["notice_fetched_at"])),
        calendar_source=str(row["calendar_source"]),
        notice_source=str(row["notice_source"]),
        recorded_at=_aware(row["recorded_at"]),
    )


def load_generation_closures(
    session: Session, *, generation_id: uuid.UUID, cutoff: datetime | None = None
) -> tuple[GenerationClosure, ...]:
    """Confirmed closures in date order; with ``cutoff``, only those known by then.

    A closure recorded (or whose evidence was fetched) after a read's fixed
    cutoff is not used by that read, so a late governor reproduces the read.
    """
    rows = session.execute(
        text(
            f"SELECT {_CLOSURE_COLUMNS} FROM paper_shadow_generation_closures "
            "WHERE generation_id = :generation_id ORDER BY session_date"
        ),
        {"generation_id": generation_id},
    ).mappings()
    closures = tuple(_closure_from_row(dict(row)) for row in rows)
    if cutoff is None:
        return closures
    return tuple(item for item in closures if item.available_at(cutoff))


def closure_record_hash(generation_id: uuid.UUID, closure: GenerationClosure) -> str:
    return canonical_hash({"generation_id": str(generation_id), **closure.as_json()})


def record_exchange_closure(
    session: Session,
    *,
    generation_id: uuid.UUID,
    evidence: ClosureEvidence,
    now: datetime,
) -> GenerationClosure:
    """Append one confirmed closure, or refuse without writing (N-09 (2), (5)).

    Under the strategy-wide generation lock: a closed generation, a date
    already recorded with different evidence, a failed/empty/truncated
    calendar response, a date the archived response lists as a session, drift,
    a missing notice, evidence fetched after the record or a record after the
    terminal cutoff, and a sixth closure are each refused with a stable code.
    An identical retry returns the stored record.
    """
    current = _aware(now)
    row = load_generation_manifest_row(session, generation_id=generation_id)
    lock_strategy_generations(session, strategy_id=str(row["strategy_id"]))
    if any(
        item.kind in {TERMINAL, EARLY_STOP}
        for item in recorded_reads(session, generation_id=generation_id)
    ):
        raise ClosureRefused(
            CLOSURE_GENERATION_CLOSED, "A closed generation's reads cannot be repaired."
        )
    calendar = load_generation_calendar(session, generation_id=generation_id)
    prior = load_generation_closures(session, generation_id=generation_id)
    stored = next((item for item in prior if item.session_date == evidence.session_date), None)
    if stored is not None:
        if (
            stored.calendar_response_hash == evidence.calendar_response_sha256
            and stored.notice_hash == evidence.notice_sha256
            and stored.calendar_source == evidence.calendar_source
            and stored.notice_source == evidence.notice_source
        ):
            return stored
        raise ClosureRefused(
            CLOSURE_CONFLICT, "This date is already confirmed closed with other evidence."
        )
    closure = validate_closure_evidence(calendar, evidence, recorded_at=current, prior=prior)
    record_hash = closure_record_hash(generation_id, closure)
    session.execute(
        text(
            """
            INSERT INTO paper_shadow_generation_closures
              (id, generation_id, closure_ordinal, session_date, original_index,
               calendar_source, calendar_request_start, calendar_request_end,
               calendar_http_status, calendar_response, calendar_response_sha256,
               calendar_fetched_at, notice_source, notice_content, notice_sha256,
               notice_fetched_at, recorded_at, record_hash)
            VALUES
              (:id, :generation_id, :ordinal, :session_date, :original_index,
               :calendar_source, :request_start, :request_end, :http_status,
               :calendar_response, :calendar_sha256, :calendar_fetched_at,
               :notice_source, :notice_content, :notice_sha256, :notice_fetched_at,
               :recorded_at, :record_hash)
            """
        ),
        {
            "id": uuid.uuid5(uuid.NAMESPACE_URL, f"shadow-generation-closure:{record_hash}"),
            "generation_id": generation_id,
            "ordinal": len(prior) + 1,
            "session_date": closure.session_date,
            "original_index": closure.original_index,
            "calendar_source": evidence.calendar_source,
            "request_start": evidence.calendar_request_start,
            "request_end": evidence.calendar_request_end,
            "http_status": evidence.calendar_http_status,
            "calendar_response": evidence.calendar_response,
            "calendar_sha256": evidence.calendar_response_sha256,
            "calendar_fetched_at": _aware(evidence.calendar_fetched_at),
            "notice_source": evidence.notice_source,
            "notice_content": evidence.notice_content,
            "notice_sha256": evidence.notice_sha256,
            "notice_fetched_at": _aware(evidence.notice_fetched_at),
            "recorded_at": current,
            "record_hash": record_hash,
        },
    )
    return closure


# --- registration and admission (N-02) --------------------------------------

LEGACY_OPEN_PROGRAMS_SQL = """
SELECT candidate.id
FROM paper_shadow_challenger_programs candidate
WHERE candidate.state = 'FROZEN'
  AND candidate.lifecycle_version = 'prospective-shadow-v1'
  AND candidate.strategy_id = :strategy_id
  AND NOT EXISTS (
    SELECT 1 FROM paper_shadow_challenger_promotions promotion
    WHERE promotion.program_id = candidate.id
  )
  AND NOT EXISTS (
    SELECT 1 FROM paper_shadow_challenger_assessments terminal
    WHERE terminal.program_id = candidate.id AND terminal.status = 'REJECTED'
  )
  AND NOT EXISTS (
    SELECT 1 FROM paper_shadow_challenger_plans plan
    JOIN LATERAL (
      SELECT event.state FROM paper_shadow_challenger_lifecycle_events event
      WHERE event.shadow_plan_id = plan.id ORDER BY event.sequence DESC LIMIT 1
    ) latest ON true
    WHERE plan.program_id = candidate.id AND latest.state = 'INCOMPLETE'
  )
"""


def read_active_authority(session: Session) -> ActiveAuthority | None:
    """The latest Paper activation (the actual incumbent), if it holds authority."""
    row = (
        session.execute(
            text(
                """
                SELECT strategy.strategy_id, strategy.version, strategy.parameter_hash,
                       activation.action, activation.paper_authority,
                       activation.live_authority
                FROM paper_strategy_activation_events activation
                JOIN strategy_versions strategy ON strategy.id = activation.strategy_version_id
                ORDER BY activation.occurred_at DESC, activation.id DESC
                LIMIT 1
                """
            )
        )
        .mappings()
        .one_or_none()
    )
    if (
        row is None
        or row["paper_authority"] is not True
        or row["live_authority"] is not False
        or row["action"] == "FROZEN"
    ):
        return None
    return ActiveAuthority(
        strategy_id=str(row["strategy_id"]),
        strategy_version=str(row["version"]),
        parameter_hash=str(row["parameter_hash"]),
    )


def _calendar_reasons(
    session: Session, *, calendar: GenerationCalendar, frozen_at: datetime
) -> tuple[str, ...]:
    """The frozen calendar must agree with every stored provider session it covers.

    The start session must be the first stored session after the freeze, every
    stored session up to the terminal date must be in the calendar with the same
    open and close, and no frozen date may be missing among stored dates.
    """
    rows = tuple(
        session.execute(
            text(
                """
                SELECT session_date, open_at, close_at FROM market_sessions
                WHERE open_at > :frozen_at AND session_date <= :terminal
                ORDER BY session_date
                """
            ),
            {"frozen_at": frozen_at, "terminal": calendar.terminal_session},
        ).mappings()
    )
    if not rows or rows[0]["session_date"] != calendar.start_session:
        return (ADMISSION_CALENDAR_MISMATCH,)
    frozen = {item.session_date: item for item in calendar.sessions}
    for row in rows:
        item = frozen.get(row["session_date"])
        if item is None or item.open_at != row["open_at"] or item.close_at != row["close_at"]:
            return (ADMISSION_CALENDAR_MISMATCH,)
    stored = {row["session_date"] for row in rows}
    last = rows[-1]["session_date"]
    if any(day not in stored for day in frozen if day <= last):
        return (ADMISSION_CALENDAR_MISMATCH,)
    return ()


def generation_registered(session: Session, *, registration: GenerationRegistration) -> bool:
    """Whether this registration (document hash, frozen calendar) was already admitted."""
    return (
        session.execute(
            text(
                "SELECT 1 FROM paper_shadow_generation_manifests "
                "WHERE strategy_id = :strategy_id AND registration_doc_hash = :doc_hash "
                "AND frozen_calendar_hash = :calendar_hash LIMIT 1"
            ),
            {
                "strategy_id": registration.strategy_id,
                "doc_hash": registration.registration_doc_hash,
                "calendar_hash": registration.calendar.calendar_hash,
            },
        ).first()
        is not None
    )


def register_generation(
    session: Session, *, registration: GenerationRegistration, now: datetime
) -> GenerationManifest:
    """Admit B0, V1, V2 and V3 on one start session, or refuse without writing.

    Identical re-registration is idempotent. A second, different generation
    while one is open, an open legacy program, a non-prospective start, a
    calendar that disagrees with the stored provider sessions or a missing
    Paper authority is refused. The real Paper Champion is never changed.
    """
    from swing_trading_assistant.strategy.shadow_repository import _json

    current = now.astimezone(UTC)
    lock_strategy_generations(session, strategy_id=registration.strategy_id)
    authority = read_active_authority(session)
    if authority is None or authority.strategy_id != registration.strategy_id:
        raise GenerationAdmissionRefused(
            ADMISSION_AUTHORITY_UNAVAILABLE, "No Paper authority to archive for B0."
        )
    manifest = build_generation_manifest(registration, authority=authority)
    stored = session.execute(
        text(
            "SELECT generation_id FROM paper_shadow_generation_manifests "
            "WHERE manifest_hash = :manifest_hash"
        ),
        {"manifest_hash": manifest.manifest_hash},
    ).scalar_one_or_none()
    if stored is not None:
        programs = load_generation_programs(session, generation_id=stored)
        if stored != manifest.generation_id or programs != manifest.programs:
            raise GenerationAdmissionRefused(
                ADMISSION_IDENTITY_CONFLICT, "Stored generation differs from its manifest."
            )
        return manifest
    calendar = registration.calendar
    if (
        _aware(registration.frozen_at) > current
        or current >= _aware(calendar.sessions[0].open_at)
    ):
        raise GenerationAdmissionRefused(
            ADMISSION_NOT_PROSPECTIVE, "A generation is admitted before its start session opens."
        )
    if open_generation_ids(session, strategy_id=registration.strategy_id):
        raise GenerationAdmissionRefused(
            ADMISSION_ALREADY_OPEN, "One open generation per base strategy."
        )
    if session.execute(
        text(LEGACY_OPEN_PROGRAMS_SQL), {"strategy_id": registration.strategy_id}
    ).first():
        raise GenerationAdmissionRefused(
            ADMISSION_LEGACY_PROGRAM_OPEN, "A legacy Shadow program is still open."
        )
    if _calendar_reasons(session, calendar=calendar, frozen_at=_aware(registration.frozen_at)):
        raise GenerationAdmissionRefused(
            ADMISSION_CALENDAR_MISMATCH, "Frozen calendar disagrees with stored sessions."
        )
    session.execute(
        text(
            """
            INSERT INTO paper_shadow_generation_manifests
              (generation_id, strategy_id, lifecycle_version, manifest_hash, manifest,
               registration_doc_path, registration_doc_hash, b0_documented_hash,
               b0_active_authority_hash, b0_active_strategy_version,
               b0_is_research_reference, frozen_calendar_hash, frozen_calendar,
               start_session, admission_end_session, terminal_session, state,
               frozen_at, created_at)
            VALUES
              (:generation_id, :strategy_id, 'shadow-generation-v2', :manifest_hash,
               CAST(:manifest AS jsonb), :doc_path, :doc_hash, :b0_documented_hash,
               :b0_active_authority_hash, :b0_active_strategy_version,
               :b0_is_research_reference, :calendar_hash, CAST(:calendar AS jsonb),
               :start_session, :admission_end_session, :terminal_session, 'FROZEN',
               :frozen_at, :created_at)
            """
        ),
        {
            "generation_id": manifest.generation_id,
            "strategy_id": registration.strategy_id,
            "manifest_hash": manifest.manifest_hash,
            "manifest": canonical_json(manifest.manifest),
            "doc_path": registration.registration_doc_path,
            "doc_hash": registration.registration_doc_hash,
            "b0_documented_hash": manifest.b0_documented_hash,
            "b0_active_authority_hash": manifest.b0_active_authority_hash,
            "b0_active_strategy_version": authority.strategy_version,
            "b0_is_research_reference": manifest.b0_is_research_reference,
            "calendar_hash": calendar.calendar_hash,
            "calendar": canonical_json(calendar.as_json()),
            "start_session": calendar.start_session,
            "admission_end_session": calendar.admission_end_session,
            "terminal_session": calendar.terminal_session,
            "frozen_at": _aware(registration.frozen_at),
            "created_at": current,
        },
    )
    for program in manifest.programs:
        session.execute(
            text(
                """
                INSERT INTO paper_shadow_challenger_programs
                  (id, hypothesis_id, source_trial_id, strategy_id,
                   base_strategy_version, base_parameter_hash,
                   challenger_parameter_hash, challenger_parameters,
                   risk_envelope_hash, universe_release_hash,
                   market_calendar_hash, planning_policy_hash,
                   historical_evidence_hash, initial_checkpoint_hash,
                   initial_equity, initial_cash, initial_buying_power,
                   holdout_started_on, holdout_planning_ends_on, frozen_at,
                   program_hash, state, paper_authority, live_authority, created_at,
                   lifecycle_version, admission_sessions, maturation_sessions,
                   terminal_session_index, descriptive_read_indexes,
                   frozen_calendar_hash, generation_id, cohort_label)
                VALUES
                  (:id, NULL, NULL, :strategy_id,
                   :base_strategy_version, :base_parameter_hash,
                   :challenger_parameter_hash, CAST(:challenger_parameters AS jsonb),
                   :risk_envelope_hash, :universe_release_hash,
                   :market_calendar_hash, :planning_policy_hash,
                   :historical_evidence_hash, :initial_checkpoint_hash,
                   :initial_equity, :initial_cash, :initial_buying_power,
                   :holdout_started_on, :holdout_planning_ends_on, :frozen_at,
                   :program_hash, 'FROZEN', false, false, :created_at,
                   :lifecycle_version, :admission_sessions, :maturation_sessions,
                   :terminal_session_index, CAST(:descriptive_read_indexes AS jsonb),
                   :frozen_calendar_hash, :generation_id, :cohort_label)
                """
            ),
            {
                **{
                    key: getattr(program, key)
                    for key in (
                        "id", "strategy_id", "base_strategy_version", "base_parameter_hash",
                        "challenger_parameter_hash", "risk_envelope_hash",
                        "universe_release_hash", "market_calendar_hash",
                        "planning_policy_hash", "historical_evidence_hash",
                        "initial_checkpoint_hash", "initial_equity", "initial_cash",
                        "initial_buying_power", "holdout_started_on",
                        "holdout_planning_ends_on", "frozen_at", "lifecycle_version",
                        "admission_sessions", "maturation_sessions",
                        "terminal_session_index", "frozen_calendar_hash", "generation_id",
                        "cohort_label",
                    )
                },
                "challenger_parameters": _json(program.challenger_parameters),
                "descriptive_read_indexes": _json(list(program.descriptive_read_indexes or ())),
                "program_hash": program.program_hash,
                "created_at": current,
            },
        )
    # Read back through the verifier: what was written is exactly the manifest.
    if load_generation_programs(session, generation_id=manifest.generation_id) != (
        manifest.programs
    ):
        raise GenerationAdmissionRefused(
            ADMISSION_IDENTITY_CONFLICT, "Admitted programs do not reproduce the manifest."
        )
    return manifest
