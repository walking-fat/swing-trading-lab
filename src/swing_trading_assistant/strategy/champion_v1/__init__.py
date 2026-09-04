"""Public contract for the deterministic trend-pullback strategy family."""

from swing_trading_assistant.strategy.champion_v1.evaluator import evaluate
from swing_trading_assistant.strategy.champion_v1.indicators import (
    effective_regime,
    raw_regime,
    regime_observations,
    regime_scores,
    sma,
    wilder_atr14,
)
from swing_trading_assistant.strategy.champion_v1.models import (
    DEFAULT_PARAMETERS,
    PARAMETER_SCHEMA_VERSION,
    DailyBar,
    Evaluation,
    Regime,
    SignalCandidate,
    TrendPullbackParameters,
)
from swing_trading_assistant.strategy.champion_v1.pricing import (
    round_down_cent,
    round_up_cent,
)
from swing_trading_assistant.strategy.champion_v1.ranking import (
    priority_sort_key,
    priority_values,
)

__all__ = [
    "DailyBar",
    "DEFAULT_PARAMETERS",
    "Evaluation",
    "PARAMETER_SCHEMA_VERSION",
    "Regime",
    "SignalCandidate",
    "TrendPullbackParameters",
    "evaluate",
    "effective_regime",
    "raw_regime",
    "regime_observations",
    "regime_scores",
    "priority_sort_key",
    "priority_values",
    "round_down_cent",
    "round_up_cent",
    "sma",
    "wilder_atr14",
]
