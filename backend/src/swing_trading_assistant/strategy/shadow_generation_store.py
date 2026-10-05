"""PostgreSQL reads, locks and appends for Shadow generations (W-05; migration 0044).

Plain functions over a caller's session, so the planner, the governor and the
legacy nomination path share one strategy-wide lock and one notion of "open".
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import date, datetime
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
    """Programs of every open generation, B0 first, then V1, V2, V3."""
    from swing_trading_assistant.strategy.shadow_repository import _program_from_row

    rows = session.execute(
        text(
            """
            SELECT program.*
            FROM paper_shadow_challenger_programs program
            JOIN paper_shadow_generation_manifests manifest
              ON manifest.generation_id = program.generation_id
            WHERE program.lifecycle_version = 'shadow-generation-v2'
              AND program.state = 'FROZEN'
              AND NOT EXISTS (
                SELECT 1 FROM paper_shadow_generation_reads closing
                WHERE closing.generation_id = manifest.generation_id
                  AND closing.read_kind IN ('TERMINAL', 'EARLY_STOP')
              )
            ORDER BY manifest.frozen_at, manifest.generation_id, program.cohort_label
            """
        )
    ).mappings()
    return tuple(_program_from_row(dict(row)) for row in rows)


def load_generation_programs(
    session: Session, *, generation_id: uuid.UUID
) -> tuple[FrozenShadowProgram, ...]:
    from swing_trading_assistant.strategy.shadow_repository import _program_from_row

    rows = session.execute(
        text(
            "SELECT * FROM paper_shadow_challenger_programs "
            "WHERE generation_id = :generation_id ORDER BY cohort_label"
        ),
        {"generation_id": generation_id},
    ).mappings()
    return tuple(_program_from_row(dict(row)) for row in rows)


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
