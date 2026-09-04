"""Single source of truth for the active deterministic Champion release."""

from __future__ import annotations

import hashlib

from swing_trading_assistant.strategy.champion_v1.models import DEFAULT_PARAMETERS

STRATEGY_ID = "champion_trend_pullback"
STRATEGY_VERSION = "1.2.0"
PARAMETER_HASH = DEFAULT_PARAMETERS.parameter_hash
CODE_HASH = hashlib.sha256(
    b"champion_trend_pullback:1.2.0:parameters-v1:core-admission-252:"
    b"canonical-signal-210:portfolio-3slot-v1"
).hexdigest()
