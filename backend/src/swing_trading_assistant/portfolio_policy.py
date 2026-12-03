"""Deterministic bounded-capacity policy for Champion Paper candidates."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal

from swing_trading_assistant.paper_universe import DYNAMIC_BUCKET
from swing_trading_assistant.sector_classification import (
    CANONICAL_SECTORS,
    TECHNOLOGY_ETF_BUCKET,
    UNKNOWN_SECTOR,
)

MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION = Decimal("1.00")
MAX_POSITIONS_PER_BUCKET = 5
MAX_TECHNOLOGY_ETFS = 2
# N-05 / R-05: at most five positions per canonical sector (lower-case SPDR
# sector-ETF id) counted across core and dynamic names; UNKNOWN names share one
# "unknown" group under the same cap. Applies only to a candidate that carries
# a frozen sector (published under the sector policy); legacy plans keep the
# legacy rules for their whole life.
MAX_POSITIONS_PER_SECTOR = 5
SECTOR_CONCENTRATION_REASON = "PORTFOLIO_SECTOR_CONCENTRATION_LIMIT"
# DYNAMIC_BUCKET is the legacy single bucket of every dynamic name. Under the
# sector policy a dynamic candidate is bounded by its sector cap (or the
# five-name unknown group) instead of this bucket's cap; core buckets keep
# MAX_POSITIONS_PER_BUCKET.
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
    # Risk-budget and notional-cap multiplier in a YELLOW regime (GREEN: 1.00;
    # RED blocks entries). 0.50 for 12-v1, 15-v2 and 20-v3 (and so for every
    # research, replay, Shadow and B0 path through the pinned 15-v2); 1.00 for
    # 40-v4 (W-34 amendment, two-model section 9, 2026-12-01) and 40-v5 (W-36).
    yellow_regime_multiplier: Decimal = YELLOW_REGIME_SIZING_MULTIPLIER

    def regime_multiplier(self, regime_value: str) -> Decimal:
        """GREEN 1.00, YELLOW this policy's multiplier; anything else refuses."""
        if regime_value == "GREEN":
            return Decimal("1.00")
        if regime_value == "YELLOW":
            return self.yellow_regime_multiplier
        raise ValueError("Sizing requires an entry-eligible regime.")

    def limits_snapshot(self) -> dict[str, object]:
        """Exact `portfolio_selection.limits` evidence written at planning time.

        The YELLOW multiplier key appears only for a policy whose multiplier is
        not the historical 0.50, so earlier policies' evidence (and the worker's
        equality check against it) is byte-identical.
        """
        snapshot: dict[str, object] = {
            "active_or_pending_positions": self.active_or_pending_positions,
            "portfolio_planned_risk_fraction": str(self.portfolio_planned_risk_fraction),
            "portfolio_gross_notional_fraction": str(MAX_PORTFOLIO_GROSS_NOTIONAL_FRACTION),
            "positions_per_bucket": MAX_POSITIONS_PER_BUCKET,
            "technology_etfs": MAX_TECHNOLOGY_ETFS,
            "correlation_lookback_returns": CORRELATION_LOOKBACK_RETURNS,
            "maximum_pairwise_correlation": str(MAX_PAIRWISE_CORRELATION),
        }
        if self.yellow_regime_multiplier != YELLOW_REGIME_SIZING_MULTIPLIER:
            snapshot["yellow_regime_multiplier"] = str(self.yellow_regime_multiplier)
        return snapshot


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
# W-24 larger Paper envelope (owner request 2026-11-11; docs/19 §4 "2x sizing"
# replay row plus five slots). New Champion Paper plans only, from
# SIZING_V3_EFFECTIVE_SESSION on; see docs/reviews/2026-11-w24-sizing-v3.md.
PAPER_RESEARCH_20_SLOT_POLICY = PaperSizingPolicy(
    version="champion-paper-research-20-v3",
    per_trade_risk_fraction=Decimal("0.010"),
    single_plan_notional_fraction=Decimal("0.30"),
    active_or_pending_positions=20,
    portfolio_planned_risk_fraction=Decimal("0.12"),
)
# W-34 Paper envelope for the wide (300-name) universe (two-model outcome
# 2026-12-01, docs/reviews/2026-12-01-paper-evidence-rate.md sections 8 and 9):
# 40 slots, 0.5 % risk per trade, 10 % single-plan notional cap, 12 % planned
# risk, and a YELLOW multiplier of 1.00 (section 9: 0.5 % in YELLOW and GREEN
# alike; RED still blocks). Gross cap, correlation, sector cap 5 and the
# five-name unknown group unchanged. New Champion Paper plans only, from
# SIZING_V4_EFFECTIVE_SESSION on; see docs/reviews/2026-12-w34-wide-universe.md.
PAPER_RESEARCH_40_SLOT_POLICY = PaperSizingPolicy(
    version="champion-paper-research-40-v4",
    per_trade_risk_fraction=Decimal("0.005"),
    single_plan_notional_fraction=Decimal("0.10"),
    active_or_pending_positions=40,
    portfolio_planned_risk_fraction=Decimal("0.12"),
    yellow_regime_multiplier=Decimal("1.00"),
)
# W-36 Paper envelope (two-model concurrence 2026-12-02, section 12 of
# docs/reviews/2026-12-01-paper-evidence-rate.md; owner approved 2026-12-02,
# owner-decisions "Accounts and roadmap"): 40-v4 with ONE change, the
# single-plan notional cap 10 % -> 2.5 %, so 40 slots and the 100 % gross
# cap are reached together (40 x 2.5 %).
# Everything else is 40-v4's (0.5 % risk per trade, 40 slots, 12 % planned
# risk, YELLOW multiplier 1.00, gross cap, correlation, sector cap 5). New
# Champion Paper plans only, from SIZING_V5_EFFECTIVE_SESSION on; see
# docs/reviews/2026-12-w36-sizing-v5.md. The cap value is the one line below.
PAPER_RESEARCH_40_SLOT_V5_POLICY = replace(
    PAPER_RESEARCH_40_SLOT_POLICY,
    version="champion-paper-research-40-v5",
    single_plan_notional_fraction=Decimal("0.025"),
)
# Research, replay and Shadow sizing is pinned to 15-v2 (backtest constants and
# replay evidence, Shadow program payload hashes, generation-1 B0 ledgers). It
# never follows the Champion switch below.
RESEARCH_SIZING_POLICY = PAPER_DATA_VOLUME_15_SLOT_POLICY
# Deprecated alias kept for existing imports; it is the pinned research policy,
# NOT the Champion policy in force (use champion_sizing_policy(signal_session)).
CURRENT_SIZING_POLICY = RESEARCH_SIZING_POLICY
SIZING_POLICIES: dict[str, PaperSizingPolicy] = {
    policy.version: policy
    for policy in (
        LEGACY_12_SLOT_POLICY,
        PAPER_DATA_VOLUME_15_SLOT_POLICY,
        PAPER_RESEARCH_20_SLOT_POLICY,
        PAPER_RESEARCH_40_SLOT_POLICY,
        PAPER_RESEARCH_40_SLOT_V5_POLICY,
    )
}
# Identity of the CHAMPION_PAPER `portfolios` row (set by migration 0038) and the
# tag inside every commitment-ledger snapshot hash. It is portfolio metadata, not
# the limits in force: it stays 15-v2 across the W-24 switch so no stored row or
# ledger hash changes. Limits come from champion_sizing_policy() (planner) and
# claim_limits_policy() (claim gate); a plan's own sizing from its recorded version.
CHAMPION_PORTFOLIO_POLICY_VERSION = PAPER_DATA_VOLUME_15_SLOT_POLICY.version
ACCEPTED_PLAN_POLICY_VERSIONS = frozenset(SIZING_POLICIES)
# Research/Shadow (pinned 15-v2) limits. Champion code must not read these.
MAX_ACTIVE_OR_PENDING_POSITIONS = RESEARCH_SIZING_POLICY.active_or_pending_positions
MAX_PORTFOLIO_PLANNED_RISK_FRACTION = RESEARCH_SIZING_POLICY.portfolio_planned_risk_fraction

# First Champion signal session planned under 20-v3: the first signal session
# after the W-24 deploy (owner decision 2026-11-11, docs/owner-decisions.md).
# Deployed 2026-11-12 PT after that session's planner cut (published 15-v2),
# so 20-v3 starts at signal session 2026-11-13. Plans for earlier sessions stay
# 15-v2. This is the single line to edit; rollback = set it back to
# date(2099, 1, 1).
SIZING_V3_EFFECTIVE_SESSION = date(2026, 11, 13)
# First Champion signal session planned under 40-v4 (W-34). PLACEHOLDER: the
# coordinator sets the first signal session after the W-34 deploy (one line, on
# main, before deploy; normally the same date as
# paper_universe.WIDE_UNIVERSE_EFFECTIVE_SESSION). date(2099, 1, 1) = not
# active; rollback = set it back to date(2099, 1, 1).
SIZING_V4_EFFECTIVE_SESSION = date(2026, 12, 2)
# First Champion signal session planned under 40-v5 (W-36): the first signal
# session whose planner cut starts after the W-36 deploy (deploy 2026-12-03
# after that session's cut). Must be after
# SIZING_V4_EFFECTIVE_SESSION. date(2099, 1, 1) = not active; rollback = set it
# back to date(2099, 1, 1).
SIZING_V5_EFFECTIVE_SESSION = date(2026, 12, 4)


def champion_sizing_policy(signal_session: date) -> PaperSizingPolicy:
    """The sizing/capacity policy a new Champion Paper plan is published under.

    15-v2 before ``SIZING_V3_EFFECTIVE_SESSION``, 20-v3 from it, 40-v4 from
    ``SIZING_V4_EFFECTIVE_SESSION``, 40-v5 from ``SIZING_V5_EFFECTIVE_SESSION``.
    Published plans keep the version recorded on them for life
    (``sizing_policy``).
    """
    if signal_session >= SIZING_V5_EFFECTIVE_SESSION:
        return PAPER_RESEARCH_40_SLOT_V5_POLICY
    if signal_session >= SIZING_V4_EFFECTIVE_SESSION:
        return PAPER_RESEARCH_40_SLOT_POLICY
    if signal_session >= SIZING_V3_EFFECTIVE_SESSION:
        return PAPER_RESEARCH_20_SLOT_POLICY
    return PAPER_DATA_VOLUME_15_SLOT_POLICY


# Coexistence rule (W-24) for the Champion ENTRY claim, the candidate gate, the
# publication holdings gate and the worker's lifecycle gate: a candidate plan is
# admitted under the portfolio limits (slots, aggregate planned risk) of the
# Champion policy in force for the signal session it was published for, as
# recorded on the plan; every committed plan counts at its own recorded size.
# 15-v2 plans and legacy 12-v1 plans (claimed under 15-v2 limits since T5) map to
# 15-v2; 20-v3 plans to 20-v3; 40-v4 plans (W-34) to 40-v4; 40-v5 plans (W-36)
# to 40-v5. 40-v4 and 40-v5 share every portfolio limit (slots, planned risk,
# gross cap); they differ only in the single-plan notional cap, which sizes a
# new plan and is never re-applied to a committed one. An unknown version is
# already rejected by the gate (PORTFOLIO_PLAN_POLICY_VERSION_UNACCEPTED) and
# gets the 15-v2 limits.
_CLAIM_LIMITS_BY_PLAN_VERSION: dict[str, PaperSizingPolicy] = {
    LEGACY_12_SLOT_POLICY.version: PAPER_DATA_VOLUME_15_SLOT_POLICY,
    PAPER_DATA_VOLUME_15_SLOT_POLICY.version: PAPER_DATA_VOLUME_15_SLOT_POLICY,
    PAPER_RESEARCH_20_SLOT_POLICY.version: PAPER_RESEARCH_20_SLOT_POLICY,
    PAPER_RESEARCH_40_SLOT_POLICY.version: PAPER_RESEARCH_40_SLOT_POLICY,
    PAPER_RESEARCH_40_SLOT_V5_POLICY.version: PAPER_RESEARCH_40_SLOT_V5_POLICY,
}
# Most active plans any accepted envelope admits (commitment-ledger read bound).
MAX_CHAMPION_ACTIVE_OR_PENDING_POSITIONS = max(
    policy.active_or_pending_positions for policy in _CLAIM_LIMITS_BY_PLAN_VERSION.values()
)


def claim_limits_policy(plan_policy_version: object) -> PaperSizingPolicy:
    """Portfolio limits a Champion candidate is claimed under (coexistence rule)."""
    if isinstance(plan_policy_version, str):
        return _CLAIM_LIMITS_BY_PLAN_VERSION.get(
            plan_policy_version, PAPER_DATA_VOLUME_15_SLOT_POLICY
        )
    return PAPER_DATA_VOLUME_15_SLOT_POLICY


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
    policy: PaperSizingPolicy = RESEARCH_SIZING_POLICY,
) -> tuple[str, ...]:
    """Shared numeric limits for actual Paper and independent Shadow claims.

    ``policy`` supplies the slot and aggregate planned-risk limits. Shadow and
    research callers keep the pinned research default; Champion callers pass
    the policy of the coexistence rule (``claim_limits_policy``) or the
    session's ``champion_sizing_policy``.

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
    if active_plan_count >= policy.active_or_pending_positions:
        reasons.append("PORTFOLIO_SLOT_LIMIT")
    if committed_risk + candidate_risk > equity * policy.portfolio_planned_risk_fraction:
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


def validate_frozen_sector(value: object) -> str | None:
    """A frozen plan sector: a canonical id, ``unknown``, or None (not classified)."""
    if value is None:
        return None
    if not isinstance(value, str) or (
        value not in CANONICAL_SECTORS and value != UNKNOWN_SECTOR
    ):
        raise ValueError("Frozen canonical sector is invalid.")
    return value


def effective_sector(bucket: str, frozen_sector: str | None) -> str | None:
    """Sector group an existing commitment occupies.

    A plan's frozen sector is used exactly as recorded at publication. A plan
    published before the sector policy has none: a legacy dynamic plan stays in
    the five-name dynamic/unknown group; a legacy core or ETF plan is counted by
    its legacy bucket rules only and is never assigned a sector after the fact.
    """
    if frozen_sector is not None:
        return frozen_sector
    return UNKNOWN_SECTOR if bucket == DYNAMIC_BUCKET else None


def sector_concentration_reasons(
    existing: Sequence[tuple[str, str | None]],
    *,
    candidate_sector: str | None,
) -> tuple[str, ...]:
    """Five-per-canonical-sector cap over ``(bucket, frozen_sector)`` commitments."""
    if validate_frozen_sector(candidate_sector) is None:
        return ()
    occupied = sum(
        effective_sector(bucket, validate_frozen_sector(sector)) == candidate_sector
        for bucket, sector in existing
    )
    return (SECTOR_CONCENTRATION_REASON,) if occupied >= MAX_POSITIONS_PER_SECTOR else ()


def _bucket_cap_applies(bucket: str, candidate_sector: str | None) -> bool:
    """Legacy core buckets always; the shared dynamic bucket only for legacy plans."""
    return not (candidate_sector is not None and bucket == DYNAMIC_BUCKET)


def incremental_portfolio_policy_reasons(
    existing: tuple[PortfolioPolicyEvidence, ...],
    candidate: PortfolioPolicyEvidence,
    *,
    existing_sectors: tuple[str | None, ...] | None = None,
    candidate_sector: str | None = None,
) -> tuple[str, ...]:
    """Return deterministic cross-session concentration/correlation violations.

    ``candidate_sector`` is the candidate's frozen canonical sector (None: the
    candidate predates the sector policy or is an unclassified ETF, and exactly
    the legacy rules apply). ``existing_sectors`` aligns with ``existing``.
    """
    symbols = tuple(item.symbol for item in existing)
    if len(symbols) != len(set(symbols)):
        raise ValueError("Existing portfolio-policy symbols must be unique.")
    sectors = (None,) * len(existing) if existing_sectors is None else existing_sectors
    if len(sectors) != len(existing):
        raise ValueError("Existing portfolio-policy sectors are incomplete.")
    candidate_sector = validate_frozen_sector(candidate_sector)
    reasons: list[str] = []
    if candidate.symbol in symbols:
        reasons.append("PORTFOLIO_SYMBOL_DUPLICATE")
    if _bucket_cap_applies(candidate.bucket, candidate_sector) and sum(
        item.bucket == candidate.bucket for item in existing
    ) >= MAX_POSITIONS_PER_BUCKET:
        reasons.append("PORTFOLIO_BUCKET_CONCENTRATION_LIMIT")
    if candidate.bucket == TECHNOLOGY_ETF_BUCKET and sum(
        item.bucket == TECHNOLOGY_ETF_BUCKET for item in existing
    ) >= MAX_TECHNOLOGY_ETFS:
        reasons.append("PORTFOLIO_ETF_OVERLAP_LIMIT")
    reasons.extend(
        sector_concentration_reasons(
            tuple(zip((item.bucket for item in existing), sectors, strict=True)),
            candidate_sector=candidate_sector,
        )
    )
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
    candidate_sectors: Mapping[str, str | None] | None = None,
    seed_sectors: tuple[str | None, ...] | None = None,
    policy: PaperSizingPolicy = RESEARCH_SIZING_POLICY,
) -> PortfolioSelection:
    """Select ranked candidates exactly once against an immutable starting ledger.

    ``candidate_sectors`` maps a candidate symbol to its canonical sector (absent
    or None: legacy rules only); ``seed_sectors`` aligns with the seed evidence.
    ``policy`` supplies the slot and planned-risk limits (research default).
    """
    symbols = tuple(candidate.symbol for candidate, _ in candidates)
    if len(symbols) != len(set(symbols)):
        raise ValueError("Portfolio candidates must have unique symbols.")
    sectors_so_far: list[str | None] = list(
        (None,) * len(seed.policy_evidence) if seed_sectors is None else seed_sectors
    )
    if len(sectors_so_far) != len(seed.policy_evidence):
        raise ValueError("Portfolio selection seed sectors are incomplete.")
    sector_by_symbol = dict(candidate_sectors or {})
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
                        policy=policy,
                    ),
                    *incremental_portfolio_policy_reasons(
                        tuple(evidence_so_far),
                        evidence,
                        existing_sectors=tuple(sectors_so_far),
                        candidate_sector=sector_by_symbol.get(candidate.symbol),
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
        sectors_so_far.append(sector_by_symbol.get(candidate.symbol))

    return PortfolioSelection(
        selected_symbols=tuple(selected),
        skipped_reasons=skipped,
        pairwise_correlations=correlations,
        selection_ranks=ranks,
    )


@dataclass(frozen=True, slots=True)
class SectorPolicyAdmissionDelta:
    """Same ranked candidates selected under the legacy and the sector policy."""

    legacy_selected: tuple[str, ...]
    sector_selected: tuple[str, ...]
    newly_blocked: dict[str, tuple[str, ...]]
    newly_allowed: tuple[str, ...]
    sector_counts: dict[str, int]

    def snapshot(self) -> dict[str, object]:
        return {
            "legacy_selected": list(self.legacy_selected),
            "sector_selected": list(self.sector_selected),
            "newly_blocked": {key: list(value) for key, value in self.newly_blocked.items()},
            "newly_allowed": list(self.newly_allowed),
            "sector_counts": dict(self.sector_counts),
        }


def sector_policy_admission_delta(
    candidates: tuple[tuple[PortfolioCandidate, PortfolioPolicyEvidence], ...],
    *,
    seed: PortfolioSelectionSeed,
    candidate_sectors: Mapping[str, str | None],
    seed_sectors: tuple[str | None, ...] | None = None,
    policy: PaperSizingPolicy = RESEARCH_SIZING_POLICY,
) -> SectorPolicyAdmissionDelta:
    """Dry-run the sector policy against the legacy policy on one ranked population.

    Pure and side-effect free: it changes no selection, plan or snapshot. The
    planner records it per session before the policy takes effect, so the
    admission change can be measured on real populations first.
    """
    legacy = select_ranked_portfolio_candidates(candidates, seed=seed, policy=policy)
    sector = select_ranked_portfolio_candidates(
        candidates,
        seed=seed,
        candidate_sectors=candidate_sectors,
        seed_sectors=seed_sectors,
        policy=policy,
    )
    legacy_set = set(legacy.selected_symbols)
    sector_set = set(sector.selected_symbols)
    counts: dict[str, int] = {}
    for symbol in sector.selected_symbols:
        group = effective_sector(
            next(item.bucket for item, _ in candidates if item.symbol == symbol),
            validate_frozen_sector(candidate_sectors.get(symbol)),
        )
        if group is not None:
            counts[group] = counts.get(group, 0) + 1
    return SectorPolicyAdmissionDelta(
        legacy_selected=legacy.selected_symbols,
        sector_selected=sector.selected_symbols,
        newly_blocked={
            symbol: sector.skipped_reasons.get(symbol, ())
            for symbol in legacy.selected_symbols
            if symbol not in sector_set
        },
        newly_allowed=tuple(
            symbol for symbol in sector.selected_symbols if symbol not in legacy_set
        ),
        sector_counts=dict(sorted(counts.items())),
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
