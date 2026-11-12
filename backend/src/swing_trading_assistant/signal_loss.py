"""Per-session signal-loss telemetry (W-17; Phase 2 plan section 3 B3).

For each signal session this module answers: how many Champion Paper plans were
published, and where did each one end (never triggered, cancelled at the setup
floor or for another reason, claim-blocked and why, expired, filled, still open)?
How long did an eligible plan wait for its claim, and did a stale-quote skip ever
coincide with an eligible plan?

Sources (no new hot-path write except the cycle-level skip record):

- Terminal category per plan: the W-15 classification itself,
  ``execution_evidence.collect_plan_rows`` (``replay=False``: no daily bar is read).
- ``first_eligible_at`` / ``last_eligible_at``: the 5-minute activation buckets
  (``paper_plan_execution_observation_buckets``) through the same W-15 rows. ELIGIBLE
  is only possible on a quote that passed the 5-second freshness check, so these are
  "eligible on fresh quotes"; the resolution is one bucket (at most 5 minutes).
- ``claimed_at``: the ``PAPER_ENTRY_PLAN_CLAIMED`` audit event (W-15 plan row).
- Plan-check quote skips: ``STALE_OR_FUTURE_OBSERVATION`` counts in the buckets.
- Cycle-level quote skips: ``paper_quote_skip_cycles`` (migration 0047), written by
  the Paper worker loop from the ``stale_data`` cycle ledger; before 0047 it existed
  only in stdout and in a process-local ledger lost on restart, so earlier dates are
  UNKNOWN, never 0.

Storage: ``signal_loss_sessions``, append-only, one row per signal session per
computation whose content differs from the latest stored row for that session.

W-19 (``signal-loss-v2``): each plan also carries ``published_at`` (the plan row's
publication time, which the planner stamps with the start of the cycle that
published it) and ``published_after_close_seconds`` (that time minus the signal
session's ``market_sessions.close_at``; None when the close is unknown), so cut
timing is visible per session. Rows written before v2 are unchanged.

This module measures. It reads no gate, window, cap or freshness bound to decide
anything, and nothing in the execution path reads what it writes.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, fields
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant import execution_evidence as ee

QueryRunner = Callable[[str, Mapping[str, Any]], list[dict[str, Any]]]

SCHEMA_VERSION = "signal-loss-v2"  # v2 (W-19): per-plan published_at
NEW_YORK = ZoneInfo("America/New_York")
SETUP_FLOOR_CODE = "SETUP_PRICE_FLOOR_BREACHED"
GENERIC_BLOCK_CODE = "PLAN_CONTEXT_GATES_BLOCKED"
# A session's plans are published after its close; a drifting cut can publish a
# few days later at most (weekend plus the 4-hour probe). Used only to bound reads.
PUBLICATION_LAG = timedelta(days=5)
# The planner recomputes this trailing window after every cut, so a session's row
# follows its plans through the two activation sessions to their terminal states.
RECOMPUTE_WINDOW = timedelta(days=10)
MAIL_SESSIONS = 3
MAX_CYCLE_SKIPS = 64  # stale_data.StaleDataLedger keeps at most 64 per cycle
STALE_KINDS = ("ENTRY", "EXIT")

COUNT_COLUMNS = (
    "open_window", "never_triggered", "cancelled_setup_floor", "cancelled_other",
    "claim_blocked", "expired", "filled_open", "filled_closed", "unreconciled",
)
_CATEGORY_COLUMN = {
    ee.OPEN_WINDOW: "open_window",
    ee.NEVER_TRIGGERED: "never_triggered",
    ee.CLAIM_BLOCKED: "claim_blocked",
    ee.EXPIRED: "expired",
    ee.FILLED_OPEN: "filled_open",
    ee.FILLED_CLOSED: "filled_closed",
    ee.UNRECONCILED: "unreconciled",
}

MARKET_SESSIONS_SQL = """
SELECT session_date, max(close_at) AS close_at
FROM market_sessions
WHERE session_date BETWEEN CAST(:first_session AS date) AND CAST(:last_session AS date)
  AND close_at <= CAST(:as_of AS timestamptz)
GROUP BY session_date
ORDER BY session_date
"""

SKIP_CYCLES_SQL = """
SELECT market_date, cycle_started_at, skip_count, entry_skip_count, exit_skip_count,
       skips, required_exit_symbols, coverage_marker
FROM paper_quote_skip_cycles
WHERE market_date BETWEEN CAST(:first_session AS date) AND CAST(:last_session AS date)
  AND recorded_at <= CAST(:as_of AS timestamptz)
ORDER BY cycle_started_at, id
"""

ELIGIBLE_BUCKETS_SQL = """
SELECT b.symbol, b.market_session, b.bucket_started_at, b.bucket_ended_at
FROM paper_plan_execution_observation_buckets b
WHERE b.market_session BETWEEN CAST(:first_session AS date) AND CAST(:last_session AS date)
  AND coalesce(CAST(b.outcome_counts->>'ELIGIBLE' AS integer), 0) > 0
  AND b.created_at <= CAST(:as_of AS timestamptz)
ORDER BY b.bucket_started_at
"""

LATEST_HASH_SQL = """
SELECT content_hash FROM signal_loss_sessions
WHERE signal_session = CAST(:signal_session AS date)
ORDER BY as_of DESC, computed_at DESC, id DESC
LIMIT 1
"""

INSERT_SESSION_SQL = """
INSERT INTO signal_loss_sessions
  (id, signal_session, computed_at, as_of, schema_version, plans_published,
   open_window, never_triggered, cancelled_setup_floor, cancelled_other, claim_blocked,
   expired, filled_open, filled_closed, unreconciled, claim_block_reasons,
   cancel_other_reasons, plan_check_observations, plan_check_stale_skips,
   plan_check_stale_while_eligible, cycle_skips, slowest_claim_seconds,
   longest_unclaimed_eligible_seconds, plans, content_hash)
VALUES (:id, :signal_session, :computed_at, :as_of, :schema_version, :plans_published,
        :open_window, :never_triggered, :cancelled_setup_floor, :cancelled_other,
        :claim_blocked, :expired, :filled_open, :filled_closed, :unreconciled,
        CAST(:claim_block_reasons AS jsonb), CAST(:cancel_other_reasons AS jsonb),
        :plan_check_observations, :plan_check_stale_skips, :plan_check_stale_while_eligible,
        CAST(:cycle_skips AS jsonb), :slowest_claim_seconds,
        :longest_unclaimed_eligible_seconds, CAST(:plans AS jsonb), :content_hash)
"""

LATEST_SESSIONS_SQL = """
SELECT DISTINCT ON (signal_session)
       signal_session, as_of, plans_published, open_window, never_triggered,
       cancelled_setup_floor, cancelled_other, claim_blocked, expired, filled_open,
       filled_closed, unreconciled, claim_block_reasons, cancel_other_reasons,
       plan_check_observations, plan_check_stale_skips, plan_check_stale_while_eligible,
       cycle_skips, slowest_claim_seconds, longest_unclaimed_eligible_seconds, plans
FROM signal_loss_sessions
WHERE signal_session <= CAST(:signal_session AS date)
ORDER BY signal_session DESC, as_of DESC, computed_at DESC, id DESC
LIMIT :limit
"""

INSERT_SKIP_CYCLE_SQL = """
INSERT INTO paper_quote_skip_cycles
  (id, cycle_id, market_date, cycle_started_at, recorded_at, report_status, skip_count,
   entry_skip_count, exit_skip_count, skips, required_exit_symbols, coverage_marker)
VALUES (:id, :cycle_id, :market_date, :cycle_started_at, :recorded_at, :report_status,
        :skip_count, :entry_skip_count, :exit_skip_count, CAST(:skips AS jsonb),
        CAST(:required_exit_symbols AS jsonb), :coverage_marker)
ON CONFLICT (cycle_id) DO NOTHING
"""


@dataclass(frozen=True, slots=True)
class PlanLoss:
    """One plan of a session. None means UNKNOWN or not applicable (see the field)."""

    plan_id: str
    symbol: str
    published_at: datetime | None  # W-19: plan publication (start of the cut's final cycle)
    published_after_close_seconds: Decimal | None  # None: the session's close is unknown
    category: str  # a W-15 terminal category, UNRECONCILED or OPEN_WINDOW
    terminal_reason: str | None
    terminal_reason_codes: tuple[str, ...]
    claim_block_reason_codes: tuple[str, ...]
    eligible_checks: int | None  # None: no activation observation exists (UNKNOWN)
    stale_checks: int | None
    stale_checks_while_eligible: int | None
    first_eligible_at: datetime | None  # None: never ELIGIBLE (or UNKNOWN, see above)
    first_eligible_exact: bool | None
    last_eligible_at: datetime | None
    claimed_at: datetime | None  # None: never claimed
    time_to_claim_seconds: Decimal | None  # claimed_at - first_eligible_at
    unclaimed_eligible_seconds: Decimal | None  # never claimed: last - first ELIGIBLE


@dataclass(frozen=True, slots=True)
class CycleSkips:
    """Cycle-level stale-data skips during the market session of the same date."""

    cycles: int
    entry_skips: int
    exit_skips: int
    entry_skips_on_eligible_plan: int
    exit_skips_with_required_exit: int
    affected: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SessionLoss:
    signal_session: date
    as_of: datetime
    counts: Mapping[str, int]  # COUNT_COLUMNS
    claim_block_reasons: Mapping[str, int]  # per plan and code; a plan may carry several
    cancel_other_reasons: Mapping[str, int]
    plan_check_observations: int | None
    plan_check_stale_skips: int | None
    plan_check_stale_while_eligible: int | None
    cycle_skips: CycleSkips | None  # None: not recorded for this date (UNKNOWN)
    plans: tuple[PlanLoss, ...]

    @property
    def plans_published(self) -> int:
        return len(self.plans)

    def category_totals(self) -> dict[str, int]:
        """The W-15 categories (plus OPEN_WINDOW) for reconciliation with the ledger."""
        totals = Counter(plan.category for plan in self.plans)
        return {name: totals[name] for name in (
            *ee.TERMINAL_CATEGORIES, ee.UNRECONCILED, ee.OPEN_WINDOW)}

    @property
    def slowest_claim(self) -> PlanLoss | None:
        timed = [plan for plan in self.plans if plan.time_to_claim_seconds is not None]
        return max(timed, key=lambda plan: plan.time_to_claim_seconds or 0, default=None)

    @property
    def longest_unclaimed(self) -> PlanLoss | None:
        timed = [plan for plan in self.plans if plan.unclaimed_eligible_seconds is not None]
        return max(timed, key=lambda plan: plan.unclaimed_eligible_seconds or 0, default=None)


# --- derivation ---


def _seconds(later: datetime, earlier: datetime) -> Decimal:
    return Decimal(str((later - earlier).total_seconds())).quantize(Decimal("0.001"))


def plan_loss(row: ee.PlanEvidence, *, close_at: datetime | None = None) -> PlanLoss:
    first, last, claimed = row.first_eligible_at, row.last_eligible_at, row.claimed_at
    published = row.published_at
    after_close = None
    if published is not None and close_at is not None:
        after_close = _seconds(published, close_at)
    to_claim = None
    if claimed is not None and first is not None and claimed >= first:
        to_claim = _seconds(claimed, first)
    unclaimed = None
    if claimed is None and first is not None and last is not None:
        unclaimed = _seconds(last, first)
    counts = row.observation_counts
    return PlanLoss(
        plan_id=row.plan_id,
        symbol=row.symbol,
        published_at=published,
        published_after_close_seconds=after_close,
        category=row.terminal_category,
        terminal_reason=row.terminal_reason,
        terminal_reason_codes=row.terminal_reason_codes,
        claim_block_reason_codes=row.claim_block_reason_codes,
        eligible_checks=None if counts is None else counts.get("ELIGIBLE", 0),
        stale_checks=row.stale_quote_skips,
        stale_checks_while_eligible=row.stale_quote_skips_while_eligible,
        first_eligible_at=first,
        first_eligible_exact=row.first_eligible_exact,
        last_eligible_at=last,
        claimed_at=claimed,
        time_to_claim_seconds=to_claim,
        unclaimed_eligible_seconds=unclaimed,
    )


def _block_codes(plan: PlanLoss) -> tuple[str, ...]:
    specific = tuple(code for code in plan.claim_block_reason_codes if code != GENERIC_BLOCK_CODE)
    return specific or (GENERIC_BLOCK_CODE,)


def _sum_known(values: Iterable[int | None], *, plans: int) -> int | None:
    known = [value for value in values if value is not None]
    if plans and not known:
        return None  # every plan unobserved: UNKNOWN, never 0
    return sum(known)


def rollup_session(
    signal_session: date, rows: Sequence[ee.PlanEvidence], *, as_of: datetime,
    cycle_skips: CycleSkips | None, close_at: datetime | None = None,
) -> SessionLoss:
    plans = tuple(sorted(
        (plan_loss(row, close_at=close_at) for row in rows), key=lambda p: (p.symbol, p.plan_id)))
    counts = dict.fromkeys(COUNT_COLUMNS, 0)
    blocks: Counter[str] = Counter()
    cancels: Counter[str] = Counter()
    for plan in plans:
        if plan.category == ee.CANCELLED_BEFORE_SUBMISSION:
            if SETUP_FLOOR_CODE in plan.terminal_reason_codes:
                counts["cancelled_setup_floor"] += 1
            else:
                counts["cancelled_other"] += 1
                cancels.update(plan.terminal_reason_codes or (plan.terminal_reason or ee.UNKNOWN,))
            continue
        counts[_CATEGORY_COLUMN[plan.category]] += 1
        if plan.category == ee.CLAIM_BLOCKED:
            blocks.update(_block_codes(plan))
    observed = len(plans)
    return SessionLoss(
        signal_session=signal_session,
        as_of=as_of,
        counts=counts,
        claim_block_reasons=dict(sorted(blocks.items())),
        cancel_other_reasons=dict(sorted(cancels.items())),
        plan_check_observations=_sum_known(
            (None if row.observation_counts is None else sum(row.observation_counts.values())
             for row in rows), plans=observed),
        plan_check_stale_skips=_sum_known((p.stale_checks for p in plans), plans=observed),
        plan_check_stale_while_eligible=_sum_known(
            (p.stale_checks_while_eligible for p in plans), plans=observed),
        cycle_skips=cycle_skips,
        plans=plans,
    )


def _json_list(value: object) -> list[Any]:
    if isinstance(value, str):
        value = json.loads(value)
    return list(value) if isinstance(value, list | tuple) else []


def cycle_skips_by_date(
    skip_rows: Sequence[Mapping[str, Any]], eligible_buckets: Sequence[Mapping[str, Any]],
) -> dict[date, CycleSkips]:
    """Group skip cycles by New York date; a date without any row is UNKNOWN."""
    windows: dict[tuple[str, date], list[tuple[datetime, datetime]]] = {}
    for bucket in eligible_buckets:
        session = ee._date(bucket["market_session"])
        started, ended = ee._dt(bucket["bucket_started_at"]), ee._dt(bucket["bucket_ended_at"])
        if session is not None and started is not None and ended is not None:
            windows.setdefault((str(bucket["symbol"]), session), []).append((started, ended))
    grouped: dict[date, list[Mapping[str, Any]]] = {}
    for row in skip_rows:
        market_date = ee._date(row["market_date"])
        if market_date is not None:
            grouped.setdefault(market_date, []).append(row)
    result: dict[date, CycleSkips] = {}
    for market_date, rows in sorted(grouped.items()):
        cycles = entry = exit_ = entry_hit = exit_hit = 0
        affected: list[str] = []
        for row in rows:
            skips = [item for item in _json_list(row["skips"]) if isinstance(item, Mapping)]
            if not skips:
                continue  # coverage marker only
            cycles += 1
            started = ee._dt(row["cycle_started_at"])
            required = {str(symbol) for symbol in _json_list(row["required_exit_symbols"])}
            for item in skips:
                kind, symbol = str(item.get("kind")), str(item.get("symbol"))
                stamp = "UNKNOWN" if started is None else started.astimezone(UTC).strftime(
                    "%H:%MZ")
                if kind == "ENTRY":
                    entry += 1
                    if started is not None and any(
                        begin <= started < end
                        for begin, end in windows.get((symbol, market_date), ())
                    ):
                        entry_hit += 1
                        affected.append(f"ENTRY {symbol} {stamp} (plan eligible)")
                elif kind == "EXIT":
                    exit_ += 1
                    if symbol in required:
                        exit_hit += 1
                        affected.append(f"EXIT {symbol} {stamp} (exit required)")
        result[market_date] = CycleSkips(
            cycles=cycles, entry_skips=entry, exit_skips=exit_,
            entry_skips_on_eligible_plan=entry_hit, exit_skips_with_required_exit=exit_hit,
            affected=tuple(dict.fromkeys(affected))[:12],
        )
    return result


def collect_signal_loss(
    run: QueryRunner, *, first_session: date, last_session: date, as_of: datetime,
    ensure_sessions: Iterable[date] = (),
) -> tuple[SessionLoss, ...]:
    """Read-only. One SessionLoss per closed market session in the range and per
    signal session that has plans; sessions in ``ensure_sessions`` always get one."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    if last_session < first_session:
        raise ValueError("last_session precedes first_session")
    as_of = as_of.astimezone(UTC)
    as_of_date = as_of.astimezone(NEW_YORK).date()
    publication_end = max(first_session, min(last_session + PUBLICATION_LAG, as_of_date))
    collected = ee.collect_plan_rows(
        run, start_date=first_session, end_date=publication_end, as_of=as_of, replay=False,
    )
    by_session: dict[date, list[ee.PlanEvidence]] = {}
    for row in (*collected.rows, *collected.open_rows):
        session = row.signal_session
        if session is not None and first_session <= session <= last_session:
            by_session.setdefault(session, []).append(row)
    scope = {"first_session": first_session, "last_session": last_session, "as_of": as_of}
    sessions = set(by_session) | {
        session for session in ensure_sessions if first_session <= session <= last_session
    }
    closes: dict[date, datetime | None] = {}
    for market in run(MARKET_SESSIONS_SQL, scope):
        closed = ee._date(market["session_date"])
        if closed is not None:
            sessions.add(closed)
            closes[closed] = ee._dt(market.get("close_at"))
    skips = cycle_skips_by_date(run(SKIP_CYCLES_SQL, scope), run(ELIGIBLE_BUCKETS_SQL, scope))
    return tuple(
        rollup_session(session, by_session.get(session, ()), as_of=as_of,
                       cycle_skips=skips.get(session), close_at=closes.get(session))
        for session in sorted(sessions)
    )


# --- storage ---


def _jsonable(value: object) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, tuple | list):
        return [_jsonable(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    return value


def _plan_json(plan: PlanLoss) -> dict[str, Any]:
    return {item.name: _jsonable(getattr(plan, item.name)) for item in fields(plan)}


def _cycle_json(skips: CycleSkips | None) -> dict[str, Any] | None:
    if skips is None:
        return None
    return {item.name: _jsonable(getattr(skips, item.name)) for item in fields(skips)}


def session_record(loss: SessionLoss) -> dict[str, Any]:
    """The stored row (JSON fields as Python objects) without id and timestamps."""
    slowest, unclaimed = loss.slowest_claim, loss.longest_unclaimed
    return {
        "signal_session": loss.signal_session,
        "schema_version": SCHEMA_VERSION,
        "plans_published": loss.plans_published,
        **{name: loss.counts[name] for name in COUNT_COLUMNS},
        "claim_block_reasons": dict(loss.claim_block_reasons),
        "cancel_other_reasons": dict(loss.cancel_other_reasons),
        "plan_check_observations": loss.plan_check_observations,
        "plan_check_stale_skips": loss.plan_check_stale_skips,
        "plan_check_stale_while_eligible": loss.plan_check_stale_while_eligible,
        "cycle_skips": _cycle_json(loss.cycle_skips),
        "slowest_claim_seconds": None if slowest is None else slowest.time_to_claim_seconds,
        "longest_unclaimed_eligible_seconds": (
            None if unclaimed is None else unclaimed.unclaimed_eligible_seconds),
        "plans": [_plan_json(plan) for plan in loss.plans],
    }


def content_hash(record: Mapping[str, Any]) -> str:
    canonical = json.dumps(_jsonable(record), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def insert_params(loss: SessionLoss, *, computed_at: datetime) -> dict[str, Any]:
    if computed_at.tzinfo is None or computed_at.utcoffset() is None:
        raise ValueError("computed_at must be timezone-aware")
    if loss.as_of > computed_at:
        raise ValueError("as_of is after computed_at")
    record = session_record(loss)
    params = {**record, "id": uuid.uuid4(), "computed_at": computed_at.astimezone(UTC),
              "as_of": loss.as_of, "content_hash": content_hash(record)}
    for name in ("claim_block_reasons", "cancel_other_reasons", "cycle_skips", "plans"):
        value = record[name]
        params[name] = None if value is None else json.dumps(_jsonable(value), sort_keys=True)
    return params


def persist_sessions(
    session: Session, losses: Sequence[SessionLoss], *, computed_at: datetime,
) -> int:
    """Append one row per session whose content differs from its latest stored row.

    Two concurrent writers can at worst append the same content twice; the table
    is append-only evidence, so a duplicate is harmless and never overwrites.
    """
    written = 0
    for loss in losses:
        params = insert_params(loss, computed_at=computed_at)
        latest = session.execute(
            text(LATEST_HASH_SQL), {"signal_session": loss.signal_session},
        ).scalar_one_or_none()
        if latest == params["content_hash"]:
            continue
        session.execute(text(INSERT_SESSION_SQL), params)
        written += 1
    return written


def session_runner(session: Session) -> QueryRunner:
    def run(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        return [dict(row) for row in session.execute(text(sql), dict(params)).mappings()]

    return run


class SignalLossRollup:
    """Planner post-cut step: recompute the trailing window and append changed rows.

    The engine exists only for the duration of one run, because the planner builds
    its runner afresh every cycle.
    """

    def __init__(self, factory_builder: Callable[[], sessionmaker[Session]]) -> None:
        self._factory_builder = factory_builder

    def run(self, *, signal_session: date, now: datetime) -> int:
        factory = self._factory_builder()
        try:
            with factory.begin() as session:
                losses = collect_signal_loss(
                    session_runner(session), first_session=signal_session - RECOMPUTE_WINDOW,
                    last_session=signal_session, as_of=now, ensure_sessions=(signal_session,),
                )
                return persist_sessions(session, losses, computed_at=now)
        finally:
            bind = getattr(factory, "kw", {}).get("bind")
            dispose = getattr(bind, "dispose", None)
            if callable(dispose):
                dispose()


# --- cycle-level skip record (worker loop) ---


class PostgresQuoteSkipRecorder:
    """Durable copy of one Paper cycle's stale-data skips (owner decision 2 count).

    Called after the cycle has finished; it never changes the cycle, its report or
    any decision. One coverage-marker row per process and New York date makes a
    day without skips distinguishable from a day without recording.
    """

    def __init__(
        self, factory: sessionmaker[Session], *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._factory = factory
        self._clock = clock
        self._covered: set[date] = set()

    def record(
        self, *, cycle_id: str, cycle_started_at: datetime, report_status: str,
        skips: Sequence[Mapping[str, Any]], required_exit_symbols: Sequence[str],
    ) -> bool:
        if cycle_started_at.tzinfo is None or cycle_started_at.utcoffset() is None:
            return False
        market_date = cycle_started_at.astimezone(NEW_YORK).date()
        normalized = [
            {"kind": str(item["kind"]), "symbol": str(item.get("symbol", "UNKNOWN"))[:16],
             "reason": str(item.get("reason", "UNKNOWN"))[:64]}
            for item in skips[:MAX_CYCLE_SKIPS]
            if isinstance(item, Mapping) and item.get("kind") in STALE_KINDS
        ]
        marker = market_date not in self._covered
        if not normalized and not marker:
            return False
        recorded_at = max(self._clock(), cycle_started_at)
        with self._factory.begin() as session:
            # Bounded: a slow database must not hold the worker loop.
            session.execute(text("SET LOCAL statement_timeout = 2000"))
            session.execute(text(INSERT_SKIP_CYCLE_SQL), {
                "id": uuid.uuid4(), "cycle_id": str(cycle_id)[:64], "market_date": market_date,
                "cycle_started_at": cycle_started_at.astimezone(UTC),
                "recorded_at": recorded_at.astimezone(UTC),
                "report_status": str(report_status)[:32],
                "skip_count": len(normalized),
                "entry_skip_count": sum(item["kind"] == "ENTRY" for item in normalized),
                "exit_skip_count": sum(item["kind"] == "EXIT" for item in normalized),
                "skips": json.dumps(normalized, sort_keys=True),
                "required_exit_symbols": json.dumps(
                    sorted({str(symbol) for symbol in required_exit_symbols})),
                "coverage_marker": marker,
            })
        self._covered.add(market_date)
        return True


# --- daily owner mail block ---


def _minutes(value: object) -> int | None:
    if value is None:
        return None
    seconds = Decimal(str(value))
    return int((seconds / 60).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _reasons(value: object) -> str:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, Mapping) or not value:
        return ""
    return " (" + ", ".join(f"{code} {count}" for code, count in sorted(value.items())) + ")"


def _object(value: object) -> Mapping[str, Any] | None:
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, Mapping) else None


def _published(plans: Sequence[Mapping[str, Any]]) -> str:
    """W-19: " 21:21Z (close + 21 min)" from the earliest plan; "" for pre-v2 rows."""
    stamped = [plan for plan in plans if plan.get("published_at")]
    if not stamped:
        return ""
    first = min(stamped, key=lambda plan: str(plan["published_at"]))
    at = ee._dt(first["published_at"])
    if at is None:
        return ""
    text = f" {at.astimezone(UTC).strftime('%H:%MZ')}"
    lag = _minutes(first.get("published_after_close_seconds"))
    return text if lag is None else f"{text} (close + {lag} min)"


def render_session_line(record: Mapping[str, Any]) -> str:
    """One mail line from a stored row (DB mapping or ``session_record`` output)."""
    plans = [plan for plan in _json_list(record["plans"]) if isinstance(plan, Mapping)]
    parts = [f"{record['plans_published']} published{_published(plans)}"]
    if record["open_window"]:
        parts.append(f"{record['open_window']} still open")
    parts.append(f"{record['never_triggered']} never triggered")
    floor = f"{record['cancelled_setup_floor']} cancelled at setup floor"
    if record["cancelled_other"]:
        floor += f" (+{record['cancelled_other']} other{_reasons(record['cancel_other_reasons'])})"
    parts.append(floor)
    blocked = _reasons(record["claim_block_reasons"])
    parts.append(f"{record['claim_blocked']} claim-blocked{blocked}")
    unclaimed = _minutes(record["longest_unclaimed_eligible_seconds"])
    expired = f"{record['expired']} expired"
    if unclaimed is not None:
        holder = max(
            (plan for plan in plans if plan.get("unclaimed_eligible_seconds") is not None),
            key=lambda plan: Decimal(str(plan["unclaimed_eligible_seconds"])),
        )
        expired += f" (eligible, never claimed, for {unclaimed} min: {holder['symbol']})"
    parts.append(expired)
    parts.append(f"{record['filled_open'] + record['filled_closed']} filled")
    if record["unreconciled"]:
        parts.append(f"{record['unreconciled']} unreconciled")
    slowest = _minutes(record["slowest_claim_seconds"])
    if slowest is None:
        parts.append("slowest claim none")
    else:
        holder = max(
            (plan for plan in plans if plan.get("time_to_claim_seconds") is not None),
            key=lambda plan: Decimal(str(plan["time_to_claim_seconds"])),
        )
        parts.append(f"slowest claim {slowest} min ({holder['symbol']})")
    stale = record["plan_check_stale_skips"]
    cycle = _object(record["cycle_skips"])
    cycles = "UNKNOWN cycles" if cycle is None else (
        f"{cycle['cycles']} cycles (entry {cycle['entry_skips']}, exit {cycle['exit_skips']})")
    affected = [
        f"{plan['symbol']} {plan['stale_checks_while_eligible']} plan checks while eligible"
        for plan in plans if (plan.get("stale_checks_while_eligible") or 0) > 0
    ]
    if cycle is not None:
        affected.extend(str(item) for item in cycle.get("affected", ()))
    plan_checks = "UNKNOWN" if stale is None else str(stale)
    parts.append(
        f"quote skips {plan_checks} plan checks, {cycles}, "
        + ("no eligible plan affected" if not affected
           else "affected: " + ", ".join(affected[:4]))
    )
    return f"Signals {record['signal_session']}: " + "; ".join(parts) + "."


def render_mail_block(records: Sequence[Mapping[str, Any]]) -> str:
    """Short daily-mail block, most recent signal session first."""
    lines = ["SIGNAL LOSS (Paper telemetry; measures only, changes no gate)"]
    if not records:
        lines.append("UNKNOWN: no signal-loss rollup is stored yet.")
    else:
        lines.extend(render_session_line(record) for record in records[:MAIL_SESSIONS])
        lines.append("Cycle skips are for the market session of the same date; "
                     "plan checks are this session's plans in their activation sessions.")
    return "\n".join(lines)


def append_daily_mail_block(session: Any, body: str, *, signal_session: object) -> str:
    """Notifier hook: the daily mail body plus the block. Never fails the mail."""
    try:
        nested = getattr(session, "begin_nested", None)
        # A savepoint keeps a failed read (e.g. 0047 not applied) from aborting the
        # surrounding outbox transaction.
        with nested() if callable(nested) else nullcontext():
            rows = [dict(row) for row in session.execute(
                text(LATEST_SESSIONS_SQL),
                {"signal_session": str(signal_session), "limit": MAIL_SESSIONS},
            ).mappings()]
        block = render_mail_block(rows)
    except Exception:  # optional reporting block: any failure leaves the mail intact
        block = render_mail_block(()).replace(
            "no signal-loss rollup is stored yet", "the signal-loss rollup could not be read")
    return body + "\n\n" + block
