"""Append-only research disposition ledger (W-01g; ledger items A-05 and N-05).

Every AI research proposal gets a recorded disposition: REGISTERED, REJECTED
(with reasons) or DEFERRED. Sources:

* ``HYPOTHESIS``: a stored strategy hypothesis; ``proposal_id`` is the
  ``strategy_hypotheses.id`` UUID text. The trial verdict appends a row
  automatically (``strategy/trials.py``).
* ``WEEKLY_CRITIQUE``: the weekly critique's ``next_experiment``;
  ``proposal_id`` is :func:`weekly_experiment_proposal_id` (sha256 of the
  canonical JSON). The advisor appends a DEFERRED row when it stores the report.
* ``MANUAL``: a review-model, coordinator or owner reference (for example an
  owner-decision anchor), appended with ``scripts/record_disposition.py``.

There is no update or delete path. A DEFERRED proposal gets a later REGISTERED
or REJECTED row under a new idempotency key; the latest row (by
``recorded_at``) is the current disposition. A retried identical event reuses
its idempotency key and is refused (``append`` returns False).

Due rule (N-05): a proposal is due within seven calendar days (7 x 24 h) of
``proposed_at``. :func:`PostgresResearchDispositionRepository.open_proposals`
lists stored hypotheses that still have no disposition row once that window has
passed. Weekly critique experiments always get their DEFERRED row in the same
transaction that stores the report, so they cannot be missing.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

PROPOSAL_SOURCES = ("HYPOTHESIS", "WEEKLY_CRITIQUE", "MANUAL")
DISPOSITIONS = ("REGISTERED", "REJECTED", "DEFERRED")
DISPOSITION_DUE_DAYS = 7
DISPOSITION_NAMESPACE = uuid.UUID("5b0d6f8e-2f7a-4c55-8c1e-9a3d7e4b2c61")
SHADOW_PENDING_REASON = "awaiting Shadow evidence"
MODEL_REVIEW_PENDING_REASON = "awaiting model review"
GOVERNOR_REVIEWER = "system:deterministic-governor"
ADVISOR_REVIEWER = "system:advisor"

QueryRunner = Callable[[str, Mapping[str, Any]], list[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class ResearchDisposition:
    proposal_id: str
    proposal_source: str
    proposed_at: datetime
    disposition: str
    reason: str
    reviewer: str
    recorded_at: datetime
    idempotency_key: str
    strategy_hash: str | None = None
    data_hash: str | None = None
    evidence_ref: str | None = None
    id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        for name in ("proposal_id", "reason", "reviewer", "idempotency_key"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"research disposition {name} is required")
        if self.proposal_source not in PROPOSAL_SOURCES:
            raise ValueError(f"unknown proposal_source {self.proposal_source!r}")
        if self.disposition not in DISPOSITIONS:
            raise ValueError(f"unknown disposition {self.disposition!r}")
        for name in ("proposed_at", "recorded_at"):
            value = getattr(self, name)
            if not isinstance(value, datetime) or value.utcoffset() is None:
                raise ValueError(f"research disposition {name} must be timezone-aware")
        if self.recorded_at < self.proposed_at:
            raise ValueError("research disposition recorded_at precedes proposed_at")
        for name in ("strategy_hash", "data_hash", "evidence_ref"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"research disposition {name} must be text or None")

    @property
    def row_id(self) -> uuid.UUID:
        return self.id or uuid.uuid5(DISPOSITION_NAMESPACE, self.idempotency_key)


@dataclass(frozen=True, slots=True)
class OpenProposal:
    proposal_id: str
    proposal_source: str
    proposed_at: datetime
    age_days: int


@dataclass(frozen=True, slots=True)
class ResearchDispositionSummary:
    """Scorecard data block (not mailed): dispositions recorded in the reported
    month by kind, and proposals past the seven-day due window at ``as_of``."""

    month: str
    counts: Mapping[str, int] = field(default_factory=dict)
    past_due: tuple[OpenProposal, ...] = ()
    due_days: int = DISPOSITION_DUE_DAYS


INSERT_SQL = """
INSERT INTO research_dispositions
  (id, proposal_id, proposal_source, proposed_at, disposition, reason, reviewer,
   strategy_hash, data_hash, evidence_ref, recorded_at, idempotency_key)
VALUES
  (:id, :proposal_id, :proposal_source, :proposed_at, :disposition, :reason, :reviewer,
   :strategy_hash, :data_hash, :evidence_ref, :recorded_at, :idempotency_key)
ON CONFLICT ON CONSTRAINT uq_research_dispositions_idempotency_key DO NOTHING
RETURNING id
"""

# Stored hypotheses with no disposition row recorded by :as_of, proposed before
# :due_before. Read-only; runs through SQLAlchemy or the psql runner.
OPEN_PROPOSALS_SQL = """
SELECT CAST(hypothesis.id AS text) AS proposal_id,
       'HYPOTHESIS' AS proposal_source,
       hypothesis.created_at AS proposed_at
FROM strategy_hypotheses hypothesis
WHERE hypothesis.created_at < CAST(:due_before AS timestamptz)
  AND NOT EXISTS (
    SELECT 1 FROM research_dispositions disposition
    WHERE disposition.proposal_source = 'HYPOTHESIS'
      AND disposition.proposal_id = CAST(hypothesis.id AS text)
      AND disposition.recorded_at <= CAST(:as_of AS timestamptz)
  )
ORDER BY hypothesis.created_at, hypothesis.id
"""

MONTH_COUNTS_SQL = """
SELECT disposition.disposition AS disposition, count(*) AS rows
FROM research_dispositions disposition
WHERE disposition.recorded_at >= CAST(:month_start AS timestamptz)
  AND disposition.recorded_at < CAST(:month_end AS timestamptz)
  AND disposition.recorded_at <= CAST(:as_of AS timestamptz)
GROUP BY disposition.disposition
"""

TABLE_PRESENT_SQL = (
    "SELECT to_regclass('research_dispositions') IS NOT NULL AS research_dispositions_present"
)

_COLUMNS = (
    "id, proposal_id, proposal_source, proposed_at, disposition, reason, reviewer, "
    "strategy_hash, data_hash, evidence_ref, recorded_at, idempotency_key"
)


def weekly_experiment_proposal_id(experiment: Mapping[str, Any]) -> str:
    """Stable id of a weekly critique experiment: sha256 of its canonical JSON."""
    canonical = json.dumps(
        dict(experiment), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def trial_disposition(
    *, status: str, promotable: bool, reason_codes: Iterable[str]
) -> tuple[str, str]:
    """Disposition for a terminal trial verdict: a promotable (QUALIFIED) trial
    is DEFERRED until Shadow evidence exists; anything else is REJECTED with
    its status and reason codes."""
    if promotable:
        return "DEFERRED", SHADOW_PENDING_REASON
    codes = ",".join(sorted(str(code) for code in reason_codes)) or "NO_REASON_CODES"
    return "REJECTED", f"trial {status}: {codes}"


def append_disposition(session: Session, record: ResearchDisposition) -> bool:
    """Append inside the caller's transaction; False when the key already exists."""
    inserted = session.execute(
        text(INSERT_SQL),
        {
            "id": record.row_id,
            "proposal_id": record.proposal_id.strip(),
            "proposal_source": record.proposal_source,
            "proposed_at": record.proposed_at.astimezone(UTC),
            "disposition": record.disposition,
            "reason": record.reason.strip(),
            "reviewer": record.reviewer.strip(),
            "strategy_hash": record.strategy_hash,
            "data_hash": record.data_hash,
            "evidence_ref": record.evidence_ref,
            "recorded_at": record.recorded_at.astimezone(UTC),
            "idempotency_key": record.idempotency_key,
        },
    ).scalar_one_or_none()
    return inserted is not None


def _record(row: Mapping[str, Any]) -> ResearchDisposition:
    return ResearchDisposition(
        id=row["id"],
        proposal_id=row["proposal_id"],
        proposal_source=row["proposal_source"],
        proposed_at=row["proposed_at"],
        disposition=row["disposition"],
        reason=row["reason"],
        reviewer=row["reviewer"],
        strategy_hash=row["strategy_hash"],
        data_hash=row["data_hash"],
        evidence_ref=row["evidence_ref"],
        recorded_at=row["recorded_at"],
        idempotency_key=row["idempotency_key"],
    )


def _timestamp(value: object) -> datetime:
    if isinstance(value, datetime):
        moment = value
    else:
        moment = datetime.fromisoformat(str(value).replace(" ", "T"))
    if moment.utcoffset() is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def open_proposal_rows(
    rows: Iterable[Mapping[str, Any]], *, as_of: datetime
) -> tuple[OpenProposal, ...]:
    """Shape OPEN_PROPOSALS_SQL rows (datetimes or psql ISO strings)."""
    result = []
    for row in rows:
        proposed_at = _timestamp(row["proposed_at"])
        result.append(OpenProposal(
            proposal_id=str(row["proposal_id"]),
            proposal_source=str(row["proposal_source"]),
            proposed_at=proposed_at,
            age_days=(as_of.astimezone(UTC) - proposed_at).days,
        ))
    return tuple(result)


def collect_disposition_summary(
    run: QueryRunner, *, as_of: datetime, month_start: datetime, month_end: datetime,
    month: str, due_days: int = DISPOSITION_DUE_DAYS,
) -> ResearchDispositionSummary | None:
    """Read-only scorecard block; None when the ledger table does not exist."""
    present = run(TABLE_PRESENT_SQL, {})
    if not present or not present[0]["research_dispositions_present"]:
        return None
    counts = {kind: 0 for kind in DISPOSITIONS}
    for row in run(MONTH_COUNTS_SQL, {
        "month_start": month_start, "month_end": month_end, "as_of": as_of,
    }):
        counts[str(row["disposition"])] = int(row["rows"])
    due_rows = run(OPEN_PROPOSALS_SQL, {
        "due_before": as_of - timedelta(days=due_days), "as_of": as_of,
    })
    return ResearchDispositionSummary(
        month=month, counts=counts,
        past_due=open_proposal_rows(due_rows, as_of=as_of), due_days=due_days,
    )


class PostgresResearchDispositionRepository:
    """Append and read the ledger. There is deliberately no update or delete."""

    def __init__(
        self, factory: sessionmaker[Session], *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._factory = factory
        self._clock = clock

    def append(
        self,
        *,
        proposal_id: str,
        proposal_source: str,
        proposed_at: datetime,
        disposition: str,
        reason: str,
        reviewer: str,
        idempotency_key: str,
        strategy_hash: str | None = None,
        data_hash: str | None = None,
        evidence_ref: str | None = None,
        recorded_at: datetime | None = None,
    ) -> bool:
        record = ResearchDisposition(
            proposal_id=proposal_id,
            proposal_source=proposal_source,
            proposed_at=proposed_at,
            disposition=disposition,
            reason=reason,
            reviewer=reviewer,
            recorded_at=recorded_at or self._clock(),
            idempotency_key=idempotency_key,
            strategy_hash=strategy_hash,
            data_hash=data_hash,
            evidence_ref=evidence_ref,
        )
        with self._factory.begin() as session:
            return append_disposition(session, record)

    def latest_disposition_by_proposal(
        self, proposal_ids: Iterable[str] | None = None, *, proposal_source: str | None = None,
    ) -> dict[str, ResearchDisposition]:
        """Latest row per proposal (by ``recorded_at``, then ``id``), keyed by
        proposal id; optionally limited to some ids and/or one source."""
        ids = None if proposal_ids is None else sorted({str(item) for item in proposal_ids})
        if ids == []:
            return {}
        if proposal_source is not None and proposal_source not in PROPOSAL_SOURCES:
            raise ValueError(f"unknown proposal_source {proposal_source!r}")
        with self._factory() as session:
            rows = session.execute(
                text(
                    f"""
                    SELECT DISTINCT ON (proposal_source, proposal_id) {_COLUMNS}
                    FROM research_dispositions
                    WHERE (CAST(:all_ids AS boolean) OR proposal_id = ANY(CAST(:ids AS text[])))
                      AND (CAST(:source AS text) IS NULL OR proposal_source = :source)
                    ORDER BY proposal_source, proposal_id, recorded_at DESC, id DESC
                    """
                ),
                {"all_ids": ids is None, "ids": ids or [], "source": proposal_source},
            ).mappings().all()
        return {str(row["proposal_id"]): _record(dict(row)) for row in rows}

    def history(self, proposal_id: str) -> tuple[ResearchDisposition, ...]:
        with self._factory() as session:
            rows = session.execute(
                text(
                    f"SELECT {_COLUMNS} FROM research_dispositions "
                    "WHERE proposal_id = :proposal_id ORDER BY recorded_at, id"
                ),
                {"proposal_id": proposal_id},
            ).mappings().all()
        return tuple(_record(dict(row)) for row in rows)

    def open_proposals(
        self, due_days: int = DISPOSITION_DUE_DAYS, *, now: datetime | None = None,
    ) -> tuple[OpenProposal, ...]:
        """Stored proposals with no disposition row older than ``due_days``."""
        if type(due_days) is not int or due_days < 0:
            raise ValueError("due_days must be a non-negative integer")
        as_of = (now or self._clock()).astimezone(UTC)
        with self._factory() as session:
            rows = session.execute(
                text(OPEN_PROPOSALS_SQL),
                {"due_before": as_of - timedelta(days=due_days), "as_of": as_of},
            ).mappings().all()
        return open_proposal_rows([dict(row) for row in rows], as_of=as_of)

    def proposed_at_for(self, proposal_id: str, proposal_source: str) -> datetime | None:
        """The proposal's original time: its earliest ledger row, else (for a
        hypothesis) the stored hypothesis time."""
        with self._factory() as session:
            value: object = session.execute(
                text(
                    "SELECT min(proposed_at) FROM research_dispositions "
                    "WHERE proposal_id = :proposal_id AND proposal_source = :source"
                ),
                {"proposal_id": proposal_id, "source": proposal_source},
            ).scalar_one()
            if value is None and proposal_source == "HYPOTHESIS":
                value = session.execute(
                    text(
                        "SELECT created_at FROM strategy_hypotheses "
                        "WHERE CAST(id AS text) = :proposal_id"
                    ),
                    {"proposal_id": proposal_id},
                ).scalar_one_or_none()
        return None if value is None else _timestamp(value)
