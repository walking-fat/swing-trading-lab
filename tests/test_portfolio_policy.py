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


def test_twelve_slot_policy_enforces_risk_notional_cash_and_concentration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Alternating return shapes keep candidates below the
    # pairwise correlation ceiling while exercising the aggregate limits.
    paths = (
        tuple(Decimal("100") + Decimal(index) + Decimal(index % 2) for index in range(61)),
        tuple(Decimal("100") + Decimal(index) + Decimal(index % 3) for index in range(61)),
        tuple(Decimal("100") + Decimal(index) + Decimal(index % 5) for index in range(61)),
        tuple(Decimal("100") + Decimal(index) + Decimal(index % 7) for index in range(61)),
    )
    candidates = tuple(
        _candidate(
            f"T{index}",
            bucket=("core_technology", "supply_chain", "adjacent_infrastructure")[
                index % 3
            ],
            risk="250",
            notional="8000",
            closes=paths[index % len(paths)],
        )
        for index in range(13)
    )
    monkeypatch.setattr(
        "swing_trading_assistant.portfolio_policy.MAX_PAIRWISE_CORRELATION",
        Decimal("1.01"),
    )
    result = select_portfolio_candidates(
        candidates,
        portfolio_equity=Decimal("100000"),
        settled_unreserved_cash=Decimal("100000"),
    )

    assert len(result.selected_symbols) == 12
    assert result.skipped_reasons["T12"] == (
        "PORTFOLIO_SLOT_LIMIT",
        "PORTFOLIO_PLANNED_RISK_LIMIT",
        "PORTFOLIO_GROSS_NOTIONAL_LIMIT",
        "PORTFOLIO_SETTLED_CASH_LIMIT",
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
