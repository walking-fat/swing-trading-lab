"""Immutable advisor reading independent of notifier delivery and AI generation."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.ai_critique import validate_critique
from swing_trading_assistant.event_analysis import event_context_lines
from swing_trading_assistant.learning_activity import cancellation_study_lines
from swing_trading_assistant.persistence.paper_execution import canonical_hash
from swing_trading_assistant.ui_api.contracts import UiContract


class ReportSection(UiContract):
    kind: Literal[
        "paper_activity_summary",
        "strategy_observations",
        "risk_observations",
        "data_quality_observations",
        "next_review_actions",
        "strategy_change_rationale",
        "candidate_notes",
    ]
    paragraphs: tuple[str, ...] = Field(max_length=100)


class ReportView(UiContract):
    report_id: UUID
    session_date: date
    created_at: AwareDatetime
    evidence_as_of: AwareDatetime
    source_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    report_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    strategy_id: str = Field(max_length=64)
    strategy_version: str = Field(max_length=32)
    language: Literal["und"] = "und"  # Historic reports have no recorded language metadata.
    summary: str = Field(max_length=1500)
    sections: tuple[ReportSection, ...] = Field(default=(), max_length=7)
    historical: Literal[True] = True
    execution_authority: Literal[False] = False


class ReportsView(UiContract):
    generated_at: AwareDatetime
    availability: Literal["AVAILABLE", "EMPTY", "UNAVAILABLE"]
    freshness: Literal["NOT_APPLICABLE"] = "NOT_APPLICABLE"
    items: tuple[ReportView, ...] = Field(default=(), max_length=100)
    next_cursor: str | None = None
    execution_authority: Literal[False] = False


# At most one bounded document per session. No prompt, raw facts or account payloads leave here.
COLUMNS = """id, signal_session, as_of, strategy_id, strategy_version, source_set_hash,
 report_hash, created_at, CASE WHEN octet_length(report::text) <= 1048576 THEN report
 ELSE NULL END AS report"""


def _paragraph(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 5000:
        raise ValueError("Invalid report prose")
    return value


def project_report(row: Mapping[str, Any], *, now: datetime, detail: bool) -> ReportView:
    raw = row["report"]
    if (
        not isinstance(raw, dict)
        or canonical_hash(raw) != row["report_hash"]
        or row["as_of"] > row["created_at"]
        or row["created_at"] > now
        or raw.get("signal_session") != row["signal_session"].isoformat()
        or not isinstance(raw.get("as_of"), str)
        or datetime.fromisoformat(raw["as_of"].replace("Z", "+00:00")) != row["as_of"]
    ):
        raise ValueError("Invalid immutable report")
    sections = []
    if detail:
        for kind in (
            "paper_activity_summary",
            "strategy_observations",
            "risk_observations",
            "data_quality_observations",
            "next_review_actions",
            "strategy_change_rationale",
            "candidate_notes",
        ):
            value = raw.get(kind)
            if kind == "candidate_notes":
                if not isinstance(value, list) or len(value) > 100:
                    raise ValueError("Invalid candidate prose")
                paragraphs = []
                for note in value:
                    if not isinstance(note, dict):
                        raise ValueError("Invalid candidate note")
                    uncertainties = note.get("uncertainties")
                    if not isinstance(uncertainties, list) or len(uncertainties) > 20:
                        raise ValueError("Invalid candidate uncertainty")
                    paragraphs.append(
                        _paragraph(note["symbol"])
                        + " · "
                        + _paragraph(note["observation"])
                        + "\n"
                        + "\n".join(_paragraph(v) for v in uncertainties)
                    )
            elif isinstance(value, str):
                paragraphs = [_paragraph(value)]
            elif isinstance(value, list) and len(value) <= 100:
                paragraphs = [_paragraph(v) for v in value]
            else:
                raise ValueError("Invalid report section")
            if kind == "paper_activity_summary" and isinstance(raw.get("learning_activity"), dict):
                activity = raw["learning_activity"]
                if (activity.get("schema_version") != "learning-activity-v1"
                        or activity.get("strategy_id") != row["strategy_id"]
                        or activity.get("strategy_version") != row["strategy_version"]):
                    raise ValueError("Learning activity identity mismatch")
                counts = activity.get("weekly_counts", {})
                if not isinstance(counts, dict):
                    raise ValueError("Invalid learning counts")
                labels = {
                    "new_saved_hypotheses": "Saved hypotheses",
                    "unique_hypotheses_replayed": "Unique hypotheses replayed",
                    "persisted_replay_attempts": "Persisted replay attempts",
                    "terminal_replay_attempts": "Terminal replay attempts",
                    "new_prospective_programs": "New prospective programs",
                    "first_completed_prospective_programs": "First completed programs",
                }
                paragraphs.append(_paragraph(
                    f"Recorded learning activity as of {activity.get('as_of')}; "
                    f"New York week from {activity.get('week_start')}. "
                    "Source: dated report, hypothesis, trial and Shadow records."
                ))
                for key, label in labels.items():
                    count = counts.get(key)
                    shown = str(count) if type(count) is int and count >= 0 else "UNKNOWN"
                    paragraphs.append(f"{label}: {shown}.")
                for key, label in (("last_saved_daily_report", "Last saved daily report"),
                                   ("last_saved_hypothesis", "Last saved hypothesis")):
                    saved = activity.get(key)
                    paragraphs.append(_paragraph(
                        f"{label}: {saved.get('recorded_at')} / {saved.get('model')}"
                        if isinstance(saved, dict) else f"{label}: none recorded through as-of."
                    ))
                paragraphs.append(
                    "Eligibility / exact waiting gate: UNKNOWN (not durably recorded). "
                    "Paid calls: UNKNOWN; saved outputs are not a call ledger. "
                    "Completion does not endorse profitability or promotion."
                )
                paragraphs.extend(cancellation_study_lines(
                    activity.get("cancellation_floor_experiment"),
                ))
            if kind == "strategy_observations" and isinstance(raw.get("weekly_critique"), dict):
                critique = validate_critique(raw["weekly_critique"])
                paragraphs.extend([
                    "Weekly strategy critique — research only; CHANGE proposes a test, "
                    "not a strategy activation, promotion or real-account instruction.",
                    f"{critique['verdict']}: {critique['assessment']}",
                ])
                for key, label in (("supporting_evidence", "Support"),
                                   ("counterevidence", "Counterevidence"),
                                   ("limitations", "Limitation")):
                    paragraphs.extend(f"{label}: {item}" for item in critique[key])
                if critique["next_experiment"] is not None:
                    paragraphs.extend(f"Proposed test {key}: {value}"
                                      for key, value in critique["next_experiment"].items())
            if kind == "strategy_observations":
                paragraphs.extend(event_context_lines(raw))
            sections.append(ReportSection(kind=kind, paragraphs=tuple(paragraphs)))
    return ReportView(
        report_id=row["id"],
        session_date=row["signal_session"],
        created_at=row["created_at"],
        evidence_as_of=row["as_of"],
        source_hash=row["source_set_hash"],
        report_hash=row["report_hash"],
        strategy_id=row["strategy_id"],
        strategy_version=row["strategy_version"],
        summary=_paragraph(raw["executive_summary"]),
        sections=tuple(sections),
    )


def decode_cursor(cursor: str, now: datetime) -> tuple[datetime, date, UUID]:
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        if len(value) != 3:
            raise ValueError("Invalid cursor")
        cutoff, before, row_id = (
            datetime.fromisoformat(value[0]),
            date.fromisoformat(value[1]),
            UUID(value[2]),
        )
        if cutoff.tzinfo is None or cutoff > now:
            raise ValueError("Invalid cursor cutoff")
        return cutoff, before, row_id
    except (ValueError, TypeError, KeyError, UnicodeError) as error:
        raise ValueError("Invalid cursor") from error


class PostgresReportsRepository:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def read(
        self,
        *,
        now: datetime,
        limit: int = 20,
        cursor: str | None = None,
        session_date: date | None = None,
        report_id: UUID | None = None,
        detail: bool = False,
    ) -> ReportsView:
        cutoff, before, before_id = (
            decode_cursor(cursor, now) if cursor else (now, date.max, UUID(int=(1 << 128) - 1))
        )
        with self._factory() as session, session.begin():
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            session.execute(text("SET LOCAL statement_timeout = '5s'"))
            rows = (
                session.execute(
                    text(f"""
                WITH daily AS (
                  SELECT DISTINCT ON (signal_session) {COLUMNS} FROM advisor_reports
                  WHERE created_at <= :cutoff
                    AND (CAST(:session_date AS date) IS NULL OR signal_session = :session_date)
                    AND (CAST(:report_id AS uuid) IS NULL OR id = :report_id)
                  ORDER BY signal_session DESC, created_at DESC, id DESC
                ) SELECT * FROM daily WHERE (signal_session, id) < (:before, :before_id)
                ORDER BY signal_session DESC, id DESC LIMIT :count
            """),
                    dict(
                        cutoff=cutoff,
                        session_date=session_date,
                        report_id=report_id,
                        before=before,
                        before_id=before_id,
                        count=limit + 1,
                    ),
                )
                .mappings()
                .all()
            )
        items = tuple(project_report(dict(row), now=cutoff, detail=detail) for row in rows[:limit])
        next_cursor = None
        if len(rows) > limit:
            last = items[-1]
            next_cursor = base64.urlsafe_b64encode(
                json.dumps(
                    [
                        cutoff.isoformat(),
                        last.session_date.isoformat(),
                        str(last.report_id),
                    ]
                ).encode()
            ).decode()
        return ReportsView(
            generated_at=now,
            availability="AVAILABLE" if items else "EMPTY",
            items=items,
            next_cursor=next_cursor,
        )
