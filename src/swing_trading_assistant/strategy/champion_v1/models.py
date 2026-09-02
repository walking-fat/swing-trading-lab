"""Immutable inputs and outputs for Champion V1."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum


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
