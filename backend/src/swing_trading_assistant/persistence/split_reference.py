"""W-47 Part B (18.3): dated split-reference lookups, stored with their request identity.

One lookup is an unfiltered ``MassiveClient.reference_splits(symbol)`` read
(``/v3/reference/splits``, fixed ``order/sort/limit``, no date filter), followed to the last
page. A lookup is **verified** only when it succeeded, every page was read and the
provider's valid empty-response contract is established (F5). The F5 adapter check is
recorded (see ``F5_EMPTY_CONTRACT_ESTABLISHED``): a page whose ``results`` is an empty list is
the provider's valid "no split" answer. A page with an absent or non-list ``results`` never
counts as an empty answer, whatever the flag says: its lookup stays unverified, and an outcome
state without a verified lookup is UNAVAILABLE with a coverage reason (fail closed).

Derivations (18.3): ``split_lookup_verified = outcome = OK AND all_pages_read AND
empty_contract_established``; ``coverage_scope = FULL_SYMBOL_HISTORY`` and
``coverage_through`` = New York date of ``retrieved_at`` exactly when verified;
``split_coverage_from`` is never claimed (null with the scope, P3).
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.shadow_outcome_states import SplitLookupEvidence, new_york_date

_LOGGER = logging.getLogger(__name__)
_NAMESPACE = uuid.UUID("06d27229-0cf0-4fd0-8b02-04482d849c76")  # persistence.champion

PROVIDER = "massive"
ENDPOINT = "/v3/reference/splits"
# The adapter's fixed parameters (S/providers/massive.py reference_splits): no date filter.
REQUEST_PARAMS = {"order": "asc", "sort": "execution_date", "limit": 1000}
FULL_SYMBOL_HISTORY = "FULL_SYMBOL_HISTORY"
# F5 (B-4, 18.3): the adapter check is recorded, so an empty ``results`` list is an answer.
# Evidence: docs/reviews/2026-12-22-w47b-f5-and-lookup-volume.md section 1; accepted in
# docs/reviews/2026-12-14-w47-kill-record-design.md section 22. The flag never replaces the
# per-page check (``_page_has_results_list``) in ``record_split_lookup``.
F5_EMPTY_CONTRACT_ESTABLISHED = True
# The lookups of one maturation pass get their own time bound inside the planner cycle, the
# same rule as the forward refresh (history_backfill): checked before each lookup, so one
# lookup in flight may finish past it. A skipped lookup stays pending for the next pass.
MAX_SECONDS_PER_PASS = 180.0
# One lookup's own bound, checked between pages and before each retry sleep. A lookup that
# hits it is stored FAILED like any other adapter failure, never as a partial OK.
MAX_SECONDS_PER_LOOKUP = 60.0


class SplitReferenceSource(Protocol):
    def reference_splits(self, symbol: str) -> Any: ...


def _id(name: str) -> uuid.UUID:
    return uuid.uuid5(_NAMESPACE, name)


def _sha256(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def request_params_sha256(symbol: str) -> str:
    return _sha256({"ticker": symbol.strip().upper(), **REQUEST_PARAMS})


def _page_has_results_list(page: Mapping[str, Any]) -> bool:
    return isinstance(page, Mapping) and isinstance(page.get("results"), list)


def _events(results: tuple[Mapping[str, Any], ...]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for record in results:
        execution = date.fromisoformat(str(record["execution_date"]))
        split_from = Decimal(str(record["split_from"]))
        split_to = Decimal(str(record["split_to"]))
        if not (split_from > 0 and split_to > 0):
            raise ValueError("Split ratio is invalid.")
        events.append({
            "execution_date": execution, "split_from": split_from, "split_to": split_to,
            "raw_record_sha256": _sha256(dict(record)),
        })
    return events


def record_split_lookup(
    factory: sessionmaker[Session],
    *,
    symbol: str,
    instrument_id: uuid.UUID,
    source: SplitReferenceSource,
    clock: Callable[[], datetime],
    empty_contract_established: bool | None = None,
) -> uuid.UUID:
    """Read the provider once and store the lookup (success or failure) in one transaction."""
    normalized = symbol.strip().upper()
    contract = (
        F5_EMPTY_CONTRACT_ESTABLISHED
        if empty_contract_established is None else empty_contract_established
    )
    outcome, failure, pages, results = "OK", None, (), ()
    events: list[dict[str, Any]] = []
    try:
        response = source.reference_splits(normalized)
        pages = tuple(response.raw_pages)
        results = tuple(response.results)
        if getattr(response, "complete", True) is not True or response.symbol != normalized:
            raise ValueError("Split lookup is incomplete.")
        events = _events(results)
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        outcome, failure = "FAILED", f"RECORD_INVALID:{type(error).__name__}"
    except Exception as error:  # an HTTP or adapter failure is evidence, never "no split"
        outcome, failure = "FAILED", type(error).__name__
    retrieved_at = clock().astimezone(UTC)
    all_pages_read = outcome == "OK"
    established = bool(
        all_pages_read and contract and pages
        and all(_page_has_results_list(page) for page in pages)
    )
    verified = outcome == "OK" and all_pages_read and established
    lookup_id = uuid.uuid4()  # one row per provider read, never merged
    with factory.begin() as session:
        session.execute(text("""
            INSERT INTO split_reference_lookups
              (id, symbol, instrument_id, provider, endpoint, request_params_sha256,
               retrieved_at, page_count, record_count, all_pages_read,
               empty_contract_established, outcome, coverage_scope, coverage_through,
               raw_pages_sha256, failure)
            VALUES (:id, :symbol, :instrument_id, :provider, :endpoint, :params,
                    :retrieved_at, :page_count, :record_count, :all_pages_read,
                    :established, :outcome, :scope, :through, :raw, :failure)
        """), {
            "id": lookup_id, "symbol": normalized, "instrument_id": instrument_id,
            "provider": PROVIDER, "endpoint": ENDPOINT,
            "params": request_params_sha256(normalized), "retrieved_at": retrieved_at,
            "page_count": len(pages) if outcome == "OK" else 0,
            "record_count": len(results) if outcome == "OK" else 0,
            "all_pages_read": all_pages_read, "established": established,
            "outcome": outcome,
            "scope": FULL_SYMBOL_HISTORY if verified else None,
            "through": new_york_date(retrieved_at) if verified else None,
            "raw": _sha256(list(pages)) if outcome == "OK" else None,
            "failure": failure,
        })
        for event in events if outcome == "OK" else ():
            session.execute(text("""
                INSERT INTO split_reference_events
                  (id, lookup_id, execution_date, split_from, split_to, raw_record_sha256)
                VALUES (:id, :lookup_id, :execution_date, :split_from, :split_to, :hash)
                ON CONFLICT (lookup_id, raw_record_sha256) DO NOTHING
            """), {
                "id": _id(f"split-event:{lookup_id}:{event['raw_record_sha256']}"),
                "lookup_id": lookup_id, "execution_date": event["execution_date"],
                "split_from": event["split_from"], "split_to": event["split_to"],
                "hash": event["raw_record_sha256"],
            })
    if outcome != "OK":
        _LOGGER.warning("SPLIT_LOOKUP_FAILED symbol=%s failure=%s", normalized, failure)
    return lookup_id


_LOOKUP_COLUMNS = """
    lookup.id, lookup.outcome, lookup.all_pages_read, lookup.empty_contract_established,
    lookup.coverage_scope, lookup.coverage_through, lookup.retrieved_at
"""


def _evidence(session: Session, row: Mapping[Any, Any]) -> SplitLookupEvidence:
    dates = session.execute(text("""
        SELECT execution_date FROM split_reference_events WHERE lookup_id = :id
        ORDER BY execution_date, id
    """), {"id": row["id"]}).scalars().all()
    return SplitLookupEvidence(
        id=row["id"],
        outcome=row["outcome"],
        verified=bool(
            row["outcome"] == "OK" and row["all_pages_read"]
            and row["empty_contract_established"]
        ),
        coverage_scope=row["coverage_scope"],
        coverage_through=row["coverage_through"],
        execution_dates=tuple(dates),
        retrieved_at=row["retrieved_at"],
    )


def covering_lookup(
    session: Session, *, instrument_id: uuid.UUID, required_through: date,
    retrieved_from: datetime,
) -> SplitLookupEvidence | None:
    """The earliest verified lookup whose coverage reaches ``required_through`` (18.3) and
    that was retrieved at or after ``retrieved_from``, the later of the horizon session's
    close and the window's latest first-stored time (section 23.2)."""
    row = session.execute(text(f"""
        SELECT {_LOOKUP_COLUMNS} FROM split_reference_lookups lookup
        WHERE lookup.instrument_id = :instrument_id AND lookup.outcome = 'OK'
          AND lookup.all_pages_read AND lookup.empty_contract_established
          AND lookup.coverage_through >= :required
          AND lookup.retrieved_at >= :retrieved_from
        ORDER BY lookup.retrieved_at, lookup.id LIMIT 1
    """), {"instrument_id": instrument_id, "required": required_through,
           "retrieved_from": retrieved_from}).mappings().first()
    return None if row is None else _evidence(session, row)


def listing_lookups(
    session: Session, *, instrument_id: uuid.UUID, evidence_cutoff: datetime,
) -> tuple[SplitLookupEvidence, ...]:
    """Verified lookups retrieved by ``evidence_cutoff`` that list any split, earliest first.

    A lookup too early to verify a horizon still shows a split, for every horizon whose
    window or first-stored range holds it, whatever later lookups answer (23.2, 23.7)."""
    rows = session.execute(text(f"""
        SELECT {_LOOKUP_COLUMNS} FROM split_reference_lookups lookup
        WHERE lookup.instrument_id = :instrument_id AND lookup.outcome = 'OK'
          AND lookup.all_pages_read AND lookup.empty_contract_established
          AND lookup.retrieved_at <= :cutoff
          AND EXISTS (SELECT 1 FROM split_reference_events event
                      WHERE event.lookup_id = lookup.id)
        ORDER BY lookup.retrieved_at, lookup.id
    """), {"instrument_id": instrument_id, "cutoff": evidence_cutoff}).mappings().all()
    return tuple(_evidence(session, row) for row in rows)


def latest_lookup(session: Session, *, instrument_id: uuid.UUID) -> SplitLookupEvidence | None:
    row = session.execute(text(f"""
        SELECT {_LOOKUP_COLUMNS} FROM split_reference_lookups lookup
        WHERE lookup.instrument_id = :instrument_id
        ORDER BY lookup.retrieved_at DESC, lookup.id DESC LIMIT 1
    """), {"instrument_id": instrument_id}).mappings().first()
    return None if row is None else _evidence(session, row)
