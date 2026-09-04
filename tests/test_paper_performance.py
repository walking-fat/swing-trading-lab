from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from swing_trading_assistant.paper_performance import (
    PaperPerformanceError,
    PaperPerformanceFill,
    calculate_closed_paper_trade,
)

NOW = datetime(2044, 1, 2, 15, tzinfo=UTC)


def _fill(quantity: str, price: str, *, hours: int) -> PaperPerformanceFill:
    return PaperPerformanceFill(
        quantity=Decimal(quantity),
        price=Decimal(price),
        executed_at=NOW + timedelta(hours=hours),
    )


def test_closed_paper_performance_uses_reconciled_weighted_fills() -> None:
    result = calculate_closed_paper_trade(
        entry_fills=(_fill("2", "100", hours=0), _fill("1", "103", hours=1)),
        exit_fills=(_fill("1", "110", hours=2), _fill("2", "106", hours=4)),
        initial_stop=Decimal("95"),
    )

    assert result.entry_quantity == Decimal("3")
    assert result.exit_quantity == Decimal("3")
    assert result.average_entry_price == Decimal("101.00000000")
    assert result.average_exit_price == Decimal("107.33333333")
    assert result.gross_realized_pnl == Decimal("19.00000000")
    assert result.gross_return == Decimal("0.062706270627")
    assert result.initial_risk_dollars == Decimal("18.00000000")
    assert result.realized_r_multiple == Decimal("1.055555555556")
    assert result.entered_at == NOW
    assert result.closed_at == NOW + timedelta(hours=4)


@pytest.mark.parametrize(
    ("entries", "exits", "stop", "message"),
    [
        ((), (_fill("1", "100", hours=1),), "95", "requires entry and exit"),
        (
            (_fill("2", "100", hours=0),),
            (_fill("1", "105", hours=1),),
            "95",
            "do not reconcile",
        ),
        (
            (_fill("1", "100", hours=2),),
            (_fill("1", "105", hours=1),),
            "95",
            "predates final entry",
        ),
        (
            (_fill("1", "100", hours=0),),
            (_fill("1", "105", hours=1),),
            "100",
            "positive long-side risk",
        ),
    ],
)
def test_closed_paper_performance_rejects_incomplete_or_incoherent_evidence(
    entries: tuple[PaperPerformanceFill, ...],
    exits: tuple[PaperPerformanceFill, ...],
    stop: str,
    message: str,
) -> None:
    with pytest.raises(PaperPerformanceError, match=message):
        calculate_closed_paper_trade(
            entry_fills=entries,
            exit_fills=exits,
            initial_stop=Decimal(stop),
        )


def test_closed_paper_performance_exposes_a_stable_failure_code() -> None:
    with pytest.raises(PaperPerformanceError) as failure:
        calculate_closed_paper_trade(
            entry_fills=(_fill("2", "100", hours=0),),
            exit_fills=(_fill("1", "105", hours=1),),
            initial_stop=Decimal("95"),
        )

    assert failure.value.code == "PAPER_PERFORMANCE_QUANTITY_MISMATCH"
