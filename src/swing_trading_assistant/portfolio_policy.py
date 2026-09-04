"""Deterministic bounded-capacity policy for Champion Paper candidates."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

CHAMPION_PORTFOLIO_POLICY_VERSION = "champion-paper-research-12-v1"
MAX_ACTIVE_OR_PENDING_POSITIONS = 12
MAX_PORTFOLIO_PLANNED_RISK_FRACTION = Decimal("0.03")
MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION = Decimal("1.00")
MAX_POSITIONS_PER_BUCKET = 5
MAX_TECHNOLOGY_ETFS = 2
CORRELATION_LOOKBACK_RETURNS = 60
MAX_PAIRWISE_CORRELATION = Decimal("0.95")


@dataclass(frozen=True, slots=True)
class PortfolioCandidate:
    symbol: str
    bucket: str
    planned_risk: Decimal
    maximum_notional: Decimal
    closes: tuple[Decimal, ...]

    def __post_init__(self) -> None:
        if not self.symbol or self.symbol != self.symbol.strip().upper():
            raise ValueError("Candidate symbol must be normalized uppercase.")
        if not self.bucket or self.bucket != self.bucket.strip().lower():
            raise ValueError("Candidate bucket must be normalized lowercase.")
        if (
            not self.planned_risk.is_finite()
            or self.planned_risk <= 0
            or not self.maximum_notional.is_finite()
            or self.maximum_notional <= 0
        ):
            raise ValueError("Candidate risk and notional must be finite and positive.")
        if len(self.closes) < CORRELATION_LOOKBACK_RETURNS + 1 or any(
            not value.is_finite() or value <= 0 for value in self.closes
        ):
            raise ValueError("Candidate requires at least 61 finite positive closes.")


@dataclass(frozen=True, slots=True)
class PortfolioSelection:
    selected_symbols: tuple[str, ...]
    skipped_reasons: dict[str, tuple[str, ...]]
    pairwise_correlations: dict[str, dict[str, str]]


def select_portfolio_candidates(
    candidates: tuple[PortfolioCandidate, ...],
    *,
    portfolio_equity: Decimal,
    settled_unreserved_cash: Decimal,
) -> PortfolioSelection:
    """Greedily assign ranked candidates to bounded execution slots.

    ``candidates`` must already be in the strategy's deterministic priority
    order. The function never re-ranks them and never increases a plan size.
    """
    if not portfolio_equity.is_finite() or portfolio_equity <= 0:
        raise ValueError("Portfolio equity must be finite and positive.")
    if not settled_unreserved_cash.is_finite() or settled_unreserved_cash < 0:
        raise ValueError("Settled cash must be finite and non-negative.")
    symbols = tuple(candidate.symbol for candidate in candidates)
    if len(symbols) != len(set(symbols)):
        raise ValueError("Portfolio candidates must have unique symbols.")

    risk_limit = portfolio_equity * MAX_PORTFOLIO_PLANNED_RISK_FRACTION
    notional_limit = portfolio_equity * MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION
    selected: list[PortfolioCandidate] = []
    skipped: dict[str, tuple[str, ...]] = {}
    correlations: dict[str, dict[str, str]] = {}

    for candidate in candidates:
        reasons: list[str] = []
        current_risk = sum((item.planned_risk for item in selected), Decimal("0"))
        current_notional = sum(
            (item.maximum_notional for item in selected), Decimal("0")
        )
        if len(selected) >= MAX_ACTIVE_OR_PENDING_POSITIONS:
            reasons.append("PORTFOLIO_SLOT_LIMIT")
        if current_risk + candidate.planned_risk > risk_limit:
            reasons.append("PORTFOLIO_PLANNED_RISK_LIMIT")
        if current_notional + candidate.maximum_notional > notional_limit:
            reasons.append("PORTFOLIO_GROSS_NOTIONAL_LIMIT")
        if current_notional + candidate.maximum_notional > settled_unreserved_cash:
            reasons.append("PORTFOLIO_SETTLED_CASH_LIMIT")
        if (
            sum(item.bucket == candidate.bucket for item in selected)
            >= MAX_POSITIONS_PER_BUCKET
        ):
            reasons.append("PORTFOLIO_BUCKET_CONCENTRATION_LIMIT")
        if candidate.bucket == "technology_etf" and any(
            item.bucket == "technology_etf" for item in selected
        ):
            reasons.append("PORTFOLIO_ETF_OVERLAP_LIMIT")

        candidate_correlations: dict[str, str] = {}
        for existing in selected:
            correlation = return_correlation(candidate.closes, existing.closes)
            candidate_correlations[existing.symbol] = (
                "UNAVAILABLE" if correlation is None else str(correlation)
            )
            if correlation is None:
                reasons.append("PORTFOLIO_CORRELATION_UNAVAILABLE")
            elif correlation > MAX_PAIRWISE_CORRELATION:
                reasons.append("PORTFOLIO_PAIRWISE_CORRELATION_LIMIT")
        correlations[candidate.symbol] = candidate_correlations

        unique_reasons = tuple(dict.fromkeys(reasons))
        if unique_reasons:
            skipped[candidate.symbol] = unique_reasons
        else:
            selected.append(candidate)

    return PortfolioSelection(
        selected_symbols=tuple(item.symbol for item in selected),
        skipped_reasons=skipped,
        pairwise_correlations=correlations,
    )


def return_correlation(
    left_closes: tuple[Decimal, ...], right_closes: tuple[Decimal, ...]
) -> Decimal | None:
    """Return deterministic Pearson correlation over the latest 60 returns."""
    required = CORRELATION_LOOKBACK_RETURNS + 1
    if len(left_closes) < required or len(right_closes) < required:
        return None
    left = _returns(left_closes[-required:])
    right = _returns(right_closes[-required:])
    left_mean = sum(left, Decimal("0")) / Decimal(len(left))
    right_mean = sum(right, Decimal("0")) / Decimal(len(right))
    left_centered = tuple(value - left_mean for value in left)
    right_centered = tuple(value - right_mean for value in right)
    numerator = sum(
        (a * b for a, b in zip(left_centered, right_centered, strict=True)),
        Decimal("0"),
    )
    left_sum = sum((value * value for value in left_centered), Decimal("0"))
    right_sum = sum((value * value for value in right_centered), Decimal("0"))
    if left_sum == 0 or right_sum == 0:
        return None
    return numerator / (left_sum.sqrt() * right_sum.sqrt())


def _returns(closes: tuple[Decimal, ...]) -> tuple[Decimal, ...]:
    return tuple(
        current / previous - Decimal("1")
        for previous, current in zip(closes, closes[1:], strict=False)
    )
