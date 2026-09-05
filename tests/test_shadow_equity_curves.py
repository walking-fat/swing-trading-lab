"""Portfolio marks must represent each shared historical point, not an old price."""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict
from datetime import timedelta
from decimal import Decimal

import pytest
from test_shadow_challenger import _program

from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowValuationMark,
    shadow_canonical_json,
    shadow_portfolio_drawdown_r,
)
from swing_trading_assistant.strategy.shadow_repository import (
    _build_equity_curves,
    _equity_point_plan_states,
)


def _fixture():
    program = _program()
    first = program.frozen_at + timedelta(days=1)
    points = (first, first + timedelta(minutes=16), first + timedelta(minutes=32))
    instrument_id = uuid.uuid4()
    plan_id = uuid.uuid4()
    plan = {
        "id": plan_id,
        "cohort": "BASE",
        "created_at": program.frozen_at,
        "instrument_id": instrument_id,
        "symbol": "XYZ",
    }

    def observation(point, price, *, owner=plan_id):
        return {
            "shadow_plan_id": owner,
            "evidence_cutoff_at": point,
            "observation_hash": str(owner).replace("-", "") * 2,
            "activation_snapshot": {"last_trade": price, "last_trade_at": point},
            "interval_complete": True,
            "interval_evidence_hash": "b" * 64,
        }

    def event(point, state, *, owner=plan_id, sequence=1, realized="0"):
        return {
            "shadow_plan_id": owner,
            "sequence": sequence,
            "event_hash": "c" * 64,
            "state": state,
            "occurred_at": point + timedelta(minutes=16),
            "event_data": {
                "last_evidence_cutoff_at": point,
                "entry_price": "100",
                "remaining_quantity": 1,
                "realized_pnl": realized,
            },
        }

    inputs = {
        "program": program,
        "evidence_cutoff": first + timedelta(days=3),
        "market_rows": (),
        "plan_rows": (plan,),
        "event_rows": (
            event(points[0], "OPEN"),
            event(points[1], "OPEN", sequence=2),
            event(points[2], "CLOSED", sequence=3),
        ),
        "observation_rows": tuple(
            observation(point, price)
            for point, price in zip(points, ("100", "115", "100"), strict=True)
        ),
        "mark_rows": (),
    }
    return inputs, observation, event


def _mark(inputs, point, price="120", *, instrument_id=None, symbol="XYZ"):
    mark = ShadowValuationMark(
        program_id=inputs["program"].id,
        instrument_id=instrument_id or inputs["plan_rows"][0]["instrument_id"],
        symbol=symbol,
        point_at=point,
        price=Decimal(price),
        trade_at=point - timedelta(seconds=1),
        requested_start=point - timedelta(seconds=60),
        requested_end=point,
        provider="ALPACA_MARKET_DATA",
        feed="iex",
        page_hashes=("d" * 64,),
        source_hash="e" * 64,
        queried_at=point + timedelta(minutes=20),
    )
    return {**asdict(mark), "mark_hash": mark.mark_hash}


@pytest.mark.parametrize("json_rows", (False, True))
def test_terminal_mixed_waiting_plan_uses_exact_historical_mark_and_keeps_peak(json_rows):
    inputs, observation, event = _fixture()
    baseline = _build_equity_curves(**inputs)
    assert tuple(map(len, baseline)) == (5, 5)
    offset = inputs["observation_rows"][0]["evidence_cutoff_at"] + timedelta(minutes=8, seconds=30)
    waiting = {**inputs["plan_rows"][0], "id": uuid.uuid4()}
    inputs["plan_rows"] += (waiting,)
    inputs["observation_rows"] += (observation(offset, "50", owner=waiting["id"]),)
    inputs["event_rows"] += (event(offset, "CANCELED", owner=waiting["id"]),)

    assert _build_equity_curves(**inputs)[0] == ()
    mark = _mark(inputs, offset)
    if json_rows:
        mark = json.loads(shadow_canonical_json(mark))
    base, challenger = _build_equity_curves(**inputs, valuation_rows=(mark,))
    assert tuple(point.observed_at for point in base) == tuple(
        point.observed_at for point in challenger
    )
    assert len(base) == 6
    assert next(point.equity for point in base if point.observed_at == offset) == Decimal("100020")
    assert base[-1].equity == Decimal("100000")
    # An old entry mark would erase this shared point's 20-dollar risk peak.
    assert shadow_portfolio_drawdown_r(base, risk_unit=Decimal("250")) == Decimal("0.08")
    assert all(point.equity == Decimal("100000") for point in challenger)


def test_two_asynchronous_positions_need_marks_at_each_others_entry_and_exit():
    inputs, observation, event = _fixture()
    first = inputs["observation_rows"][0]["evidence_cutoff_at"]
    entry = first + timedelta(minutes=8, seconds=30)
    exit_at = first + timedelta(minutes=20, seconds=30)
    middle = first + timedelta(minutes=16)
    other = {
        **inputs["plan_rows"][0],
        "id": uuid.uuid4(),
        "instrument_id": uuid.uuid4(),
        "symbol": "ABC",
        "cohort": "CHALLENGER",
    }
    inputs["plan_rows"] += (other,)
    inputs["event_rows"] += (
        event(entry, "OPEN", owner=other["id"]),
        event(exit_at, "CLOSED", owner=other["id"], sequence=2, realized="-2"),
    )
    inputs["observation_rows"] += (
        observation(entry, "100", owner=other["id"]),
        observation(exit_at, "98", owner=other["id"]),
    )
    rows = (
        _mark(inputs, entry, "120"),
        _mark(inputs, middle, "90", instrument_id=other["instrument_id"], symbol="ABC"),
        _mark(inputs, exit_at, "118"),
    )
    assert _build_equity_curves(**inputs, valuation_rows=rows[:-1])[0] == ()
    base, challenger = _build_equity_curves(**inputs, valuation_rows=rows)
    assert len(base) == len(challenger) == 7
    assert next(p.equity for p in challenger if p.observed_at == middle) == Decimal("99990")
    assert challenger[-1].equity == Decimal("99998")
    assert base[-1].equity == Decimal("100000")


@pytest.mark.parametrize(
    "corruption",
    (
        "future_trade", "stale_trade", "future_query", "price_hash", "bad_price",
        "program", "wrong_point",
    ),
)
def test_independent_marks_reject_missing_future_stale_or_tampered_evidence(corruption):
    inputs, observation, event = _fixture()
    point = inputs["observation_rows"][0]["evidence_cutoff_at"] + timedelta(minutes=8)
    waiting = {**inputs["plan_rows"][0], "id": uuid.uuid4()}
    inputs["plan_rows"] += (waiting,)
    inputs["observation_rows"] += (observation(point, "50", owner=waiting["id"]),)
    inputs["event_rows"] += (event(point, "CANCELED", owner=waiting["id"]),)
    row = _mark(inputs, point)
    if corruption == "future_trade":
        row["trade_at"] = point + timedelta(seconds=1)
    elif corruption == "stale_trade":
        row["trade_at"] = point - timedelta(seconds=61)
    elif corruption == "future_query":
        row["queried_at"] = inputs["evidence_cutoff"] + timedelta(seconds=1)
    elif corruption == "price_hash":
        row["price"] = Decimal("999")
    elif corruption == "bad_price":
        row["price"] = "malformed-price"
    elif corruption == "program":
        row["program_id"] = uuid.uuid4()
    else:
        row["point_at"] = point + timedelta(seconds=1)
    assert _build_equity_curves(**inputs, valuation_rows=(row,))[0] == ()


def test_close_still_requires_exact_complete_interval_and_daily_mark():
    inputs, _, _ = _fixture()
    close_at = inputs["observation_rows"][1]["evidence_cutoff_at"]
    inputs["market_rows"] = ({"session_date": close_at.date(), "close_at": close_at},)
    assert _build_equity_curves(**inputs, valuation_rows=(_mark(inputs, close_at),))[0] == ()
    inputs["mark_rows"] = ({
        "instrument_id": inputs["plan_rows"][0]["instrument_id"],
        "session_date": close_at.date(),
        "close": "111",
        "raw_content_hash": "f" * 64,
        "source_at": close_at + timedelta(minutes=20),
    },)
    assert _build_equity_curves(**inputs)[0]
    observations = list(inputs["observation_rows"])
    observations[1] = {**observations[1], "interval_complete": False}
    inputs["observation_rows"] = tuple(observations)
    assert _build_equity_curves(**inputs)[0] == ()


def test_shared_state_helper_retains_economic_point_even_without_observation():
    inputs, _, event = _fixture()
    point = inputs["observation_rows"][0]["evidence_cutoff_at"] + timedelta(minutes=8)
    inputs["event_rows"] += (event(point, "REDUCED", sequence=2),)
    states = _equity_point_plan_states(**{
        key: value for key, value in inputs.items() if key != "mark_rows"
    })
    assert states[point][0][1]["state"] == "REDUCED"
    assert _build_equity_curves(**inputs)[0] == ()
    assert _build_equity_curves(**inputs, valuation_rows=(_mark(inputs, point),))[0]
