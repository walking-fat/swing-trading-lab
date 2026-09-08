"""Conditional signal research must not masquerade as a real-account action."""

from copy import deepcopy
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from swing_trading_assistant.opportunities import (
    OpportunityError,
    OpportunitySnapshot,
    _members,
    _priority,
    _validate_evaluations,
    entry_status,
    entry_windows,
)
from swing_trading_assistant.persistence.champion import _hash_json

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 9, 8, 14, tzinfo=UTC)


def _session(day, close=time(16)):
    return {
        "session_date": day,
        "open_at": datetime.combine(day, time(9, 30), NY),
        "close_at": datetime.combine(day, close, NY),
    }


@pytest.mark.parametrize(("moment", "expected"), (
    (datetime(2026, 9, 4, 13, 44, tzinfo=UTC), "UPCOMING"),
    (datetime(2026, 9, 4, 13, 45, tzinfo=UTC), "WINDOW_OPEN_PRICE_UNCHECKED"),
    (datetime(2026, 9, 4, 19, 45, tzinfo=UTC), "BETWEEN_SESSIONS"),
    (datetime(2026, 9, 5, 15, tzinfo=UTC), "BETWEEN_SESSIONS"),
    (datetime(2026, 9, 7, 15, tzinfo=UTC), "BETWEEN_SESSIONS"),
    (datetime(2026, 9, 8, 13, 45, tzinfo=UTC), "WINDOW_OPEN_PRICE_UNCHECKED"),
    (datetime(2026, 9, 8, 19, 45, tzinfo=UTC), "EXPIRED"),
))
def test_window_is_not_continuously_open_through_weekend_or_holiday(moment, expected):
    windows = entry_windows([_session(date(2026, 9, 4)), _session(date(2026, 9, 8))])
    assert entry_status(windows, moment) == expected


def test_canonical_early_close_and_dst():
    windows = entry_windows([_session(date(2026, 11, 27), time(13)),
                             _session(date(2026, 11, 30))])
    assert windows[0].opens_at == datetime(2026, 11, 27, 14, 45, tzinfo=UTC)
    assert windows[0].closes_at == datetime(2026, 11, 27, 18, tzinfo=UTC)
    assert entry_status(windows, windows[0].closes_at) == "BETWEEN_SESSIONS"
    crossing = entry_windows([_session(date(2026, 10, 30)), _session(date(2026, 11, 2))])
    assert crossing[0].opens_at.hour == 13
    assert crossing[1].opens_at.hour == 14


@pytest.mark.parametrize("sessions", ([], [_session(date(2026, 9, 8))], [
    _session(date(2026, 9, 8)), _session(date(2026, 9, 8))
]))
def test_missing_or_duplicate_calendar_is_unverified(sessions):
    assert entry_status(entry_windows(sessions), NOW) == "UNVERIFIED"


def _cohort():
    symbols = [f"T{i:03}" for i in range(100)]
    snapshot = {
        "schema_version": "1.0", "policy_version": "paper-research-dynamic-100-v1",
        "signal_session": "2026-09-04", "base_universe_version": "test",
        "target_size": 100, "core_symbols": symbols, "dynamic_members": [],
        "paper_authority": True, "live_authority": False,
    }
    release = {**snapshot, "signal_session": date(2026, 9, 4), "core_count": 100,
               "dynamic_count": 0, "complete": True, "decision_hash": _hash_json(snapshot),
               "selection_snapshot": snapshot}
    authority = {"strategy_id": "test", "version": "experimental", "parameter_hash": "a"*64,
                 "code_hash": "b"*64}
    rows = []
    for symbol in symbols:
        decision = {
            "strategy_id": "test", "strategy_version": "experimental",
            "parameter_hash": "a"*64, "code_hash": "b"*64, "status": "REJECTED",
            "bar_content_hashes": ["c"*64]*252, "effective_regime": "GREEN",
            "features": {"universe": {
                "version": f"{release['policy_version']}:{release['decision_hash'][:12]}",
                "bucket": "core_test",
            }},
        }
        rows.append({
            "symbol": symbol, "created_at": NOW, "status": "REJECTED",
            "decision_snapshot": decision, "decision_hash": _hash_json(decision),
            "input_hash": _hash_json({
                "bar_content_hashes": decision["bar_content_hashes"],
                "effective_regime": "GREEN", "strategy_id": "test",
                "strategy_version": "experimental",
            }),
        })
    return release, authority, rows


def test_exact_population_needs_no_account_or_position_evidence():
    release, authority, rows = _cohort()
    assert len(_members(release)) == 100
    _validate_evaluations(release, authority, rows, NOW)


@pytest.mark.parametrize("damage", ("missing", "duplicate", "future", "decision", "input",
                                     "version", "universe", "release"))
def test_incomplete_future_tampered_and_wrong_strategy_fail_closed(damage):
    release, authority, rows = deepcopy(_cohort())
    if damage == "missing":
        rows.pop()
    elif damage == "duplicate":
        rows[-1]["symbol"] = rows[0]["symbol"]
    elif damage == "future":
        rows[0]["created_at"] = datetime(2027, 1, 1, tzinfo=UTC)
    elif damage == "decision":
        rows[0]["decision_snapshot"]["status"] = "ACCEPTED"
    elif damage == "input":
        rows[0]["input_hash"] = "0"*64
    elif damage == "version":
        authority["version"] = "different"
    elif damage == "universe":
        release["selection_snapshot"]["core_symbols"][-1] = "REPLACEMENT"
    else:
        release["complete"] = False
    with pytest.raises(OpportunityError):
        _validate_evaluations(release, authority, rows, NOW)


def test_ranking_uses_existing_strategy_priority_then_symbol():
    def row(symbol, excess="0.1"):
        return {"symbol": symbol, "decision_snapshot": {"features": {"priority": {
            "symbol": symbol, "excess_return_vs_qqq_20": excess, "confirmation_count": 2,
            "stop_distance_fraction": "0.04", "median_dollar_volume_20": "100000000",
        }}}}
    assert [item["symbol"] for item in sorted(
        [row("BBB"), row("AAA"), row("CCC", "0.2")], key=_priority
    )] == ["CCC", "AAA", "BBB"]


def test_experimental_snapshot_cannot_grant_real_account_or_execution_authority():
    value = OpportunitySnapshot(generated_at=NOW, status="AVAILABLE", reasons=(),
                                evaluated_symbols=100, strategy_version="experimental", items=())
    assert value.real_account_action == "NOT_ASSESSED"
    assert value.research_only and not value.execution_authority and not value.latest_price_verified
    for field, invalid in (("execution_authority", True), ("research_only", False),
                           ("real_account_action", "BUY"), ("latest_price_verified", True)):
        with pytest.raises(ValidationError):
            OpportunitySnapshot.model_validate({**value.as_json_value(), field: invalid})
