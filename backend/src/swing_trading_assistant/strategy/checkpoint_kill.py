"""W-47 Part A: the CP1-4 Kill 2 record (docs/reviews/2026-12-14-w47-kill-record-design.md).

CP1-4 (docs/reviews/2026-12-12-checkpoint1-review.md section 12), with the owner's
population line of 2026-12-14: Kill 2 counts each Champion Paper plan, across all
eligible versions, once when it has at least one ALPACA_PAPER entry fill and a
CLOSED lifecycle event. A failed counterfactual replay does not remove it; a
missing or invalid actual R makes the affected cumulative readings UNKNOWN.

The sequence is ordered by ``(lifecycle_closed_at, trade_plan_id)``, where
``lifecycle_closed_at`` is the first CLOSED exit event. Every complete prefix is
evaluated from n = 1 on every cycle; a breach at n is ``n >= 100`` and the
cumulative mean strictly below -0.10 R, in full precision. From the first gap on,
every reading is UNKNOWN, never PASS.

This module holds the pure evaluator, the population loader (a query runner, so
the governor, the scorecard and the read-only render script share one SQL), and
the append-only journal writes of ``paper_checkpoint_kill_assessments``
(migration 0051). It never changes authority itself: the governor appends the
kill row (``promotion._checkpoint_kill``).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from swing_trading_assistant.paper_performance import (
    PaperPerformanceError,
    PaperPerformanceFill,
    calculate_closed_paper_trade,
)
from swing_trading_assistant.scorecard import (
    AVERAGE_R_FLOOR,
    AVERAGE_R_FLOOR_TRADES,
)

QueryRunner = Callable[[str, Mapping[str, Any]], list[dict[str, Any]]]

KILL_RULE_2 = "DOCS19_KILL_2"
KILL2_POLICY_VERSION = "cp1-4-kill2-v1"
# The reason codes of a kill row (A4). The first code is what every reader keys on.
CHECKPOINT_KILL_2_REASON = "CHECKPOINT_KILL_2_AVERAGE_R_BELOW_FLOOR"
CHAMPION_PAPER_IDLE_AFTER_KILL = "CHAMPION_PAPER_IDLE_AFTER_KILL"
KILL_CODES = (CHECKPOINT_KILL_2_REASON, CHAMPION_PAPER_IDLE_AFTER_KILL)
# Reported in the governor cycle result while an unresolved UNKNOWN incident is open.
KILL2_UNKNOWN_INCIDENT_OPEN = "CHECKPOINT_KILL_2_UNKNOWN_INCIDENT_OPEN"
# Audit actions written with a kill row and with a combined kill + hard-freeze row.
KILL_RECORDED_AUDIT_ACTION = "PAPER_CHECKPOINT_KILL_RECORDED"
KILL_HARD_FREEZE_AUDIT_ACTION = "PAPER_CHECKPOINT_KILL_HARD_FREEZE_RECORDED"
RETIRED_PLAN_AUDIT_ACTION = "PAPER_TRADE_PLAN_CANCELED_FOR_CHECKPOINT_KILL"

# Per-plan evidence codes (Q1). PAPER_PERFORMANCE_* come from paper_performance.
KILL2_EVIDENCE_CONTRADICTORY = "KILL2_EVIDENCE_CONTRADICTORY"
KILL2_ACTUAL_R_INVALID = "KILL2_ACTUAL_R_INVALID"
KILL2_UNSUPPORTED_FILL_EVIDENCE = "KILL2_UNSUPPORTED_FILL_EVIDENCE"

KIND_READING_100 = "READING_100"
KIND_READING_100_UNKNOWN = "READING_100_UNKNOWN"
KIND_BREACH = "BREACH"
KIND_GAP_OPENED = "GAP_OPENED"
KIND_GAP_RESOLVED = "GAP_RESOLVED"
KIND_FINDING = "RECONCILIATION_FINDING"

PASS, BREACH, UNKNOWN, BELOW_THRESHOLD = "PASS", "BREACH", "UNKNOWN", "BELOW_THRESHOLD"

KILL_RECORD_NAMESPACE = uuid.UUID("5d0f3a52-1c47-4c6e-9b1e-47a0c4d2e801")
_EXIT_PURPOSES = frozenset({
    "ENSURE_PROTECTIVE_STOP", "EXIT_SUBMIT_MARKET_SELL", "EXIT_SUBMIT_STOP_SELL",
    "EXIT_REPLACE_STOP_SELL",
})
# Terminal entry execution states (A4a): anything else is an outstanding commitment.
TERMINAL_ENTRY_STATES = frozenset({"FILLED", "CANCELED", "REJECTED", "EXPIRED", "KILLED"})

# Every CHAMPION_PAPER plan with a CLOSED exit event at or before as_of, with all
# its fills (any broker, any purpose) and whether any broker order of it shows a
# fill. Classification happens in Python so a plan is never dropped silently.
KILL2_POPULATION_SQL = """
SELECT CAST(plan.id AS text) AS plan_id, plan.initial_stop,
       CAST(signal.strategy_version_id AS text) AS strategy_version_id,
       closed.closed_at AS lifecycle_closed_at,
       CAST(fill.id AS text) AS fill_id, fill.broker, fill.quantity, fill.price,
       fill.executed_at, intent.purpose,
       EXISTS (SELECT 1 FROM paper_order_observations observation
               JOIN order_intents filled_intent
                 ON filled_intent.id = observation.order_intent_id
               WHERE filled_intent.trade_plan_id = plan.id
                 AND observation.cumulative_filled_quantity > 0
                 AND observation.observed_at <= CAST(:as_of AS timestamptz))
         AS broker_order_filled
FROM trade_plans plan
JOIN signals signal ON signal.id = plan.signal_id
JOIN LATERAL (
  SELECT min(event.occurred_at) AS closed_at
  FROM paper_exit_events event
  WHERE event.trade_plan_id = plan.id AND event.phase = 'CLOSED'
) closed ON closed.closed_at IS NOT NULL
LEFT JOIN order_intents intent ON intent.trade_plan_id = plan.id
LEFT JOIN paper_fill_observations fill
  ON fill.order_intent_id = intent.id
 AND fill.executed_at <= CAST(:as_of AS timestamptz)
WHERE plan.portfolio = 'CHAMPION_PAPER'
  AND closed.closed_at <= CAST(:as_of AS timestamptz)
ORDER BY closed.closed_at, plan.id, fill.executed_at NULLS LAST, fill.id NULLS LAST
"""

STORED_RECORDS_SQL = """
SELECT CAST(id AS text) AS id, kind, status, triggering_trade_count,
       CAST(triggering_plan_id AS text) AS triggering_plan_id, triggering_closed_at,
       CAST(triggering_strategy_version_id AS text) AS triggering_strategy_version_id,
       detected_at, evidence_hash, cumulative_r, average_r, unknown_reasons,
       CAST(resolves_id AS text) AS resolves_id, finding,
       CAST(strategy_version_id AS text) AS strategy_version_id, strategy_version,
       parameter_hash, CAST(activation_event_id AS text) AS activation_event_id,
       idempotency_key
FROM paper_checkpoint_kill_assessments
WHERE rule = :rule
ORDER BY detected_at, idempotency_key
"""


# ---------------------------------------------------------------------------
# Pure evaluator


@dataclass(frozen=True, slots=True)
class Kill2Row:
    """One eligible plan in lifecycle-close order. ``r`` is None when unknown."""

    plan_id: str
    closed_at: datetime
    strategy_version_id: str
    r: Decimal | None
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Kill2Population:
    rows: tuple[Kill2Row, ...]
    never_filled: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Reading:
    n: int
    plan_id: str
    closed_at: datetime
    strategy_version_id: str
    cumulative_r: Decimal | None
    average_r: Decimal | None
    evidence_hash: str
    status: str


@dataclass(frozen=True, slots=True)
class Gap:
    position: int
    plan_id: str
    closed_at: datetime
    strategy_version_id: str
    reasons: tuple[str, ...]
    missing_plan_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Kill2Assessment:
    rows: tuple[Kill2Row, ...]
    closed_count: int
    first_gap: Gap | None
    reading_100: Reading | None
    reading_100_unknown: Reading | None
    first_breach: Reading | None
    latest: Reading | None
    current: str
    unknown_reasons: tuple[Mapping[str, Any], ...] = field(default=())

    def prefix_hash(self, n: int) -> str:
        return evidence_hash(self.rows[:n])


def canonical_evidence(rows: Sequence[Kill2Row]) -> dict[str, Any]:
    """F1: ordered plan ids, close times and values; a missing R is never zero."""
    return {
        "policy": KILL2_POLICY_VERSION,
        "rows": [
            [
                row.plan_id,
                row.closed_at.astimezone(UTC).isoformat(),
                str(row.r) if row.r is not None else {"missing": sorted(set(row.reasons))},
            ]
            for row in rows
        ],
    }


def evidence_hash(rows: Sequence[Kill2Row]) -> str:
    return _hash_json(canonical_evidence(rows))


def order_rows(rows: Sequence[Kill2Row]) -> tuple[Kill2Row, ...]:
    """Lifecycle-close order with the plan UUID as the stable tie-break (CP1-4)."""
    return tuple(sorted(
        rows, key=lambda row: (row.closed_at.astimezone(UTC), uuid.UUID(row.plan_id)),
    ))


def breaches(cumulative: Decimal, n: int) -> bool:
    """Strictly below the floor at n >= 100; compared exactly, never rounded."""
    return n >= AVERAGE_R_FLOOR_TRADES and cumulative < AVERAGE_R_FLOOR * n


def assess_kill2(rows: Sequence[Kill2Row]) -> Kill2Assessment:
    ordered = order_rows(rows)
    closed_count = len(ordered)
    gap_index = next((index for index, row in enumerate(ordered) if row.r is None), None)
    missing = tuple((index + 1, row) for index, row in enumerate(ordered) if row.r is None)
    first_gap = None
    if gap_index is not None:
        row = ordered[gap_index]
        first_gap = Gap(
            gap_index + 1, row.plan_id, row.closed_at, row.strategy_version_id,
            tuple(sorted(set(row.reasons))), tuple(item.plan_id for _, item in missing),
        )
    complete = closed_count if gap_index is None else gap_index
    cumulative = Decimal("0")
    first_breach: Reading | None = None
    reading_100: Reading | None = None
    latest: Reading | None = None
    for index in range(complete):
        n = index + 1
        value = ordered[index].r
        assert value is not None
        cumulative += value
        status = BREACH if breaches(cumulative, n) else PASS
        if n in (AVERAGE_R_FLOOR_TRADES, complete) or (
            status == BREACH and first_breach is None
        ):
            reading = _reading(ordered, n, cumulative, status)
            if n == AVERAGE_R_FLOOR_TRADES:
                reading_100 = reading
            if status == BREACH and first_breach is None:
                first_breach = reading
            if n == complete:
                latest = reading
    reading_100_unknown = None
    if reading_100 is None and closed_count >= AVERAGE_R_FLOOR_TRADES:
        reading_100_unknown = _reading(ordered, AVERAGE_R_FLOOR_TRADES, None, UNKNOWN)
    if closed_count < AVERAGE_R_FLOOR_TRADES:
        current = BELOW_THRESHOLD
    elif first_breach is not None:
        current = BREACH
    elif first_gap is not None:
        current = UNKNOWN
    else:
        current = PASS
    return Kill2Assessment(
        rows=ordered,
        closed_count=closed_count,
        first_gap=first_gap,
        reading_100=reading_100,
        reading_100_unknown=reading_100_unknown,
        first_breach=first_breach,
        latest=latest,
        current=current,
        unknown_reasons=tuple(
            {"position": position, "plan_id": row.plan_id,
             "reasons": sorted(set(row.reasons))}
            for position, row in missing
        ),
    )


def _reading(
    ordered: Sequence[Kill2Row], n: int, cumulative: Decimal | None, status: str,
) -> Reading:
    row = ordered[n - 1]
    return Reading(
        n=n, plan_id=row.plan_id, closed_at=row.closed_at,
        strategy_version_id=row.strategy_version_id,
        cumulative_r=cumulative,
        average_r=None if cumulative is None else cumulative / Decimal(n),
        evidence_hash=evidence_hash(ordered[:n]),
        status=status,
    )


# ---------------------------------------------------------------------------
# Population loader (Q1)


def classify_plan(
    plan_rows: Sequence[Mapping[str, Any]],
) -> tuple[Decimal | None, tuple[str, ...]] | None:
    """(R, reasons) for an eligible plan; None for a confirmed never-filled plan."""
    head = plan_rows[0]
    entry: list[PaperPerformanceFill] = []
    exits: list[PaperPerformanceFill] = []
    unsupported = False
    seen: set[str] = set()
    try:
        for row in plan_rows:
            fill_id = row.get("fill_id")
            if fill_id is None:
                continue
            if str(fill_id) in seen:
                unsupported = True
                continue
            seen.add(str(fill_id))
            if row.get("broker") != "ALPACA_PAPER":
                unsupported = True
                continue
            fill = PaperPerformanceFill(
                quantity=_decimal(row["quantity"]), price=_decimal(row["price"]),
                executed_at=_datetime(row["executed_at"]),
            )
            if row.get("purpose") == "ENTRY":
                entry.append(fill)
            elif row.get("purpose") in _EXIT_PURPOSES:
                exits.append(fill)
            else:
                unsupported = True
    except (ArithmeticError, InvalidOperation, KeyError, TypeError, ValueError):
        return None, (KILL2_ACTUAL_R_INVALID,)
    if not entry and not exits and not unsupported and not _truthy(head.get("broker_order_filled")):
        return None
    if not entry:
        # Exit fills, an unsupported fill or a filled broker order with no recorded
        # entry fill: never classed as "never filled" (Q1).
        return None, (KILL2_EVIDENCE_CONTRADICTORY,)
    if unsupported:
        return None, (KILL2_UNSUPPORTED_FILL_EVIDENCE,)
    if sum((fill.quantity for fill in exits), Decimal("0")) > sum(
        (fill.quantity for fill in entry), Decimal("0")
    ):
        return None, (KILL2_EVIDENCE_CONTRADICTORY,)
    try:
        result = calculate_closed_paper_trade(
            entry_fills=tuple(entry), exit_fills=tuple(exits),
            initial_stop=_decimal(head["initial_stop"]),
        )
    except PaperPerformanceError as error:
        return None, (error.code,)
    except (ArithmeticError, InvalidOperation, KeyError, TypeError, ValueError):
        return None, (KILL2_ACTUAL_R_INVALID,)
    value = result.realized_r_multiple
    if not value.is_finite():
        return None, (KILL2_ACTUAL_R_INVALID,)
    return value, ()


def population_from_rows(rows: Sequence[Mapping[str, Any]]) -> Kill2Population:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["plan_id"]), []).append(row)
    eligible: list[Kill2Row] = []
    never_filled: list[str] = []
    for plan_id, plan_rows in grouped.items():
        classified = classify_plan(plan_rows)
        if classified is None:
            never_filled.append(plan_id)
            continue
        value, reasons = classified
        head = plan_rows[0]
        eligible.append(Kill2Row(
            plan_id=plan_id,
            closed_at=_datetime(head["lifecycle_closed_at"]),
            strategy_version_id=str(head["strategy_version_id"]),
            r=value, reasons=reasons,
        ))
    return Kill2Population(order_rows(eligible), tuple(sorted(never_filled)))


def load_kill2_population(run: QueryRunner, *, as_of: datetime) -> Kill2Population:
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware.")
    return population_from_rows(run(KILL2_POPULATION_SQL, {"as_of": as_of}))


def session_runner(session: Any) -> QueryRunner:
    from sqlalchemy import text

    def run(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        return [dict(row) for row in session.execute(text(sql), dict(params)).mappings()]

    return run


# ---------------------------------------------------------------------------
# Append-only journal (migration 0051)


@dataclass(frozen=True, slots=True)
class Kill2RecordResult:
    assessment: Kill2Assessment
    breach: Mapping[str, Any] | None
    open_incident: Mapping[str, Any] | None
    written: tuple[str, ...]


def stored_records(run: QueryRunner) -> list[dict[str, Any]]:
    return run(STORED_RECORDS_SQL, {"rule": KILL_RULE_2})


def open_incident(records: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    resolved = {str(row["resolves_id"]) for row in records if row["kind"] == KIND_GAP_RESOLVED}
    opened = [row for row in records
              if row["kind"] == KIND_GAP_OPENED and str(row["id"]) not in resolved]
    return opened[-1] if opened else None


def record_kill2(
    session: Any, *, active: Mapping[str, Any], now: datetime,
) -> Kill2RecordResult:
    """The governor's Kill 2 record step (A4 steps 1-5). Writes evidence rows only.

    Runs inside the governor's two advisory locks, so one writer at a time.
    """
    run = session_runner(session)
    population = load_kill2_population(run, as_of=now)
    assessment = assess_kill2(population.rows)
    records = stored_records(run)
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        by_kind.setdefault(str(record["kind"]), []).append(record)
    written: list[str] = []

    def insert(**values: Any) -> dict[str, Any] | None:
        row = _insert_record(session, active=active, now=now, **values)
        if row is not None:
            records.append(row)
            by_kind.setdefault(str(row["kind"]), []).append(row)
            written.append(str(row["kind"]))
        return row

    threshold = assessment.closed_count >= AVERAGE_R_FLOOR_TRADES
    # Step 2: the 100-trade reading. READING_100 is written once, only resolved.
    # A later READING_100_UNKNOWN is still written after a resolved READING_100
    # (W-47 B2): a late-journaled earlier close can put missing evidence into
    # the first 100, and that distinct unknown evidence must be recorded.
    if threshold:
        if assessment.reading_100 is not None and not by_kind.get(KIND_READING_100):
            insert(kind=KIND_READING_100, reading=assessment.reading_100,
                   status=assessment.reading_100.status, unknown_reasons=(),
                   key=f"kill2:{KIND_READING_100}")
        elif assessment.reading_100_unknown is not None:
            unknown = assessment.reading_100_unknown
            if not any(row["evidence_hash"] == unknown.evidence_hash
                       for row in by_kind.get(KIND_READING_100_UNKNOWN, ())):
                insert(kind=KIND_READING_100_UNKNOWN, reading=unknown, status=UNKNOWN,
                       unknown_reasons=_reasons_through(assessment, AVERAGE_R_FLOOR_TRADES),
                       key=f"kill2:{KIND_READING_100_UNKNOWN}:{unknown.evidence_hash}")
    # Step 3: gap incidents, one open at a time.
    incident = open_incident(records)
    gap = assessment.first_gap
    if threshold and gap is not None and incident is None:
        earlier = sum(1 for row in by_kind.get(KIND_GAP_OPENED, ())
                      if row["triggering_plan_id"] == gap.plan_id)
        gap_reading = Reading(
            n=gap.position, plan_id=gap.plan_id, closed_at=gap.closed_at,
            strategy_version_id=gap.strategy_version_id, cumulative_r=None, average_r=None,
            evidence_hash=assessment.prefix_hash(gap.position), status=UNKNOWN,
        )
        insert(kind=KIND_GAP_OPENED, reading=gap_reading, status=UNKNOWN,
               unknown_reasons=assessment.unknown_reasons,
               key=f"kill2:{KIND_GAP_OPENED}:{gap.plan_id}:{earlier}")
    elif incident is not None and gap is None and assessment.closed_count:
        last = assessment.latest
        assert last is not None
        insert(kind=KIND_GAP_RESOLVED, reading=last, status=last.status if
               assessment.first_breach is None else BREACH, unknown_reasons=(),
               resolves_id=incident["id"],
               key=f"kill2:{KIND_GAP_RESOLVED}:{incident['id']}")
    # Step 4: the first breach, at most one row ever (partial unique index).
    if assessment.first_breach is not None and not by_kind.get(KIND_BREACH):
        insert(kind=KIND_BREACH, reading=assessment.first_breach, status=BREACH,
               unknown_reasons=(), key=f"kill2:{KIND_BREACH}")
    # Step 5 (F2): stored prefix hashes against the fresh sequence.
    for kind in (KIND_READING_100, KIND_BREACH):
        for stored in by_kind.get(kind, ())[:1]:
            count = int(stored["triggering_trade_count"])
            fresh = assessment.prefix_hash(count) if assessment.closed_count >= count else (
                evidence_hash(assessment.rows))
            if fresh == stored["evidence_hash"]:
                continue
            key = f"kill2:FINDING:{stored['id']}:{fresh}"
            if any(row["idempotency_key"] == key for row in by_kind.get(KIND_FINDING, ())):
                continue
            stored_breach = next(iter(by_kind.get(KIND_BREACH, ())), None)
            fresh_breach = assessment.first_breach
            changed = fresh_breach is not None and (
                stored_breach is None
                or fresh_breach.evidence_hash != stored_breach["evidence_hash"]
            )
            finding = {
                "checked_kind": kind,
                "checked_count": count,
                "stored_hash": stored["evidence_hash"],
                "fresh_hash": fresh,
                "reconstructed_plan_ids": [row.plan_id for row in assessment.rows[:count]],
                "fresh_earliest_breach": (
                    _reading_json(fresh_breach) if changed and fresh_breach else None
                ),
                "stored_rows_unchanged": True,
            }
            # The checked record's own identity; the fresh facts are in ``finding``.
            finding_reading = Reading(
                n=count, plan_id=str(stored["triggering_plan_id"]),
                closed_at=_datetime(stored["triggering_closed_at"]),
                strategy_version_id=str(stored["triggering_strategy_version_id"]),
                cumulative_r=None, average_r=None, evidence_hash=fresh,
                status=assessment.current if assessment.current in {PASS, BREACH} else UNKNOWN,
            )
            insert(kind=KIND_FINDING, reading=finding_reading,
                   status=finding_reading.status, unknown_reasons=(),
                   resolves_id=stored["id"], finding=finding, key=key)
    return Kill2RecordResult(
        assessment=assessment, breach=next(iter(by_kind.get(KIND_BREACH, ())), None),
        open_incident=open_incident(records), written=tuple(written),
    )


def _reasons_through(assessment: Kill2Assessment, n: int) -> tuple[Mapping[str, Any], ...]:
    return tuple(item for item in assessment.unknown_reasons if int(item["position"]) <= n)


def _reading_json(reading: Reading) -> dict[str, Any]:
    return {
        "n": reading.n, "plan_id": reading.plan_id,
        "closed_at": reading.closed_at.astimezone(UTC).isoformat(),
        "strategy_version_id": reading.strategy_version_id,
        "cumulative_r": None if reading.cumulative_r is None else str(reading.cumulative_r),
        "average_r": None if reading.average_r is None else str(reading.average_r),
        "evidence_hash": reading.evidence_hash, "status": reading.status,
    }


def _insert_record(
    session: Any, *, active: Mapping[str, Any], now: datetime, kind: str, reading: Reading,
    status: str, unknown_reasons: Sequence[Mapping[str, Any]], key: str,
    resolves_id: object | None = None, finding: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    from sqlalchemy import text

    record_id = uuid.uuid5(KILL_RECORD_NAMESPACE, key)
    values = {
        "id": record_id, "rule": KILL_RULE_2, "policy_version": KILL2_POLICY_VERSION,
        "kind": kind, "count": reading.n, "plan_id": uuid.UUID(reading.plan_id),
        "closed_at": reading.closed_at.astimezone(UTC),
        "triggering_version": uuid.UUID(reading.strategy_version_id),
        "detected_at": now.astimezone(UTC), "evidence_hash": reading.evidence_hash,
        "cumulative_r": reading.cumulative_r, "average_r": reading.average_r,
        "status": status, "unknown_reasons": _json(list(unknown_reasons)),
        "resolves_id": None if resolves_id is None else uuid.UUID(str(resolves_id)),
        "finding": None if finding is None else _json(finding),
        "strategy_version_id": active["strategy_version_id"],
        "strategy_version": str(active["version"]),
        "parameter_hash": str(active["parameter_hash"]),
        "activation_event_id": active["activation_event_id"],
        "idempotency_key": key,
    }
    inserted = session.execute(text(
        """
        INSERT INTO paper_checkpoint_kill_assessments
          (id, rule, policy_version, kind, triggering_trade_count, triggering_plan_id,
           triggering_closed_at, triggering_strategy_version_id, detected_at,
           evidence_hash, cumulative_r, average_r, status, unknown_reasons,
           resolves_id, finding, strategy_version_id, strategy_version,
           parameter_hash, activation_event_id, idempotency_key)
        VALUES
          (:id, :rule, :policy_version, :kind, :count, :plan_id, :closed_at,
           :triggering_version, :detected_at, :evidence_hash, :cumulative_r,
           :average_r, :status, CAST(:unknown_reasons AS jsonb), :resolves_id,
           CAST(:finding AS jsonb), :strategy_version_id, :strategy_version,
           :parameter_hash, :activation_event_id, :idempotency_key)
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING id
        """
    ), values).scalar_one_or_none()
    if inserted is None:
        return None
    return {
        "id": str(record_id), "kind": kind, "status": status,
        "triggering_trade_count": reading.n, "triggering_plan_id": reading.plan_id,
        "triggering_closed_at": reading.closed_at.astimezone(UTC),
        "triggering_strategy_version_id": reading.strategy_version_id,
        "detected_at": now.astimezone(UTC), "evidence_hash": reading.evidence_hash,
        "cumulative_r": reading.cumulative_r, "average_r": reading.average_r,
        "unknown_reasons": list(unknown_reasons),
        "resolves_id": None if resolves_id is None else str(resolves_id),
        "finding": finding, "strategy_version_id": str(active["strategy_version_id"]),
        "strategy_version": str(active["version"]),
        "parameter_hash": str(active["parameter_hash"]),
        "activation_event_id": str(active["activation_event_id"]),
        "idempotency_key": key,
    }


# ---------------------------------------------------------------------------
# Outstanding entries (A4a item 4)

OUTSTANDING_ENTRIES_SQL = """
SELECT CAST(intent.id AS text) AS order_intent_id, CAST(plan.id AS text) AS trade_plan_id,
       CAST(signal.strategy_version_id AS text) AS strategy_version_id,
       execution.state AS execution_state,
       (SELECT attempt_event.event_type
        FROM paper_order_attempts attempt
        JOIN paper_order_attempt_events attempt_event ON attempt_event.attempt_id = attempt.id
        WHERE attempt.order_intent_id = intent.id
        ORDER BY attempt.attempt_number DESC, attempt_event.event_sequence DESC
        LIMIT 1) AS latest_attempt_event
FROM order_intents intent
JOIN trade_plans plan ON plan.id = intent.trade_plan_id
JOIN signals signal ON signal.id = plan.signal_id
LEFT JOIN LATERAL (
  SELECT event.state FROM paper_execution_events event
  WHERE event.order_intent_id = intent.id
  ORDER BY event.event_version DESC LIMIT 1
) execution ON true
WHERE intent.purpose = 'ENTRY'
  AND plan.portfolio = 'CHAMPION_PAPER'
  AND plan.state <> 'CLOSED'
  AND (CAST(:strategy_version_id AS uuid) IS NULL
       OR signal.strategy_version_id = CAST(:strategy_version_id AS uuid))
  AND COALESCE(execution.state, 'PUBLISHED') NOT IN
      ('FILLED', 'CANCELED', 'REJECTED', 'EXPIRED', 'KILLED')
ORDER BY intent.id
"""

LATER_ENTRY_FILLS_SQL = """
SELECT CAST(fill.id AS text) AS fill_id, CAST(intent.id AS text) AS order_intent_id,
       CAST(plan.id AS text) AS trade_plan_id, fill.quantity, fill.price,
       fill.executed_at, fill.observed_at
FROM paper_fill_observations fill
JOIN order_intents intent ON intent.id = fill.order_intent_id
JOIN trade_plans plan ON plan.id = intent.trade_plan_id
WHERE intent.purpose = 'ENTRY' AND plan.portfolio = 'CHAMPION_PAPER'
  AND fill.observed_at > CAST(:detected_at AS timestamptz)
ORDER BY fill.observed_at, fill.id
"""

ENTRY_TERMINAL_AT_SQL = """
SELECT CAST(event.order_intent_id AS text) AS order_intent_id,
       min(event.occurred_at) FILTER (
         WHERE event.state IN ('FILLED', 'CANCELED', 'REJECTED', 'EXPIRED', 'KILLED')
       ) AS terminal_at,
       (array_agg(event.state ORDER BY event.event_version DESC))[1] AS latest_state
FROM paper_execution_events event
WHERE CAST(event.order_intent_id AS text) IN (SELECT jsonb_array_elements_text(
  CAST(:intent_ids AS jsonb)))
GROUP BY event.order_intent_id
ORDER BY 1
"""


def entry_class(execution_state: object, latest_attempt_event: object) -> str:
    state = None if execution_state is None else str(execution_state)
    attempt = None if latest_attempt_event is None else str(latest_attempt_event)
    if state == "PARTIALLY_FILLED":
        return "PARTIALLY_FILLED"
    if state in {"SUBMITTED", "CANCEL_PENDING"}:
        return "WORKING"
    if state == "QUARANTINED":
        return "QUARANTINED"
    if state == "SUBMISSION_UNCERTAIN" or attempt in {"UNKNOWN", "ERROR"}:
        return "AMBIGUOUS"
    if attempt == "SENT":
        return "SENT"
    if attempt is None:
        return "UNSENT_RESERVATION"
    return f"OTHER_{state or 'UNKNOWN'}"


def outstanding_entries(
    run: QueryRunner, *, strategy_version_id: object | None,
) -> dict[str, Any]:
    rows = run(OUTSTANDING_ENTRIES_SQL, {
        "strategy_version_id": None if strategy_version_id is None else str(strategy_version_id),
    })
    entries = [
        {**row, "entry_class": entry_class(row["execution_state"], row["latest_attempt_event"])}
        for row in rows
    ]
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry["entry_class"]] = counts.get(entry["entry_class"], 0) + 1
    return {"count": len(entries), "by_class": dict(sorted(counts.items())),
            "entries": entries}


# ---------------------------------------------------------------------------
# Deadlines (Q2, 14.1 item 5): they run from detection, whatever the mail setting.

SESSIONS_CLOSING_AFTER_SQL = """
SELECT session_date, close_at
FROM market_sessions
WHERE close_at > CAST(:after AS timestamptz)
ORDER BY session_date
LIMIT 2
"""
READING_REPORT_SESSIONS = 1
ESCALATION_SESSIONS = 2


def session_close_deadline(
    run: QueryRunner, *, detected_at: object, sessions: int,
) -> datetime | None:
    """Close of the n-th stored market session that completes after detection.

    A session in progress at detection counts as the first (the earlier, stricter
    reading). None when the stored calendar does not reach that far yet.
    """
    rows = run(SESSIONS_CLOSING_AFTER_SQL, {"after": _datetime(detected_at)})
    if len(rows) < sessions:
        return None
    return _datetime(rows[sessions - 1]["close_at"]).astimezone(UTC)


def escalation_deadline(run: QueryRunner, *, detected_at: object) -> datetime | None:
    """Q2: resolve or escalate an UNKNOWN incident within two completed sessions."""
    return session_close_deadline(run, detected_at=detected_at, sessions=ESCALATION_SESSIONS)


def reading_report_deadline(run: QueryRunner, *, detected_at: object) -> datetime | None:
    """CP1-4: report the 100-trade reading (UNKNOWN included) within one session."""
    return session_close_deadline(
        run, detected_at=detected_at, sessions=READING_REPORT_SESSIONS,
    )


# ---------------------------------------------------------------------------
# Helpers


def _json(value: object) -> str:
    """The governor's canonical JSON (``promotion._json``; equality pinned by a test)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _hash_json(value: object) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _decimal(value: object) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        raise TypeError("float evidence is not accepted")
    return Decimal(str(value))


def _datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        raise TypeError("a date is not a timestamp")
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp without zone")
    return parsed


def _truthy(value: object) -> bool:
    return value is True or (isinstance(value, str) and value.lower() in {"t", "true"})
