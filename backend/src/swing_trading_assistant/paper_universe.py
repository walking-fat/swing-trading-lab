"""Deterministic daily Paper research universe selection."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from swing_trading_assistant.sector_classification import SectorClassification

PAPER_RESEARCH_UNIVERSE_POLICY = "paper-research-dynamic-100-v1"
PAPER_UNAVAILABLE_COVERAGE_POLICY = "paper-research-dynamic-100-v2"
PAPER_RESEARCH_UNIVERSE_SIZE = 100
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
# Deploy constraint: the planner must run this code before it starts this session;
# if the deploy slips, move the date forward before deploying.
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
# decision hashes) and only record the dry-run admission delta. Deploy
# constraint: the planner must run this code before it starts this session. The
# release deploys the night of 2026-10-05, so sessions 10-06, 10-07, 10-08,
# 10-09 and 10-12 record legacy-vs-sector deltas before the cap applies.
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
class EligibleDynamicCandidate:
    nomination_id: UUID
    assessment_id: UUID
    symbol: str
    liquidity_rank: int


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

    @property
    def nomination_coverage_complete(self) -> bool:
        return not self.unavailable_nominations


def build_paper_research_universe(
    *,
    signal_session: date,
    base_universe_version: str,
    core_symbols: tuple[str, ...],
    core_buckets: tuple[tuple[str, str], ...],
    dynamic_candidates: tuple[EligibleDynamicCandidate, ...],
    unavailable_nominations: tuple[dict[str, Any], ...] = (),
    nomination_count: int | None = None,
) -> PaperResearchUniverse:
    """Keep every reviewed anchor and fill the remaining 100 slots by liquidity."""
    normalized_core = tuple(symbol.strip().upper() for symbol in core_symbols)
    bucket_map = dict(core_buckets)
    if (
        not base_universe_version.strip()
        or not normalized_core
        or len(normalized_core) > PAPER_RESEARCH_UNIVERSE_SIZE
        or len(normalized_core) != len(set(normalized_core))
        or set(bucket_map) != set(normalized_core)
        or any(_SYMBOL.fullmatch(symbol) is None for symbol in normalized_core)
        or any(not bucket or bucket != bucket.strip().lower() for bucket in bucket_map.values())
    ):
        raise ValueError("Reviewed Core Universe identity is invalid.")

    seen = set(normalized_core)
    ordered_dynamic = sorted(
        dynamic_candidates,
        key=lambda candidate: (candidate.liquidity_rank, candidate.symbol),
    )
    selected: list[EligibleDynamicCandidate] = []
    identities: set[tuple[UUID, UUID]] = set()
    for candidate in ordered_dynamic:
        if len(normalized_core) + len(selected) >= PAPER_RESEARCH_UNIVERSE_SIZE:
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
        if len(normalized_core) + len(selected) == PAPER_RESEARCH_UNIVERSE_SIZE:
            break

    symbols = (*normalized_core, *(candidate.symbol for candidate in selected))
    unavailable_symbols = {item["symbol"] for item in unavailable_nominations}
    if unavailable_symbols.intersection(symbols):
        raise ValueError("Unavailable evidence cannot admit a universe member.")
    buckets = (
        *((symbol, bucket_map[symbol]) for symbol in normalized_core),
        *((candidate.symbol, DYNAMIC_BUCKET) for candidate in selected),
    )
    snapshot = paper_research_universe_snapshot(
        signal_session=signal_session,
        base_universe_version=base_universe_version,
        core_symbols=normalized_core,
        selected=tuple(selected),
        unavailable_nominations=unavailable_nominations,
        nomination_count=nomination_count,
        qualified_dynamic_count=len(dynamic_candidates),
    )
    decision_hash = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return PaperResearchUniverse(
        policy_version=(PAPER_UNAVAILABLE_COVERAGE_POLICY if unavailable_nominations
                        else PAPER_RESEARCH_UNIVERSE_POLICY),
        signal_session=signal_session,
        base_universe_version=base_universe_version,
        symbols=tuple(symbols),
        buckets=tuple(buckets),
        core_count=len(normalized_core),
        dynamic_count=len(selected),
        decision_hash=decision_hash,
        dynamic_candidates=tuple(selected),
        unavailable_nominations=unavailable_nominations,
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
