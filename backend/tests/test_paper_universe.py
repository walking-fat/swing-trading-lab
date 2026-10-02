from datetime import date
from uuid import UUID

import pytest

from swing_trading_assistant.paper_universe import (
    CHAMPION_CANDIDATE_EXCLUSION_EFFECTIVE_SESSION,
    CHAMPION_EXCLUDED_CANDIDATE_SYMBOLS,
    PAPER_RESEARCH_UNIVERSE_SIZE,
    EligibleDynamicCandidate,
    build_paper_research_universe,
    champion_candidate_excluded,
)


def test_ps_084_benchmark_and_sensor_symbols_are_excluded_from_the_effective_session() -> None:
    assert sorted(CHAMPION_EXCLUDED_CANDIDATE_SYMBOLS) == [
        "AGG", "BIL", "IEF", "QQQ", "SPY", "XLK",
    ]
    assert CHAMPION_CANDIDATE_EXCLUSION_EFFECTIVE_SESSION.isoformat() == "2026-10-05"
    for symbol in CHAMPION_EXCLUDED_CANDIDATE_SYMBOLS:
        assert champion_candidate_excluded(symbol, signal_session=date(2026, 10, 5))
        assert not champion_candidate_excluded(symbol, signal_session=date(2026, 10, 2))
    assert champion_candidate_excluded(" qqq ", signal_session=date(2026, 10, 6))
    for symbol in ("SMH", "SOXX", "VGT", "IGV", "NVDA"):
        assert not champion_candidate_excluded(symbol, signal_session=date(2026, 10, 6))


def _candidate(index: int, *, rank: int | None = None) -> EligibleDynamicCandidate:
    return EligibleDynamicCandidate(
        nomination_id=UUID(int=index * 2 + 1),
        assessment_id=UUID(int=index * 2 + 2),
        symbol=f"D{index:03d}",
        liquidity_rank=index + 1 if rank is None else rank,
    )


def test_daily_paper_universe_keeps_anchors_and_fills_to_one_hundred() -> None:
    core = tuple(f"C{index:03d}" for index in range(54))
    result = build_paper_research_universe(
        signal_session=date(2026, 9, 4),
        base_universe_version="core-v1",
        core_symbols=core,
        core_buckets=tuple((symbol, "core_technology") for symbol in core),
        dynamic_candidates=tuple(_candidate(index) for index in range(100)),
    )

    assert len(result.symbols) == PAPER_RESEARCH_UNIVERSE_SIZE
    assert result.symbols[:54] == core
    assert result.dynamic_count == 46
    assert all(bucket == "dynamic_candidate" for _, bucket in result.buckets[54:])
    assert len(result.decision_hash) == 64


def test_daily_paper_universe_ranks_dynamic_members_deterministically() -> None:
    result = build_paper_research_universe(
        signal_session=date(2026, 9, 4),
        base_universe_version="core-v1",
        core_symbols=("AAPL",),
        core_buckets=(("AAPL", "core_technology"),),
        dynamic_candidates=(_candidate(1, rank=2), _candidate(2, rank=1)),
    )

    assert result.symbols == ("AAPL", "D002", "D001")


def test_daily_paper_universe_rejects_overlap_with_reviewed_core() -> None:
    overlapping = EligibleDynamicCandidate(UUID(int=1), UUID(int=2), "AAPL", 1)
    with pytest.raises(ValueError, match="Dynamic universe candidate identity"):
        build_paper_research_universe(
            signal_session=date(2026, 9, 4),
            base_universe_version="core-v1",
            core_symbols=("AAPL",),
            core_buckets=(("AAPL", "core_technology"),),
            dynamic_candidates=(overlapping,),
        )
