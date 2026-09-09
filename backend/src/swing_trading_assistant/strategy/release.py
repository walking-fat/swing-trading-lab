"""Validated strategy release identity carried through planning and evidence."""

from __future__ import annotations

import re
from dataclasses import dataclass

from swing_trading_assistant.strategy.champion_v1.identity import (
    CODE_HASH,
    PARAMETER_HASH,
    STRATEGY_ID,
    STRATEGY_VERSION,
)
from swing_trading_assistant.strategy.champion_v1.models import (
    DEFAULT_PARAMETERS,
    TrendPullbackParameters,
)

_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class StrategyRelease:
    """One immutable declarative release of the fixed trend-pullback code family."""

    strategy_id: str
    version: str
    parameter_hash: str
    code_hash: str
    parameters: TrendPullbackParameters

    def __post_init__(self) -> None:
        if _IDENTIFIER.fullmatch(self.strategy_id) is None:
            raise ValueError("Strategy release id is invalid.")
        if _VERSION.fullmatch(self.version) is None:
            raise ValueError("Strategy release version is invalid.")
        if _DIGEST.fullmatch(self.parameter_hash) is None:
            raise ValueError("Strategy release parameter hash is invalid.")
        if _DIGEST.fullmatch(self.code_hash) is None:
            raise ValueError("Strategy release code hash is invalid.")
        if self.parameter_hash != self.parameters.parameter_hash:
            raise ValueError("Strategy release parameters do not match their hash.")


BASELINE_RELEASE = StrategyRelease(
    strategy_id=STRATEGY_ID,
    version=STRATEGY_VERSION,
    parameter_hash=PARAMETER_HASH,
    code_hash=CODE_HASH,
    parameters=DEFAULT_PARAMETERS,
)
