"""Deterministic daily Paper research universe selection."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

from swing_trading_assistant.sector_classification import SectorClassification

# Legacy 100-name policy (54 reviewed core + up to 46 dynamic). Every signal
# session before WIDE_UNIVERSE_EFFECTIVE_SESSION keeps it, byte for byte.
PAPER_RESEARCH_UNIVERSE_POLICY = "paper-research-dynamic-100-v1"
PAPER_UNAVAILABLE_COVERAGE_POLICY = "paper-research-dynamic-100-v2"
PAPER_RESEARCH_UNIVERSE_SIZE = 100
# W-34 wide policy (docs/reviews/2026-12-w34-wide-universe.md): the same core
# plus up to 246 dynamic names, same eligibility and (liquidity_rank, symbol)
# ordering. "-v1" is a release with complete nomination coverage, "-v2" one
# with recorded PROFILE_UNAVAILABLE nominations, exactly as for the 100 policy.
WIDE_UNIVERSE_POLICY = "paper-research-dynamic-300-v1"
WIDE_UNAVAILABLE_COVERAGE_POLICY = "paper-research-dynamic-300-v2"
WIDE_UNIVERSE_SIZE = 300
# Nominations per wide session: about 57 % of assessed nominations are
# eligible on the host (2026-11-13 on), so 246 places need about 430; 500 keeps
# a margin of several standard deviations so a normal day is not short.
WIDE_DISCOVERY_NOMINATIONS = 500
# Assessments per planner cycle (about one minute apart) for a wide session;
# the legacy policy keeps universe_enrichment.ENRICHMENT_BATCH_SIZE (10).
WIDE_ENRICHMENT_BATCH_SIZE = 50
# A wide release is a full research population only with at least this many
# dynamic names (W-32 style floor: a pool this short points at an upstream
# assessment failure, not a market fact; see paper_universe_coverage).
WIDE_MINIMUM_RESEARCH_DYNAMIC_COUNT = 200
# First signal session released under the wide policy and planned under it.
# PLACEHOLDER: the coordinator sets the first signal session after the W-34
# deploy (one line, on main, before deploy). date(2099, 1, 1) = not active;
# rollback = set it back to date(2099, 1, 1).
WIDE_UNIVERSE_EFFECTIVE_SESSION = date(2026, 12, 2)

# Origin tiers frozen per member (wide releases only). ``dynamic_1_46`` is the
# set of dynamic names the legacy 100 policy would have admitted that session
# from the same dated inputs: its nomination list bounded at 100 before
# eligibility, then eligible candidates by (liquidity_rank, symbol) up to 100
# members. It is derived by running the legacy selector, never a rank cutoff.
ORIGIN_TIER_POLICY = "paper-origin-tier-v1"
ORIGIN_TIER_CORE = "core"
ORIGIN_TIER_LEGACY_DYNAMIC = "dynamic_1_46"
ORIGIN_TIER_WIDE_DYNAMIC = "dynamic_47_246"
ORIGIN_TIERS = (ORIGIN_TIER_CORE, ORIGIN_TIER_LEGACY_DYNAMIC, ORIGIN_TIER_WIDE_DYNAMIC)
DYNAMIC_BUCKET = "dynamic_candidate"
# Owner rule: benchmarks (scorecard: SPY, QQQ, IEF, AGG, BIL) and regime sensors
# (SPY, QQQ, XLK) are never Paper sleeve (Champion) candidates. They stay universe
# members so bars, regime sensing, research populations and universe-release
# hashes are unchanged; the Champion workflow rejects them at admission with
# CHAMPION_EXCLUDED_SYMBOL_REASON, so no plan is ever published for them.
CHAMPION_EXCLUDED_CANDIDATE_SYMBOLS = frozenset({"SPY", "QQQ", "XLK", "IEF", "AGG", "BIL"})
CHAMPION_EXCLUDED_SYMBOL_REASON = "BENCHMARK_OR_SENSOR_SYMBOL_EXCLUDED"
CHAMPION_CANDIDATE_EXCLUSION_POLICY = "benchmark-sensor-exclusion-v1"
# First signal session evaluated under the exclusion. Earlier sessions keep their
# original admission so a partial Champion recompute and every Shadow planning
# replay (verify_planning_run) reproduce the decisions recorded under older code.
CHAMPION_CANDIDATE_EXCLUSION_EFFECTIVE_SESSION = date(2026, 10, 5)


def champion_candidate_excluded(symbol: str, *, signal_session: date) -> bool:
    """True when ``symbol`` may not be a Champion candidate for ``signal_session``."""
    return (
        signal_session >= CHAMPION_CANDIDATE_EXCLUSION_EFFECTIVE_SESSION
        and symbol.strip().upper() in CHAMPION_EXCLUDED_CANDIDATE_SYMBOLS
    )


# N-05 / R-05 canonical-sector policy (W-03). The planner archives and freezes
# the SPDR sector classification for every session from deploy on; from this
# signal session on, Champion evaluations record each member's frozen sector and
# portfolio selection, the publication gate and the claim enforce the
# five-per-sector cap. Earlier sessions keep their original admission (and
# decision hashes) and only record the dry-run admission delta (sessions
# 2026-10-06 .. 2026-10-12).
SECTOR_POLICY_EFFECTIVE_SESSION = date(2026, 10, 13)


def sector_policy_effective(signal_session: date) -> bool:
    return signal_session >= SECTOR_POLICY_EFFECTIVE_SESSION


@dataclass(frozen=True, slots=True)
class UniverseMember:
    """One Paper-universe member: legacy bucket plus frozen canonical sector."""

    symbol: str
    legacy_bucket: str
    classification: SectorClassification

    @property
    def canonical_sector(self) -> str | None:
        return self.classification.canonical_sector


def classified_universe_members(
    buckets: tuple[tuple[str, str], ...],
    classifications: Mapping[str, SectorClassification],
) -> tuple[UniverseMember, ...]:
    """(symbol, legacy_bucket, canonical_sector) for every member, fail-closed."""
    symbols = tuple(symbol for symbol, _ in buckets)
    if len(symbols) != len(set(symbols)) or set(symbols) != set(classifications):
        raise ValueError("Sector classification must cover exactly the universe members.")
    members = []
    for symbol, bucket in buckets:
        classification = classifications[symbol]
        if classification.symbol != symbol or classification.legacy_bucket != bucket:
            raise ValueError("Sector classification identity does not match the member.")
        members.append(UniverseMember(symbol, bucket, classification))
    return tuple(members)


_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,14}\Z")


@dataclass(frozen=True, slots=True)
class PaperUniversePolicy:
    """One versioned daily-universe contract; a release records its version."""

    complete_version: str
    coverage_version: str
    target_size: int
    nomination_limit: int
    enrichment_batch_size: int
    origin_tiers: bool

    def version(self, *, coverage_complete: bool) -> str:
        return self.complete_version if coverage_complete else self.coverage_version

    @property
    def versions(self) -> tuple[str, str]:
        return (self.complete_version, self.coverage_version)


LEGACY_PAPER_UNIVERSE_POLICY = PaperUniversePolicy(
    complete_version=PAPER_RESEARCH_UNIVERSE_POLICY,
    coverage_version=PAPER_UNAVAILABLE_COVERAGE_POLICY,
    target_size=PAPER_RESEARCH_UNIVERSE_SIZE,
    nomination_limit=100,
    enrichment_batch_size=10,
    origin_tiers=False,
)
WIDE_PAPER_UNIVERSE_POLICY = PaperUniversePolicy(
    complete_version=WIDE_UNIVERSE_POLICY,
    coverage_version=WIDE_UNAVAILABLE_COVERAGE_POLICY,
    target_size=WIDE_UNIVERSE_SIZE,
    nomination_limit=WIDE_DISCOVERY_NOMINATIONS,
    enrichment_batch_size=WIDE_ENRICHMENT_BATCH_SIZE,
    origin_tiers=True,
)
PAPER_UNIVERSE_POLICIES = (LEGACY_PAPER_UNIVERSE_POLICY, WIDE_PAPER_UNIVERSE_POLICY)
_POLICY_BY_VERSION = {
    version: policy for policy in PAPER_UNIVERSE_POLICIES for version in policy.versions
}
SUPPORTED_PAPER_UNIVERSE_VERSIONS = tuple(_POLICY_BY_VERSION)


def paper_universe_policy(signal_session: date) -> PaperUniversePolicy:
    """The universe policy a signal session is released (and planned) under."""
    if signal_session >= WIDE_UNIVERSE_EFFECTIVE_SESSION:
        return WIDE_PAPER_UNIVERSE_POLICY
    return LEGACY_PAPER_UNIVERSE_POLICY


def universe_policy_for_version(version: object) -> PaperUniversePolicy:
    """Resolve a recorded release policy version; unknown versions fail closed."""
    if not isinstance(version, str) or version not in _POLICY_BY_VERSION:
        raise ValueError("Unknown Paper universe policy version.")
    return _POLICY_BY_VERSION[version]


@dataclass(frozen=True, slots=True)
class EligibleDynamicCandidate:
    nomination_id: UUID
    assessment_id: UUID
    symbol: str
    liquidity_rank: int


@dataclass(frozen=True, slots=True)
class UniverseOrigins:
    """The release identity and per-member origin tiers frozen into evaluations."""

    policy_version: str
    decision_hash: str
    tiers: Mapping[str, str]

    def member_snapshot(self, symbol: str) -> dict[str, str]:
        tier = self.tiers.get(symbol)
        if tier not in ORIGIN_TIERS:
            raise ValueError("Origin tier cannot be derived for a universe member.")
        return {
            "tier": tier,
            "tier_policy_version": ORIGIN_TIER_POLICY,
            "universe_policy_version": self.policy_version,
            "universe_decision_hash": self.decision_hash,
        }


@dataclass(frozen=True, slots=True)
class PaperResearchUniverse:
    policy_version: str
    signal_session: date
    base_universe_version: str
    symbols: tuple[str, ...]
    buckets: tuple[tuple[str, str], ...]
    core_count: int
    dynamic_count: int
    decision_hash: str
    dynamic_candidates: tuple[EligibleDynamicCandidate, ...]
    unavailable_nominations: tuple[dict[str, Any], ...] = ()
    target_size: int = PAPER_RESEARCH_UNIVERSE_SIZE
    selection_snapshot: Mapping[str, Any] = field(default_factory=dict)
    origin_tiers: tuple[tuple[str, str], ...] = ()
    research_population_complete: bool = False

    @property
    def nomination_coverage_complete(self) -> bool:
        return not self.unavailable_nominations

    @property
    def origins(self) -> UniverseOrigins | None:
        """Frozen tiers for a tiered (wide) release; None for a legacy one."""
        if not self.origin_tiers:
            return None
        return UniverseOrigins(
            policy_version=self.policy_version,
            decision_hash=self.decision_hash,
            tiers=dict(self.origin_tiers),
        )


def _normalized_core(
    core_symbols: tuple[str, ...],
    core_buckets: tuple[tuple[str, str], ...],
    *,
    base_universe_version: str,
    target_size: int,
) -> tuple[tuple[str, ...], dict[str, str]]:
    normalized_core = tuple(symbol.strip().upper() for symbol in core_symbols)
    bucket_map = dict(core_buckets)
    if (
        not base_universe_version.strip()
        or not normalized_core
        or len(normalized_core) > target_size
        or len(normalized_core) != len(set(normalized_core))
        or set(bucket_map) != set(normalized_core)
        or any(_SYMBOL.fullmatch(symbol) is None for symbol in normalized_core)
        or any(not bucket or bucket != bucket.strip().lower() for bucket in bucket_map.values())
    ):
        raise ValueError("Reviewed Core Universe identity is invalid.")
    return normalized_core, bucket_map


def select_dynamic_members(
    normalized_core: tuple[str, ...],
    dynamic_candidates: tuple[EligibleDynamicCandidate, ...],
    *,
    target_size: int,
) -> tuple[EligibleDynamicCandidate, ...]:
    """The selector of every policy: eligible names by (liquidity_rank, symbol)."""
    seen = set(normalized_core)
    ordered_dynamic = sorted(
        dynamic_candidates,
        key=lambda candidate: (candidate.liquidity_rank, candidate.symbol),
    )
    selected: list[EligibleDynamicCandidate] = []
    identities: set[tuple[UUID, UUID]] = set()
    for candidate in ordered_dynamic:
        if len(normalized_core) + len(selected) >= target_size:
            break
        if (
            _SYMBOL.fullmatch(candidate.symbol) is None
            or candidate.symbol != candidate.symbol.strip().upper()
            or candidate.liquidity_rank < 1
            or candidate.symbol in seen
            or (candidate.nomination_id, candidate.assessment_id) in identities
        ):
            raise ValueError("Dynamic universe candidate identity is invalid.")
        seen.add(candidate.symbol)
        identities.add((candidate.nomination_id, candidate.assessment_id))
        selected.append(candidate)
        if len(normalized_core) + len(selected) == target_size:
            break
    return tuple(selected)


def legacy_admitted_dynamic(
    normalized_core: tuple[str, ...],
    dynamic_candidates: tuple[EligibleDynamicCandidate, ...],
) -> tuple[EligibleDynamicCandidate, ...]:
    """Dynamic names the legacy 100 policy admits from the same dated inputs.

    The legacy nomination list is the discovery's first 100 nominations
    (``liquidity_rank`` 1..100: ranks are assigned in the same deterministic
    order, so the wide list's first 100 are exactly the legacy list); the legacy
    selector then runs unchanged on the eligible ones among them.
    """
    legacy = LEGACY_PAPER_UNIVERSE_POLICY
    return select_dynamic_members(
        normalized_core,
        tuple(
            candidate for candidate in dynamic_candidates
            if candidate.liquidity_rank <= legacy.nomination_limit
        ),
        target_size=legacy.target_size,
    )


def build_paper_research_universe(
    *,
    signal_session: date,
    base_universe_version: str,
    core_symbols: tuple[str, ...],
    core_buckets: tuple[tuple[str, str], ...],
    dynamic_candidates: tuple[EligibleDynamicCandidate, ...],
    unavailable_nominations: tuple[dict[str, Any], ...] = (),
    nomination_count: int | None = None,
    policy: PaperUniversePolicy | None = None,
) -> PaperResearchUniverse:
    """Keep every reviewed anchor and fill the remaining slots by liquidity.

    ``policy`` defaults to the policy of ``signal_session``. For the wide
    policy ``dynamic_candidates`` must hold every eligible nomination of the
    session (not a pre-truncated list): the origin tiers are derived from it.
    """
    policy = paper_universe_policy(signal_session) if policy is None else policy
    normalized_core, bucket_map = _normalized_core(
        core_symbols, core_buckets,
        base_universe_version=base_universe_version, target_size=policy.target_size,
    )
    selected = select_dynamic_members(
        normalized_core, dynamic_candidates, target_size=policy.target_size
    )
    symbols = (*normalized_core, *(candidate.symbol for candidate in selected))
    unavailable_symbols = {item["symbol"] for item in unavailable_nominations}
    if unavailable_symbols.intersection(symbols):
        raise ValueError("Unavailable evidence cannot admit a universe member.")
    buckets = (
        *((symbol, bucket_map[symbol]) for symbol in normalized_core),
        *((candidate.symbol, DYNAMIC_BUCKET) for candidate in selected),
    )
    policy_version = policy.version(coverage_complete=not unavailable_nominations)
    tiers: tuple[tuple[str, str], ...] = ()
    if policy.origin_tiers:
        tiers = _origin_tiers(normalized_core, selected, dynamic_candidates)
        snapshot = wide_research_universe_snapshot(
            policy=policy,
            signal_session=signal_session,
            base_universe_version=base_universe_version,
            core_symbols=normalized_core,
            selected=selected,
            tiers=dict(tiers),
            unavailable_nominations=unavailable_nominations,
            nomination_count=nomination_count,
            qualified_dynamic_count=len(dynamic_candidates),
        )
        research_complete = snapshot["research_population_complete"] is True
    else:
        if policy is not LEGACY_PAPER_UNIVERSE_POLICY:
            raise ValueError("Unknown Paper universe policy.")
        snapshot = paper_research_universe_snapshot(
            signal_session=signal_session,
            base_universe_version=base_universe_version,
            core_symbols=normalized_core,
            selected=selected,
            unavailable_nominations=unavailable_nominations,
            nomination_count=nomination_count,
            qualified_dynamic_count=len(dynamic_candidates),
        )
        research_complete = (
            not unavailable_nominations and len(symbols) == policy.target_size
        )
    decision_hash = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return PaperResearchUniverse(
        policy_version=policy_version,
        signal_session=signal_session,
        base_universe_version=base_universe_version,
        symbols=tuple(symbols),
        buckets=tuple(buckets),
        core_count=len(normalized_core),
        dynamic_count=len(selected),
        decision_hash=decision_hash,
        dynamic_candidates=selected,
        unavailable_nominations=unavailable_nominations,
        target_size=policy.target_size,
        selection_snapshot=snapshot,
        origin_tiers=tiers,
        research_population_complete=research_complete,
    )


def _origin_tiers(
    normalized_core: tuple[str, ...],
    selected: tuple[EligibleDynamicCandidate, ...],
    dynamic_candidates: tuple[EligibleDynamicCandidate, ...],
) -> tuple[tuple[str, str], ...]:
    legacy = {candidate.symbol for candidate in legacy_admitted_dynamic(
        normalized_core, dynamic_candidates
    )}
    selected_symbols = [candidate.symbol for candidate in selected]
    if not legacy <= set(selected_symbols):
        # Cannot happen with one ordering; refuse rather than guess a tier.
        raise ValueError("Origin tier cannot be derived: legacy members not selected.")
    return (
        *((symbol, ORIGIN_TIER_CORE) for symbol in normalized_core),
        *(
            (
                symbol,
                ORIGIN_TIER_LEGACY_DYNAMIC if symbol in legacy else ORIGIN_TIER_WIDE_DYNAMIC,
            )
            for symbol in selected_symbols
        ),
    )


def paper_research_universe_snapshot(
    *,
    signal_session: date,
    base_universe_version: str,
    core_symbols: tuple[str, ...],
    selected: tuple[EligibleDynamicCandidate, ...],
    unavailable_nominations: tuple[dict[str, Any], ...] = (),
    nomination_count: int | None = None,
    qualified_dynamic_count: int | None = None,
) -> dict[str, object]:
    """The legacy 100-policy selection snapshot (unchanged since W-13/W-32)."""
    return {
        "schema_version": "1.0",
        "policy_version": (PAPER_UNAVAILABLE_COVERAGE_POLICY if unavailable_nominations
                           else PAPER_RESEARCH_UNIVERSE_POLICY),
        "signal_session": signal_session.isoformat(),
        "base_universe_version": base_universe_version,
        "target_size": PAPER_RESEARCH_UNIVERSE_SIZE,
        "core_symbols": list(core_symbols),
        "dynamic_members": [
            {
                "symbol": candidate.symbol,
                "liquidity_rank": candidate.liquidity_rank,
                "nomination_id": str(candidate.nomination_id),
                "assessment_id": str(candidate.assessment_id),
            }
            for candidate in selected
        ],
        "paper_authority": True,
        "live_authority": False,
        **({
            "selection_processing_complete": True,
            "nomination_coverage_complete": False,
            "unavailable_nominations": list(unavailable_nominations),
            "unavailable_count": len(unavailable_nominations),
            "nomination_count": nomination_count,
            "qualified_dynamic_count": qualified_dynamic_count,
            "pending_count": 0,
            "selected_count": len(core_symbols) + len(selected),
            "target_gap": PAPER_RESEARCH_UNIVERSE_SIZE - len(core_symbols) - len(selected),
            "disposition_policy_version": "profile-unavailable-v1",
        } if unavailable_nominations else {}),
    }


def build_evidence_snapshot(
    snapshot: Mapping[str, Any],
    *,
    activation_event_id: str,
    source_identity: Mapping[str, str],
) -> dict[str, object]:
    """W-47 Part B (B-3, Q8): the hashed snapshot of an evidence-only release.

    The publication snapshot builders write ``"paper_authority": True``; an evidence
    release expresses disabled entry authority instead: the same selection facts, no
    ``paper_authority`` key, ``entry_authority_state: DISABLED``, the dated FROZEN
    activation row and the five-field source identity (19.9.1). Its sha256 is the
    evidence release's decision hash.
    """
    evidence = {
        key: value for key, value in snapshot.items()
        if key not in {"paper_authority", "live_authority"}
    }
    if "entry_authority_state" in evidence or "source_identity" in evidence:
        raise ValueError("Snapshot is already an evidence snapshot.")
    evidence["live_authority"] = False
    evidence["entry_authority_state"] = "DISABLED"
    evidence["activation_event_id"] = str(activation_event_id)
    evidence["source_identity"] = {str(key): str(value) for key, value in source_identity.items()}
    return evidence


def wide_research_population_complete(
    *,
    core_count: int,
    dynamic_count: int,
    qualified_dynamic_count: int,
    legacy_dynamic_count: int,
    coverage_complete: bool,
) -> bool:
    """Complete-release rule for a wide release (research, Shadow, trials).

    Operationally every processed release is usable; as a full research
    population a wide release also needs: complete nomination coverage; every
    eligible nomination admitted up to the target (a short pool is the
    market's, not the selector's); at least WIDE_MINIMUM_RESEARCH_DYNAMIC_COUNT
    dynamic names; and a full legacy tier (the legacy policy would itself have
    released a full 100-name population that day).
    """
    wide = WIDE_PAPER_UNIVERSE_POLICY
    legacy = LEGACY_PAPER_UNIVERSE_POLICY
    return (
        coverage_complete
        and dynamic_count == min(wide.target_size - core_count, qualified_dynamic_count)
        and dynamic_count >= WIDE_MINIMUM_RESEARCH_DYNAMIC_COUNT
        and legacy_dynamic_count == legacy.target_size - core_count
    )


def wide_research_universe_snapshot(
    *,
    policy: PaperUniversePolicy,
    signal_session: date,
    base_universe_version: str,
    core_symbols: tuple[str, ...],
    selected: tuple[EligibleDynamicCandidate, ...],
    tiers: Mapping[str, str],
    unavailable_nominations: tuple[dict[str, Any], ...] = (),
    nomination_count: int | None = None,
    qualified_dynamic_count: int,
) -> dict[str, object]:
    """Selection snapshot of a tiered (wide) release; every member's tier is frozen."""
    coverage_complete = not unavailable_nominations
    legacy_dynamic_count = sum(
        tiers[candidate.symbol] == ORIGIN_TIER_LEGACY_DYNAMIC for candidate in selected
    )
    return {
        "schema_version": "1.0",
        "policy_version": policy.version(coverage_complete=coverage_complete),
        "signal_session": signal_session.isoformat(),
        "base_universe_version": base_universe_version,
        "target_size": policy.target_size,
        "core_symbols": list(core_symbols),
        "dynamic_members": [
            {
                "symbol": candidate.symbol,
                "liquidity_rank": candidate.liquidity_rank,
                "nomination_id": str(candidate.nomination_id),
                "assessment_id": str(candidate.assessment_id),
                "origin_tier": tiers[candidate.symbol],
            }
            for candidate in selected
        ],
        "paper_authority": True,
        "live_authority": False,
        "origin_tier_policy": {
            "version": ORIGIN_TIER_POLICY,
            "core_tier": ORIGIN_TIER_CORE,
            "legacy_tier": ORIGIN_TIER_LEGACY_DYNAMIC,
            "wide_tier": ORIGIN_TIER_WIDE_DYNAMIC,
            "legacy_policy_version": PAPER_RESEARCH_UNIVERSE_POLICY,
            "legacy_target_size": LEGACY_PAPER_UNIVERSE_POLICY.target_size,
            "legacy_nomination_limit": LEGACY_PAPER_UNIVERSE_POLICY.nomination_limit,
        },
        "legacy_dynamic_count": legacy_dynamic_count,
        "nomination_limit": policy.nomination_limit,
        "nomination_count": nomination_count,
        "qualified_dynamic_count": qualified_dynamic_count,
        "selected_count": len(core_symbols) + len(selected),
        "target_gap": policy.target_size - len(core_symbols) - len(selected),
        "minimum_research_dynamic_count": WIDE_MINIMUM_RESEARCH_DYNAMIC_COUNT,
        "research_population_complete": wide_research_population_complete(
            core_count=len(core_symbols),
            dynamic_count=len(selected),
            qualified_dynamic_count=qualified_dynamic_count,
            legacy_dynamic_count=legacy_dynamic_count,
            coverage_complete=coverage_complete,
        ),
        "selection_processing_complete": True,
        "nomination_coverage_complete": coverage_complete,
        "unavailable_nominations": list(unavailable_nominations),
        "unavailable_count": len(unavailable_nominations),
        "pending_count": 0,
        **({"disposition_policy_version": "profile-unavailable-v1"}
           if unavailable_nominations else {}),
    }


def verified_origin_tiers(snapshot: Mapping[str, Any]) -> dict[str, str]:
    """Every member's tier from a wide release snapshot, re-derived and checked.

    The legacy-tier members must be exactly what the legacy selector admits
    from the snapshot's own members: the first ``min(100 - core, members with
    liquidity_rank <= 100)`` dynamic members in (liquidity_rank, symbol) order.
    (Every eligible nomination of rank <= 100 precedes every later one, and the
    wide selector admits a prefix of the same order.) Raises ValueError.
    """
    policy = universe_policy_for_version(snapshot.get("policy_version"))
    core = snapshot.get("core_symbols")
    dynamic = snapshot.get("dynamic_members")
    tier_policy = snapshot.get("origin_tier_policy")
    if (
        not policy.origin_tiers
        or not isinstance(core, list)
        or not isinstance(dynamic, list)
        or not isinstance(tier_policy, Mapping)
        or tier_policy.get("version") != ORIGIN_TIER_POLICY
        or any(not isinstance(item, Mapping) for item in dynamic)
    ):
        raise ValueError("Origin tier evidence is unavailable.")
    order = [(item.get("liquidity_rank"), item.get("symbol")) for item in dynamic]
    if any(type(rank) is not int or not isinstance(symbol, str) for rank, symbol in order):
        raise ValueError("Origin tier evidence is invalid.")
    if order != sorted(order):
        raise ValueError("Origin tier evidence is not in selection order.")
    legacy = LEGACY_PAPER_UNIVERSE_POLICY
    within_legacy_list = sum(rank <= legacy.nomination_limit for rank, _ in order)
    legacy_count = min(legacy.target_size - len(core), within_legacy_list)
    tiers: dict[str, str] = {}
    for symbol in core:
        if not isinstance(symbol, str) or symbol in tiers:
            raise ValueError("Origin tier evidence is invalid.")
        tiers[symbol] = ORIGIN_TIER_CORE
    for index, item in enumerate(dynamic):
        expected = (
            ORIGIN_TIER_LEGACY_DYNAMIC if index < legacy_count else ORIGIN_TIER_WIDE_DYNAMIC
        )
        symbol = item["symbol"]
        if item.get("origin_tier") != expected or symbol in tiers:
            raise ValueError("Origin tier evidence does not reproduce.")
        tiers[symbol] = expected
    if snapshot.get("legacy_dynamic_count") != legacy_count:
        raise ValueError("Origin tier evidence does not reproduce.")
    return tiers
