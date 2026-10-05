"""W-15 / P-04 Paper execution-evidence ledger on a hand-computed seeded fixture.

Fixture (published 2026-09-28 to 2026-10-02, as of 2026-10-20 00:00Z):

- AAA FILLED_CLOSED: trigger 100, max 101, stop 95, ATR 2, fixed-10-v1.
  Replay: day-1 open 99.5 < trigger, high 100.8 -> entry 100 x 1.001 = 100.1000,
  risk 5.1, target 107.75 never hit, day-10 close 102 -> exit 102 x 0.999 = 101.898,
  R = 1.798 / 5.1 = 0.352549. Actual: 10 @ 100.20 in, 10 @ 101.80 out (market sell,
  decision bid 101.85), R = 16 / 52 = 0.307692. Replay minus actual = +0.0449 R,
  entry (100.1 - 100.2) / 100.1 = -9.99 bp, exit (101.898 - 101.80) / 101.898 = +9.62 bp.
  Claim bucket: one valid quote, ask 100.15 -> entry slippage 0.05 / 100.15 = 4.99 bp,
  vs trigger 20.00 bp; exit slippage 0.05 / 101.85 = 4.91 bp.
- BBB FILLED_CLOSED: trigger 50, max 51, stop 48, ATR 1. Replay: open 50.2 >= trigger
  -> 50.2502, risk 2.2502; day 2 low 47.5 <= 48, open 49 -> exit 48 x 0.999 = 47.952,
  R = -2.2982 / 2.2502 = -1.021331. Actual: 20 @ 50.30 in, 20 @ 47.90 out (protective
  stop 48), R = -48 / 46 = -1.043478. Replay minus actual = +0.0221 R. Claim bucket max
  ask 50.25 over three quotes (not exact) -> 9.95 bp; vs trigger 60.00 bp; exit
  0.10 / 48 = 20.83 bp; entry -9.91 bp, exit +10.84 bp versus replay.
- CCC FILLED_OPEN: 5 @ 30.10, claim ask 30.05 (exact) -> 16.64 bp; vs trigger 33.33 bp;
  bars end before the 10-session horizon -> replay PENDING; realized R UNKNOWN.
- DDD CANCELLED (MAXIMUM_ENTRY_EXCEEDED, ELIGIBLE twice) -> missed: maximum entry.
- EEE CLAIM_BLOCKED (bucket concentration, ELIGIBLE once) -> missed: claim blocked.
- FFF NEVER_TRIGGERED (two stale-quote skips, never ELIGIBLE) -> not missed.
- GGG CLAIM_BLOCKED (slot limit, ELIGIBLE once) -> missed: capacity.
- HHH EXPIRED (ELIGIBLE twice, never claimed, one stale-quote skip) -> missed: stale quote.
- III still inside its validity window -> excluded, not in the ledger.

Aggregates: matched 2; replay minus actual R mean = median = 0.0335; entry adverse
slippage {4.99, 9.95, 16.64}: median 9.95, mean 10.53, nearest-rank p95 16.64; exit
adverse {4.91, 20.83}: p95 20.83; sessions covered 3 (09-29, 09-30, 10-01).
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from swing_trading_assistant import execution_evidence as ee

AS_OF = datetime(2026, 10, 20, tzinfo=UTC)
START, END = date(2026, 9, 28), date(2026, 10, 2)


def _sessions(start: date, end: date) -> list[date]:
    days, day = [], start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def _bar(day: date, o: str, h: str, low: str, c: str) -> dict[str, Any]:
    return {"session_date": day, "open": o, "high": h, "low": low, "close": c, "volume": "1000"}


def _bars() -> dict[str, list[dict[str, Any]]]:
    aaa, bbb, ccc = [], [], []
    for day in _sessions(date(2026, 8, 24), date(2026, 10, 20)):
        if day <= date(2026, 9, 28):
            aaa.append(_bar(day, "99", "99.5", "98.5", "99"))
            bbb.append(_bar(day, "49.5", "49.8", "49.2", "49.5"))
        elif day == date(2026, 9, 29):
            aaa.append(_bar(day, "99.5", "100.8", "99", "100.5"))
            bbb.append(_bar(day, "50.2", "50.6", "50.0", "50.4"))
        elif day < date(2026, 10, 12):
            aaa.append(_bar(day, "100.5", "101.5", "100", "101"))
            bbb.append(_bar(day, "49", "49.2", "47.5", "47.8") if day == date(2026, 9, 30)
                       else _bar(day, "47.8", "48.5", "47.0", "48"))
        else:
            aaa.append(_bar(day, "101", "102.5", "100.5", "102"))
            bbb.append(_bar(day, "47.8", "48.5", "47.0", "48"))
        if day <= date(2026, 10, 5):  # CCC: the replay horizon is not complete yet
            if day < date(2026, 10, 1):
                ccc.append(_bar(day, "29.8", "29.9", "29.6", "29.8"))
            else:
                ccc.append(_bar(day, "29.9", "30.2", "29.8", "30.1"))
    return {"AAA": aaa, "BBB": bbb, "CCC": ccc}


def _ts(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


EXPIRY = ("PAPER_TRADE_PLAN_EXPIRED_UNSUBMITTED", ["ENTRY_WINDOW_EXPIRED"])


def _plan(symbol: str, *, state: str, signal: date, trigger: str = "100", maximum: str = "101",
          stop: str = "95", atr: str | None = "2", quantity: int = 10,
          has_intent: bool = False, closed_at: str | None = None, claimed_at: str | None = None,
          terminal: tuple[str, list[str]] | None = None,
          expires: str = "2026-10-02T19:45:00") -> dict[str, Any]:
    return {
        "plan_id": f"plan-{symbol}", "symbol": symbol, "strategy_id": "champion",
        "strategy_version": "v3", "signal_session": signal, "exit_policy": "fixed-10-v1",
        "atr14": atr, "published_at": datetime.combine(signal, datetime.min.time(), UTC)
        + timedelta(hours=21), "valid_from": _ts("2026-09-29T13:45:00"),
        "expires_at": _ts(expires), "state": state, "entry_trigger": trigger,
        "maximum_entry": maximum, "initial_stop": stop, "quantity": quantity,
        "has_entry_intent": has_intent,
        "closed_at": None if closed_at is None else _ts(closed_at),
        "claimed_at": None if claimed_at is None else _ts(claimed_at),
        "terminal_action": None if terminal is None else terminal[0],
        "terminal_reason_codes": None if terminal is None else terminal[1],
        "terminal_at": None,
    }


def _bucket(symbol: str, session: date, started: str, *, outcomes: dict[str, int],
            reasons: dict[str, int] | None = None, valid: int = 1,
            maximum_ask: str | None = None) -> dict[str, Any]:
    begin = _ts(started)
    return {"plan_id": f"plan-{symbol}", "market_session": session,
            "bucket_started_at": begin, "bucket_ended_at": begin + timedelta(minutes=5),
            "valid_quote_count": valid, "maximum_ask": maximum_ask,
            "outcome_counts": outcomes, "reason_counts": reasons or {}}


def _fill(symbol: str, purpose: str, quantity: str, price: str, at: str,
          reference: str | None = None) -> dict[str, Any]:
    return {"plan_id": f"plan-{symbol}", "purpose": purpose, "quantity": quantity,
            "price": price, "executed_at": _ts(at), "exit_reference_price": reference}


D29, D30, D01 = date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 1)


def _fixture() -> dict[str, list[dict[str, Any]]]:
    plans = [
        _plan("AAA", state="CLOSED", signal=date(2026, 9, 28), has_intent=True,
              closed_at="2026-10-12T19:46:00", claimed_at="2026-09-29T13:52:05"),
        _plan("BBB", state="CLOSED", signal=date(2026, 9, 28), trigger="50", maximum="51",
              stop="48", atr="1", quantity=20, has_intent=True,
              closed_at="2026-09-30T14:11:00", claimed_at="2026-09-29T13:46:20"),
        _plan("CCC", state="ACTIVE", signal=date(2026, 9, 30), trigger="30", maximum="30.5",
              stop="29", atr="0.5", quantity=5, has_intent=True,
              claimed_at="2026-10-01T14:00:10"),
        _plan("DDD", state="CANCELED", signal=date(2026, 9, 28),
              terminal=("PAPER_TRADE_PLAN_CANCELED_BEFORE_SUBMISSION",
                        ["MAXIMUM_ENTRY_EXCEEDED"])),
        _plan("EEE", state="EXPIRED", signal=date(2026, 9, 29), terminal=EXPIRY),
        _plan("FFF", state="EXPIRED", signal=date(2026, 9, 29), terminal=EXPIRY),
        _plan("GGG", state="EXPIRED", signal=date(2026, 9, 30), terminal=EXPIRY),
        _plan("HHH", state="EXPIRED", signal=date(2026, 9, 30), terminal=EXPIRY),
        _plan("III", state="PUBLISHED_NO_SUBMISSION", signal=date(2026, 10, 2),
              expires="2026-10-25T19:45:00"),
    ]
    buckets = [
        _bucket("AAA", D29, "2026-09-29T13:45:00", outcomes={"WAIT": 6}, valid=6,
                reasons={"ENTRY_TRIGGER_NOT_REACHED": 6}, maximum_ask="99.9"),
        _bucket("AAA", D29, "2026-09-29T13:50:00", outcomes={"ELIGIBLE": 1},
                maximum_ask="100.15"),
        _bucket("BBB", D29, "2026-09-29T13:45:00", outcomes={"ELIGIBLE": 1, "WAIT": 2},
                reasons={"ENTRY_TRIGGER_NOT_REACHED": 2}, valid=3, maximum_ask="50.25"),
        _bucket("CCC", D01, "2026-10-01T14:00:00", outcomes={"ELIGIBLE": 1},
                maximum_ask="30.05"),
        _bucket("DDD", D29, "2026-09-29T14:00:00",
                outcomes={"ELIGIBLE": 2, "WAIT": 5, "CANCEL": 1},
                reasons={"ENTRY_TRIGGER_NOT_REACHED": 5, "MAXIMUM_ENTRY_EXCEEDED": 1}, valid=8),
        _bucket("EEE", D30, "2026-09-30T14:00:00",
                outcomes={"ELIGIBLE": 1, "BLOCKED": 3, "WAIT": 2}, valid=6,
                reasons={"PLAN_CONTEXT_GATES_BLOCKED": 3,
                         "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT": 3,
                         "ENTRY_TRIGGER_NOT_REACHED": 2}),
        _bucket("FFF", D30, "2026-09-30T15:00:00", outcomes={"WAIT": 10}, valid=8,
                reasons={"ENTRY_TRIGGER_NOT_REACHED": 8, "STALE_OR_FUTURE_OBSERVATION": 2}),
        _bucket("GGG", D01, "2026-10-01T15:00:00", outcomes={"ELIGIBLE": 1, "BLOCKED": 1},
                reasons={"PLAN_CONTEXT_GATES_BLOCKED": 1, "PORTFOLIO_SLOT_LIMIT": 1}, valid=2),
        _bucket("HHH", D01, "2026-10-01T16:00:00", outcomes={"ELIGIBLE": 2, "WAIT": 3},
                reasons={"STALE_OR_FUTURE_OBSERVATION": 1, "ENTRY_TRIGGER_NOT_REACHED": 2},
                valid=4),
    ]
    fills = [
        _fill("AAA", "ENTRY", "10", "100.20", "2026-09-29T13:52:10"),
        _fill("AAA", "EXIT_SUBMIT_MARKET_SELL", "10", "101.80", "2026-10-12T19:45:30",
              "101.85"),
        _fill("BBB", "ENTRY", "20", "50.30", "2026-09-29T13:46:30"),
        _fill("BBB", "ENSURE_PROTECTIVE_STOP", "20", "47.90", "2026-09-30T14:10:00", "48"),
        _fill("CCC", "ENTRY", "5", "30.10", "2026-10-01T14:00:20"),
    ]
    kinds = [{"plan_id": "plan-AAA", "kind": "TIME_EXIT"}]
    return {"plans": plans, "buckets": buckets, "fills": fills, "kinds": kinds}


class FakeRunner:
    def __init__(self, data: Mapping[str, list[dict[str, Any]]]) -> None:
        self.data = data
        self.bars = _bars()
        self.bar_symbols: list[str] = []

    def __call__(self, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        assert sql.lstrip().upper().startswith("SELECT")
        if sql is ee.TRADED_PLAN_BARS_SQL:
            self.bar_symbols.append(params["symbol"])
            return [row for row in self.bars.get(params["symbol"], [])
                    if params["start_date"] <= row["session_date"] <= params["end_date"]]
        assert params == {"start_date": START, "end_date": END, "as_of": AS_OF}
        key = {ee.PLANS_SQL: "plans", ee.BUCKETS_SQL: "buckets", ee.FILLS_SQL: "fills",
               ee.COMMAND_KINDS_SQL: "kinds"}[sql]
        return [dict(row) for row in self.data[key]]


def _collect(data: Mapping[str, list[dict[str, Any]]] | None = None) -> ee.ExecutionEvidence:
    return ee.collect_execution_evidence(
        FakeRunner(data or _fixture()), start_date=START, end_date=END, as_of=AS_OF)


def _rows(evidence: ee.ExecutionEvidence) -> dict[str, ee.PlanEvidence]:
    return {row.symbol: row for row in evidence.plans}


def _q(value: Decimal | None, quantum: str) -> Decimal | None:
    return None if value is None else value.quantize(Decimal(quantum))


def test_every_fixture_plan_lands_in_exactly_one_terminal_category():
    evidence = _collect()
    rows = _rows(evidence)
    assert {symbol: row.terminal_category for symbol, row in rows.items()} == {
        "AAA": ee.FILLED_CLOSED, "BBB": ee.FILLED_CLOSED, "CCC": ee.FILLED_OPEN,
        "DDD": ee.CANCELLED_BEFORE_SUBMISSION, "EEE": ee.CLAIM_BLOCKED,
        "FFF": ee.NEVER_TRIGGERED, "GGG": ee.CLAIM_BLOCKED, "HHH": ee.EXPIRED,
    }
    assert evidence.open_window_excluded == ("plan-III",)
    assert evidence.reconciliation_passed is True
    assert evidence.reconciled_percent == Decimal(100)
    assert evidence.category_counts[ee.UNRECONCILED] == 0
    assert sum(evidence.category_counts.values()) == len(evidence.plans) == 8
    assert rows["DDD"].terminal_reason == "MAXIMUM_ENTRY_EXCEEDED"
    assert rows["HHH"].terminal_reason == "ELIGIBLE_NOT_CLAIMED"
    assert rows["EEE"].entry_claim == "BLOCKED"
    assert rows["EEE"].claim_block_reason_codes == (
        "PLAN_CONTEXT_GATES_BLOCKED", "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT")
    assert rows["FFF"].entry_claim == "NOT_ATTEMPTED"
    assert rows["FFF"].stale_quote_skips == 2
    assert rows["DDD"].observation_counts == {
        "ELIGIBLE": 2, "WAIT": 5, "CANCEL": 1, "BLOCKED": 0, "ERROR": 0}


def test_replay_versus_actual_discrepancy_on_filled_plans():
    rows = _rows(_collect())
    aaa, bbb = rows["AAA"], rows["BBB"]
    assert aaa.replay_status == "TRADED"
    assert aaa.replay_entry_price == Decimal("100.1")
    assert aaa.replay_exit_price == Decimal("101.898")
    assert _q(aaa.replay_r, "0.000001") == Decimal("0.352549")
    assert aaa.realized_r == Decimal("0.307692307692")
    assert _q(aaa.replay_minus_actual_r, "0.0001") == Decimal("0.0449")
    assert _q(aaa.replay_minus_actual_entry_bp, "0.01") == Decimal("-9.99")
    assert _q(aaa.replay_minus_actual_exit_bp, "0.01") == Decimal("9.62")
    assert aaa.exit_reason == "TIME_EXIT"
    assert aaa.replay_entry_session == date(2026, 9, 29)
    assert aaa.replay_exit_session == date(2026, 10, 12)
    assert bbb.replay_exit_price == Decimal("47.952")
    assert bbb.realized_r == Decimal("-1.043478260870")
    assert _q(bbb.replay_minus_actual_r, "0.0001") == Decimal("0.0221")
    assert _q(bbb.replay_minus_actual_entry_bp, "0.01") == Decimal("-9.91")
    assert _q(bbb.replay_minus_actual_exit_bp, "0.01") == Decimal("10.84")
    assert bbb.exit_reason == "INITIAL_STOP"
    assert rows["CCC"].replay_status == "PENDING"
    assert rows["DDD"].replay_status == "NOT_TRADED_NOT_READ"


def test_slippage_and_aggregates_are_hand_computed():
    evidence = _collect()
    rows = _rows(evidence)
    assert _q(rows["AAA"].entry_slippage_vs_claim_ask_bp, "0.01") == Decimal("4.99")
    assert rows["AAA"].claim_ask_exact is True
    assert rows["BBB"].claim_ask_exact is False
    assert _q(rows["AAA"].entry_slippage_vs_trigger_bp, "0.01") == Decimal("20.00")
    assert _q(rows["CCC"].entry_slippage_vs_trigger_bp, "0.01") == Decimal("33.33")
    assert _q(rows["AAA"].exit_adverse_slippage_bp, "0.01") == Decimal("4.91")
    assert _q(rows["BBB"].exit_adverse_slippage_bp, "0.01") == Decimal("20.83")
    assert evidence.matched_trades == 2
    assert evidence.sessions_covered == 3
    r = evidence.replay_minus_actual_r
    assert (r.count, r.unknown) == (2, 0)
    assert _q(r.mean, "0.0001") == _q(r.median, "0.0001") == Decimal("0.0335")
    entry = evidence.entry_adverse_slippage_bp
    assert entry.count == 3
    assert _q(entry.median, "0.01") == Decimal("9.95")
    assert _q(entry.mean, "0.01") == Decimal("10.53")
    assert _q(entry.p95, "0.01") == Decimal("16.64")
    exit_ = evidence.exit_adverse_slippage_bp
    assert (exit_.count, exit_.unknown) == (2, 0)
    assert _q(exit_.p95, "0.01") == Decimal("20.83")
    assert evidence.missed_opportunities == {
        "capacity": 1, "claim_blocked": 1, "maximum_entry_exceeded": 1,
        "stale_quote": 1, "other": 0}


def test_nearest_rank_percentile():
    values = [Decimal(n) for n in range(1, 21)]  # 1..20: rank ceil(0.95 * 20) = 19
    assert ee.percentile(values, Decimal("0.95")) == Decimal(19)
    assert ee.percentile(values[:3], Decimal("0.95")) == Decimal(3)
    assert ee.percentile([], Decimal("0.95")) is None


def test_unreconciled_plans_fail_the_ledger_with_reasons():
    data = _fixture()
    data["plans"] += [
        _plan("JJJ", state="EXPIRED", signal=date(2026, 9, 29), terminal=EXPIRY),
        _plan("KKK", state="CANCELED", signal=date(2026, 9, 29)),
    ]
    evidence = _collect(data)
    rows = _rows(evidence)
    assert rows["JJJ"].terminal_category == ee.UNRECONCILED
    assert rows["JJJ"].unreconciled_reasons == ("NO_ACTIVATION_OBSERVATIONS",)
    assert rows["KKK"].unreconciled_reasons == ("CANCEL_EVIDENCE_MISSING",)
    assert evidence.reconciliation_passed is False
    assert evidence.reconciled_percent == Decimal(80)
    assert evidence.evidence_status == "INCOMPLETE"
    assert "RECONCILIATION_BELOW_100_PERCENT" in evidence.incomplete_reasons
    report = ee.render_json(evidence)
    assert report["reconciliation"]["unreconciled"] == [
        {"plan_id": "plan-JJJ", "symbol": "JJJ", "reasons": ["NO_ACTIVATION_OBSERVATIONS"]},
        {"plan_id": "plan-KKK", "symbol": "KKK", "reasons": ["CANCEL_EVIDENCE_MISSING"]},
    ]


def test_closed_trade_with_unreconciled_fills_is_unreconciled():
    data = _fixture()
    data["fills"][1] = _fill("AAA", "EXIT_SUBMIT_MARKET_SELL", "9", "101.80",
                             "2026-10-12T19:45:30", "101.85")
    rows = _rows(_collect(data))
    assert rows["AAA"].terminal_category == ee.UNRECONCILED
    assert rows["AAA"].unreconciled_reasons == ("PAPER_PERFORMANCE_QUANTITY_MISMATCH",)


def test_unknown_is_never_counted_as_zero():
    data = _fixture()
    data["fills"][1] = _fill("AAA", "EXIT_SUBMIT_MARKET_SELL", "10", "101.80",
                             "2026-10-12T19:45:30", None)
    data["plans"].append(
        _plan("JJJ", state="EXPIRED", signal=date(2026, 9, 29), terminal=EXPIRY))
    evidence = _collect(data)
    rows = _rows(evidence)
    assert rows["AAA"].exit_adverse_slippage_bp is None
    exit_ = evidence.exit_adverse_slippage_bp
    assert (exit_.count, exit_.unknown) == (1, 1)
    assert _q(exit_.mean, "0.01") == Decimal("20.83")  # not (0 + 20.83) / 2
    assert rows["CCC"].realized_r is None
    assert evidence.replay_minus_actual_r.count == 2  # the open trade is not a 0 R sample
    assert rows["JJJ"].observation_counts is None
    assert rows["JJJ"].stale_quote_skips is None
    report = ee.render_json(evidence)
    plans = {row["symbol"]: row for row in report["plans"]}
    assert plans["JJJ"]["observation_counts"] == "UNKNOWN"
    assert plans["JJJ"]["stale_quote_skips"] == "UNKNOWN"
    assert plans["CCC"]["realized_r"] == "UNKNOWN"
    assert plans["CCC"]["replay_r"] == "UNKNOWN"
    assert plans["AAA"]["exit_adverse_slippage_bp"] == "UNKNOWN"
    for row in report["plans"]:
        assert row["manual_response"] == "UNKNOWN"
        assert row["manual_delay_seconds"] == "UNKNOWN"
    assert report["manual_evidence"]["manual_response"] == "UNKNOWN"


def test_incomplete_below_minimums_and_measured_when_met(monkeypatch):
    evidence = _collect()
    assert evidence.evidence_status == "INCOMPLETE"
    assert evidence.incomplete_reasons == (
        "SESSIONS_BELOW_MINIMUM", "MATCHED_TRADES_BELOW_MINIMUM")
    assert ee.MINIMUM_SESSIONS == 60 and ee.MINIMUM_MATCHED_TRADES == 30
    frozen = (ee.TARGET_MEAN_R_DISCREPANCY, ee.TARGET_P95_ADVERSE_SLIPPAGE_BP)
    assert frozen == (Decimal("0.05"), Decimal("20"))
    monkeypatch.setattr(ee, "MINIMUM_SESSIONS", 3)
    monkeypatch.setattr(ee, "MINIMUM_MATCHED_TRADES", 2)
    assert _collect().evidence_status == "MEASURED"
    monkeypatch.setattr(ee, "MINIMUM_MATCHED_TRADES", 3)
    assert _collect().incomplete_reasons == ("MATCHED_TRADES_BELOW_MINIMUM",)


def test_bars_are_read_only_for_traded_plans():
    runner = FakeRunner(_fixture())
    evidence = ee.collect_execution_evidence(runner, start_date=START, end_date=END,
                                             as_of=AS_OF)
    assert sorted(runner.bar_symbols) == ["AAA", "BBB", "CCC"]
    assert evidence.bar_symbols_read == ("AAA", "BBB", "CCC")


def test_report_holds_no_aggregate_strategy_return():
    report = ee.render_json(_collect())
    aggregates = json.dumps(report["aggregates"])
    for forbidden in ("realized_r", "replay_r\"", "return", "pnl", "win_rate"):
        assert forbidden not in aggregates
    assert report["scope"] == "paper_execution_reconciliation_not_strategy_evaluation"
    assert report["tolerances"]["status"] == "FROZEN_REPORTED_NOT_PASS_FAIL"
    assert report["aggregates"]["replay_minus_actual_r"]["mean"] == "0.0335"
    assert report["aggregates"]["entry_adverse_slippage_vs_claim_ask_bp"]["p95"] == "16.64"
    text = ee.render_text(_collect())
    assert "INCOMPLETE" in text and "UNKNOWN (T10 not connected)" in text


def test_script_renders_json_and_summary(monkeypatch, tmp_path, capsys):
    from scripts import render_execution_evidence as script

    monkeypatch.setattr(script, "psql_runner", lambda _command: FakeRunner(_fixture()))
    output = tmp_path / "evidence.json"
    assert script.main([
        "--start", "2026-09-28", "--end", "2026-10-02", "--as-of", "2026-10-20T00:00:00Z",
        "--psql-command", "unused", "--output", str(output),
    ]) == 0
    report = json.loads(output.read_text())
    assert report["reconciliation"]["passed"] is True
    assert report["aggregates"]["matched_trades"] == 2
    assert "Execution evidence 2026-09-28 to 2026-10-02" in capsys.readouterr().out


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL"
)
def test_ledger_sql_runs_read_only_on_postgres():
    from sqlalchemy import create_engine, text

    engine = create_engine(os.environ["DATABASE_URL"])
    assert engine.url.database.startswith("swing_ui_positions_")
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")

            def run(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
                return [dict(row) for row in connection.execute(text(sql), dict(params))
                        .mappings()]

            evidence = ee.collect_execution_evidence(
                run, start_date=START, end_date=END, as_of=AS_OF)
            assert evidence.plans == ()
            assert evidence.evidence_status == "INCOMPLETE"
            assert run(ee.TRADED_PLAN_BARS_SQL, {
                "symbol": "AAA", "start_date": START, "end_date": END, "as_of": AS_OF,
            }) == []
            connection.rollback()
    finally:
        engine.dispose()
