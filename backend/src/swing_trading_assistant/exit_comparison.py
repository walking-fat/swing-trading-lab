"""Paired exit comparison (T6): fixed-10-v1 vs conditional-hold-v1 on closed Paper trades.

For each closed Paper trade the actual outcome comes from its broker fills
(policy recorded in the plan's immutable exit lifecycle; legacy plans are
fixed-10-v1). The counterfactual replays the *other* policy on completed daily
bars from the actual entry session, with the actual average entry, the plan's
initial stop and its frozen signal ATR14, using the daily replay rules of
``strategy/backtest.py`` (stop first, gap priced at the open, +1.5R half,
runner stop max(entry, highest close - 2 x ATR14) from the next session,
lower-PnL path on a time-exit day, 0.10% exit slippage).

Read-only research evidence: it changes no strategy and grants no authority.
Both policies are identical before holding day 10, so a trade that actually
closed earlier has the same outcome under the other policy (SHARED_PATH). A
counterfactual that has not finished within the available bars is PENDING and
excluded from the aggregate.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from swing_trading_assistant.paper_performance import (
    PaperPerformanceError,
    PaperPerformanceFill,
    calculate_closed_paper_trade,
)
from swing_trading_assistant.strategy.champion_v1.pricing import round_down_cent, round_up_cent
from swing_trading_assistant.strategy.exit_policy import (
    CONDITIONAL_EXIT_POLICY,
    FIXED_EXIT_POLICY,
    extension_conditions_met,
    max_holding_sessions,
)

NEW_YORK = ZoneInfo("America/New_York")
EXIT_SLIPPAGE = Decimal("0.0010")
FIRST_TARGET_R = Decimal("1.50")
RUNNER_ATR = Decimal("2.00")
POLICIES = (FIXED_EXIT_POLICY, CONDITIONAL_EXIT_POLICY)
SHARED_PATH_SESSIONS = 10  # the policies diverge only from holding day 10
_EXIT_PURPOSES = {
    "ENSURE_PROTECTIVE_STOP", "EXIT_SUBMIT_MARKET_SELL", "EXIT_SUBMIT_STOP_SELL",
    "EXIT_REPLACE_STOP_SELL",
}

QueryRunner = Callable[[str, Mapping[str, Any]], list[dict[str, Any]]]

CLOSED_TRADE_FILLS_SQL = """
SELECT CAST(p.id AS text) AS plan_id, i.symbol, p.initial_stop,
       coalesce(p.decision_snapshot->'exit_lifecycle'->>'exit_policy', 'fixed-10-v1')
         AS exit_policy,
       p.decision_snapshot->'exit_lifecycle'->>'fixed_atr14' AS fixed_atr14,
       f.quantity, f.price, f.executed_at, oi.purpose
FROM trade_plans p
JOIN signals s ON s.id = p.signal_id
JOIN instruments i ON i.id = s.instrument_id
JOIN order_intents oi ON oi.trade_plan_id = p.id
JOIN paper_fill_observations f ON f.order_intent_id = oi.id AND f.broker = 'ALPACA_PAPER'
WHERE p.portfolio = 'CHAMPION_PAPER'
  AND f.executed_at <= CAST(:as_of AS timestamptz)
  AND EXISTS (SELECT 1 FROM paper_exit_events e
              WHERE e.trade_plan_id = p.id AND e.phase = 'CLOSED'
                AND e.occurred_at <= CAST(:as_of AS timestamptz))
ORDER BY p.id, f.executed_at, f.id
"""
TRADE_BARS_SQL = """
SELECT instrument.symbol, bar.session_date, bar.open, bar.high, bar.low, bar.close
FROM daily_bars bar JOIN instruments instrument ON instrument.id = bar.instrument_id
WHERE instrument.symbol IN (SELECT DISTINCT i.symbol FROM trade_plans p
                            JOIN signals s ON s.id = p.signal_id
                            JOIN instruments i ON i.id = s.instrument_id
                            WHERE p.portfolio = 'CHAMPION_PAPER')
  AND bar.quality_status = 'VALID' AND bar.is_complete = true
  AND bar.session_date >= CAST(:start_date AS date)
  AND bar.session_date <= CAST(:end_date AS date)
ORDER BY instrument.symbol, bar.session_date, bar.ingested_at
"""


@dataclass(frozen=True, slots=True)
class Bar:
    session: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True, slots=True)
class PolicyOutcome:
    policy: str
    realized_r: Decimal
    holding_sessions: int
    exit_session: date
    source: str  # ACTUAL | REPLAY | SHARED_PATH


@dataclass(frozen=True, slots=True)
class PairedTrade:
    plan_id: str
    symbol: str
    actual_policy: str
    actual: PolicyOutcome
    counterfactual: PolicyOutcome | None  # None = PENDING (not finished in available bars)


@dataclass(frozen=True, slots=True)
class PolicyAggregate:
    policy: str
    trades: int
    average_r: Decimal | None
    win_rate: Decimal | None
    average_holding_sessions: Decimal | None


@dataclass(frozen=True, slots=True)
class ExitComparison:
    trades: tuple[PairedTrade, ...]
    aggregates: tuple[PolicyAggregate, ...]  # over completed pairs only
    pending: int
    excluded: int

    def summary_line(self) -> str:
        paired = len(self.trades) - self.pending
        if paired == 0:
            return (f"Exit A/B: no completed pairs ({self.pending} pending, "
                    f"{self.excluded} excluded)")
        actual = {policy: sum(t.actual_policy == policy for t in self.trades
                              if t.counterfactual is not None) for policy in POLICIES}
        parts = []
        for aggregate in self.aggregates:
            short = "fixed-10" if aggregate.policy == FIXED_EXIT_POLICY else "cond-hold"
            parts.append(
                f"{short} {_r(aggregate.average_r)} win {_pct(aggregate.win_rate)} "
                f"hold {_one(aggregate.average_holding_sessions)}d"
            )
        return (f"Exit A/B n={paired} ({actual[FIXED_EXIT_POLICY]} fixed/"
                f"{actual[CONDITIONAL_EXIT_POLICY]} cond actual): " + " | ".join(parts))


def _r(value: Decimal | None) -> str:
    return "UNKNOWN" if value is None else f"{value:+.2f}R"


def _pct(value: Decimal | None) -> str:
    return "UNKNOWN" if value is None else f"{value * 100:.0f}%"


def _one(value: Decimal | None) -> str:
    return "UNKNOWN" if value is None else f"{value:.1f}"


def _exit_price(value: Decimal) -> Decimal:
    return value * (Decimal(1) - EXIT_SLIPPAGE)


def replay_policy(
    bars: Sequence[Bar], *, entry_index: int, entry: Decimal, initial_stop: Decimal,
    atr14: Decimal, policy: str,
) -> PolicyOutcome | None:
    """Replay one policy from the entry session (holding day 1); None if unfinished."""
    if policy not in POLICIES:
        raise ValueError("Paired comparison supports fixed-10-v1 and conditional-hold-v1.")
    risk = entry - initial_stop
    if risk <= 0 or atr14 <= 0:
        raise ValueError("Paired comparison requires positive risk and ATR.")
    limit = max_holding_sessions(policy)
    target = round_up_cent(entry + FIRST_TARGET_R * risk)
    stop, target_hit, highest = initial_stop, False, None
    realized, remaining = Decimal(0), Decimal(1)
    for index in range(entry_index, min(len(bars), entry_index + limit)):
        bar = bars[index]
        day = index - entry_index + 1
        if bar.low <= stop:
            price = min(bar.open, stop) if day > 1 else stop
            realized += remaining * (_exit_price(price) - entry)
            return PolicyOutcome(policy, realized / risk, day, bar.session, "REPLAY")
        prior = tuple(previous.close for previous in bars[max(0, index - 6):index])
        if day >= 10 and (
            policy == FIXED_EXIT_POLICY or day >= limit
            or not extension_conditions_met(prior, entry, risk)
        ):
            full = remaining * (_exit_price(bar.close) - entry)
            if not target_hit and bar.high >= target:
                split = Decimal("0.5") * (_exit_price(target) - entry) + Decimal("0.5") * (
                    _exit_price(bar.close) - entry)
                full = min(full, split)
            realized += full
            return PolicyOutcome(policy, realized / risk, day, bar.session, "REPLAY")
        if not target_hit and bar.high >= target:
            realized += Decimal("0.5") * (_exit_price(target) - entry)
            remaining, target_hit = Decimal("0.5"), True
            stop = round_down_cent(entry)
            if bar.low <= stop:
                realized += remaining * (_exit_price(stop) - entry)
                return PolicyOutcome(policy, realized / risk, day, bar.session, "REPLAY")
        highest = bar.close if highest is None else max(highest, bar.close)
        if target_hit:
            stop = max(stop, round_down_cent(entry), round_down_cent(highest - RUNNER_ATR * atr14))
    return None


def _as_date(value: object) -> date:
    if isinstance(value, datetime):
        return value.astimezone(NEW_YORK).date()
    if isinstance(value, date):
        return value
    text = str(value)
    if "T" in text or " " in text:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(NEW_YORK).date()
    return date.fromisoformat(text)


def _as_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def pair_trades(
    fills: Sequence[Mapping[str, Any]], bars_by_symbol: Mapping[str, Sequence[Bar]],
) -> tuple[tuple[PairedTrade, ...], int]:
    """Return paired trades and the count excluded for incomplete evidence."""
    by_plan: dict[str, list[Mapping[str, Any]]] = {}
    for row in fills:
        by_plan.setdefault(str(row["plan_id"]), []).append(row)
    paired: list[PairedTrade] = []
    excluded = 0
    for plan_id, rows in sorted(by_plan.items()):
        head = rows[0]
        policy = str(head["exit_policy"] or FIXED_EXIT_POLICY)
        try:
            if policy not in POLICIES:
                raise ValueError(policy)

            def fill(row: Mapping[str, Any]) -> PaperPerformanceFill:
                return PaperPerformanceFill(Decimal(str(row["quantity"])),
                                            Decimal(str(row["price"])),
                                            _as_datetime(row["executed_at"]))

            stop = Decimal(str(head["initial_stop"]))
            result = calculate_closed_paper_trade(
                entry_fills=tuple(fill(r) for r in rows if r["purpose"] == "ENTRY"),
                exit_fills=tuple(fill(r) for r in rows if r["purpose"] in _EXIT_PURPOSES),
                initial_stop=stop,
            )
            atr = Decimal(str(head["fixed_atr14"]))
            symbol = str(head["symbol"])
            bars = list(bars_by_symbol.get(symbol, ()))
            entered = result.entered_at.astimezone(NEW_YORK).date()
            closed = result.closed_at.astimezone(NEW_YORK).date()
            entry_index = next(i for i, bar in enumerate(bars) if bar.session == entered)
            held = sum(entered <= bar.session <= closed for bar in bars)
            actual = PolicyOutcome(policy, result.realized_r_multiple, held, closed, "ACTUAL")
            other = POLICIES[1 - POLICIES.index(policy)]
            counterfactual: PolicyOutcome | None
            if 0 < held < SHARED_PATH_SESSIONS:
                # Both policies share stop/target/runner rules before holding
                # day 10, so an earlier actual exit is the counterfactual too.
                counterfactual = PolicyOutcome(
                    other, result.realized_r_multiple, held, closed, "SHARED_PATH"
                )
            else:
                counterfactual = replay_policy(
                    bars, entry_index=entry_index, entry=result.average_entry_price,
                    initial_stop=stop, atr14=atr, policy=other,
                )
        except (PaperPerformanceError, StopIteration, ArithmeticError, KeyError, TypeError,
                ValueError):
            excluded += 1
            continue
        paired.append(PairedTrade(plan_id, symbol, policy, actual, counterfactual))
    return tuple(paired), excluded


def aggregate(trades: Sequence[PairedTrade]) -> tuple[PolicyAggregate, ...]:
    complete = [t for t in trades if t.counterfactual is not None]
    result = []
    for policy in POLICIES:
        outcomes = [
            t.actual if t.actual_policy == policy else t.counterfactual
            for t in complete
        ]
        values = [o for o in outcomes if o is not None]
        n = len(values)
        result.append(PolicyAggregate(
            policy, n,
            None if not n else sum((o.realized_r for o in values), Decimal(0)) / n,
            None if not n else Decimal(sum(o.realized_r > 0 for o in values)) / n,
            None if not n else Decimal(sum(o.holding_sessions for o in values)) / n,
        ))
    return tuple(result)


def collect_exit_comparison(run: QueryRunner, *, as_of: datetime) -> ExitComparison:
    fills = run(CLOSED_TRADE_FILLS_SQL, {"as_of": as_of})
    if not fills:
        return ExitComparison((), aggregate(()), 0, 0)
    start = min(_as_date(row["executed_at"]) for row in fills)
    # Six prior closes feed the conditional extension check.
    bars_by_symbol: dict[str, list[Bar]] = {}
    for row in run(TRADE_BARS_SQL, {"start_date": date.fromordinal(start.toordinal() - 14),
                                    "end_date": _as_date(as_of)}):
        bar = Bar(_as_date(row["session_date"]), Decimal(str(row["open"])),
                  Decimal(str(row["high"])), Decimal(str(row["low"])),
                  Decimal(str(row["close"])))
        series = bars_by_symbol.setdefault(str(row["symbol"]), [])
        if series and series[-1].session == bar.session:
            series[-1] = bar  # latest ingested revision wins
        else:
            series.append(bar)
    trades, excluded = pair_trades(fills, bars_by_symbol)
    pending = sum(t.counterfactual is None for t in trades)
    return ExitComparison(trades, aggregate(trades), pending, excluded)
