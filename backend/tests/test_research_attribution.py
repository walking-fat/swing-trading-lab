"""Immutable attribution is bounded and never claims net or promotion evidence."""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from swing_trading_assistant.research_attribution import (
    EVIDENCE_LIMIT,
    _trade_facts,
    collect_research_attribution,
)

NOW = datetime(2026, 9, 25, 20, tzinfo=UTC)


def _plan():
    return {
        "id": "plan",
        "symbol": "TEST",
        "signal_session": date(2026, 9, 23),
        "published_at": NOW - timedelta(days=2),
        "initial_stop": Decimal("90"),
        "parameter_hash": "a" * 64,
        "code_hash": "b" * 64,
    }


def _fills():
    return [
        {
            "id": "entry",
            "broker": "ALPACA_PAPER",
            "quantity": Decimal("2"),
            "price": Decimal("100"),
            "executed_at": NOW - timedelta(days=1),
            "observed_at": NOW - timedelta(days=1),
            "content_hash": "c" * 64,
            "purpose": "ENTRY",
        },
        {
            "id": "exit",
            "broker": "ALPACA_PAPER",
            "quantity": Decimal("2"),
            "price": Decimal("105"),
            "executed_at": NOW - timedelta(seconds=1),
            "observed_at": NOW,
            "content_hash": "d" * 64,
            "purpose": "EXIT_SUBMIT_MARKET_SELL",
        },
    ]


def _events():
    return [
        {
            "id": "closed",
            "event_version": 2,
            "phase": "CLOSED",
            "occurred_at": NOW,
            "exit_hash": "e" * 64,
        }
    ]


def test_reconciled_gross_trade_retains_evidence_and_unknown_costs():
    facts = _trade_facts(_plan(), _fills(), _events(), [])
    assert facts["performance"]["gross_realized_pnl"] == "10.00000000"
    assert facts["performance"]["realized_r_multiple"] == "0.500000000000"
    assert facts["performance_status"] == "COMPLETE_GROSS_CLOSED"
    assert facts["fees"] is facts["net_realized_pnl"] is facts["confirmed_exit_reason"] is None
    assert len(facts["fills"]) == 2
    json.dumps(facts)


@pytest.mark.parametrize(
    "case,code",
    [
        ("partial", "PAPER_PERFORMANCE_QUANTITY_MISMATCH"),
        ("duplicate", "DUPLICATE_FILL_EVIDENCE"),
        ("late_close", "FILL_AFTER_CLOSED_LIFECYCLE"),
        ("open", "NO_CLOSED_LIFECYCLE_AS_OF"),
        ("truncated", "EVIDENCE_TRUNCATED"),
        ("no_fills", "NO_OBSERVED_FILLS_AS_OF"),
    ],
)
def test_incomplete_evidence_never_becomes_performance(case, code):
    fills, events = _fills(), _events()
    if case == "partial":
        fills[1]["quantity"] = Decimal("1")
    elif case == "duplicate":
        fills.append(fills[0])
    elif case == "late_close":
        events[0]["occurred_at"] -= timedelta(hours=1)
    elif case == "open":
        events = []
    elif case == "truncated":
        events *= EVIDENCE_LIMIT + 1
    elif case == "no_fills":
        fills = []
    facts = _trade_facts(_plan(), fills, events, [])
    assert facts["performance"] is None
    assert code in facts["reason_codes"]
    assert len(facts["exit_events"]) <= EVIDENCE_LIMIT


def test_collector_sample_cannot_promote_or_invent_equity():
    session = MagicMock()
    session.execute.return_value.mappings.return_value.all.side_effect = [
        [_plan()],
        _fills(),
        _events(),
        [],
    ]
    facts = collect_research_attribution(
        session, as_of=NOW, strategy_id="test", strategy_version="v3"
    )
    assert facts["strategy_version"] == "v3"
    assert facts["portfolio_attribution"]["complete_closed_trades"] == 1
    assert facts["portfolio_attribution"]["gross_realized_pnl"] == "10.00000000"
    assert facts["portfolio_attribution"]["equity"] is None
    assert facts["promotion_eligible"] is False
    session.commit.assert_not_called()
    session.flush.assert_not_called()
    json.dumps(facts)


def test_empty_population_and_naive_asof_fail_closed():
    session = MagicMock()
    session.execute.return_value.mappings.return_value.all.return_value = []
    facts = collect_research_attribution(
        session, as_of=NOW, strategy_id="test", strategy_version="v3"
    )
    assert facts["portfolio_attribution"]["gross_realized_pnl"] is None
    with pytest.raises(ValueError, match="timezone-aware"):
        collect_research_attribution(
            session, as_of=NOW.replace(tzinfo=None), strategy_id="test", strategy_version="v3"
        )
