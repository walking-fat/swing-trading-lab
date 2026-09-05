"""Deterministic daily-bar replay for bounded trend-pullback Challengers."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from swing_trading_assistant.strategy.champion_v1 import (
    DailyBar,
    TrendPullbackParameters,
    effective_regime,
    evaluate,
)

EVALUATOR_VERSION = "trend-pullback-daily-replay-v2"
MINIMUM_HISTORY_SESSIONS = 252
STRATEGY_LOOKBACK_SESSIONS = 210
ENTRY_WINDOW_SESSIONS = 2
HOLDING_WINDOW_SESSIONS = 10
ROUND_TRIP_SIDE_SLIPPAGE = Decimal("0.0010")
FIRST_TARGET_R_MULTIPLE = Decimal("1.50")
RUNNER_TRAILING_ATR_MULTIPLE = Decimal("2.00")
MINIMUM_TOTAL_TRADES = 30
MINIMUM_WALK_FORWARD_TRADES = 8
MINIMUM_HOLDOUT_TRADES = 8
MINIMUM_OPPORTUNITIES_PER_SESSION = Decimal("0.10")
MINIMUM_ACTIVITY_RETENTION = Decimal("0.80")


@dataclass(frozen=True, slots=True)
class ReplayTrade:
    symbol: str
    signal_session: date
    regime: str
    entry_session: date
    exit_session: date
    entry_price: Decimal
    initial_stop: Decimal
    gross_return: Decimal
    realized_r: Decimal
    exit_reason: str


@dataclass(frozen=True, slots=True)
class ReplayMetrics:
    signal_sessions: int
    trades: int
    opportunities_per_session: Decimal
    winning_trades: int
    losing_trades: int
    average_return: Decimal | None
    average_r: Decimal | None
    profit_factor: Decimal | None
    maximum_drawdown: Decimal
    regimes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StrategyReplay:
    development: ReplayMetrics
    walk_forward: ReplayMetrics
    walk_forward_folds: tuple[ReplayMetrics, ReplayMetrics]
    holdout: ReplayMetrics
    all_periods: ReplayMetrics


@dataclass(frozen=True, slots=True)
class ChallengerTrial:
    evaluator_version: str
    data_cutoff: date
    source_set_hash: str
    base_parameter_hash: str
    challenger_parameter_hash: str
    status: str
    promotable: bool
    reason_codes: tuple[str, ...]
    base: StrategyReplay
    challenger: StrategyReplay

    def metrics_value(self) -> dict[str, Any]:
        return {
            "evaluator_version": self.evaluator_version,
            "data_cutoff": self.data_cutoff.isoformat(),
            "cost_model": {
                "side_slippage_fraction": str(ROUND_TRIP_SIDE_SLIPPAGE),
                "same_bar_ambiguity": "ADVERSE_PATH_FIRST",
                "entry_window_sessions": ENTRY_WINDOW_SESSIONS,
                "holding_window_sessions": HOLDING_WINDOW_SESSIONS,
                "first_target_r_multiple": str(FIRST_TARGET_R_MULTIPLE),
                "runner_trailing_atr_multiple": str(RUNNER_TRAILING_ATR_MULTIPLE),
            },
            "base_parameter_hash": self.base_parameter_hash,
            "challenger_parameter_hash": self.challenger_parameter_hash,
            "base": _json_safe(asdict(self.base)),
            "challenger": _json_safe(asdict(self.challenger)),
            "decision": {
                "status": self.status,
                "promotable": self.promotable,
                "reason_codes": list(self.reason_codes),
            },
        }

    @property
    def trial_hash(self) -> str:
        return _hash_json(
            {
                "source_set_hash": self.source_set_hash,
                "metrics": self.metrics_value(),
            }
        )


def evaluate_challenger(
    *,
    bars_by_symbol: Mapping[str, Sequence[DailyBar]],
    base_parameters: TrendPullbackParameters,
    challenger_parameters: TrendPullbackParameters,
    source_set_hash: str,
    base_parameter_hash: str | None = None,
) -> ChallengerTrial:
    """Replay both identities on identical chronological evidence and gate promotion."""
    _validate_hash(source_set_hash, "source_set_hash")
    if base_parameter_hash is not None:
        _validate_hash(base_parameter_hash, "base_parameter_hash")
    normalized = _validated_aligned_bars(bars_by_symbol)
    sessions = tuple(bar.session for bar in normalized["SPY"])
    signal_indexes = tuple(
        range(
            STRATEGY_LOOKBACK_SESSIONS - 1,
            len(sessions) - HOLDING_WINDOW_SESSIONS,
        )
    )
    if len(signal_indexes) < 12:
        raise ValueError("Replay requires at least twelve out-of-warmup signal sessions.")
    development_indexes, walk_indexes, holdout_indexes = _partition(signal_indexes)
    base_trades = _replay(normalized, base_parameters, signal_indexes)
    challenger_trades = _replay(normalized, challenger_parameters, signal_indexes)
    base = _strategy_replay(
        base_trades,
        sessions=sessions,
        development_indexes=development_indexes,
        walk_indexes=walk_indexes,
        holdout_indexes=holdout_indexes,
    )
    challenger = _strategy_replay(
        challenger_trades,
        sessions=sessions,
        development_indexes=development_indexes,
        walk_indexes=walk_indexes,
        holdout_indexes=holdout_indexes,
    )
    incomplete: list[str] = []
    rejected: list[str] = []
    if challenger.all_periods.trades < MINIMUM_TOTAL_TRADES:
        incomplete.append("INSUFFICIENT_TOTAL_REPLAY_TRADES")
    if challenger.walk_forward.trades < MINIMUM_WALK_FORWARD_TRADES:
        incomplete.append("INSUFFICIENT_WALK_FORWARD_TRADES")
    if challenger.holdout.trades < MINIMUM_HOLDOUT_TRADES:
        incomplete.append("INSUFFICIENT_HOLDOUT_TRADES")
    if challenger.all_periods.opportunities_per_session < MINIMUM_OPPORTUNITIES_PER_SESSION:
        incomplete.append("INSUFFICIENT_OPPORTUNITY_RATE")
    if len(challenger.all_periods.regimes) < 2:
        incomplete.append("INSUFFICIENT_REGIME_COVERAGE")
    _compare_period(
        challenger.walk_forward,
        base.walk_forward,
        prefix="WALK_FORWARD",
        reasons=rejected,
    )
    _compare_period(
        challenger.holdout,
        base.holdout,
        prefix="HOLDOUT",
        reasons=rejected,
    )
    for index, fold in enumerate(challenger.walk_forward_folds, start=1):
        if fold.trades == 0 or fold.average_r is None or fold.average_r <= 0:
            rejected.append(f"WALK_FORWARD_FOLD_{index}_NOT_POSITIVE")
    if challenger.all_periods.maximum_drawdown > base.all_periods.maximum_drawdown:
        rejected.append("MAXIMUM_DRAWDOWN_DEGRADED")
    if (
        base.all_periods.opportunities_per_session > 0
        and challenger.all_periods.opportunities_per_session
        < base.all_periods.opportunities_per_session * MINIMUM_ACTIVITY_RETENTION
    ):
        rejected.append("OPPORTUNITY_RATE_DEGRADED")

    if incomplete:
        status = "INCOMPLETE"
        reasons = tuple(sorted(set(incomplete)))
    elif rejected:
        status = "REJECTED"
        reasons = tuple(sorted(set(rejected)))
    else:
        status = "QUALIFIED"
        reasons = ()
    return ChallengerTrial(
        evaluator_version=EVALUATOR_VERSION,
        data_cutoff=sessions[-1],
        source_set_hash=source_set_hash,
        base_parameter_hash=base_parameter_hash or base_parameters.parameter_hash,
        challenger_parameter_hash=challenger_parameters.parameter_hash,
        status=status,
        promotable=status == "QUALIFIED",
        reason_codes=reasons,
        base=base,
        challenger=challenger,
    )


def _validated_aligned_bars(
    bars_by_symbol: Mapping[str, Sequence[DailyBar]],
) -> dict[str, tuple[DailyBar, ...]]:
    required_sensors = {"SPY", "QQQ", "XLK"}
    if not required_sensors.issubset(bars_by_symbol):
        raise ValueError("Replay requires SPY, QQQ, and XLK sensor histories.")
    if len(set(bars_by_symbol) - required_sensors) < 1:
        raise ValueError("Replay requires at least one candidate symbol.")
    normalized = {
        symbol.strip().upper(): tuple(values) for symbol, values in bars_by_symbol.items()
    }
    if len(normalized) != len(bars_by_symbol):
        raise ValueError("Replay symbols must be unique after normalization.")
    reference_sessions = tuple(bar.session for bar in normalized["SPY"])
    if len(reference_sessions) < MINIMUM_HISTORY_SESSIONS:
        raise ValueError("Replay requires at least 252 complete sessions.")
    if any(
        reference_sessions[index - 1] >= reference_sessions[index]
        for index in range(1, len(reference_sessions))
    ):
        raise ValueError("Replay sessions must be strictly ordered.")
    for symbol, bars in normalized.items():
        if tuple(bar.session for bar in bars) != reference_sessions:
            raise ValueError(f"Replay history for {symbol} is not session-aligned.")
        if any(
            bar.open <= 0
            or bar.high < max(bar.open, bar.close, bar.low)
            or bar.low > min(bar.open, bar.close, bar.high)
            or bar.close <= 0
            or bar.volume < 0
            for bar in bars
        ):
            raise ValueError(f"Replay history for {symbol} contains invalid bars.")
    return normalized


def _partition(
    indexes: tuple[int, ...],
) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
    development_end = max(1, len(indexes) // 2)
    remaining = len(indexes) - development_end
    walk_count = max(1, remaining // 2)
    walk_end = development_end + walk_count
    development = indexes[:development_end]
    walk = indexes[development_end:walk_end]
    holdout = indexes[walk_end:]
    if not development or len(walk) < 2 or len(holdout) < 2:
        raise ValueError("Replay partitions are too small.")
    return development, walk, holdout


def _replay(
    bars_by_symbol: Mapping[str, tuple[DailyBar, ...]],
    parameters: TrendPullbackParameters,
    signal_indexes: tuple[int, ...],
) -> tuple[ReplayTrade, ...]:
    trades: list[ReplayTrade] = []
    spy = bars_by_symbol["SPY"]
    qqq = bars_by_symbol["QQQ"]
    xlk = bars_by_symbol["XLK"]
    for signal_index in signal_indexes:
        history_start = signal_index - STRATEGY_LOOKBACK_SESSIONS + 1
        regime = effective_regime(
            list(spy[history_start : signal_index + 1]),
            list(qqq[history_start : signal_index + 1]),
            list(xlk[history_start : signal_index + 1]),
        )
        if regime is None:
            continue
        for symbol in sorted(set(bars_by_symbol) - {"SPY", "QQQ", "XLK"}):
            bars = bars_by_symbol[symbol]
            result = evaluate(
                list(bars[history_start : signal_index + 1]),
                regime,
                parameters=parameters,
            )
            if result.candidate is None:
                continue
            trade = _simulate_trade(
                symbol=symbol,
                bars=bars,
                signal_index=signal_index,
                regime=regime.value,
                entry_trigger=result.candidate.entry_trigger,
                maximum_entry=result.candidate.maximum_entry,
                initial_stop=result.candidate.initial_stop,
                atr14=result.candidate.atr14,
            )
            if trade is not None:
                trades.append(trade)
    return tuple(trades)


def _simulate_trade(
    *,
    symbol: str,
    bars: tuple[DailyBar, ...],
    signal_index: int,
    regime: str,
    entry_trigger: Decimal,
    maximum_entry: Decimal,
    initial_stop: Decimal,
    atr14: Decimal,
) -> ReplayTrade | None:
    entry_index: int | None = None
    entry_price: Decimal | None = None
    for index in range(signal_index + 1, signal_index + ENTRY_WINDOW_SESSIONS + 1):
        bar = bars[index]
        if bar.open > maximum_entry:
            continue
        raw_entry = bar.open if bar.open >= entry_trigger else entry_trigger
        if bar.open < entry_trigger and bar.high < entry_trigger:
            continue
        slipped_entry = raw_entry * (Decimal(1) + ROUND_TRIP_SIDE_SLIPPAGE)
        if slipped_entry > maximum_entry:
            continue
        entry_index = index
        entry_price = _price(slipped_entry)
        break
    if entry_index is None or entry_price is None:
        return None
    initial_risk = entry_price - initial_stop
    if initial_risk <= 0:
        return None
    first_target = entry_price + FIRST_TARGET_R_MULTIPLE * initial_risk
    active_stop = initial_stop
    target_hit = False
    realized_pnl = Decimal(0)
    remaining = Decimal(1)
    exit_index = min(signal_index + HOLDING_WINDOW_SESSIONS, len(bars) - 1)
    exit_reason = "TIME_EXIT"
    for index in range(entry_index, exit_index + 1):
        bar = bars[index]
        if bar.low <= active_stop:
            raw_exit = min(bar.open, active_stop)
            exit_price = _price(raw_exit * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE))
            realized_pnl += remaining * (exit_price - entry_price)
            remaining = Decimal(0)
            exit_index = index
            exit_reason = "RUNNER_STOP" if target_hit else "INITIAL_STOP"
            break
        if not target_hit and bar.high >= first_target:
            target_exit = _price(first_target * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE))
            realized_pnl += Decimal("0.5") * (target_exit - entry_price)
            remaining = Decimal("0.5")
            target_hit = True
            active_stop = entry_price
            if bar.low <= active_stop:
                runner_exit = _price(active_stop * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE))
                realized_pnl += remaining * (runner_exit - entry_price)
                remaining = Decimal(0)
                exit_index = index
                exit_reason = "TARGET_THEN_BREAKEVEN"
                break
        if target_hit:
            active_stop = max(
                entry_price,
                _price(bar.high - RUNNER_TRAILING_ATR_MULTIPLE * atr14),
            )
    if remaining:
        time_exit = _price(bars[exit_index].close * (Decimal(1) - ROUND_TRIP_SIDE_SLIPPAGE))
        realized_pnl += remaining * (time_exit - entry_price)
    return ReplayTrade(
        symbol=symbol,
        signal_session=bars[signal_index].session,
        regime=regime,
        entry_session=bars[entry_index].session,
        exit_session=bars[exit_index].session,
        entry_price=entry_price,
        initial_stop=initial_stop,
        gross_return=realized_pnl / entry_price,
        realized_r=realized_pnl / initial_risk,
        exit_reason=exit_reason,
    )


def _strategy_replay(
    trades: tuple[ReplayTrade, ...],
    *,
    sessions: tuple[date, ...],
    development_indexes: tuple[int, ...],
    walk_indexes: tuple[int, ...],
    holdout_indexes: tuple[int, ...],
) -> StrategyReplay:
    development_dates = {sessions[index] for index in development_indexes}
    walk_dates = {sessions[index] for index in walk_indexes}
    holdout_dates = {sessions[index] for index in holdout_indexes}
    fold_boundary = len(walk_indexes) // 2
    first_fold = {sessions[index] for index in walk_indexes[:fold_boundary]}
    second_fold = {sessions[index] for index in walk_indexes[fold_boundary:]}
    return StrategyReplay(
        development=_metrics(
            tuple(trade for trade in trades if trade.signal_session in development_dates),
            len(development_dates),
        ),
        walk_forward=_metrics(
            tuple(trade for trade in trades if trade.signal_session in walk_dates),
            len(walk_dates),
        ),
        walk_forward_folds=(
            _metrics(
                tuple(trade for trade in trades if trade.signal_session in first_fold),
                len(first_fold),
            ),
            _metrics(
                tuple(trade for trade in trades if trade.signal_session in second_fold),
                len(second_fold),
            ),
        ),
        holdout=_metrics(
            tuple(trade for trade in trades if trade.signal_session in holdout_dates),
            len(holdout_dates),
        ),
        all_periods=_metrics(trades, len(development_dates | walk_dates | holdout_dates)),
    )


def _metrics(trades: tuple[ReplayTrade, ...], signal_sessions: int) -> ReplayMetrics:
    if not trades:
        return ReplayMetrics(
            signal_sessions,
            0,
            Decimal(0),
            0,
            0,
            None,
            None,
            None,
            Decimal(0),
            (),
        )
    returns = tuple(trade.gross_return for trade in trades)
    positive = sum((value for value in returns if value > 0), Decimal(0))
    negative = -sum((value for value in returns if value < 0), Decimal(0))
    daily: dict[date, list[Decimal]] = defaultdict(list)
    for trade in trades:
        daily[trade.signal_session].append(trade.gross_return)
    equity = peak = Decimal(1)
    maximum_drawdown = Decimal(0)
    for session in sorted(daily):
        day_return = sum(daily[session], Decimal(0)) / Decimal(len(daily[session]))
        equity *= Decimal(1) + day_return
        peak = max(peak, equity)
        maximum_drawdown = max(maximum_drawdown, (peak - equity) / peak)
    return ReplayMetrics(
        signal_sessions=signal_sessions,
        trades=len(trades),
        opportunities_per_session=Decimal(len(trades)) / Decimal(signal_sessions),
        winning_trades=sum(value > 0 for value in returns),
        losing_trades=sum(value < 0 for value in returns),
        average_return=sum(returns, Decimal(0)) / Decimal(len(returns)),
        average_r=sum((trade.realized_r for trade in trades), Decimal(0)) / Decimal(len(trades)),
        profit_factor=None if negative == 0 else positive / negative,
        maximum_drawdown=maximum_drawdown,
        regimes=tuple(sorted({trade.regime for trade in trades})),
    )


def _compare_period(
    challenger: ReplayMetrics,
    base: ReplayMetrics,
    *,
    prefix: str,
    reasons: list[str],
) -> None:
    if challenger.average_r is None or challenger.average_r <= 0:
        reasons.append(f"{prefix}_AVERAGE_R_NOT_POSITIVE")
    if challenger.profit_factor is None or challenger.profit_factor < Decimal("1.05"):
        reasons.append(f"{prefix}_PROFIT_FACTOR_BELOW_MINIMUM")
    if (
        challenger.average_r is not None
        and base.average_r is not None
        and challenger.average_r < base.average_r
    ):
        reasons.append(f"{prefix}_AVERAGE_R_DEGRADED")
    if challenger.maximum_drawdown > base.maximum_drawdown:
        reasons.append(f"{prefix}_DRAWDOWN_DEGRADED")


def _price(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def _hash_json(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _validate_hash(value: str, name: str) -> None:
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest.")
