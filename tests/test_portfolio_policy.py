from decimal import Decimal

import pytest

from swing_trading_assistant.portfolio_policy import (
    PortfolioCandidate,
    return_correlation,
    select_portfolio_candidates,
)


def _closes(*, step: str = "1", reverse: bool = False) -> tuple[Decimal, ...]:
    values = tuple(Decimal("100") + Decimal(step) * index for index in range(61))
    return tuple(reversed(values)) if reverse else values


def _candidate(
    symbol: str,
    *,
    bucket: str = "core_technology",
    risk: str = "40",
    notional: str = "1500",
    closes: tuple[Decimal, ...] | None = None,
) -> PortfolioCandidate:
    return PortfolioCandidate(
        symbol=symbol,
        bucket=bucket,
        planned_risk=Decimal(risk),
        maximum_notional=Decimal(notional),
        closes=closes or _closes(),
    )


def test_three_slot_policy_enforces_risk_notional_cash_and_concentration() -> None:
    # Alternating return shapes keep the first three candidates below the
    # pairwise correlation ceiling while exercising the aggregate limits.
    paths = (
        tuple(Decimal("100") + Decimal(index) + Decimal(index % 2) for index in range(61)),
        tuple(Decimal("100") + Decimal(index) + Decimal(index % 3) for index in range(61)),
        tuple(Decimal("100") + Decimal(index) + Decimal(index % 5) for index in range(61)),
        tuple(Decimal("100") + Decimal(index) + Decimal(index % 7) for index in range(61)),
    )
    result = select_portfolio_candidates(
        (
            _candidate("AAPL", closes=paths[0]),
            _candidate("AMAT", bucket="supply_chain", closes=paths[1]),
            _candidate("UBER", bucket="adjacent_infrastructure", closes=paths[2]),
            _candidate("MSFT", closes=paths[3]),
        ),
        portfolio_equity=Decimal("20000"),
        settled_unreserved_cash=Decimal("20000"),
    )

    assert result.selected_symbols == ("AAPL", "AMAT", "UBER")
    assert result.skipped_reasons["MSFT"] == (
        "PORTFOLIO_SLOT_LIMIT",
        "PORTFOLIO_PLANNED_RISK_LIMIT",
    )


def test_policy_blocks_a_second_etf_and_highly_correlated_candidate() -> None:
    path = tuple(Decimal("100") + Decimal(index * index) / 100 for index in range(61))
    result = select_portfolio_candidates(
        (
            _candidate("QQQ", bucket="technology_etf", closes=path),
            _candidate("XLK", bucket="technology_etf", closes=path),
            _candidate("AAPL", closes=path),
        ),
        portfolio_equity=Decimal("20000"),
        settled_unreserved_cash=Decimal("20000"),
    )

    assert result.selected_symbols == ("QQQ",)
    assert "PORTFOLIO_ETF_OVERLAP_LIMIT" in result.skipped_reasons["XLK"]
    assert "PORTFOLIO_PAIRWISE_CORRELATION_LIMIT" in result.skipped_reasons["AAPL"]


def test_correlation_requires_nonconstant_complete_history() -> None:
    assert return_correlation(_closes(), _closes()) > Decimal("0.999999")
    constant = tuple(Decimal("100") for _ in range(61))
    assert return_correlation(constant, _closes()) is None


def test_policy_rejects_duplicate_symbols() -> None:
    with pytest.raises(ValueError, match="unique symbols"):
        select_portfolio_candidates(
            (_candidate("AAPL"), _candidate("AAPL")),
            portfolio_equity=Decimal("20000"),
            settled_unreserved_cash=Decimal("20000"),
        )
