"""Immutable inputs, bounded parameters, and outputs for Champion V1."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Any

PARAMETER_SCHEMA_VERSION = "trend-pullback-parameters-v1"


@dataclass(frozen=True, slots=True)
class TrendPullbackParameters:
    """Declarative strategy family parameters allowed to enter automated trials."""

    pullback_depth_min: Decimal = Decimal("0.03")
    pullback_depth_max: Decimal = Decimal("0.10")
    confirmation_minimum: int = 2
    close_location_minimum: Decimal = Decimal("0.65")
    maximum_entry_atr_multiple: Decimal = Decimal("0.50")
    maximum_entry_close_fraction: Decimal = Decimal("0.02")
    stop_atr_multiple: Decimal = Decimal("0.25")
    maximum_risk_fraction: Decimal = Decimal("0.08")

    exit_policy: str = "fixed-10-v1"

    def __post_init__(self) -> None:
        from swing_trading_assistant.strategy.exit_policy import EXIT_POLICIES

        if self.exit_policy not in EXIT_POLICIES:
            raise ValueError("Unsupported exit policy")
        allowed: dict[str, frozenset[object]] = {
            "pullback_depth_min": frozenset(
                Decimal(value) for value in ("0.02", "0.03", "0.04", "0.05")
            ),
            "pullback_depth_max": frozenset(
                Decimal(value) for value in ("0.08", "0.10", "0.12", "0.15")
            ),
            "confirmation_minimum": frozenset((2, 3)),
            "close_location_minimum": frozenset(
                Decimal(value) for value in ("0.55", "0.65", "0.75")
            ),
            "maximum_entry_atr_multiple": frozenset(
                Decimal(value) for value in ("0.25", "0.50", "0.75")
            ),
            "maximum_entry_close_fraction": frozenset(Decimal(value) for value in ("0.01", "0.02")),
            "stop_atr_multiple": frozenset(
                Decimal(value) for value in ("0.15", "0.25", "0.35", "0.50")
            ),
            "maximum_risk_fraction": frozenset(
                Decimal(value) for value in ("0.06", "0.08", "0.10")
            ),
        }
        for name, values in allowed.items():
            if getattr(self, name) not in values:
                raise ValueError(f"{name} is outside the automated strategy envelope.")
        if self.pullback_depth_min >= self.pullback_depth_max:
            raise ValueError("Pullback minimum must be smaller than its maximum.")

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> TrendPullbackParameters:
        expected = set(asdict(cls())) - {"exit_policy"}
        if set(value) not in (expected, expected | {"exit_policy"}):
            raise ValueError("Strategy parameters must contain the exact bounded field set.")
        confirmation = value["confirmation_minimum"]
        if not isinstance(confirmation, int) or isinstance(confirmation, bool):
            raise ValueError("confirmation_minimum must be an integer.")
        try:
            return cls(
                exit_policy=str(value.get("exit_policy", "fixed-10-v1")),
                pullback_depth_min=Decimal(str(value["pullback_depth_min"])),
                pullback_depth_max=Decimal(str(value["pullback_depth_max"])),
                confirmation_minimum=confirmation,
                close_location_minimum=Decimal(str(value["close_location_minimum"])),
                maximum_entry_atr_multiple=Decimal(str(value["maximum_entry_atr_multiple"])),
                maximum_entry_close_fraction=Decimal(str(value["maximum_entry_close_fraction"])),
                stop_atr_multiple=Decimal(str(value["stop_atr_multiple"])),
                maximum_risk_fraction=Decimal(str(value["maximum_risk_fraction"])),
            )
        except (KeyError, TypeError, ValueError, ArithmeticError) as error:
            raise ValueError("Strategy parameters are invalid.") from error

    def as_json_value(self) -> dict[str, str | int]:
        return {
            key: str(value) if isinstance(value, Decimal) else value
            for key, value in asdict(self).items()
            if key != "exit_policy" or value != "fixed-10-v1"
        }

    @property
    def parameter_hash(self) -> str:
        canonical: dict[str, Any] = {
            "schema_version": PARAMETER_SCHEMA_VERSION,
            "parameters": self.as_json_value(),
        }
        return hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def changed_fields(self, other: TrendPullbackParameters) -> tuple[str, ...]:
        return tuple(
            name for name in asdict(self) if getattr(self, name) != getattr(other, name)
        )


DEFAULT_PARAMETERS = TrendPullbackParameters()


class Regime(StrEnum):
    GREEN = "GREEN"
    YELLOW = "YELLOW"
    RED = "RED"


@dataclass(frozen=True, slots=True)
class DailyBar:
    session: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True, slots=True)
class SignalCandidate:
    pivot_session: date
    signal_session: date
    pivot_high: Decimal
    pullback_low: Decimal
    pullback_depth: Decimal
    atr14: Decimal
    confirmation_count: int
    confirmation_predicates: tuple[bool, bool, bool]
    entry_trigger: Decimal
    maximum_entry: Decimal
    initial_stop: Decimal


@dataclass(frozen=True, slots=True)
class Evaluation:
    candidate: SignalCandidate | None
    rejection_reasons: tuple[str, ...]
    decision_snapshot: dict[str, object] = field(default_factory=dict)
