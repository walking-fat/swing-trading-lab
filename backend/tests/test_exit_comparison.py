"""T6 paired fixed-10 vs conditional-hold comparison on closed Paper trades."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from swing_trading_assistant.exit_comparison import (
    CLOSED_TRADE_FILLS_SQL,
    Bar,
    collect_exit_comparison,
    replay_policy,
)
from swing_trading_assistant.scorecard import collect_scorecard_facts, render_scorecard_email
from swing_trading_assistant.strategy.checkpoint_kill import KILL2_POPULATION_SQL

D = Decimal
START = date(2026, 9, 1)


def _bars(closes, *, lows=None):
    rows = []
    for index, close in enumerate(closes):
        low = (lows or {}).get(index, close - D("0.5"))
        rows.append(Bar(START + timedelta(days=index), close, close + D("0.5"), low, close))
    return rows


def _fills(plan, *, entry_day, exit_day, exit_price, policy=None, symbol="AAA"):
    base = dict(plan_id=plan, symbol=symbol, initial_stop="90", exit_policy=policy,
                fixed_atr14="2")
    entered = datetime(2026, 9, 1, 15, tzinfo=UTC) + timedelta(days=entry_day)
    closed = datetime(2026, 9, 1, 19, tzinfo=UTC) + timedelta(days=exit_day)
    return [
        {**base, "quantity": "10", "price": "100", "executed_at": entered.isoformat(),
         "purpose": "ENTRY"},
        {**base, "quantity": "10", "price": str(exit_price), "executed_at": closed.isoformat(),
         "purpose": "EXIT_SUBMIT_MARKET_SELL"},
    ]


def test_replay_known_answer_conditional_extends_to_hard_day_15():
    # Six prior rising closes above +0.5R keep extending; day 15 is the hard stop.
    closes = [D(100) + D(i) for i in range(20)]
    outcome = replay_policy(_bars(closes), entry_index=0, entry=D(100), initial_stop=D(90),
                            atr14=D(10), policy="conditional-hold-v1")
    assert outcome is not None and outcome.holding_sessions == 15
    assert outcome.exit_session == START + timedelta(days=14)
    # Target +1.5R (115) never reached before day 15 close 114 -> (114 x 0.999 - 100) / 10.
    assert outcome.realized_r == (D(114) * D("0.999") - D(100)) / D(10)
    fixed = replay_policy(_bars(closes), entry_index=0, entry=D(100), initial_stop=D(90),
                          atr14=D(10), policy="fixed-10-v1")
    assert fixed is not None and fixed.holding_sessions == 10
    assert fixed.realized_r == (D(109) * D("0.999") - D(100)) / D(10)


def test_replay_stop_first_and_unfinished_is_pending():
    stopped = replay_policy(_bars([D(100)] * 5, lows={3: D(89)}), entry_index=0, entry=D(100),
                            initial_stop=D(90), atr14=D(2), policy="fixed-10-v1")
    assert stopped is not None and stopped.holding_sessions == 4
    assert stopped.realized_r == (D(90) * D("0.999") - D(100)) / D(10)
    assert replay_policy(_bars([D(100)] * 5), entry_index=0, entry=D(100),
                         initial_stop=D(90), atr14=D(2), policy="fixed-10-v1") is None


def _runner(fills, bars):
    rows = [{"symbol": "AAA", "session_date": b.session.isoformat(), "open": str(b.open),
             "high": str(b.high), "low": str(b.low), "close": str(b.close)} for b in bars]
    return lambda sql, params: fills if sql == CLOSED_TRADE_FILLS_SQL else rows


def test_collect_pairs_shared_path_replay_and_aggregates():
    closes = [D(100) + D(i) for i in range(25)]
    # Legacy (no exit_policy) trade stopped on day 3: shared path under both policies.
    early = _fills("p1", entry_day=0, exit_day=2, exit_price="90")
    # Legacy trade closed at day 10: conditional counterfactual replays to day 15.
    late = _fills("p2", entry_day=5, exit_day=14, exit_price="109")
    comparison = collect_exit_comparison(_runner(early + late, _bars(closes)),
                                         as_of=datetime(2026, 9, 30, tzinfo=UTC))
    assert comparison.pending == 0 and comparison.excluded == 0
    first, second = comparison.trades
    assert first.actual_policy == "fixed-10-v1"
    assert first.counterfactual is not None and first.counterfactual.source == "SHARED_PATH"
    assert first.counterfactual.realized_r == first.actual.realized_r == D(-1)
    assert second.counterfactual is not None and second.counterfactual.source == "REPLAY"
    assert second.counterfactual.holding_sessions == 15
    fixed, conditional = comparison.aggregates
    assert fixed.trades == conditional.trades == 2
    assert fixed.average_r == (D(-1) + D("0.9")) / 2
    assert fixed.win_rate == D("0.5") and fixed.average_holding_sessions == D("6.5")
    assert conditional.average_holding_sessions == D(9)
    line = comparison.summary_line()
    assert line.startswith("Exit A/B n=2 (2 fixed/0 cond actual): fixed-10 -0.05R win 50%")


def test_incomplete_evidence_is_excluded_not_invented():
    broken = _fills("p1", entry_day=0, exit_day=2, exit_price="90")[:1]  # no exit fill
    comparison = collect_exit_comparison(_runner(broken, _bars([D(100)] * 5)),
                                         as_of=datetime(2026, 9, 30, tzinfo=UTC))
    assert comparison.excluded == 1 and comparison.trades == ()
    assert "no completed pairs" in comparison.summary_line()


def _kill2_rows(fills):
    """The same fills as the W-47 Kill 2 population query returns them."""
    closed = max(row["executed_at"] for row in fills)
    return [{**row, "plan_id": "00000000-0000-0000-0000-000000000001",
             "fill_id": f"f{index}", "broker": "ALPACA_PAPER",
             "strategy_version_id": "00000000-0000-0000-0000-0000000000aa",
             "lifecycle_closed_at": closed, "broker_order_filled": True}
            for index, row in enumerate(fills)]


def test_scorecard_carries_exit_comparison_into_facts_and_safety_flags():
    """The owner mail no longer prints the exit line (W-01d); the facts keep it. Since
    W-47 the safety flags read the Kill 2 population, UNKNOWN when it cannot be read."""
    days = [date(2026, 9, 9), date(2026, 9, 10), date(2026, 9, 30), date(2026, 10, 1)]
    series = [{"session_date": d, "equity": 100000 + i, "invested": 0}
              for i, d in enumerate(days)]
    early = _fills("p1", entry_day=0, exit_day=2, exit_price="90")

    def run(sql, params):
        if sql == CLOSED_TRADE_FILLS_SQL:
            return early
        if sql == KILL2_POPULATION_SQL:
            return _kill2_rows(early)
        if "market_sessions" in sql:
            return series
        if "bar.open" in sql:
            return [{"symbol": "AAA", "session_date": b.session, "open": b.open,
                     "high": b.high, "low": b.low, "close": b.close}
                    for b in _bars([D(100)] * 5)]
        return []

    facts = collect_scorecard_facts(run, month_end=datetime(2026, 10, 2, tzinfo=UTC),
                                    generated_at=datetime(2026, 10, 2, tzinfo=UTC))
    assert facts.extra["exit_comparison"].startswith("Exit A/B n=1")
    assert facts.extra["closed_trades"]["closed"] == 1
    flag = facts.safety_flags.average_r_below_floor
    assert flag.status == "FALSE"  # 1 trade < 100, inputs present
    assert flag.inputs["closed_trades"] == 1
    assert D(flag.inputs["average_r"]) == D("-1")
    _, body = render_scorecard_email(facts, month="2026-10")
    assert len(body.splitlines()) <= 14
    assert "Exit" not in body and "R" not in body.replace("QQQ", "").replace("SPY", "")

    def failing(sql, params):
        if sql in (CLOSED_TRADE_FILLS_SQL, KILL2_POPULATION_SQL):
            raise RuntimeError("relation missing")
        return run(sql, params)

    facts = collect_scorecard_facts(failing, month_end=datetime(2026, 10, 2, tzinfo=UTC),
                                    generated_at=datetime(2026, 10, 2, tzinfo=UTC))
    assert facts.extra["exit_comparison"] == "Exit A/B: UNKNOWN"
    assert facts.extra["closed_trades"] is None
    assert facts.safety_flags.average_r_below_floor.status == "UNKNOWN"
    assert facts.safety_flags.no_edge_after_many_trades.status == "UNKNOWN"
    assert "UNKNOWN" not in render_scorecard_email(facts, month="2026-10")[1]
