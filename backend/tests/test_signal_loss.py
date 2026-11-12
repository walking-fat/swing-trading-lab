"""W-17 per-session signal-loss telemetry on synthetic fixtures.

1. Ten signal sessions (2026-10-05 .. 2026-10-16) with every terminal category: the
   rollup's per-session counts add up to the W-15 ledger's totals for the same plans.
2. The two latency leads of docs/reviews/2026-10-19-execution-evidence.md:
   TXN (2026-10-12 plan) ELIGIBLE on fresh quotes 2026-10-13 17:45-18:50Z, never
   claimed -> expired, eligible unclaimed 17:45:05 -> 18:54:35 = 4,170 s (69.5 min);
   ABBV (2026-10-02 plan) first ELIGIBLE 2026-10-05 16:50:05Z, claimed 18:56:10Z ->
   time to claim 7,565 s (126 min).
3. Quote skips: a stale plan check inside an ELIGIBLE bucket and an ENTRY cycle skip
   while the plan's bucket was ELIGIBLE are "affected"; an EXIT skip without a
   required exit is not; a date without any recorded cycle is UNKNOWN, never 0.
"""

from __future__ import annotations

import json
import os
import uuid
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from swing_trading_assistant import execution_evidence as ee
from swing_trading_assistant import signal_loss as sl

NEW_YORK = ZoneInfo("America/New_York")
AS_OF = datetime(2026, 10, 20, tzinfo=UTC)
FLOOR = ("PAPER_TRADE_PLAN_CANCELED_BEFORE_SUBMISSION", ["SETUP_PRICE_FLOOR_BREACHED"])
MAXIMUM = ("PAPER_TRADE_PLAN_CANCELED_BEFORE_SUBMISSION", ["MAXIMUM_ENTRY_EXCEEDED"])
EXPIRY = ("PAPER_TRADE_PLAN_EXPIRED_UNSUBMITTED", ["ENTRY_WINDOW_EXPIRED"])


def _ts(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _weekdays(start: date, end: date) -> list[date]:
    days, day = [], start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def _next_session(day: date) -> date:
    day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


class Data:
    def __init__(self) -> None:
        self.plans: list[dict[str, Any]] = []
        self.buckets: list[dict[str, Any]] = []
        self.fills: list[dict[str, Any]] = []
        self.skips: list[dict[str, Any]] = []
        self.sessions: list[date] = []
        self.closes: dict[date, datetime] = {}

    def plan(self, symbol: str, signal: date, *, state: str, has_intent: bool = False,
             claimed_at: datetime | None = None, closed_at: datetime | None = None,
             terminal: tuple[str, list[str]] | None = None,
             expires: datetime | None = None) -> str:
        plan_id = f"plan-{symbol}-{signal.isoformat()}"
        self.plans.append({
            "plan_id": plan_id, "symbol": symbol, "strategy_id": "champion",
            "strategy_version": "v3", "signal_session": signal, "exit_policy": "fixed-10-v1",
            "atr14": "2", "published_at": datetime.combine(signal, datetime.min.time(), UTC)
            + timedelta(hours=21),
            "valid_from": datetime.combine(_next_session(signal), datetime.min.time(), UTC)
            + timedelta(hours=13, minutes=45),
            "expires_at": expires or datetime.combine(
                _next_session(_next_session(signal)), datetime.min.time(), UTC)
            + timedelta(hours=19, minutes=45),
            "state": state, "entry_trigger": "100", "maximum_entry": "101",
            "initial_stop": "95", "quantity": 10, "has_entry_intent": has_intent,
            "closed_at": closed_at, "claimed_at": claimed_at,
            "terminal_action": None if terminal is None else terminal[0],
            "terminal_reason_codes": None if terminal is None else terminal[1],
            "terminal_at": None,
        })
        return plan_id

    def bucket(self, plan_id: str, started: datetime, *, outcomes: dict[str, int],
               reasons: dict[str, int] | None = None, first: datetime | None = None,
               last: datetime | None = None) -> None:
        self.buckets.append({
            "plan_id": plan_id, "market_session": started.astimezone(NEW_YORK).date(),
            "bucket_started_at": started, "bucket_ended_at": started + timedelta(minutes=5),
            "valid_quote_count": sum(outcomes.values()), "maximum_ask": "100.1",
            "outcome_counts": outcomes, "reason_counts": reasons or {},
            "first_cycle_received_at": first or started + timedelta(seconds=5),
            "last_cycle_received_at": last or started + timedelta(minutes=4, seconds=35),
            "observation_count": sum(outcomes.values()),
        })

    def fill(self, plan_id: str, purpose: str, price: str, at: datetime) -> None:
        self.fills.append({"plan_id": plan_id, "purpose": purpose, "quantity": "10",
                           "price": price, "executed_at": at, "exit_reference_price": price})

    def symbol_of(self, plan_id: str) -> str:
        return next(plan["symbol"] for plan in self.plans if plan["plan_id"] == plan_id)


class FakeRunner:
    """Answers the W-15 and W-17 SELECTs with their scope filters applied."""

    def __init__(self, data: Data) -> None:
        self.data = data
        self.calls: list[str] = []

    def __call__(self, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        assert sql.lstrip().upper().startswith("SELECT")
        if sql is ee.TRADED_PLAN_BARS_SQL:
            self.calls.append("bars")
            return []
        if sql in (ee.PLANS_SQL, ee.BUCKETS_SQL, ee.FILLS_SQL, ee.COMMAND_KINDS_SQL):
            scoped = [
                plan for plan in self.data.plans
                if params["start_date"] <= plan["published_at"].astimezone(NEW_YORK).date()
                <= params["end_date"] and plan["published_at"] <= params["as_of"]
            ]
            ids = {plan["plan_id"] for plan in scoped}
            if sql is ee.PLANS_SQL:
                return [dict(plan) for plan in scoped]
            if sql is ee.BUCKETS_SQL:
                return [dict(b) for b in self.data.buckets if b["plan_id"] in ids]
            if sql is ee.FILLS_SQL:
                return [dict(f) for f in self.data.fills if f["plan_id"] in ids]
            return []
        first, last = params["first_session"], params["last_session"]
        if sql is sl.MARKET_SESSIONS_SQL:
            return [{"session_date": day, "close_at": self.data.closes.get(day)}
                    for day in self.data.sessions if first <= day <= last]
        if sql is sl.SKIP_CYCLES_SQL:
            return [dict(row) for row in self.data.skips if first <= row["market_date"] <= last]
        if sql is sl.ELIGIBLE_BUCKETS_SQL:
            return [
                {"symbol": self.data.symbol_of(b["plan_id"]), **b}
                for b in self.data.buckets
                if first <= b["market_session"] <= last
                and b["outcome_counts"].get("ELIGIBLE", 0) > 0
            ]
        raise AssertionError(f"unexpected SQL: {sql[:60]}")


SESSIONS = _weekdays(date(2026, 10, 5), date(2026, 10, 16))
KINDS = ("never", "floor", "cancel_other", "blocked", "blocked_generic", "expired",
         "filled_open", "filled_closed", "unreconciled")


def _add(data: Data, symbol: str, signal: date, kind: str) -> None:
    day = _next_session(signal)
    at = datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=15)
    if kind == "never":
        plan = data.plan(symbol, signal, state="EXPIRED", terminal=EXPIRY)
        data.bucket(plan, at, outcomes={"WAIT": 10},
                    reasons={"ENTRY_TRIGGER_NOT_REACHED": 9, "STALE_OR_FUTURE_OBSERVATION": 1})
    elif kind == "floor":
        plan = data.plan(symbol, signal, state="CANCELED", terminal=FLOOR)
        data.bucket(plan, at, outcomes={"WAIT": 4, "CANCEL": 1},
                    reasons={"ENTRY_TRIGGER_NOT_REACHED": 4, "SETUP_PRICE_FLOOR_BREACHED": 1})
    elif kind == "cancel_other":
        plan = data.plan(symbol, signal, state="CANCELED", terminal=MAXIMUM)
        data.bucket(plan, at, outcomes={"ELIGIBLE": 1, "CANCEL": 1},
                    reasons={"MAXIMUM_ENTRY_EXCEEDED": 1})
    elif kind in {"blocked", "blocked_generic"}:
        plan = data.plan(symbol, signal, state="EXPIRED", terminal=EXPIRY)
        reasons = {"PLAN_CONTEXT_GATES_BLOCKED": 3}
        if kind == "blocked":
            reasons["PORTFOLIO_BUCKET_CONCENTRATION_LIMIT"] = 3
        data.bucket(plan, at, outcomes={"BLOCKED": 3}, reasons=reasons)
    elif kind == "expired":
        plan = data.plan(symbol, signal, state="EXPIRED", terminal=EXPIRY)
        data.bucket(plan, at, outcomes={"ELIGIBLE": 2, "WAIT": 1},
                    reasons={"ENTRY_TRIGGER_NOT_REACHED": 1})
    elif kind in {"filled_open", "filled_closed"}:
        claimed = at + timedelta(minutes=3)
        closed = at + timedelta(days=3) if kind == "filled_closed" else None
        plan = data.plan(symbol, signal, state="CLOSED" if closed else "ACTIVE",
                         has_intent=True, claimed_at=claimed, closed_at=closed)
        data.bucket(plan, at, outcomes={"ELIGIBLE": 1, "WAIT": 9},
                    reasons={"ENTRY_TRIGGER_NOT_REACHED": 9})
        data.fill(plan, "ENTRY", "100.1", claimed + timedelta(seconds=5))
        if closed is not None:
            data.fill(plan, "EXIT_SUBMIT_MARKET_SELL", "101", closed)
    elif kind == "unreconciled":
        data.plan(symbol, signal, state="EXPIRED", terminal=EXPIRY)  # no buckets
    else:
        raise AssertionError(kind)


def _ten_sessions() -> Data:
    data = Data()
    data.sessions = list(SESSIONS)
    for index, signal in enumerate(SESSIONS):
        for offset in range(index % 4 + 2):  # 2..5 plans per session
            kind = KINDS[(index + offset) % len(KINDS)]
            _add(data, f"S{index}{offset}", signal, kind)
    # The last session's plans are still inside their window at AS_OF.
    data.plan("OPEN1", SESSIONS[-1], state="PUBLISHED_NO_SUBMISSION",
              expires=_ts("2026-10-21T19:45:00"))
    return data


def _rollup(data: Data, first: date = SESSIONS[0], last: date = SESSIONS[-1],
            **kwargs: Any) -> dict[date, sl.SessionLoss]:
    runner = FakeRunner(data)
    losses = sl.collect_signal_loss(runner, first_session=first, last_session=last,
                                    as_of=AS_OF, **kwargs)
    assert "bars" not in runner.calls  # classification only: no daily bar is read
    return {loss.signal_session: loss for loss in losses}


def test_rollup_totals_reconcile_with_the_w15_ledger_over_ten_sessions() -> None:
    data = _ten_sessions()
    rollup = _rollup(data)
    assert sorted(rollup) == SESSIONS
    ledger = ee.collect_execution_evidence(
        FakeRunner(data), start_date=SESSIONS[0], end_date=SESSIONS[-1], as_of=AS_OF)
    totals: Counter[str] = Counter()
    for loss in rollup.values():
        totals.update(loss.category_totals())
        record = sl.session_record(loss)
        assert record["plans_published"] == sum(record[name] for name in sl.COUNT_COLUMNS)
        assert record["cancelled_setup_floor"] + record["cancelled_other"] == (
            loss.category_totals()[ee.CANCELLED_BEFORE_SUBMISSION])
    for category, count in ledger.category_counts.items():
        assert totals[category] == count, category
    assert totals[ee.OPEN_WINDOW] == len(ledger.open_window_excluded) == 1
    assert sum(loss.plans_published for loss in rollup.values()) == (
        len(ledger.plans) + len(ledger.open_window_excluded))
    # Every category is exercised, so the reconciliation is not vacuous.
    assert all(ledger.category_counts[name] > 0 for name in ee.TERMINAL_CATEGORIES)
    assert ledger.category_counts[ee.UNRECONCILED] > 0
    blocked = Counter()
    for loss in rollup.values():
        blocked.update(loss.claim_block_reasons)
    assert set(blocked) == {"PORTFOLIO_BUCKET_CONCENTRATION_LIMIT", "PLAN_CONTEXT_GATES_BLOCKED"}
    assert sum(blocked.values()) == ledger.category_counts[ee.CLAIM_BLOCKED]
    other = Counter()
    for loss in rollup.values():
        other.update(loss.cancel_other_reasons)
    assert dict(other) == {"MAXIMUM_ENTRY_EXCEEDED": sum(
        loss.counts["cancelled_other"] for loss in rollup.values())}


def test_single_session_and_session_without_plans() -> None:
    data = _ten_sessions()
    one = _rollup(data, SESSIONS[3], SESSIONS[3], ensure_sessions=(SESSIONS[3],))
    assert list(one) == [SESSIONS[3]]
    full = _rollup(data)
    assert sl.session_record(one[SESSIONS[3]]) == sl.session_record(full[SESSIONS[3]])
    data.sessions.append(date(2026, 10, 19))
    empty = _rollup(data, date(2026, 10, 19), date(2026, 10, 19))[date(2026, 10, 19)]
    assert empty.plans_published == 0
    assert empty.plan_check_stale_skips == 0  # no plan: zero checks, not UNKNOWN
    assert empty.cycle_skips is None  # nothing recorded for the date: UNKNOWN


def _latency() -> Data:
    data = Data()
    data.sessions = [date(2026, 10, 2), date(2026, 10, 12)]
    txn = data.plan("TXN", date(2026, 10, 12), state="EXPIRED", terminal=(
        "PAPER_TRADE_PLAN_EXPIRED_UNSUBMITTED", ["MAXIMUM_ENTRY_EXCEEDED"]))
    data.bucket(txn, _ts("2026-10-13T17:40:00"), outcomes={"WAIT": 10},
                reasons={"ENTRY_TRIGGER_NOT_REACHED": 10})
    start = _ts("2026-10-13T17:45:00")
    for step in range(14):  # 17:45 .. 18:50 buckets, all fresh ELIGIBLE
        stale = 2 if step == 1 else 0
        data.bucket(txn, start + timedelta(minutes=5 * step),
                    outcomes={"ELIGIBLE": 10 - stale, "WAIT": stale},
                    reasons={"STALE_OR_FUTURE_OBSERVATION": stale} if stale else {})
    abbv = data.plan("ABBV", date(2026, 10, 2), state="ACTIVE", has_intent=True,
                     claimed_at=_ts("2026-10-05T18:56:10"),
                     expires=_ts("2026-10-06T19:45:00"))
    data.bucket(abbv, _ts("2026-10-05T16:45:00"), outcomes={"WAIT": 10},
                reasons={"ENTRY_TRIGGER_NOT_REACHED": 10})
    data.bucket(abbv, _ts("2026-10-05T16:50:00"), outcomes={"ELIGIBLE": 10})
    data.bucket(abbv, _ts("2026-10-05T18:55:00"), outcomes={"ELIGIBLE": 3, "WAIT": 7},
                reasons={"ENTRY_TRIGGER_NOT_REACHED": 7})
    data.fill(abbv, "ENTRY", "264.36", _ts("2026-10-05T18:56:20"))
    return data


def test_txn_and_abbv_latency_leads() -> None:
    rollup = _rollup(_latency(), date(2026, 10, 1), date(2026, 10, 16))
    txn = rollup[date(2026, 10, 12)]
    (plan,) = txn.plans
    assert plan.category == ee.EXPIRED  # W-15: ELIGIBLE_NOT_CLAIMED
    assert plan.terminal_reason == "ELIGIBLE_NOT_CLAIMED"
    assert plan.claimed_at is None and plan.time_to_claim_seconds is None
    assert plan.first_eligible_at == _ts("2026-10-13T17:45:05")
    assert plan.first_eligible_exact is True
    assert plan.last_eligible_at == _ts("2026-10-13T18:54:35")
    assert plan.unclaimed_eligible_seconds == Decimal("4170.000")  # > 1 h, never claimed
    assert plan.stale_checks == plan.stale_checks_while_eligible == 2
    assert txn.counts["expired"] == 1
    abbv = rollup[date(2026, 10, 2)]
    (plan,) = abbv.plans
    assert plan.category == ee.FILLED_OPEN
    assert plan.first_eligible_at == _ts("2026-10-05T16:50:05")
    assert plan.claimed_at == _ts("2026-10-05T18:56:10")
    assert plan.time_to_claim_seconds == Decimal("7565.000")  # about 2 h
    assert abbv.slowest_claim is plan
    record = sl.session_record(abbv)
    assert record["slowest_claim_seconds"] == Decimal("7565.000")
    assert record["plans"][0]["time_to_claim_seconds"] == "7565.000"


def _skips(data: Data) -> None:
    def row(at: str, skips: list[dict[str, str]], *, required: list[str] | None = None,
            marker: bool = False) -> dict[str, Any]:
        started = _ts(at)
        return {"market_date": started.astimezone(NEW_YORK).date(), "cycle_started_at": started,
                "skip_count": len(skips),
                "entry_skip_count": sum(item["kind"] == "ENTRY" for item in skips),
                "exit_skip_count": sum(item["kind"] == "EXIT" for item in skips),
                "skips": json.dumps(skips), "required_exit_symbols": required or [],
                "coverage_marker": marker}

    data.skips += [
        # 10-12: recorded, no skip at all.
        row("2026-10-12T13:30:00", [], marker=True),
        # 10-13: TXN entry skip inside its ELIGIBLE 17:50 bucket; ABBV exit, none due.
        row("2026-10-13T13:30:00", [], marker=True),
        row("2026-10-13T15:00:00", [{"kind": "EXIT", "symbol": "ABBV", "reason": "QUOTE_STALE"}]),
        row("2026-10-13T17:51:00", [{"kind": "ENTRY", "symbol": "TXN", "reason": "QUOTE_STALE"}]),
        # 10-05: exit skips while the held position needed no exit.
        row("2026-10-05T14:00:00", [{"kind": "EXIT", "symbol": "ABBV", "reason": "QUOTE_STALE"},
                                    {"kind": "EXIT", "symbol": "ADI",
                                     "reason": "BROKER_SNAPSHOT_STALE"}], marker=True),
    ]


def test_quote_skips_with_and_without_an_eligible_plan_affected() -> None:
    data = _latency()
    data.sessions = [date(2026, 10, 2), date(2026, 10, 5), date(2026, 10, 12),
                     date(2026, 10, 13)]
    _skips(data)
    rollup = _rollup(data, date(2026, 10, 1), date(2026, 10, 16))
    assert rollup[date(2026, 10, 2)].cycle_skips is None  # not recorded: UNKNOWN
    assert rollup[date(2026, 10, 12)].cycle_skips == sl.CycleSkips(0, 0, 0, 0, 0, ())
    clean = rollup[date(2026, 10, 5)].cycle_skips
    assert clean == sl.CycleSkips(1, 0, 2, 0, 0, ())  # exit skips, no exit was due
    hit = rollup[date(2026, 10, 13)].cycle_skips
    assert hit is not None
    assert (hit.cycles, hit.entry_skips, hit.exit_skips) == (2, 1, 1)
    assert hit.entry_skips_on_eligible_plan == 1
    assert hit.exit_skips_with_required_exit == 0
    assert hit.affected == ("ENTRY TXN 17:51Z (plan eligible)",)
    # Plan-check level: ABBV's stale checks were never inside an ELIGIBLE bucket.
    abbv = rollup[date(2026, 10, 2)]
    assert abbv.plan_check_stale_skips == 0 and abbv.plan_check_stale_while_eligible == 0
    txn = rollup[date(2026, 10, 12)]
    assert txn.plan_check_stale_skips == 2 and txn.plan_check_stale_while_eligible == 2
    # An exit skip while an exit was required is affected too.
    data.skips.append({**data.skips[2], "cycle_started_at": _ts("2026-10-13T16:00:00"),
                       "required_exit_symbols": ["ABBV"]})
    again = _rollup(data, date(2026, 10, 13), date(2026, 10, 13))[date(2026, 10, 13)]
    assert again.cycle_skips is not None
    assert again.cycle_skips.exit_skips_with_required_exit == 1


MAIL_BLOCK = (
    "SIGNAL LOSS (Paper telemetry; measures only, changes no gate)\n"
    "Signals 2026-10-13: 0 published; 0 never triggered; 0 cancelled at setup floor; "
    "0 claim-blocked; 0 expired; 0 filled; slowest claim none; quote skips 0 plan checks, "
    "2 cycles (entry 1, exit 1), affected: ENTRY TXN 17:51Z (plan eligible).\n"
    "Signals 2026-10-12: 1 published 21:00Z; 0 never triggered; 0 cancelled at setup floor; "
    "0 claim-blocked; 1 expired (eligible, never claimed, for 70 min: TXN); 0 filled; "
    "slowest claim none; quote skips 2 plan checks, 0 cycles (entry 0, exit 0), "
    "affected: TXN 2 plan checks while eligible.\n"
    "Signals 2026-10-05: 0 published; 0 never triggered; 0 cancelled at setup floor; "
    "0 claim-blocked; 0 expired; 0 filled; slowest claim none; quote skips 0 plan checks, "
    "1 cycles (entry 0, exit 2), no eligible plan affected.\n"
    "Cycle skips are for the market session of the same date; plan checks are this "
    "session's plans in their activation sessions."
)


def _mail_records() -> list[dict[str, Any]]:
    data = _latency()
    data.sessions = [date(2026, 10, 2), date(2026, 10, 5), date(2026, 10, 12),
                     date(2026, 10, 13)]
    _skips(data)
    rollup = _rollup(data, date(2026, 10, 1), date(2026, 10, 16))
    return [sl.session_record(rollup[day]) for day in sorted(rollup, reverse=True)]


def test_daily_mail_block_text() -> None:
    records = _mail_records()
    assert sl.render_mail_block(records) == MAIL_BLOCK
    abbv = sl.render_session_line(records[-1])
    assert abbv == (
        "Signals 2026-10-02: 1 published 21:00Z; 0 never triggered; 0 cancelled at setup floor; "
        "0 claim-blocked; 0 expired; 1 filled; slowest claim 126 min (ABBV); quote skips "
        "0 plan checks, UNKNOWN cycles, no eligible plan affected."
    )
    assert sl.render_mail_block(()) == (
        "SIGNAL LOSS (Paper telemetry; measures only, changes no gate)\n"
        "UNKNOWN: no signal-loss rollup is stored yet."
    )


def test_mail_line_for_blocked_and_other_cancels_names_the_reasons() -> None:
    rollup = _rollup(_ten_sessions())
    lines = [sl.render_session_line(sl.session_record(loss)) for loss in rollup.values()]
    assert any("claim-blocked (PLAN_CONTEXT_GATES_BLOCKED 1" in line
               or "claim-blocked (PORTFOLIO_BUCKET_CONCENTRATION_LIMIT 1" in line
               for line in lines)
    assert any("(+1 other (MAXIMUM_ENTRY_EXCEEDED 1))" in line for line in lines)
    assert any("1 unreconciled" in line for line in lines)
    assert any("1 still open" in line for line in lines)


class _MailSession:
    def __init__(self, rows: list[dict[str, Any]] | Exception) -> None:
        self.rows = rows
        self.nested = 0

    def begin_nested(self) -> Any:
        from contextlib import nullcontext

        self.nested += 1
        return nullcontext()

    def execute(self, statement: object, params: Mapping[str, Any]) -> Any:
        assert "FROM signal_loss_sessions" in str(statement)
        assert params == {"signal_session": "2026-10-13", "limit": sl.MAIL_SESSIONS}
        if isinstance(self.rows, Exception):
            raise self.rows
        rows = self.rows

        class _Result:
            def mappings(self) -> list[dict[str, Any]]:
                return rows

        return _Result()


def test_notifier_hook_appends_the_block_and_never_fails_the_mail() -> None:
    db_rows = []
    for record in _mail_records()[:3]:  # the DB returns JSON columns as Python objects
        db_rows.append(json.loads(json.dumps(record, default=str)))
    session = _MailSession(db_rows)
    body = sl.append_daily_mail_block(session, "BRIEF", signal_session=date(2026, 10, 13))
    assert body == "BRIEF\n\n" + MAIL_BLOCK
    assert session.nested == 1  # read inside a savepoint
    failed = sl.append_daily_mail_block(
        _MailSession(RuntimeError("relation does not exist")), "BRIEF",
        signal_session="2026-10-13")
    assert failed.startswith("BRIEF\n\nSIGNAL LOSS")
    assert "UNKNOWN: the signal-loss rollup could not be read." in failed


def test_content_hash_ignores_timestamps_and_insert_params_are_bounded() -> None:
    loss = _rollup(_latency(), date(2026, 10, 1), date(2026, 10, 16))[date(2026, 10, 2)]
    later = sl.SessionLoss(**{**{f: getattr(loss, f) for f in loss.__slots__},
                              "as_of": AS_OF + timedelta(hours=1)})
    assert sl.content_hash(sl.session_record(loss)) == sl.content_hash(sl.session_record(later))
    params = sl.insert_params(loss, computed_at=AS_OF)
    assert json.loads(params["plans"])[0]["symbol"] == "ABBV"
    assert params["plans_published"] == 1 and params["filled_open"] == 1
    with pytest.raises(ValueError, match="after computed_at"):
        sl.insert_params(loss, computed_at=AS_OF - timedelta(seconds=1))


class _FakeTxn:
    def __init__(self, store: list[dict[str, Any]]) -> None:
        self.store = store

    def execute(self, statement: object, params: Mapping[str, Any] | None = None) -> Any:
        sql = str(statement)
        store = self.store

        class _Scalar:
            def __init__(self, value: object) -> None:
                self.value = value

            def scalar_one_or_none(self) -> object:
                return self.value

        if "SELECT content_hash" in sql:
            latest = [row for row in store if row["signal_session"] == params["signal_session"]]
            return _Scalar(latest[-1]["content_hash"] if latest else None)
        if "INSERT INTO signal_loss_sessions" in sql:
            store.append(dict(params or {}))
        if "INSERT INTO paper_quote_skip_cycles" in sql:
            store.append(dict(params or {}))
        return _Scalar(None)


def test_persist_appends_only_changed_content() -> None:
    losses = tuple(_rollup(_latency(), date(2026, 10, 1), date(2026, 10, 16)).values())
    store: list[dict[str, Any]] = []
    session = _FakeTxn(store)
    assert sl.persist_sessions(session, losses, computed_at=AS_OF) == len(losses)  # type: ignore[arg-type]
    assert sl.persist_sessions(session, losses, computed_at=AS_OF) == 0  # type: ignore[arg-type]
    assert len(store) == len(losses)


def test_quote_skip_recorder_writes_skips_and_one_coverage_marker_per_day() -> None:
    from contextlib import contextmanager

    store: list[dict[str, Any]] = []

    class _Factory:
        @contextmanager
        def begin(self) -> Any:
            yield _FakeTxn(store)

    recorder = sl.PostgresQuoteSkipRecorder(_Factory(), clock=lambda: _ts("2026-10-13T17:51:02"))  # type: ignore[arg-type]
    started = _ts("2026-10-13T17:51:00")
    assert recorder.record(cycle_id="c1", cycle_started_at=started, report_status="IDLE",
                           skips=(), required_exit_symbols=()) is True  # coverage marker
    assert recorder.record(cycle_id="c2", cycle_started_at=started, report_status="IDLE",
                           skips=(), required_exit_symbols=()) is False
    assert recorder.record(
        cycle_id="c3", cycle_started_at=started, report_status="BLOCKED",
        skips=({"kind": "ENTRY", "symbol": "TXN", "reason": "QUOTE_STALE"},
               {"kind": "SHORT", "symbol": "X", "reason": "QUOTE_STALE"}),
        required_exit_symbols=("ADI",)) is True
    marker, skip = store
    assert marker["coverage_marker"] is True and marker["skip_count"] == 0
    assert marker["market_date"] == date(2026, 10, 13)
    assert skip["coverage_marker"] is False
    assert (skip["skip_count"], skip["entry_skip_count"], skip["exit_skip_count"]) == (1, 1, 0)
    assert json.loads(skip["skips"]) == [
        {"kind": "ENTRY", "reason": "QUOTE_STALE", "symbol": "TXN"}]
    assert json.loads(skip["required_exit_symbols"]) == ["ADI"]
    assert skip["recorded_at"] == _ts("2026-10-13T17:51:02")


def test_worker_loop_records_the_cycle_skips_and_ignores_recorder_failures() -> None:
    from swing_trading_assistant import stale_data
    from swing_trading_assistant.worker import WorkerCycleReport, _record_quote_skips

    report = WorkerCycleReport(
        mode="PAPER", status="IDLE", reason_codes=(), recovered_intents=0,
        claimed_new_intent=False, submission_attempted=False, review_states=(),
        stale_data={"cycle_skips": [{"kind": "EXIT", "symbol": "ABBV",
                                     "reason": "QUOTE_STALE"}]},
    )
    calls: list[dict[str, Any]] = []

    class _Recorder:
        def record(self, **values: Any) -> bool:
            calls.append(values)
            return True

    _record_quote_skips(_Recorder(), report, _ts("2026-10-19T15:00:00"), "cycle-1")
    assert calls == [{
        "cycle_id": "cycle-1", "cycle_started_at": _ts("2026-10-19T15:00:00"),
        "report_status": "IDLE",
        "skips": ({"kind": "EXIT", "symbol": "ABBV", "reason": "QUOTE_STALE"},),
        "required_exit_symbols": (),
    }]

    class _Broken:
        def record(self, **values: Any) -> bool:
            raise RuntimeError("database down")

    _record_quote_skips(_Broken(), report, _ts("2026-10-19T15:00:00"), "cycle-2")  # no raise
    _record_quote_skips(None, report, _ts("2026-10-19T15:00:00"), "cycle-3")
    assert stale_data.SKIPPED_STALE_DATA == "SKIPPED_STALE_DATA"


def test_flag_defaults_on_and_turns_both_writers_off() -> None:
    from swing_trading_assistant.config import Settings
    from swing_trading_assistant.worker import _quote_skip_recorder

    assert Settings.from_env({}).signal_loss_rollup_enabled is True
    off = Settings.from_env({"SIGNAL_LOSS_ROLLUP_ENABLED": "false"})
    assert off.signal_loss_rollup_enabled is False
    assert _quote_skip_recorder(off) is None


def test_script_dry_run_prints_rows_without_writing(monkeypatch, capsys) -> None:
    from scripts import signal_loss_rollup as script

    data = _latency()
    monkeypatch.setattr(script, "psql_runner", lambda _command: FakeRunner(data))
    assert script.main(["--since", "2026-10-01", "--as-of", "2026-10-20T00:00:00Z",
                        "--dry-run", "--psql-command", "unused"]) == 0
    captured = capsys.readouterr()
    document = json.loads(captured.out)
    assert document["rows_written"] == 0 and document["dry_run"] is True
    sessions = {record["signal_session"]: record for record in document["records"]}
    assert sessions["2026-10-02"]["slowest_claim_seconds"] == "7565.000"
    assert "slowest claim 126 min (ABBV)" in captured.err
    with pytest.raises(SystemExit):
        script.main(["--session", "2026-10-12", "--psql-command", "unused"])


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires the migrated PostgreSQL integration service",
)
def test_rollup_and_skip_record_round_trip_in_postgres() -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.orm import sessionmaker

    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    session_date = date(2031, 3, 3)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
                with factory() as session:
                    losses = sl.collect_signal_loss(
                        sl.session_runner(session), first_session=session_date,
                        last_session=session_date, as_of=datetime(2031, 3, 4, tzinfo=UTC),
                        ensure_sessions=(session_date,))
                    assert [loss.plans_published for loss in losses] == [0]
                    computed = datetime(2031, 3, 4, 1, tzinfo=UTC)
                    assert sl.persist_sessions(session, losses, computed_at=computed) == 1
                    assert sl.persist_sessions(session, losses, computed_at=computed) == 0
                    body = sl.append_daily_mail_block(session, "BRIEF",
                                                      signal_session=session_date)
                    assert "Signals 2031-03-03: 0 published;" in body
                    assert "UNKNOWN cycles" in body
                    recorder = sl.PostgresQuoteSkipRecorder(
                        factory, clock=lambda: datetime(2031, 3, 3, 15, 0, 1, tzinfo=UTC))
                    assert recorder.record(
                        cycle_id=str(uuid.uuid4()),
                        cycle_started_at=datetime(2031, 3, 3, 15, tzinfo=UTC),
                        report_status="IDLE",
                        skips=({"kind": "EXIT", "symbol": "ABBV", "reason": "QUOTE_STALE"},),
                        required_exit_symbols=()) is True
                    later = sl.collect_signal_loss(
                        sl.session_runner(session), first_session=session_date,
                        last_session=session_date, as_of=datetime(2031, 3, 4, tzinfo=UTC),
                        ensure_sessions=(session_date,))
                    assert later[0].cycle_skips == sl.CycleSkips(1, 0, 1, 0, 0, ())
                    assert sl.persist_sessions(session, later, computed_at=computed) == 1
                    session.commit()  # releases the savepoint; the outer test txn rolls back
                for statement in (
                    "UPDATE signal_loss_sessions SET plans_published = 1",
                    "DELETE FROM paper_quote_skip_cycles",
                    "TRUNCATE signal_loss_sessions",
                ):
                    nested = connection.begin_nested()
                    with pytest.raises(DBAPIError):
                        connection.execute(text(statement))
                    nested.rollback()
                nested = connection.begin_nested()
                with pytest.raises(DBAPIError):  # counts must reconcile with the plans array
                    connection.execute(text(sl.INSERT_SESSION_SQL), {
                        **sl.insert_params(later[0], computed_at=computed),
                        "never_triggered": 1,
                    })
                nested.rollback()
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def test_skip_recorder_engine_bounds_connecting_but_main_factory_is_unchanged(
    monkeypatch,
) -> None:
    from swing_trading_assistant import database
    from swing_trading_assistant.config import Settings
    from swing_trading_assistant.worker import (
        QUOTE_SKIP_CONNECT_TIMEOUT_SECONDS,
        _quote_skip_recorder,
    )

    engines: list[dict[str, Any]] = []
    monkeypatch.setattr(database, "create_engine",
                        lambda url, **kwargs: engines.append(kwargs) or object())
    settings = Settings.from_env({})
    assert isinstance(_quote_skip_recorder(settings), sl.PostgresQuoteSkipRecorder)
    database.build_session_factory(settings)
    assert QUOTE_SKIP_CONNECT_TIMEOUT_SECONDS == 2
    assert engines == [
        {"pool_pre_ping": True, "connect_args": {"connect_timeout": 2}},
        {"pool_pre_ping": True},
    ]


def test_w19_held_symbol_block_and_publication_time_in_the_rollup() -> None:
    """10-27 LLY shape: held symbol, BLOCKED for the whole window, 0 eligible checks."""
    data = Data()
    signal = date(2026, 10, 27)
    data.sessions = [signal]
    data.closes = {signal: _ts("2026-10-27T20:00:00")}
    plan = data.plan("LLY", signal, state="EXPIRED", terminal=EXPIRY)
    for day in (_ts("2026-10-28T14:00:00"), _ts("2026-10-29T14:00:00")):
        # What the Paper worker now records per held-symbol check (W-19).
        data.bucket(plan, day, outcomes={"BLOCKED": 60},
                    reasons={"PLAN_CONTEXT_GATES_BLOCKED": 60, "SAME_SYMBOL_ACTIVE_PLAN": 60})
    later = datetime(2026, 11, 2, tzinfo=UTC)

    def rollup() -> sl.SessionLoss:
        (loss,) = sl.collect_signal_loss(FakeRunner(data), first_session=signal,
                                         last_session=signal, as_of=later)
        return loss

    loss = rollup()
    (row,) = loss.plans
    assert row.category == ee.CLAIM_BLOCKED and row.eligible_checks == 0
    assert loss.claim_block_reasons == {"SAME_SYMBOL_ACTIVE_PLAN": 1}
    assert row.published_at == _ts("2026-10-27T21:00:00")
    assert row.published_after_close_seconds == Decimal("3600.000")
    record = sl.session_record(loss)
    assert record["schema_version"] == "signal-loss-v2"
    assert record["plans"][0]["published_at"] == "2026-10-27T21:00:00+00:00"
    assert record["plans"][0]["published_after_close_seconds"] == "3600.000"
    params = sl.insert_params(loss, computed_at=later)
    assert len(json.loads(params["plans"])) == params["plans_published"] == 1  # constraint
    assert sl.render_session_line(record).startswith(
        "Signals 2026-10-27: 1 published 21:00Z (close + 60 min); 0 never triggered; "
        "0 cancelled at setup floor; 1 claim-blocked (SAME_SYMBOL_ACTIVE_PLAN 1);")
    # A row stored before W-19 (no published_at) renders exactly as before.
    old = {**record, "plans": [{key: value for key, value in record["plans"][0].items()
                                if not key.startswith("published")}]}
    assert sl.render_session_line(old).startswith("Signals 2026-10-27: 1 published; ")
    # Without the specific code the rollup still falls back to the generic one.
    data.buckets = [{**bucket, "reason_counts": {"PLAN_CONTEXT_GATES_BLOCKED": 60}}
                    for bucket in data.buckets]
    assert rollup().claim_block_reasons == {"PLAN_CONTEXT_GATES_BLOCKED": 1}
