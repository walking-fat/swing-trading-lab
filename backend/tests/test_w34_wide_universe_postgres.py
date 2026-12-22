"""W-34 against PostgreSQL: wide release from stored discovery, frozen plan origins."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from test_champion_workflow import FakeSource, _candidate_response, _sensor_response, _sessions
from w47b_support import publication_binding

import swing_trading_assistant.paper_universe as paper_universe
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.paper_universe import (
    LEGACY_PAPER_UNIVERSE_POLICY,
    ORIGIN_TIER_LEGACY_DYNAMIC,
    ORIGIN_TIER_WIDE_DYNAMIC,
    EligibleDynamicCandidate,
    UniverseOrigins,
    build_paper_research_universe,
)
from swing_trading_assistant.paper_universe_coverage import research_population_complete
from swing_trading_assistant.persistence import PostgresChampionRepository
from swing_trading_assistant.persistence.paper_execution import (
    _pending_entry_policy_evidence_from_session,
)
from swing_trading_assistant.planning import PortfolioSnapshot
from swing_trading_assistant.providers import (
    MassiveDailyBarsResponse,
    MassiveFullMarketSnapshotResponse,
    MassiveTickerReferenceResponse,
)
from swing_trading_assistant.universe_discovery import (
    DISCOVERY_VERSION,
    nominate_from_full_market_snapshot,
)
from swing_trading_assistant.universe_enrichment import (
    ASSESSMENT_VERSION,
    assess_nomination_profile_and_history,
)
from swing_trading_assistant.workflows.champion_daily import ChampionDailyWorkflow

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires isolated migrated PostgreSQL",
)

CORE = (*(f"K{index:03d}" for index in range(52)), "QQQ", "XLK")
CORE_BUCKETS = tuple((symbol, "core_technology") for symbol in CORE)


def _market_sessions(first: date) -> tuple[MarketSession, ...]:
    return tuple(
        MarketSession(
            session_date=first + timedelta(days=index),
            open_at=datetime.combine(first + timedelta(days=index), datetime.min.time(),
                                     tzinfo=UTC).replace(hour=14, minute=30),
            close_at=datetime.combine(first + timedelta(days=index), datetime.min.time(),
                                      tzinfo=UTC).replace(hour=21),
        )
        for index in range(252)
    )


def _snapshot(signal_session: date, *, liquid: int) -> MassiveFullMarketSnapshotResponse:
    updated = int(datetime.combine(signal_session, datetime.min.time(), tzinfo=UTC)
                  .replace(hour=20).timestamp() * 1_000_000_000)
    rows = tuple(
        {
            "ticker": f"E{index:04d}",
            "updated": updated,
            # The first ``liquid`` names pass the USD 50 million prefilter.
            "day": {"c": 100, "v": (2_000_000 - index) if index < liquid else 1_000},
        }
        for index in range(1000)
    )
    return MassiveFullMarketSnapshotResponse(
        "OK", rows, {"status": "OK", "count": len(rows), "tickers": list(rows)},
    )


def _eligible(rank: int) -> bool:
    # Half of the legacy list (odd ranks), two thirds of the extension.
    return rank % 2 == 1 if rank <= 100 else rank % 3 != 0


def _assess_all(repository: PostgresChampionRepository, sessions, recorded_at) -> dict[str, int]:  # type: ignore[no-untyped-def]
    signal_session = sessions[-1].session_date
    ranks: dict[str, int] = {}
    while True:
        work = repository.pending_universe_enrichments(
            signal_session=signal_session, discovery_version=DISCOVERY_VERSION,
            assessment_version=ASSESSMENT_VERSION, limit=50,
        )
        if not work:
            return ranks
        for item in work:
            rank = int(item.symbol[1:]) + 1
            ranks[item.symbol] = rank
            profile_result = {
                "ticker": item.symbol, "type": "CS", "active": True, "market": "stocks",
                "locale": "us", "currency_name": "USD",
            }
            profile = MassiveTickerReferenceResponse(
                item.symbol, "OK", profile_result, {"status": "OK", "results": profile_result},
            )
            volume = 600_000 if _eligible(rank) else 1_000
            bar_rows = tuple(
                {
                    "t": int(datetime.combine(market.session_date, datetime.min.time(),
                                              tzinfo=UTC).replace(hour=20).timestamp() * 1000),
                    "o": 100, "h": 102, "l": 99, "c": 101, "v": volume,
                }
                for market in sessions
            )
            bars = MassiveDailyBarsResponse(
                item.symbol, "OK", bar_rows, {"status": "OK", "results": list(bar_rows)},
            )
            assessment = assess_nomination_profile_and_history(
                item, profile_response=profile, bars_response=bars,
                history_sessions=sessions, recorded_at=recorded_at,
            )
            assert assessment.eligible is _eligible(rank)
            assert repository.persist_universe_assessment(
                assessment=assessment, profile_response=profile, bars_response=bars,
                history_sessions=sessions, recorded_at=recorded_at,
            )


def test_wide_release_from_stored_discovery_and_its_legacy_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(bind=connection, class_=Session, expire_on_commit=False,
                           join_transaction_mode="create_savepoint")
    repository = PostgresChampionRepository(factory)
    sessions = _market_sessions(date(2046, 3, 2))
    signal_session = sessions[-1].session_date
    recorded_at = sessions[-1].close_at + timedelta(hours=1)
    monkeypatch.setattr(paper_universe, "WIDE_UNIVERSE_EFFECTIVE_SESSION", signal_session)
    try:
        response = _snapshot(signal_session, liquid=400)
        summary = nominate_from_full_market_snapshot(
            response, signal_session=signal_session, core_symbols=CORE,
            maximum_nominations=500,
        )
        assert (summary.eligible_before_limit, len(summary.nominations)) == (400, 400)
        assert repository.persist_discovery(
            summary=summary, provider_response=response, recorded_at=recorded_at,
        )
        ranks = _assess_all(repository, sessions, recorded_at)
        assert len(ranks) == 400
        arguments = {
            "signal_session": signal_session, "discovery_version": DISCOVERY_VERSION,
            "assessment_version": ASSESSMENT_VERSION, "base_universe_version": "core-v1",
            "core_symbols": CORE, "core_buckets": CORE_BUCKETS, "recorded_at": recorded_at,
            **publication_binding(repository, signal_session, recorded_at),
        }
        universe = repository.resolve_paper_research_universe(**arguments)
        assert repository.resolve_paper_research_universe(**arguments) == universe
        assert (universe.policy_version, universe.target_size, len(universe.symbols)) == (
            "paper-research-dynamic-300-v1", 300, 300,
        )
        assert universe.research_population_complete
        # The legacy tier is the legacy selector on the same stored inputs.
        eligible = tuple(
            EligibleDynamicCandidate(member.nomination_id, member.assessment_id,
                                     member.symbol, member.liquidity_rank)
            for member in universe.dynamic_candidates
        )
        legacy = build_paper_research_universe(
            signal_session=signal_session, base_universe_version="core-v1",
            core_symbols=CORE, core_buckets=CORE_BUCKETS,
            dynamic_candidates=tuple(item for item in eligible if item.liquidity_rank <= 100),
            policy=LEGACY_PAPER_UNIVERSE_POLICY,
        )
        tiers = dict(universe.origin_tiers)
        legacy_dynamic = legacy.symbols[legacy.core_count:]
        assert [s for s, t in universe.origin_tiers if t == ORIGIN_TIER_LEGACY_DYNAMIC] == list(
            legacy_dynamic
        )
        assert len(legacy_dynamic) == 46
        assert all(ranks[s] <= 100 for s in legacy_dynamic)
        assert all(
            tiers[s] == ORIGIN_TIER_WIDE_DYNAMIC
            for s in universe.symbols[len(CORE):] if ranks[s] > 100
        )
        row = connection.execute(text("""
            SELECT policy_version, signal_session, base_universe_version, target_size,
                   core_count, dynamic_count, decision_hash, selection_snapshot,
                   paper_authority, live_authority, complete, operational_usable
            FROM paper_universe_releases WHERE signal_session = :day
        """), {"day": signal_session}).mappings().one()
        assert (row["target_size"], row["core_count"], row["dynamic_count"]) == (300, 54, 246)
        assert row["decision_hash"] == universe.decision_hash
        assert research_population_complete(row)
        assert row["selection_snapshot"]["nomination_count"] == 400
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


def test_wide_release_refuses_a_discovery_cut_under_the_legacy_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(bind=connection, class_=Session, expire_on_commit=False,
                           join_transaction_mode="create_savepoint")
    repository = PostgresChampionRepository(factory)
    sessions = _market_sessions(date(2046, 6, 1))
    signal_session = sessions[-1].session_date
    recorded_at = sessions[-1].close_at + timedelta(hours=1)
    try:
        response = _snapshot(signal_session, liquid=400)
        # The cut started under the legacy policy (100 nominations) ...
        summary = nominate_from_full_market_snapshot(
            response, signal_session=signal_session, core_symbols=CORE,
        )
        assert len(summary.nominations) == 100
        assert repository.persist_discovery(
            summary=summary, provider_response=response, recorded_at=recorded_at,
        )
        _assess_all(repository, sessions, recorded_at)
        # ... and the wide policy took effect before its release: fail closed.
        monkeypatch.setattr(paper_universe, "WIDE_UNIVERSE_EFFECTIVE_SESSION", signal_session)
        with pytest.raises(ValueError, match="full wide nomination list"):
            repository.resolve_paper_research_universe(
                signal_session=signal_session, discovery_version=DISCOVERY_VERSION,
                assessment_version=ASSESSMENT_VERSION, base_universe_version="core-v1",
                core_symbols=CORE, core_buckets=CORE_BUCKETS, recorded_at=recorded_at,
                **publication_binding(repository, signal_session, recorded_at),
            )
    finally:
        outer.rollback()
        connection.close()
        engine.dispose()


def _publish(repository, sessions, *, origins: UniverseOrigins | None):  # type: ignore[no-untyped-def]
    history = sessions[:252]
    source = FakeSource({name: _sensor_response(name, history) for name in ("SPY", "QQQ", "XLK")})
    source.responses["XYZ"] = _candidate_response("XYZ", history)
    universe_version = (
        "test-publication" if origins is None
        else f"{origins.policy_version}:{origins.decision_hash[:12]}"
    )
    extra = {} if origins is None else {"universe_origins": origins}
    return ChampionDailyWorkflow(source, repository).run(
        symbols=("XYZ",), universe_version=universe_version,
        universe_buckets={"XYZ": "dynamic_candidate"}, history_sessions=history,
        activation_sessions=(sessions[252], sessions[253]),
        portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
        now=history[-1].close_at + timedelta(minutes=20), **extra,
    )


@pytest.mark.parametrize("wide", [False, True])
def test_published_plan_freezes_its_origin_tier_and_release(wide: bool) -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    origins = UniverseOrigins(
        policy_version="paper-research-dynamic-300-v1", decision_hash="cd" * 32,
        tiers={"XYZ": ORIGIN_TIER_WIDE_DYNAMIC},
    ) if wide else None
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            repository = PostgresChampionRepository(factory)
            summary = _publish(repository, _sessions(267), origins=origins)
            assert summary.published_plan_symbols == ("XYZ",)
            rows = connection.execute(text("""
                SELECT o.origin_tier, o.tier_policy_version, o.universe_policy_version,
                       o.universe_decision_hash, p.decision_hash
                FROM paper_plan_universe_origins o JOIN trade_plans p ON p.id = o.trade_plan_id
            """)).all()
            if wide:
                assert rows == [(
                    ORIGIN_TIER_WIDE_DYNAMIC, "paper-origin-tier-v1",
                    "paper-research-dynamic-300-v1", "cd" * 32, summary.published_plan_hash,
                )]
            else:
                assert rows == []
            snapshot = connection.execute(text("""
                SELECT e.decision_snapshot FROM strategy_evaluations e
                JOIN instruments i ON i.id = e.instrument_id WHERE i.symbol = 'XYZ'
            """)).scalar_one()
            universe = snapshot["features"]["universe"]
            assert ("origin" in universe) is wide
            # The append-only record cannot be rewritten.
            if wide:
                with (
                    pytest.raises(Exception, match="(?i)append|immutable|journal"),
                    connection.begin_nested(),
                ):
                    connection.execute(text(
                        "UPDATE paper_plan_universe_origins SET origin_tier = 'core'"
                    ))
            # The claim side still verifies the plan's policy evidence.
            with factory() as session:
                assert _pending_entry_policy_evidence_from_session(
                    session, decision_hash=str(summary.published_plan_hash),
                ) is not None
            transaction.rollback()
    finally:
        engine.dispose()
