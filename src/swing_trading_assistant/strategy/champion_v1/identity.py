"""Single source of truth for the active deterministic Champion release."""

from __future__ import annotations

import hashlib

from swing_trading_assistant.strategy.champion_v1.models import DEFAULT_PARAMETERS

STRATEGY_ID = "champion_trend_pullback"
STRATEGY_VERSION = "1.2.2"
PARAMETER_HASH = DEFAULT_PARAMETERS.parameter_hash
LEGACY_STRATEGY_VERSION = "1.1.0"
LEGACY_PARAMETER_HASH = hashlib.sha256(b"champion_trend_pullback:1.1.0:docs/07").hexdigest()
PREVIOUS_STRATEGY_VERSION = "1.2.0"
CAPITAL_REALIGNED_STRATEGY_VERSION = "1.2.1"
SUPPORTED_BASELINE_IDENTITIES = frozenset(
    {
        (LEGACY_STRATEGY_VERSION, LEGACY_PARAMETER_HASH),
        (PREVIOUS_STRATEGY_VERSION, PARAMETER_HASH),
        (CAPITAL_REALIGNED_STRATEGY_VERSION, PARAMETER_HASH),
        (STRATEGY_VERSION, PARAMETER_HASH),
    }
)
CODE_HASH = hashlib.sha256(
    b"champion_trend_pullback:1.2.2:parameters-v1:core-admission-252:"
    b"canonical-signal-210:portfolio-3slot-v1:paper-capital-100k:"
    b"portfolio-selection-envelope-v2"
).hexdigest()
