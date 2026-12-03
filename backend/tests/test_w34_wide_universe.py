"""W-34: the wide (300-name) Paper universe, origin tiers and legacy byte identity.

The real effective session is a placeholder set by the coordinator at release;
tests pass the policy explicitly or move the switch with monkeypatch.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest

import swing_trading_assistant.paper_universe as paper_universe
from swing_trading_assistant.paper_universe import (
    LEGACY_PAPER_UNIVERSE_POLICY,
    ORIGIN_TIER_CORE,
    ORIGIN_TIER_LEGACY_DYNAMIC,
    ORIGIN_TIER_WIDE_DYNAMIC,
    WIDE_PAPER_UNIVERSE_POLICY,
    WIDE_UNIVERSE_EFFECTIVE_SESSION,
    EligibleDynamicCandidate,
    PaperResearchUniverse,
    PaperUniversePolicy,
    UniverseOrigins,
    build_paper_research_universe,
    paper_universe_policy,
    universe_policy_for_version,
    verified_origin_tiers,
)
from swing_trading_assistant.paper_universe_coverage import (
    operational_release_usable,
    release_coverage_facts,
    research_population_complete,
    research_release_complete,
)
from swing_trading_assistant.providers import MassiveFullMarketSnapshotResponse
from swing_trading_assistant.universe_discovery import (
    DISCOVERY_NOMINATION_BOUND,
    MAX_DISCOVERY_NOMINATIONS,
    nominate_from_full_market_snapshot,
)
from swing_trading_assistant.universe_enrichment import ENRICHMENT_BATCH_SIZE

SESSION = date(2026, 12, 14)
STAMP = int(datetime(2026, 12, 14, 21, tzinfo=UTC).timestamp() * 1_000_000_000)
CORE = (*(f"C{index:03d}" for index in range(52)), "QQQ", "XLK")
CORE_BUCKETS = tuple((symbol, "core_technology") for symbol in CORE)
# Computed on main (d7a34bb) before W-34; legacy releases must never change.
LEGACY_COMPLETE_HASH = "46e91992029cb02dd43a9155494961c1b61b8ef9110bee600a74201f5e8727bb"
LEGACY_COVERAGE_HASH = "23607d88dd42c5c90553410113031fcda04aa7ac04ce88cfe6555c2025587a8a"


# --- policy constants and the session switch --------------------------------


def test_policies_and_placeholder_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    # The coordinator sets the real date at release (after the last legacy cut).
    assert date(2026, 12, 1) < WIDE_UNIVERSE_EFFECTIVE_SESSION
    monkeypatch.setattr(paper_universe, "WIDE_UNIVERSE_EFFECTIVE_SESSION", date(2099, 1, 1))
    legacy, wide = LEGACY_PAPER_UNIVERSE_POLICY, WIDE_PAPER_UNIVERSE_POLICY
    assert legacy.versions == ("paper-research-dynamic-100-v1", "paper-research-dynamic-100-v2")
    assert wide.versions == ("paper-research-dynamic-300-v1", "paper-research-dynamic-300-v2")
    assert (legacy.target_size, legacy.nomination_limit, legacy.enrichment_batch_size) == (
        100, MAX_DISCOVERY_NOMINATIONS, ENRICHMENT_BATCH_SIZE,
    )
    assert (wide.target_size, wide.nomination_limit, wide.enrichment_batch_size) == (300, 500, 50)
    assert wide.nomination_limit <= DISCOVERY_NOMINATION_BOUND
    assert paper_universe_policy(SESSION) is legacy
    for version in (*legacy.versions, *wide.versions):
        assert universe_policy_for_version(version).target_size in (100, 300)
    for unknown in ("paper-research-dynamic-200-v1", None, 300):
        with pytest.raises(ValueError, match="Unknown Paper universe policy"):
            universe_policy_for_version(unknown)


def test_switch_applies_from_the_effective_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(paper_universe, "WIDE_UNIVERSE_EFFECTIVE_SESSION", SESSION)
    assert paper_universe_policy(SESSION - timedelta(days=1)) is LEGACY_PAPER_UNIVERSE_POLICY
    assert paper_universe_policy(SESSION) is WIDE_PAPER_UNIVERSE_POLICY
    assert paper_universe_policy(SESSION).nomination_limit == 500
    assert paper_universe_policy(SESSION - timedelta(days=1)).nomination_limit == 100


# --- legacy byte identity ------------------------------------------------------


def _legacy_fixture_candidates() -> tuple[EligibleDynamicCandidate, ...]:
    return tuple(
        EligibleDynamicCandidate(UUID(int=i * 2 + 1), UUID(int=i * 2 + 2), f"D{i:03d}", i + 1)
        for i in range(100)
    )


def test_legacy_release_hashes_are_byte_identical(monkeypatch: pytest.MonkeyPatch) -> None:
    core = tuple(f"C{i:03d}" for i in range(54))
    buckets = tuple((symbol, "core_technology") for symbol in core)
    kwargs = {
        "signal_session": date(2026, 11, 30), "base_universe_version": "core-v1",
        "core_symbols": core, "core_buckets": buckets,
    }
    complete = build_paper_research_universe(
        **kwargs, dynamic_candidates=_legacy_fixture_candidates(),
    )
    coverage = build_paper_research_universe(
        **kwargs, dynamic_candidates=_legacy_fixture_candidates()[:40],
        unavailable_nominations=({
            "nomination_id": str(UUID(int=999)), "symbol": "ZZZ",
            "reason": "PROFILE_UNAVAILABLE", "http_status": 404,
        },),
        nomination_count=100,
    )
    assert (complete.policy_version, complete.decision_hash) == (
        "paper-research-dynamic-100-v1", LEGACY_COMPLETE_HASH,
    )
    assert (coverage.policy_version, coverage.decision_hash) == (
        "paper-research-dynamic-100-v2", LEGACY_COVERAGE_HASH,
    )
    assert complete.origins is None and complete.research_population_complete
    assert not coverage.research_population_complete
    # Moving the switch to a later session changes nothing for an earlier one.
    monkeypatch.setattr(paper_universe, "WIDE_UNIVERSE_EFFECTIVE_SESSION", date(2026, 12, 1))
    again = build_paper_research_universe(
        **kwargs, dynamic_candidates=_legacy_fixture_candidates(),
    )
    assert again.decision_hash == LEGACY_COMPLETE_HASH


# --- the dated-input pipeline: discovery -> eligibility -> selection --------------


def _row(symbol: str, dollar_volume: int) -> dict[str, object]:
    return {"ticker": symbol, "updated": STAMP, "day": {"c": 100, "v": dollar_volume // 100}}


def _snapshot(rows: list[dict[str, object]]) -> MassiveFullMarketSnapshotResponse:
    return MassiveFullMarketSnapshotResponse(
        "OK", tuple(rows), {"status": "OK", "count": len(rows), "tickers": rows},
    )


def _market(count: int, *, ties: bool = False) -> list[dict[str, object]]:
    """``count`` dynamic names by falling dollar volume plus noise the screen drops."""
    rows = [
        # With ties, pairs share a dollar volume; discovery breaks them by symbol.
        _row(f"N{index:04d}", 10_000_000_000 - (index // 2 if ties else index) * 10_000_000)
        for index in range(count)
    ]
    rows += [
        _row("QQQ", 90_000_000_000),  # already core
        _row("C001", 80_000_000_000),  # already core
        _row("bad sym", 70_000_000_000),  # invalid symbol
        _row("1ABC", 60_000_000_000),  # invalid symbol
        _row("THIN", 1_000_000),  # below the dollar-volume prefilter
    ]
    return rows


def _pipeline(
    rows: list[dict[str, object]],
    eligible: frozenset[str] | None,
    *,
    policy: PaperUniversePolicy,
) -> PaperResearchUniverse:
    """One policy's release from the same dated inputs (snapshot + assessments)."""
    summary = nominate_from_full_market_snapshot(
        _snapshot(rows), signal_session=SESSION, core_symbols=CORE,
        minimum_source_count=1, maximum_nominations=policy.nomination_limit,
    )
    candidates = tuple(
        EligibleDynamicCandidate(
            uuid5(NAMESPACE_URL, f"n:{item.symbol}"), uuid5(NAMESPACE_URL, f"a:{item.symbol}"),
            item.symbol, item.liquidity_rank,
        )
        for item in summary.nominations
        if eligible is None or item.symbol in eligible
    )
    return build_paper_research_universe(
        signal_session=SESSION, base_universe_version="core-v1", core_symbols=CORE,
        core_buckets=CORE_BUCKETS, dynamic_candidates=candidates,
        nomination_count=len(summary.nominations), policy=policy,
    )


def _tier_symbols(universe: PaperResearchUniverse, tier: str) -> list[str]:
    return [symbol for symbol, value in universe.origin_tiers if value == tier]


def _assert_legacy_tier_is_the_old_selector(
    rows: list[dict[str, object]], eligible: frozenset[str] | None
) -> tuple[PaperResearchUniverse, PaperResearchUniverse]:
    old = _pipeline(rows, eligible, policy=LEGACY_PAPER_UNIVERSE_POLICY)
    wide = _pipeline(rows, eligible, policy=WIDE_PAPER_UNIVERSE_POLICY)
    old_dynamic = list(old.symbols[old.core_count:])
    assert _tier_symbols(wide, ORIGIN_TIER_LEGACY_DYNAMIC) == old_dynamic
    assert _tier_symbols(wide, ORIGIN_TIER_CORE) == list(CORE)
    assert wide.symbols[: old.core_count + len(old_dynamic)] == old.symbols
    assert verified_origin_tiers(wide.selection_snapshot) == dict(wide.origin_tiers)
    return old, wide


def _eligible_every(rows: list[dict[str, object]], keep: int, of: int) -> frozenset[str]:
    names = [str(row["ticker"]) for row in rows if str(row["ticker"]).startswith("N")]
    return frozenset(name for index, name in enumerate(names) if index % of < keep)


def test_normal_day_releases_300_and_the_legacy_tier_is_the_old_universe() -> None:
    rows = _market(700)
    eligible = _eligible_every(rows, 4, 7)  # about 57 % eligible, as on the host
    old, wide = _assert_legacy_tier_is_the_old_selector(rows, eligible)
    assert (old.policy_version, len(old.symbols)) == ("paper-research-dynamic-100-v1", 100)
    assert (wide.policy_version, len(wide.symbols), wide.target_size) == (
        "paper-research-dynamic-300-v1", 300, 300,
    )
    assert len(_tier_symbols(wide, ORIGIN_TIER_LEGACY_DYNAMIC)) == 46
    assert len(_tier_symbols(wide, ORIGIN_TIER_WIDE_DYNAMIC)) == 200
    assert wide.research_population_complete
    snapshot = wide.selection_snapshot
    assert snapshot["nomination_count"] == 500 and snapshot["nomination_limit"] == 500
    assert snapshot["legacy_dynamic_count"] == 46
    assert {member["origin_tier"] for member in snapshot["dynamic_members"]} == {
        ORIGIN_TIER_LEGACY_DYNAMIC, ORIGIN_TIER_WIDE_DYNAMIC,
    }
    # The decision hash binds the snapshot, tiers included.
    expected = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert wide.decision_hash == expected


def test_old_nomination_list_is_the_wide_lists_first_hundred() -> None:
    rows = _market(700, ties=True)
    old = nominate_from_full_market_snapshot(
        _snapshot(rows), signal_session=SESSION, core_symbols=CORE, minimum_source_count=1,
    )
    wide = nominate_from_full_market_snapshot(
        _snapshot(rows), signal_session=SESSION, core_symbols=CORE, minimum_source_count=1,
        maximum_nominations=500,
    )
    assert len(old.nominations) == 100 and len(wide.nominations) == 500
    assert wide.nominations[:100] == old.nominations
    assert old.eligible_before_limit == wide.eligible_before_limit
    assert old.exclusion_counts == wide.exclusion_counts
    assert old.exclusion_counts["ALREADY_CORE"] == 2
    assert old.exclusion_counts["INVALID_SYMBOL"] == 2


def test_ties_in_dollar_volume_keep_the_old_selection() -> None:
    rows = _market(700, ties=True)
    _assert_legacy_tier_is_the_old_selector(rows, _eligible_every(rows, 1, 2))


def test_ties_in_liquidity_rank_at_the_boundary_follow_the_symbol_order() -> None:
    def candidate(symbol: str, rank: int) -> EligibleDynamicCandidate:
        return EligibleDynamicCandidate(
            uuid5(NAMESPACE_URL, symbol), uuid5(NAMESPACE_URL, f"a{symbol}"), symbol, rank,
        )

    candidates = (
        *(candidate(f"R{rank:03d}", rank) for rank in range(1, 46)),
        candidate("TIEB", 46), candidate("TIEA", 46),  # 46th place decided by symbol
        *(candidate(f"W{rank:03d}", rank) for rank in range(101, 400)),
    )
    kwargs = {
        "signal_session": SESSION, "base_universe_version": "core-v1",
        "core_symbols": CORE, "core_buckets": CORE_BUCKETS, "dynamic_candidates": candidates,
    }
    old = build_paper_research_universe(**kwargs, policy=LEGACY_PAPER_UNIVERSE_POLICY)
    wide = build_paper_research_universe(**kwargs, policy=WIDE_PAPER_UNIVERSE_POLICY)
    tiers = dict(wide.origin_tiers)
    assert old.symbols[-1] == "TIEA" and "TIEB" not in old.symbols
    assert tiers["TIEA"] == ORIGIN_TIER_LEGACY_DYNAMIC
    assert tiers["TIEB"] == ORIGIN_TIER_WIDE_DYNAMIC
    assert _tier_symbols(wide, ORIGIN_TIER_LEGACY_DYNAMIC) == list(old.symbols[old.core_count:])


def test_benchmark_and_sensor_names_keep_their_membership_and_tier() -> None:
    rows = _market(700)
    rows.append(_row("SPY", 95_000_000_000))  # a sensor/benchmark that is not core
    eligible = _eligible_every(rows, 4, 7) | {"SPY"}
    old, wide = _assert_legacy_tier_is_the_old_selector(rows, eligible)
    # Exclusion is at Champion admission, not membership: same tier as the old universe.
    assert "SPY" in old.symbols and dict(wide.origin_tiers)["SPY"] == ORIGIN_TIER_LEGACY_DYNAMIC
    # Already-core names stay core; invalid symbols never appear.
    assert dict(wide.origin_tiers)["QQQ"] == ORIGIN_TIER_CORE
    assert not {"BAD SYM", "1ABC", "THIN"} & set(wide.symbols)


def test_short_eligible_list_in_the_first_hundred_nominations() -> None:
    rows = _market(700)
    names = [str(row["ticker"]) for row in rows if str(row["ticker"]).startswith("N")]
    # Ranks 1..100 are N0000..N0099: only 30 of them eligible; most later ones are.
    eligible = frozenset(names[:30]) | frozenset(names[100:600:2]) | {"N0150"}
    old, wide = _assert_legacy_tier_is_the_old_selector(rows, eligible)
    assert len(old.symbols) == 84  # the old policy would itself have been short
    assert len(_tier_symbols(wide, ORIGIN_TIER_LEGACY_DYNAMIC)) == 30
    # Eligible under the wide list but outside the old 100 nominations.
    tiers = dict(wide.origin_tiers)
    assert tiers["N0150"] == ORIGIN_TIER_WIDE_DYNAMIC
    assert tiers["N0100"] == ORIGIN_TIER_WIDE_DYNAMIC
    assert all(tiers[name] == ORIGIN_TIER_LEGACY_DYNAMIC for name in names[:30])
    # Not a full research population: the legacy tier is short.
    assert not wide.research_population_complete


def test_rank_cutoff_is_not_the_tier_definition() -> None:
    rows = _market(700)
    names = [str(row["ticker"]) for row in rows if str(row["ticker"]).startswith("N")]
    eligible = frozenset(names[:20]) | frozenset(names[100:])
    _, wide = _assert_legacy_tier_is_the_old_selector(rows, eligible)
    dynamic = [symbol for symbol, tier in wide.origin_tiers if tier != ORIGIN_TIER_CORE]
    # The first 46 selected dynamic names include ranks above 100 here; a rank
    # cutoff at 46 would label them dynamic_1_46. The tier does not.
    assert len(_tier_symbols(wide, ORIGIN_TIER_LEGACY_DYNAMIC)) == 20
    assert all(dict(wide.origin_tiers)[name] == ORIGIN_TIER_WIDE_DYNAMIC for name in dynamic[20:46])


@pytest.mark.parametrize(("eligible_count", "complete"), [(260, True), (200, True), (199, False)])
def test_short_wide_pool_and_the_complete_release_rule(
    eligible_count: int, complete: bool
) -> None:
    rows = _market(700)
    names = [str(row["ticker"]) for row in rows if str(row["ticker"]).startswith("N")]
    eligible = frozenset(names[:eligible_count])
    _, wide = _assert_legacy_tier_is_the_old_selector(rows, eligible)
    assert wide.dynamic_count == min(eligible_count, 246)
    assert wide.research_population_complete is complete
    assert wide.selection_snapshot["research_population_complete"] is complete
    row = _release_row(wide)
    assert research_release_complete(row) and operational_release_usable(row)
    assert research_population_complete(row) is complete
    assert release_coverage_facts(row)["qualification_coverage_complete"] is complete


def test_unavailable_nominations_make_a_wide_coverage_release() -> None:
    rows = _market(700)
    eligible = _eligible_every(rows, 4, 7)
    summary = nominate_from_full_market_snapshot(
        _snapshot(rows), signal_session=SESSION, core_symbols=CORE,
        minimum_source_count=1, maximum_nominations=500,
    )
    missing = next(item for item in summary.nominations if item.symbol not in eligible)
    wide = build_paper_research_universe(
        signal_session=SESSION, base_universe_version="core-v1", core_symbols=CORE,
        core_buckets=CORE_BUCKETS,
        dynamic_candidates=_pipeline(rows, eligible, policy=WIDE_PAPER_UNIVERSE_POLICY)
        .dynamic_candidates,
        unavailable_nominations=({
            "nomination_id": str(uuid5(NAMESPACE_URL, missing.symbol)),
            "symbol": missing.symbol, "reason": "PROFILE_UNAVAILABLE", "http_status": 404,
        },),
        policy=WIDE_PAPER_UNIVERSE_POLICY,
    )
    assert wide.policy_version == "paper-research-dynamic-300-v2"
    assert not wide.research_population_complete
    row = _release_row(wide)
    assert operational_release_usable(row)
    assert not research_release_complete(row) and not research_population_complete(row)


def _release_row(universe: PaperResearchUniverse) -> dict[str, object]:
    return {
        "policy_version": universe.policy_version,
        "signal_session": universe.signal_session,
        "base_universe_version": universe.base_universe_version,
        "target_size": universe.target_size,
        "core_count": universe.core_count,
        "dynamic_count": universe.dynamic_count,
        "decision_hash": universe.decision_hash,
        "selection_snapshot": json.loads(json.dumps(universe.selection_snapshot)),
        "paper_authority": True,
        "live_authority": False,
        "complete": universe.nomination_coverage_complete,
        "operational_usable": True,
    }


@pytest.mark.parametrize("damage", [
    "relabel", "swap", "count", "order", "flag", "policy", "target",
])
def test_tampered_wide_release_fails_closed(damage: str) -> None:
    rows = _market(700)
    _, wide = _assert_legacy_tier_is_the_old_selector(rows, _eligible_every(rows, 4, 7))
    row = _release_row(wide)
    snapshot = row["selection_snapshot"]
    assert isinstance(snapshot, dict)
    members = snapshot["dynamic_members"]
    if damage == "relabel":
        members[50]["origin_tier"] = ORIGIN_TIER_LEGACY_DYNAMIC
    elif damage == "swap":
        members[45]["origin_tier"], members[46]["origin_tier"] = (
            members[46]["origin_tier"], members[45]["origin_tier"],
        )
    elif damage == "count":
        snapshot["legacy_dynamic_count"] = 45
    elif damage == "order":
        members[0], members[1] = members[1], members[0]
    elif damage == "flag":
        snapshot["qualified_dynamic_count"] = 10  # recorded flag no longer derivable
    elif damage == "policy":
        row["policy_version"] = snapshot["policy_version"] = "paper-research-dynamic-200-v1"
    else:
        row["target_size"] = 100
    assert not research_population_complete(row)
    if damage in {"relabel", "swap", "count", "order", "policy"}:
        assert not operational_release_usable(row)
        with pytest.raises(ValueError):
            verified_origin_tiers(snapshot)


def test_inconsistent_legacy_membership_refuses_to_guess_a_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _market(700)
    eligible = _eligible_every(rows, 4, 7)
    stray = EligibleDynamicCandidate(UUID(int=7), UUID(int=8), "STRAY", 1)
    monkeypatch.setattr(
        paper_universe, "legacy_admitted_dynamic", lambda core, candidates: (stray,),
    )
    with pytest.raises(ValueError, match="Origin tier cannot be derived"):
        _pipeline(rows, eligible, policy=WIDE_PAPER_UNIVERSE_POLICY)


def test_origins_snapshot_and_identity() -> None:
    rows = _market(700)
    _, wide = _assert_legacy_tier_is_the_old_selector(rows, _eligible_every(rows, 4, 7))
    origins = wide.origins
    assert isinstance(origins, UniverseOrigins)
    symbol = _tier_symbols(wide, ORIGIN_TIER_WIDE_DYNAMIC)[0]
    assert origins.member_snapshot(symbol) == {
        "tier": ORIGIN_TIER_WIDE_DYNAMIC,
        "tier_policy_version": "paper-origin-tier-v1",
        "universe_policy_version": "paper-research-dynamic-300-v1",
        "universe_decision_hash": wide.decision_hash,
    }
    with pytest.raises(ValueError, match="Origin tier cannot be derived"):
        origins.member_snapshot("NOT_A_MEMBER")


# --- the Champion workflow freezes tier and release identity -------------------


def test_workflow_freezes_origin_only_when_given() -> None:
    from test_sector_champion_workflow import _snapshots
    from test_w24_sizing_v3 import _workflow_run

    from swing_trading_assistant.workflows import champion_daily

    plain_summary, plain_repository, _ = _workflow_run(SESSION)
    origins = UniverseOrigins(
        policy_version="paper-research-dynamic-300-v1",
        decision_hash="ab" * 32,
        tiers={"TEST": ORIGIN_TIER_CORE, "TWIN": ORIGIN_TIER_WIDE_DYNAMIC},
    )
    original_run = champion_daily.ChampionDailyWorkflow.run

    def run_with_origins(self, **values):  # type: ignore[no-untyped-def]
        values["universe_version"] = f"paper-research-dynamic-300-v1:{'ab' * 6}"
        return original_run(self, **values, universe_origins=origins)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(champion_daily.ChampionDailyWorkflow, "run", run_with_origins)
        summary, repository, _ = _workflow_run(SESSION)
    plain = _snapshots(plain_repository)
    tiered = _snapshots(repository)
    assert summary.published_plan_symbols == plain_summary.published_plan_symbols
    for symbol in ("TEST", "TWIN"):
        assert "origin" not in plain[symbol]["features"]["universe"]  # type: ignore[index]
        assert (
            tiered[symbol]["features"]["universe"]["origin"]  # type: ignore[index]
            == origins.member_snapshot(symbol)
        )

    def mismatched(self, **values):  # type: ignore[no-untyped-def]
        return original_run(self, **values, universe_origins=origins)  # version not bound

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(champion_daily.ChampionDailyWorkflow, "run", mismatched)
        with pytest.raises(ValueError, match="origin tiers must match"):
            _workflow_run(SESSION)


# Computed on main (d7a34bb) before W-34 with the W-24 workflow fixture:
# (published plan hashes, sha256 of the evaluation snapshots) per session.
WORKFLOW_GOLDEN = {
    date(2026, 11, 12): (
        "b128d0cc03d0ca366841533078b9dcd60e6ed4e43220f32d9d7e5ad822febeca",
        "84dbe67599e54981ce9a2ef556f314aa46df13ba291dcbf261f4c7b66cc0111a",
    ),
    date(2026, 11, 13): (
        "2207a2c1395eb827c3b217a336a46c813230dae33f2807b141b4d74271b2d2d7",
        "82087db59f30e591bf78f1250cbe321bd8c30290e619163e7923b243d35102e6",
    ),
    date(2026, 12, 14): (
        "85d5a53616f2bdfa349e20b97d7dba39d19829c3aaac28ae879a06def65a4e95",
        "eed5700d8d9f3bb37d48c56afc0ae5c9edc8bdaef9f7d13d6e1073fb74332554",
    ),
}


@pytest.mark.parametrize("session", sorted(WORKFLOW_GOLDEN))
def test_plan_and_evaluation_hashes_before_the_switch_are_byte_identical(
    session: date, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_sector_champion_workflow import _snapshots
    from test_w24_sizing_v3 import _workflow_run

    import swing_trading_assistant.portfolio_policy as portfolio_policy

    # Both W-34 switches off (the placeholder); 2026-11-12/13 are real old sessions.
    monkeypatch.setattr(paper_universe, "WIDE_UNIVERSE_EFFECTIVE_SESSION", date(2099, 1, 1))
    monkeypatch.setattr(portfolio_policy, "SIZING_V4_EFFECTIVE_SESSION", date(2099, 1, 1))
    monkeypatch.setattr(portfolio_policy, "SIZING_V5_EFFECTIVE_SESSION", date(2099, 1, 1))
    summary, repository, _ = _workflow_run(session)
    digest = hashlib.sha256(
        json.dumps(_snapshots(repository), sort_keys=True, default=str).encode()
    ).hexdigest()
    assert (summary.published_plan_hashes, digest) == (
        (WORKFLOW_GOLDEN[session][0],), WORKFLOW_GOLDEN[session][1],
    )


# --- the planner: nomination cap and assessment batch by session -------------


def test_planner_uses_the_wide_cap_and_batch_only_under_the_wide_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_plan_only_runtime import NOW, FakeRepository, _factory, _settings

    from swing_trading_assistant.worker import run_worker_cycle

    class Recording(FakeRepository):
        def __init__(self) -> None:
            super().__init__()
            self.limits: list[object] = []
            self.nominations: list[int] = []

        def persist_discovery(self, **values: object) -> bool:
            self.nominations.append(len(values["summary"].nominations))  # type: ignore[attr-defined]
            return True

        def pending_universe_enrichments(self, **values: object) -> tuple[()]:
            self.limits.append(values["limit"])
            return ()

    settings = replace(_settings(), universe_discovery_enabled=True)
    legacy = Recording()
    factory, _, _, _, legacy_workflow = _factory(repository=legacy)
    run_worker_cycle(settings=settings, factory=factory, now=NOW)
    assert (legacy.nominations, legacy.limits) == ([100], [10])
    assert "universe_origins" not in legacy_workflow.values

    monkeypatch.setattr(paper_universe, "WIDE_UNIVERSE_EFFECTIVE_SESSION", date(2000, 1, 1))
    wide = Recording()
    factory, _, _, _, wide_workflow = _factory(repository=wide)
    run_worker_cycle(settings=settings, factory=factory, now=NOW)
    assert (wide.nominations, wide.limits) == ([500], [50])
    origins = wide_workflow.values["universe_origins"]
    assert isinstance(origins, UniverseOrigins)
    assert origins.policy_version == "paper-research-dynamic-300-v1"
    assert set(origins.tiers.values()) == {ORIGIN_TIER_CORE}
