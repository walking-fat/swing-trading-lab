"""W-03 (N-05 / R-05): five-per-canonical-sector cap across core and dynamic names."""

from __future__ import annotations

from decimal import Decimal

import pytest
from test_entry_portfolio_policy_gate import _evidence, _hex, _prod_plan
from test_paper_worker_runtime import PORTFOLIO_COMMITMENT_HASH, PORTFOLIO_ID

from swing_trading_assistant.paper_worker_runtime import _valid_sector_selection
from swing_trading_assistant.persistence import PersistenceConflict, PortfolioCommitment
from swing_trading_assistant.persistence.paper_execution import (
    _portfolio_policy_sector_from_row,
    entry_portfolio_claim_reasons,
    entry_portfolio_policy_reasons,
)
from swing_trading_assistant.portfolio_policy import (
    SECTOR_CONCENTRATION_REASON,
    PortfolioCandidate,
    PortfolioSelectionSeed,
    incremental_portfolio_policy_reasons,
    sector_policy_admission_delta,
    select_portfolio_candidates,
    select_ranked_portfolio_candidates,
)

BUCKET = "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT"
ETF = "PORTFOLIO_ETF_OVERLAP_LIMIT"


def _existing(*items: tuple[str, str, str | None]):  # type: ignore[no-untyped-def]
    evidence = tuple(_evidence(symbol, bucket) for symbol, bucket, _ in items)
    sectors = tuple(sector for *_, sector in items)
    return evidence, sectors


def _commitment(*items: tuple[str, str, str | None]) -> PortfolioCommitment:
    evidence, sectors = _existing(*items)
    return PortfolioCommitment(
        portfolio_id=PORTFOLIO_ID,
        # Pending entries: ACTIVE plans whose ENTRY has not filled hold no
        # position yet, but they are commitments and occupy their slot.
        positions={},
        active_plan_count=len(items),
        decision_hashes=tuple(_hex(symbol) for symbol, *_ in items),
        symbols=tuple(symbol for symbol, *_ in items),
        signal_sessions=tuple("2026-10-19" for _ in items),
        planned_risk=Decimal("100") * len(items),
        maximum_notional=Decimal("1000") * len(items),
        complete=True,
        snapshot_hash=PORTFOLIO_COMMITMENT_HASH,
        policy_evidence=evidence,
        policy_sectors=sectors,
    )


def _reasons(existing, symbol: str, bucket: str, sector: str | None):  # type: ignore[no-untyped-def]
    evidence, sectors = existing
    return incremental_portfolio_policy_reasons(
        evidence, _evidence(symbol, bucket), existing_sectors=sectors, candidate_sector=sector,
    )


def test_core_and_dynamic_names_in_one_sector_hit_the_cap_together() -> None:
    existing = _existing(
        ("NVDA", "core_technology", "xlk"),
        ("AMD", "core_technology", "xlk"),
        ("ANET", "core_technology", "xlk"),
        ("MU", "dynamic_candidate", "xlk"),
        ("QCOM", "dynamic_candidate", "xlk"),
    )
    # A dynamic semiconductor and a core name are counted in one xlk group.
    assert _reasons(existing, "TXN", "dynamic_candidate", "xlk") == (SECTOR_CONCENTRATION_REASON,)
    assert _reasons(existing, "CRWD", "core_technology", "xlk") == (SECTOR_CONCENTRATION_REASON,)
    # Another sector is unaffected.
    assert _reasons(existing, "JPM", "dynamic_candidate", "xlf") == ()


def test_dynamic_names_spread_across_sectors_beyond_the_old_bucket_cap() -> None:
    existing = _existing(
        ("JPM", "dynamic_candidate", "xlf"),
        ("XOM", "dynamic_candidate", "xle"),
        ("TMO", "dynamic_candidate", "xlv"),
        ("WMT", "dynamic_candidate", "xlp"),
        ("CAT", "dynamic_candidate", "xli"),
    )
    assert _reasons(existing, "NEE", "dynamic_candidate", "xlu") == ()
    # A legacy (pre-policy) dynamic plan keeps the legacy bucket cap.
    assert _reasons(existing, "NEE", "dynamic_candidate", None) == (BUCKET,)


def test_unknown_and_conflicting_names_share_one_five_name_group() -> None:
    existing = _existing(
        ("TSM", "supply_chain", "unknown"),  # foreign listing: in no SPDR file
        ("ASML", "supply_chain", "unknown"),
        ("GOOGL", "dynamic_candidate", "unknown"),  # conflict is frozen as unknown
        ("OLD1", "dynamic_candidate", None),  # legacy dynamic plan: unknown group
        ("OLD2", "dynamic_candidate", None),
    )
    assert _reasons(existing, "ARM", "dynamic_candidate", "unknown") == (
        SECTOR_CONCENTRATION_REASON,
    )
    assert _reasons(existing, "SHOP", "supply_chain", "unknown") == (
        SECTOR_CONCENTRATION_REASON,
    )
    # Unknown never spreads into a sector, and a known sector is not blocked by it.
    assert _reasons(existing, "MSFT", "core_technology", "xlk") == ()


def test_legacy_core_plans_are_never_assigned_a_sector_after_the_fact() -> None:
    existing = _existing(*((f"C{i}", "core_technology", None) for i in range(4)))
    assert _reasons(existing, "MSFT", "core_technology", "xlk") == ()
    assert _reasons(existing, "MSFT", "dynamic_candidate", "unknown") == ()


def test_legacy_constraints_are_unchanged() -> None:
    core = _existing(*((f"C{i}", "core_technology", "xlk" if i < 2 else "xlc") for i in range(5)))
    assert BUCKET in _reasons(core, "NEW", "core_technology", "xlf")
    etfs = _existing(("IGV", "technology_etf", None), ("VGT", "technology_etf", None))
    assert _reasons(etfs, "SMH", "technology_etf", None) == (ETF,)
    # No sectors anywhere: exactly the pre-W-03 behaviour.
    legacy = _existing(*((f"D{i}", "dynamic_candidate", None) for i in range(5)))
    assert incremental_portfolio_policy_reasons(
        legacy[0], _evidence("D9", "dynamic_candidate")
    ) == (BUCKET,)
    with pytest.raises(ValueError):
        _reasons(legacy, "D9", "dynamic_candidate", "materials")


def test_pending_entries_count_at_the_claim_gate() -> None:
    commitment = _commitment(*((f"P{i}", "dynamic_candidate", "xlv") for i in range(5)))
    plan = _prod_plan("MRK", "e86ddb387611" + "0" * 52, "488.60", "1065.12")
    evidence = _evidence("MRK", "dynamic_candidate")
    gate = entry_portfolio_policy_reasons(
        plan=plan, commitment=commitment, candidate_policy_evidence=evidence,
        candidate_sector="xlv",
    )
    claim = entry_portfolio_claim_reasons(
        plan=plan, commitment=commitment, candidate_policy_evidence=evidence,
        equity=Decimal("100000"), cash=Decimal("50000"), buying_power=Decimal("50000"),
        candidate_sector="xlv",
    )
    assert gate == (SECTOR_CONCENTRATION_REASON,)
    assert SECTOR_CONCENTRATION_REASON in claim


def test_a_later_remapping_cannot_free_a_committed_slot() -> None:
    # Five plans froze xlk at publication. Today's classification would map
    # AMZN to xly, but the commitment carries the frozen sectors, not today's.
    commitment = _commitment(
        ("AMZN", "core_technology", "xlk"),
        *((f"K{i}", "dynamic_candidate", "xlk") for i in range(4)),
    )
    plan = _prod_plan("ORCL", "aa" * 32, "400", "4000")
    reasons = entry_portfolio_policy_reasons(
        plan=plan, commitment=commitment,
        candidate_policy_evidence=_evidence("ORCL", "core_technology"), candidate_sector="xlk",
    )
    assert reasons == (SECTOR_CONCENTRATION_REASON,)
    # ...and it cannot take one either: an xly candidate sees no xly occupancy.
    assert entry_portfolio_policy_reasons(
        plan=plan, commitment=commitment,
        candidate_policy_evidence=_evidence("ORCL", "core_technology"), candidate_sector="xly",
    ) == ()


def _row(selection: dict[str, object], universe: dict[str, object]) -> dict[str, object]:
    return {
        "signal_decision_snapshot": {
            "portfolio_selection": selection, "features": {"universe": universe},
        }
    }


def test_frozen_sector_is_read_from_the_hash_bound_signal_snapshot() -> None:
    legacy = _row({"bucket": "core_technology"}, {"bucket": "core_technology"})
    assert _portfolio_policy_sector_from_row(legacy) is None  # type: ignore[arg-type]
    frozen = _row(
        {"bucket": "dynamic_candidate", "canonical_sector": "xle"},
        {"bucket": "dynamic_candidate", "sector": {"canonical_sector": "xle"}},
    )
    assert _portfolio_policy_sector_from_row(frozen) == "xle"  # type: ignore[arg-type]
    for broken in (
        _row({"canonical_sector": "xle"}, {"sector": {"canonical_sector": "xlk"}}),
        _row({"canonical_sector": "energy"}, {"sector": {"canonical_sector": "energy"}}),
        _row({}, {"sector": {"canonical_sector": "xle"}}),
    ):
        with pytest.raises(PersistenceConflict):
            _portfolio_policy_sector_from_row(broken)  # type: ignore[arg-type]


def test_worker_candidate_verifier_accepts_only_valid_sector_selection_keys() -> None:
    assert _valid_sector_selection({"bucket": "core_technology"})
    sector = {
        "canonical_sector": "xlk", "sector_policy_version": "spdr-sector-holdings-v1",
        "positions_per_sector": 5,
    }
    assert _valid_sector_selection(sector)
    assert _valid_sector_selection({**sector, "canonical_sector": None})  # unclassified ETF
    assert not _valid_sector_selection({**sector, "canonical_sector": "tech"})
    assert not _valid_sector_selection({**sector, "positions_per_sector": 6})
    assert not _valid_sector_selection({**sector, "sector_policy_version": "other"})


def _candidate(symbol: str, bucket: str) -> tuple[PortfolioCandidate, object]:
    evidence = _evidence(symbol, bucket)
    return (
        PortfolioCandidate(
            symbol=symbol, bucket=bucket, planned_risk=Decimal("100"),
            maximum_notional=Decimal("1000"), closes=evidence.closes,
        ),
        evidence,
    )


SEED = PortfolioSelectionSeed(
    active_plan_count=0, committed_risk=Decimal("0"), committed_notional=Decimal("0"),
    equity=Decimal("100000"), available_cash=Decimal("100000"),
    available_buying_power=Decimal("100000"),
)


def test_planner_dry_run_reports_blocked_and_allowed_deltas_for_a_sample_universe() -> None:
    # Ranked sample: three core xlk names, four dynamic semiconductors (xlk),
    # four dynamic names in other sectors and two unclassifiable dynamics.
    universe = (
        ("NVDA", "core_technology", "xlk"), ("AVGO", "core_technology", "xlk"),
        ("AMD", "core_technology", "xlk"), ("MU", "dynamic_candidate", "xlk"),
        ("QCOM", "dynamic_candidate", "xlk"), ("TXN", "dynamic_candidate", "xlk"),
        ("ADI", "dynamic_candidate", "xlk"), ("JPM", "dynamic_candidate", "xlf"),
        ("XOM", "dynamic_candidate", "xle"), ("UNH", "dynamic_candidate", "xlv"),
        ("CAT", "dynamic_candidate", "xli"), ("TSM", "dynamic_candidate", "unknown"),
        ("SHOP", "dynamic_candidate", "unknown"),
    )
    candidates = tuple(_candidate(symbol, bucket) for symbol, bucket, _ in universe)
    sectors = {symbol: sector for symbol, _, sector in universe}
    delta = sector_policy_admission_delta(
        candidates, seed=SEED, candidate_sectors=sectors,  # type: ignore[arg-type]
    )
    # Legacy: 3 core + the first five dynamics (bucket cap). Sector policy: xlk
    # stops at five across both populations; other sectors and unknowns enter.
    assert delta.legacy_selected == (
        "NVDA", "AVGO", "AMD", "MU", "QCOM", "TXN", "ADI", "JPM",
    )
    assert delta.sector_selected == (
        "NVDA", "AVGO", "AMD", "MU", "QCOM", "JPM", "XOM", "UNH", "CAT", "TSM", "SHOP",
    )
    assert delta.newly_blocked == {
        "TXN": (SECTOR_CONCENTRATION_REASON,), "ADI": (SECTOR_CONCENTRATION_REASON,),
    }
    assert delta.newly_allowed == ("XOM", "UNH", "CAT", "TSM", "SHOP")
    assert delta.sector_counts == {
        "unknown": 2, "xle": 1, "xlf": 1, "xli": 1, "xlk": 5, "xlv": 1,
    }
    # Without sectors the ranked selection is exactly the legacy one.
    assert select_ranked_portfolio_candidates(
        candidates, seed=SEED,  # type: ignore[arg-type]
    ).selected_symbols == delta.legacy_selected


def test_unranked_selector_applies_the_same_sector_cap() -> None:
    universe = [(f"S{i}", "dynamic_candidate" if i % 2 else "core_technology") for i in range(7)]
    candidates = tuple(_candidate(symbol, bucket)[0] for symbol, bucket in universe)
    result = select_portfolio_candidates(
        candidates, portfolio_equity=Decimal("100000"),
        settled_unreserved_cash=Decimal("100000"),
        sectors={symbol: "xlk" for symbol, _ in universe},
    )
    assert result.selected_symbols == ("S0", "S1", "S2", "S3", "S4")
    assert result.skipped_reasons["S5"] == (SECTOR_CONCENTRATION_REASON,)
