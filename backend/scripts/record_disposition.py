"""Append one research disposition (W-01g ledger, A-05 / N-05); never updates or deletes.

For the review models (fable51, gpt61sol), the coordinator and the owner:

    python -m scripts.record_disposition --proposal-id <id> --source HYPOTHESIS \\
        --disposition REJECTED --reason "Duplicate of an earlier variant." \\
        --reviewer gpt61sol --evidence-ref docs/reviews/2026-10-strategy-plan-consolidated.md

    python -m scripts.record_disposition --list-open        # proposals past the due window
    python -m scripts.record_disposition --show <proposal-id>

``--proposed-at`` defaults to the proposal's first ledger row, or for a
hypothesis to its stored time; a new MANUAL proposal must give it. The
idempotency key defaults to a hash of the event (proposal, disposition, reason,
reviewer, evidence), so re-running the same command is refused instead of
duplicated; pass ``--idempotency-key`` to set one explicitly. The database URL
comes from ``--database-url`` or ``DATABASE_URL``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.persistence.research_dispositions import (
    DISPOSITION_DUE_DAYS,
    DISPOSITIONS,
    PROPOSAL_SOURCES,
    PostgresResearchDispositionRepository,
)


def _timestamp(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamps need a UTC offset, e.g. 2026-10-05T16:00Z")
    return moment.astimezone(UTC)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list-open", action="store_true",
                      help="print proposals with no disposition past the due window")
    mode.add_argument("--show", metavar="PROPOSAL_ID", help="print a proposal's ledger rows")
    parser.add_argument("--due-days", type=int, default=DISPOSITION_DUE_DAYS)
    parser.add_argument("--proposal-id")
    parser.add_argument("--source", choices=PROPOSAL_SOURCES)
    parser.add_argument("--disposition", choices=DISPOSITIONS)
    parser.add_argument("--reason")
    parser.add_argument("--reviewer")
    parser.add_argument("--evidence-ref")
    parser.add_argument("--strategy-hash")
    parser.add_argument("--data-hash")
    parser.add_argument("--proposed-at", type=_timestamp)
    parser.add_argument("--recorded-at", type=_timestamp)
    parser.add_argument("--idempotency-key")
    return parser


def default_idempotency_key(args: argparse.Namespace) -> str:
    event = {
        "proposal_id": args.proposal_id, "source": args.source,
        "disposition": args.disposition, "reason": args.reason.strip(),
        "reviewer": args.reviewer.strip(), "evidence_ref": args.evidence_ref,
    }
    digest = hashlib.sha256(
        json.dumps(event, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"research-disposition:manual:{digest}"


def _row(record: Any) -> dict[str, Any]:
    return {
        "proposal_id": record.proposal_id, "proposal_source": record.proposal_source,
        "proposed_at": record.proposed_at.isoformat(), "disposition": record.disposition,
        "reason": record.reason, "reviewer": record.reviewer,
        "recorded_at": record.recorded_at.isoformat(), "evidence_ref": record.evidence_ref,
    }


def run(
    argv: Sequence[str] | None, repository: PostgresResearchDispositionRepository,
) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.list_open:
        for item in repository.open_proposals(args.due_days):
            print(json.dumps({
                "proposal_id": item.proposal_id, "proposal_source": item.proposal_source,
                "proposed_at": item.proposed_at.isoformat(), "age_days": item.age_days,
            }, sort_keys=True))
        return 0
    if args.show:
        for record in repository.history(args.show):
            print(json.dumps(_row(record), sort_keys=True))
        return 0
    missing = [name for name in ("proposal_id", "source", "disposition", "reason", "reviewer")
               if not (getattr(args, name) or "").strip()]
    if missing:
        parser.error("missing " + ", ".join("--" + name.replace("_", "-") for name in missing))
    proposed_at = args.proposed_at or repository.proposed_at_for(args.proposal_id, args.source)
    if proposed_at is None:
        parser.error("--proposed-at is required for a proposal with no earlier record")
    inserted = repository.append(
        proposal_id=args.proposal_id,
        proposal_source=args.source,
        proposed_at=proposed_at,
        disposition=args.disposition,
        reason=args.reason,
        reviewer=args.reviewer,
        idempotency_key=args.idempotency_key or default_idempotency_key(args),
        strategy_hash=args.strategy_hash,
        data_hash=args.data_hash,
        evidence_ref=args.evidence_ref,
        recorded_at=args.recorded_at,
    )
    if not inserted:
        print("Refused: this disposition event is already recorded (same idempotency key).")
        return 1
    print(f"Recorded {args.disposition} for {args.source} {args.proposal_id}.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    url = _parser().parse_known_args(argv)[0].database_url
    if not url:
        print("DATABASE_URL or --database-url is required.", file=sys.stderr)
        return 2
    engine = create_engine(url, pool_pre_ping=True)
    try:
        factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
        return run(argv, PostgresResearchDispositionRepository(factory))
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
