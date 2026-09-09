"""Pure setup evaluation for the deterministic trend-pullback strategy family."""

from decimal import Decimal

from swing_trading_assistant.strategy.champion_v1.indicators import sma, wilder_atr14
from swing_trading_assistant.strategy.champion_v1.models import (
    DEFAULT_PARAMETERS,
    DailyBar,
    Evaluation,
    Regime,
    SignalCandidate,
    TrendPullbackParameters,
)
from swing_trading_assistant.strategy.champion_v1.pricing import (
    CENT,
    round_down_cent,
    round_up_cent,
)


def _latest_pivot(bars: list[DailyBar], signal_index: int) -> int | None:
    for pivot in range(signal_index - 2, signal_index - 9, -1):
        if pivot < 5:
            continue
        window_high = max(bar.high for bar in bars[pivot - 5 : pivot + 2])
        if bars[pivot].high == window_high:
            return pivot
    return None


def evaluate(
    bars: list[DailyBar],
    effective_regime: Regime,
    *,
    parameters: TrendPullbackParameters = DEFAULT_PARAMETERS,
) -> Evaluation:
    if len(bars) < 210:
        return Evaluation(
            None,
            ("INSUFFICIENT_HISTORY",),
            {"history_count": len(bars), "canonical_history_count": 210},
        )

    # Pin the Wilder seed and every lookback to one canonical input window.
    # Otherwise the same latest 210 bars could produce a different ATR merely
    # because a caller happened to fetch additional older history.
    bars = bars[-210:]
    if any(bars[index - 1].session >= bars[index].session for index in range(1, len(bars))):
        return Evaluation(
            None,
            ("INVALID_BAR_ORDER",),
            {"history_count": len(bars), "canonical_history_count": 210},
        )

    t = len(bars) - 1
    reasons: list[str] = []
    sma50_t = sma(bars, t, 50)
    sma200_t = sma(bars, t, 200)
    if bars[t].close <= sma50_t:
        reasons.append("CLOSE_NOT_ABOVE_SMA50")
    if sma50_t <= sma200_t:
        reasons.append("SMA50_NOT_ABOVE_SMA200")
    if sma50_t <= sma(bars, t - 10, 50):
        reasons.append("SMA50_NOT_RISING")
    if effective_regime not in {Regime.GREEN, Regime.YELLOW}:
        reasons.append("REGIME_INELIGIBLE")

    snapshot: dict[str, object] = {
        "history_count": len(bars),
        "canonical_history_count": 210,
        "signal_session": bars[t].session.isoformat(),
        "effective_regime": effective_regime.value,
        "sma50": str(sma50_t),
        "sma200": str(sma200_t),
        "sma50_t_minus_10": str(sma(bars, t - 10, 50)),
    }

    pivot = _latest_pivot(bars, t)
    if pivot is None:
        reasons.append("NO_QUALIFYING_PIVOT")
        snapshot["pivot_candidates"] = []
        return Evaluation(None, tuple(reasons), snapshot)

    pivot_high = bars[pivot].high
    pullback_bars = bars[pivot + 1 : t + 1]
    pullback_low = min(bar.low for bar in pullback_bars)
    pullback_depth = (pivot_high - pullback_low) / pivot_high
    if not parameters.pullback_depth_min <= pullback_depth <= parameters.pullback_depth_max:
        reasons.append("PULLBACK_DEPTH_OUT_OF_RANGE")
    if any(bar.high > pivot_high for bar in pullback_bars):
        reasons.append("PIVOT_HIGH_EXCEEDED")
    if any(bars[index].close < sma(bars, index, 50) for index in range(pivot + 1, t + 1)):
        reasons.append("PULLBACK_CLOSED_BELOW_SMA50")

    last = bars[t]
    previous = bars[t - 1]
    predicates = (
        last.close > last.open,
        last.close > previous.close,
        last.high != last.low
        and (last.close - last.low) / (last.high - last.low) >= parameters.close_location_minimum,
    )
    confirmation_count = sum(predicates)
    if confirmation_count < parameters.confirmation_minimum:
        reasons.append("REVERSAL_NOT_CONFIRMED")

    atr14 = wilder_atr14(bars, t)
    entry_trigger = round_up_cent(last.high + CENT)
    maximum_entry = round_down_cent(
        min(
            entry_trigger + (parameters.maximum_entry_atr_multiple * atr14),
            last.close * (Decimal(1) + parameters.maximum_entry_close_fraction),
        )
    )
    initial_stop = round_down_cent(pullback_low - (parameters.stop_atr_multiple * atr14))
    if initial_stop <= 0:
        reasons.append("INITIAL_STOP_NON_POSITIVE")
    if initial_stop >= entry_trigger:
        reasons.append("INITIAL_STOP_NOT_BELOW_TRIGGER")
    if maximum_entry < entry_trigger:
        reasons.append("MAXIMUM_ENTRY_BELOW_TRIGGER")
    if (maximum_entry - initial_stop) / maximum_entry > parameters.maximum_risk_fraction:
        reasons.append("ENTRY_RISK_DISTANCE_TOO_WIDE")

    snapshot.update(
        {
            "selected_pivot_index": pivot,
            "pivot_session": bars[pivot].session.isoformat(),
            "pivot_high": str(pivot_high),
            "pullback_low": str(pullback_low),
            "pullback_depth": str(pullback_depth),
            "confirmation_predicates": list(predicates),
            "confirmation_count": confirmation_count,
            "atr14": str(atr14),
            "entry_trigger": str(entry_trigger),
            "maximum_entry": str(maximum_entry),
            "initial_stop": str(initial_stop),
        }
    )

    if reasons:
        return Evaluation(None, tuple(reasons), snapshot)
    return Evaluation(
        SignalCandidate(
            pivot_session=bars[pivot].session,
            signal_session=last.session,
            pivot_high=pivot_high,
            pullback_low=pullback_low,
            pullback_depth=pullback_depth,
            atr14=atr14,
            confirmation_count=confirmation_count,
            confirmation_predicates=predicates,
            entry_trigger=entry_trigger,
            maximum_entry=maximum_entry,
            initial_stop=initial_stop,
        ),
        (),
        snapshot,
    )
