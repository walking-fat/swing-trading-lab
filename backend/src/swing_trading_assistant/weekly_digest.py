"""Weekly owner digest (docs/18 owner decision 3, task T3).

One plain-text email per ISO week, due Saturday 08:00 America/Los_Angeles and
deduplicated by ``digest:{ISO-week}`` in ``notification_outbox``.

Collection is read-only SQL over existing Paper evidence plus the host health
incident log (mirrored read-only into the notifier container, see
``cloud_health_alert``). Every missing input renders as an explicit UNKNOWN;
nothing is estimated or back-filled.

Windows:
* performance: last completed session close of the previous week -> last
  completed session close of this week (equity and SPY/QQQ use the same two
  closes);
* events (trades, lifecycle counts, learning, incidents, diagnostics): the
  seven days ending at the scheduled send time, so consecutive digests
  partition events without overlap.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from swing_trading_assistant.notification_policy import (
    DIAGNOSTIC_EARLY_REPLAY,
    DIAGNOSTIC_EVIDENCE_FAILURE,
    DIAGNOSTIC_EXECUTION_STARVATION,
    EXIT_ROUTINE,
    INTENT_ROUTINE,
    NotificationPolicy,
)
from swing_trading_assistant.paper_performance import (
    PaperPerformanceError,
    PaperPerformanceFill,
    calculate_closed_paper_trade,
)

LOS_ANGELES = ZoneInfo("America/Los_Angeles")
NEW_YORK = ZoneInfo("America/New_York")
DIGEST_WEEKDAY = 6  # ISO Saturday
DIGEST_LOCAL_TIME = time(8, 0)
# A digest missed for the whole weekend is skipped rather than sent on Monday.
DIGEST_GRACE = timedelta(hours=40)
DIGEST_SOURCE_NAMESPACE = uuid.UUID("5b0f6c1e-4a53-4d7e-9a61-7f2b1d0c9e31")
EQUITY_MAX_AGE = timedelta(hours=24)
SESSION_LOOKBACK_DAYS = 200
MAX_LISTED_ROWS = 25
BENCHMARKS = ("SPY", "QQQ")
UNKNOWN = "UNKNOWN"
EMAIL_SUBJECT_PREFIX = "[Swing Paper]"

QueryRunner = Callable[[str, Mapping[str, Any]], list[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class DigestSlot:
    iso_week: str
    scheduled_at: datetime
    window_start: datetime
    monday: date

    @property
    def dedupe_key(self) -> str:
        return f"digest:{self.iso_week}"

    @property
    def source_id(self) -> uuid.UUID:
        return uuid.uuid5(DIGEST_SOURCE_NAMESPACE, self.dedupe_key)


def slot_for_week(iso_year: int, iso_week: int) -> DigestSlot:
    saturday = date.fromisocalendar(iso_year, iso_week, DIGEST_WEEKDAY)
    scheduled = datetime.combine(saturday, DIGEST_LOCAL_TIME, LOS_ANGELES).astimezone(UTC)
    return DigestSlot(
        iso_week=f"{iso_year}-W{iso_week:02d}",
        scheduled_at=scheduled,
        window_start=(
            datetime.combine(saturday - timedelta(days=7), DIGEST_LOCAL_TIME, LOS_ANGELES)
            .astimezone(UTC)
        ),
        monday=date.fromisocalendar(iso_year, iso_week, 1),
    )


def due_slot(now: datetime) -> DigestSlot | None:
    """The digest slot due at ``now``, or None outside Sat 08:00 PT + grace."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    iso = now.astimezone(LOS_ANGELES).date().isocalendar()
    slot = slot_for_week(iso.year, iso.week)
    if slot.scheduled_at <= now.astimezone(UTC) < slot.scheduled_at + DIGEST_GRACE:
        return slot
    return None


# ---------------------------------------------------------------------------
# Read-only queries. Parameters are plain :name binds so the same text runs
# through SQLAlchemy or psql variables (dry-run tooling).

SESSIONS_SQL = """
SELECT session_date, close_at FROM market_sessions
WHERE session_date >= :lookback AND session_date <= :last_day AND close_at <= :as_of
ORDER BY session_date
"""
EQUITY_SQL = """
SELECT equity, broker_observed_at FROM paper_account_observations
WHERE is_complete = true AND broker_observed_at <= :at AND broker_observed_at >= :min_at
ORDER BY broker_observed_at DESC LIMIT 1
"""
BENCHMARK_SQL = """
SELECT instrument.symbol, bar.session_date, bar.close, bar.ingested_at
FROM daily_bars bar JOIN instruments instrument ON instrument.id = bar.instrument_id
WHERE instrument.symbol IN ('SPY', 'QQQ') AND bar.quality_status = 'VALID'
  AND bar.is_complete = true AND bar.session_date IN (:start_date, :end_date)
  AND bar.ingested_at <= :as_of
ORDER BY bar.ingested_at
"""
FILLS_SQL = """
SELECT plan.id::text AS plan_id, instrument.symbol, intent.purpose,
       fill.broker_order_id, fill.broker_fill_id, fill.quantity, fill.price,
       fill.executed_at, plan.initial_stop
FROM paper_fill_observations fill
JOIN order_intents intent ON intent.id = fill.order_intent_id
JOIN trade_plans plan ON plan.id = intent.trade_plan_id
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
WHERE fill.executed_at < :as_of
ORDER BY fill.executed_at, fill.id
"""
CLOSED_SQL = """
SELECT trade_plan_id::text AS plan_id, min(occurred_at) AS closed_at
FROM paper_exit_events WHERE phase = 'CLOSED'
GROUP BY trade_plan_id
HAVING min(occurred_at) >= :window_start AND min(occurred_at) < :as_of
"""
# Only the owner-facing lifecycle states/phases (the ones previously emailed).
INTENT_COUNTS_SQL = """
SELECT state, count(*) AS events FROM order_intent_events
WHERE occurred_at >= :window_start AND occurred_at < :as_of
  AND state IN ('ACKNOWLEDGED', 'PARTIALLY_FILLED', 'FILLED', 'PROTECTED', 'CLOSED',
                'REJECTED', 'EXPIRED', 'CANCELED', 'UNKNOWN', 'QUARANTINED')
GROUP BY state ORDER BY state
"""
EXIT_COUNTS_SQL = """
WITH first_phase AS (
  SELECT phase, discrepancy_codes, occurred_at,
         row_number() OVER (PARTITION BY trade_plan_id, phase
                            ORDER BY event_version, id) AS occurrence
  FROM paper_exit_events
)
SELECT phase, count(*) AS events,
       count(*) FILTER (
         WHERE jsonb_array_length(coalesce(discrepancy_codes, '[]'::jsonb)) > 0
       ) AS discrepancies
FROM first_phase
WHERE occurrence = 1 AND occurred_at >= :window_start AND occurred_at < :as_of
  AND phase IN ('INITIAL_PROTECTION', 'FIRST_REDUCTION_PENDING', 'RUNNER',
                'FULL_EXIT_PENDING', 'PROTECTIVE_EXIT_PENDING', 'CLOSED', 'QUARANTINED')
GROUP BY phase ORDER BY phase
"""
POSITIONS_SQL = """
WITH snap AS (
  SELECT id, broker_observed_at FROM paper_position_snapshots
  WHERE is_complete = true AND broker_observed_at <= :as_of
  ORDER BY broker_observed_at DESC LIMIT 1
)
SELECT snap.broker_observed_at, instrument.symbol, item.quantity, item.average_entry,
       item.current_price, item.market_value
FROM snap
LEFT JOIN paper_position_snapshot_items item ON item.snapshot_id = snap.id
LEFT JOIN instruments instrument ON instrument.id = item.instrument_id
ORDER BY instrument.symbol
"""
ACTIVE_PLANS_SQL = """
SELECT plan.id::text AS plan_id, instrument.symbol,
       plan.exit_lifecycle IS NOT NULL AS has_lifecycle,
       plan.exit_lifecycle->>'exit_policy' AS exit_policy,
       (SELECT event.phase FROM paper_exit_events event
        WHERE event.trade_plan_id = plan.id AND event.occurred_at < :as_of
        ORDER BY event.event_version DESC LIMIT 1) AS exit_phase
FROM trade_plans plan
JOIN signals signal ON signal.id = plan.signal_id
JOIN instruments instrument ON instrument.id = signal.instrument_id
WHERE plan.state = 'ACTIVE'
ORDER BY instrument.symbol, plan.published_at
"""
HYPOTHESES_SQL = """
SELECT count(*) AS total, count(*) FILTER (WHERE executable) AS executable
FROM strategy_hypotheses WHERE created_at >= :window_start AND created_at < :as_of
"""
TRIALS_SQL = """
SELECT status, promotable, reason_codes FROM strategy_trials
WHERE created_at >= :window_start AND created_at < :as_of
"""
SHADOW_PROGRAMS_SQL = """
SELECT state, count(*) AS programs,
       count(*) FILTER (WHERE created_at >= :window_start) AS new_programs
FROM paper_shadow_challenger_programs WHERE created_at < :as_of
GROUP BY state ORDER BY state
"""
SHADOW_ASSESSMENTS_SQL = """
SELECT status, count(*) AS assessments FROM paper_shadow_challenger_assessments
WHERE created_at >= :window_start AND created_at < :as_of
GROUP BY status ORDER BY status
"""
ACTIVATIONS_SQL = """
SELECT activation.action, strategy.version, activation.reason_codes, activation.occurred_at
FROM paper_strategy_activation_events activation
JOIN strategy_versions strategy ON strategy.id = activation.strategy_version_id
WHERE activation.occurred_at < :as_of
ORDER BY activation.occurred_at DESC, activation.id DESC
LIMIT 20
"""
LEARNING_HEALTH_SQL = """
SELECT created_at, signal_session, report->'learning_health' AS learning_health
FROM advisor_reports
WHERE created_at < :as_of AND report->'learning_health' IS NOT NULL
ORDER BY created_at DESC LIMIT 1
"""
DIAGNOSTICS_SQL = """
SELECT action, count(*) AS events,
       count(DISTINCT event_data->>'failure_code') AS distinct_codes
FROM audit_events
WHERE action IN ('EARLY_DIAGNOSTIC_REPLAY', 'EXECUTION_DIAGNOSTIC_FAILED_CLOSED')
  AND occurred_at >= :window_start AND occurred_at < :as_of
GROUP BY action ORDER BY action
"""
STARVATION_SQL = """
SELECT status, count(*) AS assessments FROM paper_execution_starvation_assessments
WHERE created_at >= :window_start AND created_at < :as_of
GROUP BY status ORDER BY status
"""
EMAILS_SQL = """
SELECT source_type, count(*) AS sent FROM notification_outbox
WHERE state = 'SENT' AND delivered_at >= :window_start AND delivered_at < :as_of
GROUP BY source_type ORDER BY source_type
"""


# ---------------------------------------------------------------------------
# Value coercion: SQLAlchemy returns native types; psql JSON returns strings.


def _dec(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def _ts(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def _day(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _json(value: object) -> object:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _codes(value: object) -> list[str]:
    value = _json(value)
    if isinstance(value, list):
        return [str(item) for item in value]
    return []


# ---------------------------------------------------------------------------
# Collection


def collect_digest_facts(
    run: QueryRunner,
    *,
    slot: DigestSlot,
    policy: NotificationPolicy | None = None,
    incident_log: Path | None = None,
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """Assemble digest facts. Each section is independent: a failing input is UNKNOWN."""
    policy = policy or NotificationPolicy.default()
    as_of = slot.scheduled_at
    window = {"window_start": slot.window_start, "as_of": as_of}
    sessions = [
        (day, close)
        for row in run(SESSIONS_SQL, {
            "lookback": slot.monday - timedelta(days=SESSION_LOOKBACK_DAYS),
            "last_day": slot.monday + timedelta(days=4),
            "as_of": as_of,
        })
        if (day := _day(row["session_date"])) is not None
        and (close := _ts(row["close_at"])) is not None
    ]
    fills = run(FILLS_SQL, {"as_of": as_of})
    return {
        "iso_week": slot.iso_week,
        "scheduled_at": slot.scheduled_at,
        "window_start": slot.window_start,
        "generated_at": generated_at or as_of,
        "performance": _performance(run, slot, sessions),
        "trades": _trades(run, fills, window, policy),
        "positions": _positions(run, fills, as_of, sessions),
        "learning": _learning(run, window),
        "health": read_health_incidents(incident_log, slot),
        "diagnostics": _diagnostics(run, window, policy),
        "emails": [
            (str(row["source_type"]), int(row["sent"])) for row in run(EMAILS_SQL, window)
        ],
    }


def _performance(
    run: QueryRunner, slot: DigestSlot, sessions: Sequence[tuple[date, datetime]],
) -> dict[str, Any]:
    this_week = [item for item in sessions if item[0] >= slot.monday]
    before = [item for item in sessions if item[0] < slot.monday]
    if not this_week or not before:
        return {"status": UNKNOWN, "reason": "NO_COMPLETED_SESSION_PAIR"}
    start_day, start_close = before[-1]
    end_day, end_close = this_week[-1]
    result: dict[str, Any] = {
        "status": "OK", "start_session": start_day, "end_session": end_day,
        "sessions": len(this_week),
    }
    for label, close in (("start", start_close), ("end", end_close)):
        rows = run(EQUITY_SQL, {"at": close, "min_at": close - EQUITY_MAX_AGE})
        equity = _dec(rows[0]["equity"]) if rows else None
        result[f"equity_{label}"] = equity
        result[f"equity_{label}_at"] = _ts(rows[0]["broker_observed_at"]) if rows else None
    bars: dict[tuple[str, date], Decimal] = {}
    for row in run(BENCHMARK_SQL, {
        "start_date": start_day, "end_date": end_day, "as_of": slot.scheduled_at,
    }):
        day = _day(row["session_date"])
        close_value = _dec(row["close"])
        if day is not None and close_value is not None and close_value > 0:
            bars[(str(row["symbol"]), day)] = close_value  # later ingestion wins
    result["benchmarks"] = {
        symbol: (bars.get((symbol, start_day)), bars.get((symbol, end_day)))
        for symbol in BENCHMARKS
    }
    return result


def _trades(
    run: QueryRunner, fills: Sequence[Mapping[str, Any]], window: Mapping[str, datetime],
    policy: NotificationPolicy,
) -> dict[str, Any]:
    start, as_of = window["window_start"], window["as_of"]
    plans: dict[str, dict[str, Any]] = {}
    seen: set[tuple[str, str]] = set()
    for row in fills:
        identity = (str(row["broker_order_id"]), str(row["broker_fill_id"]))
        if identity in seen:
            continue
        seen.add(identity)
        quantity, price, at = _dec(row["quantity"]), _dec(row["price"]), _ts(row["executed_at"])
        if quantity is None or price is None or at is None:
            continue
        plan = plans.setdefault(str(row["plan_id"]), {
            "symbol": str(row["symbol"]), "initial_stop": _dec(row["initial_stop"]),
            "entries": [], "exits": [],
        })
        side = "entries" if row["purpose"] == "ENTRY" else "exits"
        plan[side].append(PaperPerformanceFill(quantity, price, at))

    opened = sorted(
        (min(fill.executed_at for fill in plan["entries"]), plan["symbol"])
        for plan in plans.values()
        if plan["entries"] and start <= min(fill.executed_at for fill in plan["entries"]) < as_of
    )
    realized = Decimal(0)
    realized_fills = 0
    unpriced_fills = 0
    for plan in plans.values():
        for fill in plan["exits"]:
            if not start <= fill.executed_at < as_of:
                continue
            prior = [item for item in plan["entries"] if item.executed_at <= fill.executed_at]
            quantity = sum((item.quantity for item in prior), Decimal(0))
            if quantity <= 0:
                unpriced_fills += 1
                continue
            average = sum((item.quantity * item.price for item in prior), Decimal(0)) / quantity
            realized += fill.quantity * (fill.price - average)
            realized_fills += 1

    closed = []
    for row in run(CLOSED_SQL, window):
        closed_plan = plans.get(str(row["plan_id"]))
        entry: dict[str, Any] = {
            "symbol": closed_plan["symbol"] if closed_plan else UNKNOWN,
            "closed_at": _ts(row["closed_at"]),
            "r_multiple": None, "pnl": None, "reason": None,
        }
        if closed_plan is None or closed_plan["initial_stop"] is None:
            entry["reason"] = "NO_FILL_EVIDENCE"
        else:
            try:
                trade = calculate_closed_paper_trade(
                    entry_fills=tuple(closed_plan["entries"]),
                    exit_fills=tuple(closed_plan["exits"]),
                    initial_stop=closed_plan["initial_stop"],
                )
                entry["r_multiple"] = trade.realized_r_multiple
                entry["pnl"] = trade.gross_realized_pnl
            except PaperPerformanceError as error:
                entry["reason"] = error.code
        closed.append(entry)
    closed.sort(key=lambda item: (item["closed_at"] or as_of, item["symbol"]))
    return {
        "opened": opened,
        "closed": closed,
        "realized_pnl": realized if realized_fills or not unpriced_fills else None,
        "realized_fills": realized_fills,
        "unpriced_exit_fills": unpriced_fills,
        "intent_counts": (
            [(str(row["state"]), int(row["events"])) for row in run(INTENT_COUNTS_SQL, window)]
            if policy.in_digest(INTENT_ROUTINE) else None
        ),
        "exit_counts": (
            [
                (str(row["phase"]), int(row["events"]), int(row["discrepancies"]))
                for row in run(EXIT_COUNTS_SQL, window)
            ]
            if policy.in_digest(EXIT_ROUTINE) else None
        ),
    }


def _positions(
    run: QueryRunner, fills: Sequence[Mapping[str, Any]], as_of: datetime,
    sessions: Sequence[tuple[date, datetime]],
) -> dict[str, Any]:
    rows = run(POSITIONS_SQL, {"as_of": as_of})
    if not rows:
        return {"status": UNKNOWN, "reason": "NO_COMPLETE_POSITION_SNAPSHOT"}
    plans: dict[str, dict[str, Any]] = {}
    for row in run(ACTIVE_PLANS_SQL, {"as_of": as_of}):
        plans[str(row["symbol"])] = dict(row)  # latest published ACTIVE plan per symbol
    first_entry: dict[str, datetime] = {}
    active_ids = {str(plan["plan_id"]): symbol for symbol, plan in plans.items()}
    for fill_row in fills:
        symbol = active_ids.get(str(fill_row["plan_id"]))
        at = _ts(fill_row["executed_at"])
        if symbol is None or fill_row["purpose"] != "ENTRY" or at is None:
            continue
        first_entry[symbol] = min(first_entry.get(symbol, at), at)
    items = []
    unrealized = Decimal(0)
    unrealized_known = True
    for item_row in rows:
        if item_row["symbol"] is None:
            continue
        quantity, average = _dec(item_row["quantity"]), _dec(item_row["average_entry"])
        price = _dec(item_row["current_price"])
        pnl = (
            (price - average) * quantity
            if quantity is not None and average is not None and price is not None else None
        )
        if pnl is None:
            unrealized_known = False
        else:
            unrealized += pnl
        symbol = str(item_row["symbol"])
        plan = plans.get(symbol)
        entered = first_entry.get(symbol)
        held = (
            sum(1 for day, _ in sessions if day >= entered.astimezone(NEW_YORK).date())
            if entered is not None else None
        )
        policy = None
        if plan is not None and plan["has_lifecycle"] in (True, "t", "true"):
            policy = plan["exit_policy"] or "fixed-10-v1"
        items.append({
            "symbol": symbol, "quantity": quantity, "average_entry": average,
            "current_price": price, "unrealized": pnl, "entered_at": entered,
            "sessions_held": held, "exit_policy": policy,
            "exit_phase": plan["exit_phase"] if plan else None,
        })
    return {
        "status": "OK", "observed_at": _ts(rows[0]["broker_observed_at"]), "items": items,
        "unrealized_pnl": unrealized if unrealized_known else None,
    }


def _learning(run: QueryRunner, window: Mapping[str, datetime]) -> dict[str, Any]:
    start = window["window_start"]
    hypotheses = run(HYPOTHESES_SQL, window)
    trials = run(TRIALS_SQL, window)
    trial_status: Counter[str] = Counter()
    trial_reasons: Counter[str] = Counter()
    promotable = 0
    for row in trials:
        trial_status[str(row["status"])] += 1
        promotable += int(row["promotable"] in (True, "t", "true"))
        trial_reasons.update(_codes(row["reason_codes"]))
    activations = run(ACTIVATIONS_SQL, window)
    current = activations[0] if activations else None
    week_activations = [
        {
            "action": str(row["action"]), "version": str(row["version"]),
            "reasons": _codes(row["reason_codes"]), "occurred_at": _ts(row["occurred_at"]),
        }
        for row in activations
        if (at := _ts(row["occurred_at"])) is not None and at >= start
    ]
    health_rows = run(LEARNING_HEALTH_SQL, window)
    learning_health: dict[str, Any] | None = None
    if health_rows:
        raw = _json(health_rows[0]["learning_health"])
        if isinstance(raw, Mapping):
            learning_health = {
                "status": raw.get("status"),
                "wait_reasons": _codes(raw.get("wait_reasons")),
                "next_condition": raw.get("next_condition"),
                "as_of": raw.get("as_of") or health_rows[0]["created_at"],
                "stages": raw.get("stages") if isinstance(raw.get("stages"), Mapping) else None,
            }
    return {
        "hypotheses": (
            (int(hypotheses[0]["total"]), int(hypotheses[0]["executable"]))
            if hypotheses else (0, 0)
        ),
        "trials": sorted(trial_status.items()),
        "trial_promotable": promotable,
        "trial_top_reasons": trial_reasons.most_common(3),
        "shadow_programs": [
            (str(row["state"]), int(row["programs"]), int(row["new_programs"]))
            for row in run(SHADOW_PROGRAMS_SQL, window)
        ],
        "shadow_assessments": [
            (str(row["status"]), int(row["assessments"]))
            for row in run(SHADOW_ASSESSMENTS_SQL, window)
        ],
        "current": (
            {"action": str(current["action"]), "version": str(current["version"]),
             "occurred_at": _ts(current["occurred_at"])}
            if current else None
        ),
        "activations": list(reversed(week_activations)),
        "learning_health": learning_health,
    }


def _diagnostics(
    run: QueryRunner, window: Mapping[str, datetime], policy: NotificationPolicy,
) -> dict[str, Any]:
    audit = {str(row["action"]): row for row in run(DIAGNOSTICS_SQL, window)}
    early = audit.get("EARLY_DIAGNOSTIC_REPLAY")
    failed = audit.get("EXECUTION_DIAGNOSTIC_FAILED_CLOSED")
    return {
        "early_replay": (
            int(early["events"]) if early else 0
        ) if policy.in_digest(DIAGNOSTIC_EARLY_REPLAY) else None,
        "evidence_failures": (
            (int(failed["events"]), int(failed["distinct_codes"])) if failed else (0, 0)
        ) if policy.in_digest(DIAGNOSTIC_EVIDENCE_FAILURE) else None,
        "starvation": [
            (str(row["status"]), int(row["assessments"])) for row in run(STARVATION_SQL, window)
        ] if policy.in_digest(DIAGNOSTIC_EXECUTION_STARVATION) else None,
    }


def read_health_incidents(path: Path | None, slot: DigestSlot) -> dict[str, Any]:
    """Summarise the host incident log (T2) for the event window, or UNKNOWN."""
    if path is None:
        return {"status": UNKNOWN, "reason": "INCIDENT_LOG_NOT_CONFIGURED"}
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return {"status": UNKNOWN, "reason": "INCIDENT_LOG_MISSING"}
    except OSError:
        return {"status": UNKNOWN, "reason": "INCIDENT_LOG_UNREADABLE"}
    start, end = slot.window_start, slot.scheduled_at
    opened: list[dict[str, Any]] = []
    resolved: list[dict[str, Any]] = []
    open_now: dict[str, dict[str, Any]] = {}
    failures = 0
    stale_days: list[dict[str, Any]] = []
    malformed = 0
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            malformed += 1
            continue
        if not isinstance(record, dict):
            malformed += 1
            continue
        at = _ts(record.get("recorded_at"))
        if at is None or at >= end:
            continue
        event = record.get("event")
        in_window = at >= start
        if event == "INCIDENT_OPENED":
            open_now[str(record.get("incident_id"))] = record
            if in_window:
                opened.append(record)
        elif event == "INCIDENT_RESOLVED":
            open_now.pop(str(record.get("incident_id")), None)
            if in_window:
                resolved.append(record)
        elif event == "NOTIFICATION_FAILED" and in_window:
            failures += 1
        elif event == "STALE_DATA_DAILY" and in_window:
            stale_days.append(record)
    return {
        "status": "OK", "opened": opened, "resolved": resolved,
        "open_at_end": list(open_now.values()), "notification_failures": failures,
        "stale_days": stale_days, "malformed_lines": malformed,
    }


# ---------------------------------------------------------------------------
# Rendering


def _money(value: Decimal | None, *, signed: bool = True) -> str:
    if value is None:
        return UNKNOWN
    return f"{value:+,.2f}" if signed else f"{value:,.2f}"


def _quantity(value: Decimal | None) -> str:
    return UNKNOWN if value is None else f"{value.normalize():f}"


def _pct(start: Decimal | None, end: Decimal | None) -> Decimal | None:
    if start is None or end is None or start <= 0:
        return None
    return (end - start) / start * 100


def _pct_text(value: Decimal | None) -> str:
    return UNKNOWN if value is None else f"{value:+.2f}%"


def _pt(value: datetime | None) -> str:
    if value is None:
        return UNKNOWN
    return value.astimezone(LOS_ANGELES).strftime("%Y-%m-%d %H:%M PT")


def _utc(value: datetime | None) -> str:
    return UNKNOWN if value is None else value.astimezone(UTC).strftime("%Y-%m-%d %H:%MZ")


def _counts(pairs: Sequence[tuple[str, int]] | None, *, empty: str = "none") -> str:
    if pairs is None:
        return "not tracked (policy OFF)"
    return ", ".join(f"{key}={value}" for key, value in pairs) if pairs else empty


def render_weekly_digest(facts: Mapping[str, Any]) -> tuple[str, str]:
    lines = [
        f"Swing Paper 周报 / Weekly digest — {facts['iso_week']}",
        f"Events: {_pt(facts['window_start'])} → {_pt(facts['scheduled_at'])}. "
        "Paper only; no real-account order is authorized.",
        "",
    ]
    lines += _render_performance(facts["performance"], facts["trades"], facts["positions"])
    lines += _render_trades(facts["trades"])
    lines += _render_positions(facts["positions"])
    lines += _render_learning(facts["learning"])
    lines += _render_health(facts["health"])
    lines += _render_diagnostics(facts["diagnostics"], facts["emails"])
    lines.append(f"Generated {_utc(facts['generated_at'])}. Missing inputs are shown as UNKNOWN.")
    body = "\n".join(lines)
    return f"{EMAIL_SUBJECT_PREFIX} Weekly digest — {facts['iso_week']}", body


def _render_performance(
    perf: Mapping[str, Any], trades: Mapping[str, Any], positions: Mapping[str, Any],
) -> list[str]:
    lines = ["一、业绩 PERFORMANCE (session close → close)"]
    if perf.get("status") != "OK":
        lines.append(f"Equity / benchmarks: UNKNOWN ({perf.get('reason')}).")
    else:
        start, end = perf["equity_start"], perf["equity_end"]
        change = end - start if start is not None and end is not None else None
        paper = _pct(start, end)
        lines.append(
            f"Window: close {perf['start_session']} → close {perf['end_session']} "
            f"({perf['sessions']} sessions)."
        )
        lines.append(
            f"Paper equity: {_money(start, signed=False)} → {_money(end, signed=False)} "
            f"({_money(change)}, {_pct_text(paper)})."
        )
        for symbol, (bench_start, bench_end) in perf["benchmarks"].items():
            bench = _pct(bench_start, bench_end)
            excess = paper - bench if paper is not None and bench is not None else None
            lines.append(
                f"{symbol}: {_money(bench_start, signed=False)} → "
                f"{_money(bench_end, signed=False)} ({_pct_text(bench)}); "
                f"Paper vs {symbol}: "
                + (UNKNOWN if excess is None else f"{excess:+.2f} pp") + "."
            )
    realized = trades["realized_pnl"]
    note = (
        f"; {trades['unpriced_exit_fills']} exit fill(s) without entry evidence"
        if trades["unpriced_exit_fills"] else ""
    )
    lines.append(
        f"Realized P&L (gross, {trades['realized_fills']} exit fills this window): "
        f"{_money(realized)}{note}."
    )
    if positions.get("status") == "OK":
        lines.append(
            f"Unrealized P&L (snapshot {_utc(positions['observed_at'])}): "
            f"{_money(positions['unrealized_pnl'])} across "
            f"{len(positions['items'])} position(s)."
        )
    else:
        lines.append(f"Unrealized P&L: UNKNOWN ({positions.get('reason')}).")
    return [*lines, ""]


def _render_trades(trades: Mapping[str, Any]) -> list[str]:
    lines = ["二、交易 TRADES"]
    opened = trades["opened"]
    lines.append(
        f"Opened: {len(opened)}"
        + (": " + ", ".join(
            f"{symbol} {at.astimezone(NEW_YORK).date()}" for at, symbol in opened[:MAX_LISTED_ROWS]
        ) if opened else "") + "."
    )
    closed = trades["closed"]
    lines.append(f"Closed: {len(closed)}" + ("." if not closed else ":"))
    for item in closed[:MAX_LISTED_ROWS]:
        if item["r_multiple"] is None:
            outcome = f"R {UNKNOWN} ({item['reason']})"
        else:
            outcome = f"{item['r_multiple']:+.2f}R, {_money(item['pnl'])}"
        lines.append(f"  {item['symbol']} closed {_utc(item['closed_at'])}: {outcome}")
    known = [item["r_multiple"] for item in closed if item["r_multiple"] is not None]
    if known:
        lines.append(
            f"  Avg R {sum(known) / len(known):+.2f} over {len(known)}; "
            f"wins {sum(1 for value in known if value > 0)}/{len(known)}."
        )
    lines.append("Order-intent events: " + _counts(trades["intent_counts"]) + ".")
    exits = trades["exit_counts"]
    if exits is None:
        lines.append("Exit phases: not tracked (policy OFF).")
    else:
        discrepancies = sum(item[2] for item in exits)
        lines.append(
            "Exit phases (first occurrence): "
            + _counts([(phase, count) for phase, count, _ in exits])
            + f"; with discrepancies: {discrepancies}."
        )
    return [*lines, ""]


def _render_positions(positions: Mapping[str, Any]) -> list[str]:
    if positions.get("status") != "OK":
        return ["三、持仓 OPEN POSITIONS", f"UNKNOWN ({positions.get('reason')}).", ""]
    items = positions["items"]
    lines = [f"三、持仓 OPEN POSITIONS ({len(items)})"]
    if not items:
        lines.append("None in the latest complete broker snapshot.")
    for item in items[:MAX_LISTED_ROWS]:
        held = item["sessions_held"]
        lines.append(
            f"  {item['symbol']}: qty {_quantity(item['quantity'])} @ "
            f"{_money(item['average_entry'], signed=False)} → "
            f"{_money(item['current_price'], signed=False)}, "
            f"unrealized {_money(item['unrealized'])}; "
            f"held {UNKNOWN if held is None else f'{held} sessions'}; "
            f"exit {item['exit_policy'] or UNKNOWN}"
            + (f" ({item['exit_phase']})" if item["exit_phase"] else "")
        )
    if len(items) > MAX_LISTED_ROWS:
        lines.append(f"  … {len(items) - MAX_LISTED_ROWS} more (private API).")
    return [*lines, ""]


def _render_learning(learning: Mapping[str, Any]) -> list[str]:
    lines = ["四、策略与学习 STRATEGY / LEARNING"]
    current = learning["current"]
    lines.append(
        "Latest authority event: "
        + (
            f"{current['action']} {current['version']} at {_utc(current['occurred_at'])}."
            if current else f"{UNKNOWN}."
        )
    )
    activations = learning["activations"]
    lines.append(f"Activations this week: {len(activations)}" + ("." if not activations else ":"))
    for item in activations[:MAX_LISTED_ROWS]:
        lines.append(
            f"  {item['action']} {item['version']} {_utc(item['occurred_at'])} — "
            + (", ".join(item["reasons"][:3]) or "no reason codes")
        )
    total, executable = learning["hypotheses"]
    lines.append(f"Hypotheses: {total} new ({executable} executable).")
    reasons = ", ".join(f"{code}×{count}" for code, count in learning["trial_top_reasons"])
    lines.append(
        f"Trials: {sum(count for _, count in learning['trials'])} "
        f"({_counts(learning['trials'])}); promotable {learning['trial_promotable']}"
        + (f"; top reasons {reasons}" if reasons else "") + "."
    )
    programs = learning["shadow_programs"]
    lines.append(
        "Shadow programs: "
        + (", ".join(f"{state}={count} (+{new} new)" for state, count, new in programs)
           if programs else "none")
        + "; assessments this week: " + _counts(learning["shadow_assessments"]) + "."
    )
    health = learning["learning_health"]
    if health is None:
        lines.append(f"Waiting reason: {UNKNOWN} (no learning-health record).")
    else:
        lines.append(
            f"Learning status: {health['status'] or UNKNOWN} as of {health['as_of']}; "
            f"waiting on: {', '.join(health['wait_reasons']) or 'nothing recorded'}."
        )
        if health["next_condition"]:
            lines.append(f"Next condition: {str(health['next_condition'])[:240]}")
        stages = health.get("stages")
        if isinstance(stages, Mapping):
            labels = (
                ("analysis", "last_analysis_at"), ("hypothesis", "last_hypothesis_at"),
                ("trial", "last_trial_at"), ("shadow", "last_shadow_program_at"),
                ("promotion", "last_promotion_at"),
                ("rollback/freeze", "last_rollback_or_freeze_at"),
            )
            lines.append(
                "Last stages: "
                + "; ".join(f"{label} {str(stages.get(key) or 'never')[:16]}"
                            for label, key in labels)
                + "."
            )
    return [*lines, ""]


def _render_health(health: Mapping[str, Any]) -> list[str]:
    lines = ["五、健康 HEALTH"]
    if health.get("status") != "OK":
        lines.append(f"Incidents: {UNKNOWN} ({health.get('reason')}).")
        lines.append(f"Stale-data skips: {UNKNOWN} ({health.get('reason')}).")
        return [*lines, ""]
    opened, resolved = health["opened"], health["resolved"]
    critical = sum(1 for item in opened if item.get("severity") == "critical")
    lines.append(
        f"Incidents opened: {len(opened)} (critical/P1 {critical}); resolved: {len(resolved)}."
    )
    for item in resolved[:MAX_LISTED_ROWS]:
        lines.append(
            f"  resolved {item.get('root_cause')} [{item.get('severity')}]: "
            f"{item.get('started_at')} → {item.get('ended_at')}"
        )
    still_open = health["open_at_end"]
    lines.append(
        "Open at digest time: "
        + (", ".join(str(item.get("root_cause")) for item in still_open) or "none") + "."
    )
    if health["notification_failures"]:
        lines.append(f"Alert email delivery failures: {health['notification_failures']}.")
    days = health["stale_days"]
    if not days:
        lines.append(f"Stale-data skips: {UNKNOWN} (no daily roll-up recorded this window).")
    else:
        def total(key: str) -> int:
            return sum(int(day.get(key) or 0) for day in days)

        def peak(key: str) -> float:
            return max(float(day.get(key) or 0) for day in days)

        lines.append(
            f"Stale-data skips ({len(days)} day roll-ups): entries deferred "
            f"{total('entries_deferred')}, exits deferred {total('exits_deferred')}; "
            f"skipped cycles entry {total('entry_skipped_cycles')} / exit "
            f"{total('exit_skipped_cycles')}; max deferral entry "
            f"{peak('max_entry_deferral_seconds'):.0f}s / exit "
            f"{peak('max_exit_deferral_seconds'):.0f}s."
        )
    return [*lines, ""]


def _render_diagnostics(
    diagnostics: Mapping[str, Any], emails: Sequence[tuple[str, int]],
) -> list[str]:
    lines = ["六、诊断 DIAGNOSTICS"]
    early = diagnostics["early_replay"]
    lines.append(
        "Early-replay diagnostics: "
        + ("not tracked (policy OFF)" if early is None else str(early)) + "."
    )
    failures = diagnostics["evidence_failures"]
    lines.append(
        "Evidence-collection failures: "
        + ("not tracked (policy OFF)" if failures is None
           else f"{failures[0]} ({failures[1]} distinct codes)") + "."
    )
    lines.append("Execution-starvation assessments: " + _counts(diagnostics["starvation"]) + ".")
    lines.append(
        f"Emails sent this window: {sum(count for _, count in emails)}"
        + (" (" + _counts(list(emails)) + ")" if emails else "") + "."
    )
    return [*lines, ""]
