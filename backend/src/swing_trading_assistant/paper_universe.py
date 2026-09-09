"""Deterministic daily Paper research universe selection."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from uuid import UUID

PAPER_RESEARCH_UNIVERSE_POLICY = "paper-research-dynamic-100-v1"
PAPER_RESEARCH_UNIVERSE_SIZE = 100
DYNAMIC_BUCKET = "dynamic_candidate"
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


def build_paper_research_universe(
    *,
    signal_session: date,
    base_universe_version: str,
    core_symbols: tuple[str, ...],
    core_buckets: tuple[tuple[str, str], ...],
    dynamic_candidates: tuple[EligibleDynamicCandidate, ...],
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
    buckets = (
        *((symbol, bucket_map[symbol]) for symbol in normalized_core),
        *((candidate.symbol, DYNAMIC_BUCKET) for candidate in selected),
    )
    snapshot = paper_research_universe_snapshot(
        signal_session=signal_session,
        base_universe_version=base_universe_version,
        core_symbols=normalized_core,
        selected=tuple(selected),
    )
    decision_hash = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return PaperResearchUniverse(
        policy_version=PAPER_RESEARCH_UNIVERSE_POLICY,
        signal_session=signal_session,
        base_universe_version=base_universe_version,
        symbols=tuple(symbols),
        buckets=tuple(buckets),
        core_count=len(normalized_core),
        dynamic_count=len(selected),
        decision_hash=decision_hash,
        dynamic_candidates=tuple(selected),
    )


def paper_research_universe_snapshot(
    *,
    signal_session: date,
    base_universe_version: str,
    core_symbols: tuple[str, ...],
    selected: tuple[EligibleDynamicCandidate, ...],
) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "policy_version": PAPER_RESEARCH_UNIVERSE_POLICY,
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
    }
