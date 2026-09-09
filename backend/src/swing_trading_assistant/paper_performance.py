"""Deterministic realized performance over immutable Paper fill evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

MONEY_QUANTUM = Decimal("0.00000001")
RATIO_QUANTUM = Decimal("0.000000000001")


class PaperPerformanceError(ValueError):
    """A stable fail-closed reason for incomplete or incoherent fill evidence."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class PaperPerformanceFill:
    quantity: Decimal
    price: Decimal
    executed_at: datetime


@dataclass(frozen=True, slots=True)
class ClosedPaperTradePerformance:
    entry_quantity: Decimal
    exit_quantity: Decimal
    average_entry_price: Decimal
    average_exit_price: Decimal
    entry_cost: Decimal
    exit_proceeds: Decimal
    gross_realized_pnl: Decimal
    gross_return: Decimal
    initial_risk_dollars: Decimal
    realized_r_multiple: Decimal
    entered_at: datetime
    closed_at: datetime


def calculate_closed_paper_trade(
    *,
    entry_fills: tuple[PaperPerformanceFill, ...],
    exit_fills: tuple[PaperPerformanceFill, ...],
    initial_stop: Decimal,
) -> ClosedPaperTradePerformance:
    """Calculate a closed long Paper trade without inventing missing fill evidence."""
    if not entry_fills:
        raise PaperPerformanceError(
            "PAPER_PERFORMANCE_NO_ENTRY_FILLS",
            "A closed Paper trade requires entry and exit fills.",
        )
    if not exit_fills:
        raise PaperPerformanceError(
            "PAPER_PERFORMANCE_NO_EXIT_FILLS",
            "A closed Paper trade requires entry and exit fills.",
        )
    if initial_stop <= 0 or not initial_stop.is_finite():
        raise PaperPerformanceError(
            "PAPER_PERFORMANCE_INVALID_INITIAL_STOP",
            "Initial stop must be finite and positive.",
        )
    for fill in (*entry_fills, *exit_fills):
        if (
            fill.quantity <= 0
            or fill.price <= 0
            or not fill.quantity.is_finite()
            or not fill.price.is_finite()
            or fill.executed_at.tzinfo is None
        ):
            raise PaperPerformanceError(
                "PAPER_PERFORMANCE_INVALID_FILL",
                "Paper performance fills must be positive and timestamped.",
            )

    entry_quantity = sum((fill.quantity for fill in entry_fills), Decimal("0"))
    exit_quantity = sum((fill.quantity for fill in exit_fills), Decimal("0"))
    if entry_quantity != exit_quantity:
        raise PaperPerformanceError(
            "PAPER_PERFORMANCE_QUANTITY_MISMATCH",
            "Closed Paper entry and exit quantities do not reconcile.",
        )
    entered_at = min(fill.executed_at for fill in entry_fills)
    final_entry_at = max(fill.executed_at for fill in entry_fills)
    closed_at = max(fill.executed_at for fill in exit_fills)
    if min(fill.executed_at for fill in exit_fills) < final_entry_at:
        raise PaperPerformanceError(
            "PAPER_PERFORMANCE_EXIT_BEFORE_FINAL_ENTRY",
            "Paper exit evidence predates final entry evidence.",
        )

    entry_cost = sum(
        (fill.quantity * fill.price for fill in entry_fills), Decimal("0")
    )
    exit_proceeds = sum(
        (fill.quantity * fill.price for fill in exit_fills), Decimal("0")
    )
    average_entry = entry_cost / entry_quantity
    average_exit = exit_proceeds / exit_quantity
    if initial_stop >= average_entry:
        raise PaperPerformanceError(
            "PAPER_PERFORMANCE_NONPOSITIVE_INITIAL_RISK",
            "Initial stop does not define positive long-side risk.",
        )
    initial_risk = entry_quantity * (average_entry - initial_stop)
    gross_pnl = exit_proceeds - entry_cost

    return ClosedPaperTradePerformance(
        entry_quantity=entry_quantity,
        exit_quantity=exit_quantity,
        average_entry_price=_money(average_entry),
        average_exit_price=_money(average_exit),
        entry_cost=_money(entry_cost),
        exit_proceeds=_money(exit_proceeds),
        gross_realized_pnl=_money(gross_pnl),
        gross_return=_ratio(gross_pnl / entry_cost),
        initial_risk_dollars=_money(initial_risk),
        realized_r_multiple=_ratio(gross_pnl / initial_risk),
        entered_at=entered_at,
        closed_at=closed_at,
    )


def _money(value: Decimal) -> Decimal:
    return value.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def _ratio(value: Decimal) -> Decimal:
    return value.quantize(RATIO_QUANTUM, rounding=ROUND_HALF_UP)
