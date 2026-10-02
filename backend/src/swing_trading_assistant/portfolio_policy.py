"""Deterministic bounded-capacity policy for Champion Paper candidates."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION = Decimal("1.00")
MAX_POSITIONS_PER_BUCKET = 5
MAX_TECHNOLOGY_ETFS = 2
CORRELATION_LOOKBACK_RETURNS = 60
MAX_PAIRWISE_CORRELATION = Decimal("0.95")
MAX_PORTFOLIO_POLICY_EVIDENCE_BARS = 252
YELLOW_REGIME_SIZING_MULTIPLIER = Decimal("0.50")


@dataclass(frozen=True, slots=True)
class PaperSizingPolicy:
    """One immutable Paper sizing/capacity contract; plans record its version."""

    version: str
    per_trade_risk_fraction: Decimal
    single_plan_notional_fraction: Decimal
    active_or_pending_positions: int
    portfolio_planned_risk_fraction: Decimal

    def limits_snapshot(self) -> dict[str, object]:
        """Exact `portfolio_selection.limits` evidence written at planning time."""
        return {
            "active_or_pending_positions": self.active_or_pending_positions,
            "portfolio_planned_risk_fraction": str(self.portfolio_planned_risk_fraction),
            "portfolio_gross_notional_fraction": str(MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION),
            "positions_per_bucket": MAX_POSITIONS_PER_BUCKET,
            "technology_etfs": MAX_TECHNOLOGY_ETFS,
            "correlation_lookback_returns": CORRELATION_LOOKBACK_RETURNS,
            "maximum_pairwise_correlation": str(MAX_PAIRWISE_CORRELATION),
        }


# Legacy contract: plans published before T5 keep it for their whole life.
LEGACY_12_SLOT_POLICY = PaperSizingPolicy(
    version="champion-paper-research-12-v1",
    per_trade_risk_fraction=Decimal("0.0025"),
    single_plan_notional_fraction=Decimal("0.10"),
    active_or_pending_positions=12,
    portfolio_planned_risk_fraction=Decimal("0.03"),
)
# Paper-only data-volume envelope (owner decision 4, docs/18 T5). New plans only.
PAPER_DATA_VOLUME_15_SLOT_POLICY = PaperSizingPolicy(
    version="champion-paper-research-15-v2",
    per_trade_risk_fraction=Decimal("0.005"),
    single_plan_notional_fraction=Decimal("0.15"),
    active_or_pending_positions=15,
    portfolio_planned_risk_fraction=Decimal("0.06"),
)
CURRENT_SIZING_POLICY = PAPER_DATA_VOLUME_15_SLOT_POLICY
SIZING_POLICIES: dict[str, PaperSizingPolicy] = {
    policy.version: policy for policy in (LEGACY_12_SLOT_POLICY, PAPER_DATA_VOLUME_15_SLOT_POLICY)
}
# Portfolio-level (current) limits; a plan's own frozen sizing comes from its version.
CHAMPION_PORTFOLIO_POLICY_VERSION = CURRENT_SIZING_POLICY.version
ACCEPTED_PLAN_POLICY_VERSIONS = frozenset(SIZING_POLICIES)
MAX_ACTIVE_OR_PENDING_POSITIONS = CURRENT_SIZING_POLICY.active_or_pending_positions
MAX_PORTFOLIO_PLANNED_RISK_FRACTION = CURRENT_SIZING_POLICY.portfolio_planned_risk_fraction


def sizing_policy(version: object) -> PaperSizingPolicy:
    """Resolve a recorded plan policy version; unknown versions fail closed."""
    if not isinstance(version, str) or version not in SIZING_POLICIES:
        raise ValueError("Unknown Paper sizing policy version.")
    return SIZING_POLICIES[version]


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
class HoldingsPolicyDecision:
    """Holdings-dependent Champion publication decision, frozen per signal session.

    ``held_symbols`` already hold an ACTIVE plan; ``blocked`` maps a selected
    symbol to the ENTRY-claim portfolio rule codes it would fail against the
    ACTIVE holdings. Neither changes any limit or the ranked selection.
    """

    held_symbols: frozenset[str]
    blocked: dict[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class PortfolioSelection:
    selected_symbols: tuple[str, ...]
    skipped_reasons: dict[str, tuple[str, ...]]
    pairwise_correlations: dict[str, dict[str, str]]
    selection_ranks: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PortfolioSelectionSeed:
    """Immutable starting ledger for one deterministic ranked selection pass."""

    active_plan_count: int
    committed_risk: Decimal
    committed_notional: Decimal
    equity: Decimal
    available_cash: Decimal
    available_buying_power: Decimal
    policy_evidence: tuple[PortfolioPolicyEvidence, ...] = ()

    def __post_init__(self) -> None:
        reasons = portfolio_capacity_reasons(
            active_plan_count=self.active_plan_count,
            committed_risk=self.committed_risk,
            committed_notional=self.committed_notional,
            candidate_risk=Decimal("1"),
            candidate_notional=Decimal("1"),
            equity=self.equity,
            cash=self.available_cash,
            buying_power=self.available_buying_power,
        )
        if reasons == ("PORTFOLIO_CAPACITY_FACTS_INVALID",):
            raise ValueError("Portfolio selection seed is invalid.")
        symbols = tuple(item.symbol for item in self.policy_evidence)
        if len(symbols) != len(set(symbols)) or len(symbols) != self.active_plan_count:
            raise ValueError("Portfolio selection seed evidence is incomplete.")


def portfolio_capacity_reasons(
    *,
    active_plan_count: int,
    committed_risk: Decimal,
    committed_notional: Decimal,
    candidate_risk: Decimal,
    candidate_notional: Decimal,
    equity: Decimal,
    cash: Decimal,
    buying_power: Decimal,
) -> tuple[str, ...]:
    """Shared numeric limits for actual Paper and independent Shadow claims.

    Cash and buying power must already exclude pending reservations. Shadow
    callers supply their own cohort's ledger, never the Champion's spare cash.
    The caller owns locking, identity/correlation checks and evidence hashing.
    """
    amounts = (
        committed_risk, committed_notional, candidate_risk,
        candidate_notional, equity, cash, buying_power,
    )
    if (
        type(active_plan_count) is not int
        or active_plan_count < 0
        or any(not value.is_finite() for value in amounts)
        or min(committed_risk, committed_notional, cash, buying_power) < 0
        or min(candidate_risk, candidate_notional, equity) <= 0
    ):
        return ("PORTFOLIO_CAPACITY_FACTS_INVALID",)
    reasons: list[str] = []
    if active_plan_count >= MAX_ACTIVE_OR_PENDING_POSITIONS:
        reasons.append("PORTFOLIO_SLOT_LIMIT")
    if committed_risk + candidate_risk > equity * MAX_PORTFOLIO_PLANNED_RISK_FRACTION:
        reasons.append("PORTFOLIO_PLANNED_RISK_LIMIT")
    if committed_notional + candidate_notional > equity * MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION:
        reasons.append("PORTFOLIO_GROSS_NOTIONAL_LIMIT")
    if candidate_notional > cash:
        reasons.append("PORTFOLIO_SETTLED_CASH_LIMIT")
    if candidate_notional > buying_power:
        reasons.append("PORTFOLIO_BUYING_POWER_LIMIT")
    return tuple(reasons)


@dataclass(frozen=True, slots=True)
class PortfolioPolicyEvidence:
    """Immutable bucket and daily-close evidence used by an atomic ENTRY claim."""

    symbol: str
    bucket: str
    sessions: tuple[str, ...]
    closes: tuple[Decimal, ...]
    bar_content_hashes: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.symbol or self.symbol != self.symbol.strip().upper():
            raise ValueError("Portfolio-policy symbol must be normalized uppercase.")
        if not self.bucket or self.bucket != self.bucket.strip().lower():
            raise ValueError("Portfolio-policy bucket must be normalized lowercase.")
        required = CORRELATION_LOOKBACK_RETURNS + 1
        if not (
            len(self.sessions) == len(self.closes) == len(self.bar_content_hashes)
            and required <= len(self.sessions) <= MAX_PORTFOLIO_POLICY_EVIDENCE_BARS
        ):
            raise ValueError(
                "Portfolio-policy evidence requires between 61 and 252 complete daily bars."
            )
        parsed_sessions = tuple(date.fromisoformat(value) for value in self.sessions)
        if parsed_sessions != tuple(sorted(set(parsed_sessions))):
            raise ValueError("Portfolio-policy sessions must be unique and chronological.")
        if any(not value.is_finite() or value <= 0 for value in self.closes):
            raise ValueError("Portfolio-policy closes must be finite and positive.")
        if any(
            len(value) != 64
            or value != value.lower()
            or any(character not in "0123456789abcdef" for character in value)
            for value in self.bar_content_hashes
        ):
            raise ValueError("Portfolio-policy bar hash is invalid.")


def incremental_portfolio_policy_reasons(
    existing: tuple[PortfolioPolicyEvidence, ...],
    candidate: PortfolioPolicyEvidence,
) -> tuple[str, ...]:
    """Return deterministic cross-session concentration/correlation violations."""
    symbols = tuple(item.symbol for item in existing)
    if len(symbols) != len(set(symbols)):
        raise ValueError("Existing portfolio-policy symbols must be unique.")
    reasons: list[str] = []
    if candidate.symbol in symbols:
        reasons.append("PORTFOLIO_SYMBOL_DUPLICATE")
    if sum(item.bucket == candidate.bucket for item in existing) >= MAX_POSITIONS_PER_BUCKET:
        reasons.append("PORTFOLIO_BUCKET_CONCENTRATION_LIMIT")
    if candidate.bucket == "technology_etf" and sum(
        item.bucket == "technology_etf" for item in existing
    ) >= MAX_TECHNOLOGY_ETFS:
        reasons.append("PORTFOLIO_ETF_OVERLAP_LIMIT")
    for item in existing:
        correlation = _aligned_evidence_correlation(candidate, item)
        if correlation is None:
            reasons.append("PORTFOLIO_CORRELATION_UNAVAILABLE")
        elif correlation > MAX_PAIRWISE_CORRELATION:
            reasons.append("PORTFOLIO_PAIRWISE_CORRELATION_LIMIT")
    return tuple(dict.fromkeys(reasons))


def select_ranked_portfolio_candidates(
    candidates: tuple[tuple[PortfolioCandidate, PortfolioPolicyEvidence], ...],
    *,
    seed: PortfolioSelectionSeed,
) -> PortfolioSelection:
    """Select ranked candidates exactly once against an immutable starting ledger."""
    symbols = tuple(candidate.symbol for candidate, _ in candidates)
    if len(symbols) != len(set(symbols)):
        raise ValueError("Portfolio candidates must have unique symbols.")
    if any(
        candidate.symbol != evidence.symbol
        or candidate.bucket != evidence.bucket
        or candidate.closes != evidence.closes
        for candidate, evidence in candidates
    ):
        raise ValueError("Portfolio candidate evidence identity is inconsistent.")

    active_count = seed.active_plan_count
    committed_risk = seed.committed_risk
    committed_notional = seed.committed_notional
    available_cash = seed.available_cash
    available_buying_power = seed.available_buying_power
    evidence_so_far = list(seed.policy_evidence)
    selected: list[str] = []
    skipped: dict[str, tuple[str, ...]] = {}
    correlations: dict[str, dict[str, str]] = {}
    ranks: dict[str, int] = {}

    for candidate, evidence in candidates:
        candidate_correlations: dict[str, str] = {}
        for existing in evidence_so_far:
            correlation = _aligned_evidence_correlation(evidence, existing)
            candidate_correlations[existing.symbol] = (
                "UNAVAILABLE" if correlation is None else str(correlation)
            )
        correlations[candidate.symbol] = candidate_correlations
        reasons = tuple(
            dict.fromkeys(
                (
                    *portfolio_capacity_reasons(
                        active_plan_count=active_count,
                        committed_risk=committed_risk,
                        committed_notional=committed_notional,
                        candidate_risk=candidate.planned_risk,
                        candidate_notional=candidate.maximum_notional,
                        equity=seed.equity,
                        cash=available_cash,
                        buying_power=available_buying_power,
                    ),
                    *incremental_portfolio_policy_reasons(
                        tuple(evidence_so_far), evidence
                    ),
                )
            )
        )
        if reasons:
            skipped[candidate.symbol] = reasons
            continue
        selected.append(candidate.symbol)
        ranks[candidate.symbol] = len(selected)
        active_count += 1
        committed_risk += candidate.planned_risk
        committed_notional += candidate.maximum_notional
        available_cash -= candidate.maximum_notional
        available_buying_power -= candidate.maximum_notional
        evidence_so_far.append(evidence)

    return PortfolioSelection(
        selected_symbols=tuple(selected),
        skipped_reasons=skipped,
        pairwise_correlations=correlations,
        selection_ranks=ranks,
    )


def _aligned_evidence_correlation(
    left: PortfolioPolicyEvidence,
    right: PortfolioPolicyEvidence,
) -> Decimal | None:
    """Correlate only returns from the latest 61 identical market sessions."""
    required = CORRELATION_LOOKBACK_RETURNS + 1
    left_by_session = dict(zip(left.sessions, left.closes, strict=True))
    right_by_session = dict(zip(right.sessions, right.closes, strict=True))
    common = tuple(sorted(set(left_by_session).intersection(right_by_session)))
    if len(common) < required:
        return None
    aligned = common[-required:]
    return return_correlation(
        tuple(left_by_session[session] for session in aligned),
        tuple(right_by_session[session] for session in aligned),
    )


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
        if (
            candidate.bucket == "technology_etf"
            and sum(item.bucket == "technology_etf" for item in selected)
            >= MAX_TECHNOLOGY_ETFS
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
