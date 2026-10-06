"""W-04 step 4: replay parity for trailing-dead-money-v2.

The same daily bars run through the replay evaluator (strategy.backtest.
_simulate_trade, the parity reference) and through the production PaperExit
state machine fed with synthetic observations. A small synthetic broker plays
the stop orders: a gap through the working stop fills at the open, an intraday
touch fills at the stop, the day-60 time exit fills at the close proxy, each
less the replay's 0.10 % side slippage. Both sides must agree on exit day,
exit reason, the stop in force on every held session and realized R exactly.

Session model of the live side: the stop working at the open is the one
confirmed in an earlier session; at the first observation after the open the
machine raises it from completed closes (replace acknowledged on the next
observation); the rest of the session runs on the raised stop. A gap between
the old and the raised stop (the open is below the raised level but above the
stop working at the open) is the case the replay simplifies: it assumes the
raise was already live at the open and fills at the open. Live, the old stop
does not trigger at the open; the raise is sent at the first observation with
the market already below the new stop price, so the synthetic broker's raised
sell stop triggers at once and fills at the market (the open proxy). The
`gap_between_old_and_raised_stop` fixture pins that both sides agree there.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from test_paper_exit import _observation
from test_paper_exit import _plan as _legacy_plan

from swing_trading_assistant.execution import (
    EntryFillFact,
    PaperExitCommandKind,
    PaperExitPhase,
    apply_exit_observation,
    new_paper_exit,
)
from swing_trading_assistant.planning.champion import exit_lifecycle_for
from swing_trading_assistant.strategy.backtest import (
    ROUND_TRIP_SIDE_SLIPPAGE,
    _price,
    _simulate_trade,
)
from swing_trading_assistant.strategy.champion_v1 import DailyBar
from swing_trading_assistant.strategy.exit_policy import TRAILING_V2_POLICY

D = Decimal
NY = ZoneInfo("America/New_York")
SIGNAL_INDEX = 5
INITIAL_STOP = D(90)
ATR14 = D(2)
QUANTITY = 10


def _bars(held_closes, *, lows=None, opens=None, total=70):
    rows = []
    for index in range(total):
        session = date(2026, 1, 1) + timedelta(days=index)
        if index <= SIGNAL_INDEX:
            rows.append(DailyBar(session, D("100.5"), D("101.1"), D("100.4"), D(101),
                                 D(100000)))
            continue
        day = index - SIGNAL_INDEX
        close = held_closes[min(day, len(held_closes)) - 1]
        opened = (opens or {}).get(day, D(100) if day == 1 else close)
        low = (lows or {}).get(day, min(opened, close) - D("0.1"))
        rows.append(DailyBar(session, opened, max(opened, close) + D("0.1"), low, close,
                             D(100000)))
    return tuple(rows)


def _plan():
    plan = replace(_legacy_plan(quantity=QUANTITY), entry_trigger=D(100), maximum_entry=D(101))
    return replace(plan, exit_lifecycle=exit_lifecycle_for(
        TRAILING_V2_POLICY, initial_stop=INITIAL_STOP, pullback_low=plan.pullback_low,
        fixed_atr14=ATR14,
    ))


@dataclass(frozen=True)
class Outcome:
    exit_session: date
    exit_reason: str
    exit_price: Decimal
    realized_r: Decimal
    stop_path: tuple[tuple[date, Decimal], ...]
    gap_open: Decimal | None = None
    # (stop working at the open, open, raised stop) when the open fell between them.
    between: tuple[tuple[Decimal, Decimal, Decimal], ...] = ()


def _replay(bars) -> Outcome:
    path: list[tuple[date, Decimal]] = []
    trade = _simulate_trade(
        symbol="TEST", bars=bars, signal_index=SIGNAL_INDEX, regime="GREEN",
        entry_trigger=D(100), maximum_entry=D(101), initial_stop=INITIAL_STOP, atr14=ATR14,
        exit_policy=TRAILING_V2_POLICY, stop_path=path,
    )
    assert trade is not None
    exit_price = trade.realized_pnl + trade.entry_price  # one unit, full position
    return Outcome(trade.exit_session, trade.exit_reason, exit_price, trade.realized_r,
                   tuple(path))


def _at(session: date, hour: int, minute: int) -> datetime:
    return datetime.combine(session, time(hour, minute), NY)


def _live(bars, *, early_close: date | None = None) -> tuple[Outcome, list[datetime]]:
    """Drive the production state machine; return the outcome and TIME_EXIT times."""
    plan = _plan()
    entry_index = SIGNAL_INDEX + 1
    entry_bar = bars[entry_index]
    entry = _price(max(entry_bar.open, D(100)) * (1 + ROUND_TRIP_SIDE_SLIPPAGE))
    fills = (EntryFillFact("fill-1", QUANTITY, entry, _at(entry_bar.session, 9, 45)),)
    risk = entry - INITIAL_STOP
    exit_state = new_paper_exit(plan)
    broker_stop = INITIAL_STOP
    path: list[tuple[date, Decimal]] = []
    time_exit_at: list[datetime] = []
    between: list[tuple[Decimal, Decimal, Decimal]] = []

    def observe(at, session_index, **changes):
        nonlocal exit_state
        completed = bars[entry_index:session_index]
        highest = max((bar.close for bar in completed), default=None)
        close_at = through = None
        if highest is not None:
            best = max((bar for bar in completed if bar.close == highest),
                       key=lambda bar: bar.session)
            close_at = _at(best.session, 16, 0)
            through = _at(completed[-1].session, 16, 0)
        session_close = _at(bars[session_index].session, 16, 0)
        if bars[session_index].session == early_close:
            session_close = _at(early_close, 13, 0)
        facts = {
            "observed_at": at, "entry_fills": fills,
            "holding_day": session_index - entry_index + 1, "stop": broker_stop,
            "last_trade": bars[session_index].open, "highest_close": highest,
            **changes,
        }
        observation = replace(
            _observation(plan=plan, **facts),
            highest_complete_close_at=close_at, complete_close_through_at=through,
            completed_closes_expected_at=through, session_close_at=session_close,
        )
        transition = apply_exit_observation(exit_state, plan, observation)
        assert not transition.discrepancy_codes, transition.discrepancy_codes
        exit_state = transition.exit
        return transition.commands

    def closed(session, price, reason, gap_open=None):
        exit_price = _price(price * (1 - ROUND_TRIP_SIDE_SLIPPAGE))
        realized = QUANTITY * (exit_price - entry) / (QUANTITY * risk)
        return Outcome(session, reason, exit_price, realized, tuple(path), gap_open,
                       tuple(between))

    for index in range(entry_index, len(bars)):
        bar = bars[index]
        day = index - entry_index + 1
        reason = "TRAILING_STOP" if broker_stop > INITIAL_STOP else "INITIAL_STOP"
        if index > entry_index and bar.open <= broker_stop:
            # Gap through the working stop: the broker fills at the open.
            path.append((bar.session, broker_stop))
            observe(_at(bar.session, 9, 31), index, position=0, protective_triggered=True,
                    open_sells=0, protected=0, stop=None)
            assert exit_state.phase is PaperExitPhase.CLOSED
            return closed(bar.session, bar.open, reason, bar.open), time_exit_at
        commands = observe(_at(bar.session, 9, 50 if index == entry_index else 31), index)
        assert all(c.kind is PaperExitCommandKind.RAISE_RUNNER_STOP for c in commands)
        if commands:
            # The replace is acknowledged: the raised stop replaces the old one.
            (raise_command,) = commands
            assert raise_command.stop_price is not None
            assert raise_command.stop_price > broker_stop  # never lowered
            if broker_stop < bar.open < raise_command.stop_price:
                # Opened between the old and the raised stop: the old stop did
                # not trigger; the raised one is already above the market.
                between.append((broker_stop, bar.open, raise_command.stop_price))
            broker_stop = raise_command.stop_price
            assert not observe(_at(bar.session, 9, 32), index,
                               runner_stop_id=raise_command.command_id)
            assert exit_state.phase is PaperExitPhase.RUNNER
        path.append((bar.session, broker_stop))
        if bar.low <= broker_stop:
            # Touched intraday, or (gap between the stops) a raised stop above
            # the market triggers at once: either way min(open, stop).
            reason = "TRAILING_STOP" if broker_stop > INITIAL_STOP else "INITIAL_STOP"
            observe(_at(bar.session, 12, 0), index, position=0, protective_triggered=True,
                    open_sells=0, protected=0, stop=None)
            assert exit_state.phase is PaperExitPhase.CLOSED
            return closed(bar.session, min(bar.open, broker_stop), reason), time_exit_at
        cutoff = _at(bar.session, 12, 45) if bar.session == early_close else _at(
            bar.session, 15, 45)
        assert not observe(cutoff - timedelta(minutes=1), index)
        commands = observe(cutoff, index)
        if day < 60:
            assert commands == ()
            continue
        assert [c.kind for c in commands] == [PaperExitCommandKind.TIME_EXIT]
        time_exit_at.append(cutoff)
        observe(cutoff + timedelta(minutes=1), index, position=0, open_sells=0, protected=0,
                stop=None, full_exit_id=commands[0].command_id, full_exit_terminal=True)
        assert exit_state.phase is PaperExitPhase.CLOSED
        return closed(bar.session, bar.close, "TIME_EXIT"), time_exit_at
    raise AssertionError("live lifecycle did not exit inside the fixture")


FIXTURES = {
    # Day 3 close 112 >= +1R (110.2): stop 104 for day 4; day 4 close 113 -> 105;
    # day 5 opens 110 and trades down to 104.5: trails out at 105.
    "winner_trails_out": _bars(
        [D(102), D(106), D(112), D(113), D(109)] + [D(109)] * 55,
        lows={4: D(110), 5: D("104.5")}, opens={5: D(110)},
    ),
    # Never reaches +1R; day 3 trades through the 90 initial stop.
    "initial_stop": _bars([D(99), D(95), D(94)] + [D(94)] * 57, lows={3: D(89)}),
    # Flat below +1R for 60 sessions: hard time exit on holding day 60.
    "day_60_without_activation": _bars([D("100.5")] * 60),
    # Activated (stop 104 then 105), then a gap open at 100: both sides exit at
    # the open, not the stop.
    "gap_below_stop": _bars(
        [D(102), D(106), D(112), D(113), D(101)] + [D(101)] * 55,
        lows={4: D(110)}, opens={5: D(100)},
    ),
    # Activated (stop 104 on day 4; day 4 close 113 raises it to 105 for day 5).
    # Day 5 opens at 104.50, between the old stop 104 and the raised 105, and
    # never trades down to 104: the old stop alone would hold. Replay: the 105
    # stop is live at the open and fills at the open. Live: the raise to 105 is
    # sent with the market below it and triggers at once at the open proxy.
    "gap_between_old_and_raised_stop": _bars(
        [D(102), D(106), D(112), D(113), D(106)] + [D(106)] * 55,
        lows={4: D(110), 5: D("104.2")}, opens={5: D("104.5")},
    ),
}


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_replay_and_state_machine_agree_to_the_cent(name):
    bars = FIXTURES[name]
    replay = _replay(bars)
    live, _ = _live(bars)
    assert live.exit_session == replay.exit_session
    assert live.exit_reason == replay.exit_reason
    if live.gap_open is None:
        assert live.stop_path == replay.stop_path
    else:
        # The gap session: the broker still held the stop confirmed yesterday
        # (the raise from yesterday's close is sent after the open); the replay
        # counts that raise as live. Both are above the open, so both sides
        # fill at the open. Every earlier session matches exactly.
        assert live.stop_path[:-1] == replay.stop_path[:-1]
        assert live.stop_path[-1][1] <= replay.stop_path[-1][1]
        assert live.gap_open < live.stop_path[-1][1]
    assert live.exit_price.quantize(D("0.01")) == replay.exit_price.quantize(D("0.01"))
    assert live.realized_r == replay.realized_r


def test_fixture_known_answers():
    """Pins the numbers reported for W-04 (entry 100.10, R 10.10)."""
    expected = {
        "winner_trails_out": ("TRAILING_STOP", D("104.89500000"), 5, D(105)),
        "initial_stop": ("INITIAL_STOP", D("89.91000000"), 3, D(90)),
        "day_60_without_activation": ("TIME_EXIT", D("100.39950000"), 60, D(90)),
        "gap_below_stop": ("TRAILING_STOP", D("99.90000000"), 5, D(105)),
        "gap_between_old_and_raised_stop": ("TRAILING_STOP", D("104.39550000"), 5, D(105)),
    }
    for name, (reason, price, day, final_stop) in expected.items():
        replay = _replay(FIXTURES[name])
        assert replay.exit_reason == reason
        assert replay.exit_price == price
        assert len(replay.stop_path) == day
        assert replay.stop_path[-1][1] == final_stop
        assert replay.realized_r == (price - D("100.10000000")) / D("10.10000000")


def test_early_close_day_60_parity_and_cutoff():
    """PS-098: on an early-close day 60 the exit is due at 12:45 ET, not 15:45."""
    bars = FIXTURES["day_60_without_activation"]
    day_60 = bars[SIGNAL_INDEX + 60].session
    replay = _replay(bars)
    live, time_exits = _live(bars, early_close=day_60)
    assert time_exits == [_at(day_60, 12, 45)]
    assert (live.exit_session, live.exit_reason) == (replay.exit_session, replay.exit_reason)
    assert live.stop_path == replay.stop_path
    assert live.realized_r == replay.realized_r


def test_gap_between_old_and_raised_stop_parity():
    """PS-093: the open falls between the old and the raised stop; both sides agree.

    The old stop (104) never triggers that session (low 104.20), so the exit is
    caused only by the raise to 105 at the first in-session observation. Live and
    replay carry the same stop path and fill at the open, not at either stop.
    """
    bars = FIXTURES["gap_between_old_and_raised_stop"]
    replay = _replay(bars)
    live, _ = _live(bars)
    exit_bar = bars[SIGNAL_INDEX + 5]
    assert live.between == ((D(104), D("104.5"), D(105)),)
    assert exit_bar.low > D(104)  # the old stop alone would have held
    assert live.gap_open is None  # not a gap through the working stop
    assert live.stop_path == replay.stop_path
    assert live.stop_path[-2:] == ((bars[SIGNAL_INDEX + 4].session, D(104)),
                                   (exit_bar.session, D(105)))
    assert (live.exit_session, live.exit_reason) == (replay.exit_session, replay.exit_reason)
    assert live.exit_session == exit_bar.session
    assert live.exit_price == replay.exit_price == _price(
        exit_bar.open * (1 - ROUND_TRIP_SIDE_SLIPPAGE))
    assert live.realized_r == replay.realized_r
