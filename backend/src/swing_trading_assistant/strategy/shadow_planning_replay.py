"""Replay prospective planning through the actual production workflow, read-only."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.paper_universe_coverage import (
    research_population_complete,
    research_release_complete,
)
from swing_trading_assistant.planning import PortfolioSnapshot
from swing_trading_assistant.portfolio_policy import (
    RESEARCH_SIZING_POLICY,
    PortfolioSelectionSeed,
)
from swing_trading_assistant.providers.massive import MassiveDailyBarsResponse
from swing_trading_assistant.strategy.backtest import RESEARCH_STARTING_CAPITAL
from swing_trading_assistant.strategy.champion_v1.models import TrendPullbackParameters
from swing_trading_assistant.strategy.release import StrategyRelease
from swing_trading_assistant.strategy.shadow_challenger import (
    FrozenShadowProgram,
    ShadowCohort,
    ShadowEvaluation,
    ShadowPlan,
    ShadowPlanningCommitments,
    ShadowPlanningRun,
)
from swing_trading_assistant.strategy.shadow_runtime import (
    ShadowPlanningCollector,
    ShadowSourceEvaluation,
)
from swing_trading_assistant.workflows.champion_daily import ChampionDailyWorkflow


def verify_planning_run(
    *,
    session: Session,
    program: FrozenShadowProgram,
    run: ShadowPlanningRun,
    ledger: ShadowPlanningCommitments,
    evaluations: Sequence[ShadowEvaluation],
    plans: Sequence[ShadowPlan],
) -> None:
    """Recompute all candidates, rejected records, ranks, sizing and capacity."""
    from swing_trading_assistant.strategy.shadow_qualification import (
        ShadowEvidenceError,
        evidence_hash,
    )

    local = tuple(
        item
        for item in evaluations
        if item.cohort == run.cohort and item.signal_session == run.signal_session
    )
    expected_plans = tuple(
        item
        for item in plans
        if item.cohort == run.cohort and item.signal_session == run.signal_session
    )
    base = (
        session.execute(
            text("""
        SELECT strategy.code_hash, parameters.parameters
        FROM strategy_versions strategy
        JOIN strategy_parameter_sets parameters ON parameters.strategy_version_id=strategy.id
        WHERE strategy.strategy_id=:strategy_id AND strategy.version=:version
          AND strategy.parameter_hash=:hash AND parameters.parameter_hash=:hash
    """),
            {
                "strategy_id": program.strategy_id,
                "version": program.base_strategy_version,
                "hash": program.base_parameter_hash,
            },
        )
        .mappings()
        .one()
    )
    parameters = TrendPullbackParameters.from_mapping(
        base["parameters"] if run.cohort is ShadowCohort.BASE else program.challenger_parameters
    )
    release = StrategyRelease(
        strategy_id=program.strategy_id,
        version=(
            program.base_strategy_version
            if run.cohort is ShadowCohort.BASE
            else f"shadow-{program.challenger_parameter_hash[:20]}"
        ),
        parameter_hash=(
            program.base_parameter_hash
            if run.cohort is ShadowCohort.BASE
            else program.challenger_parameter_hash
        ),
        code_hash=base["code_hash"],
        parameters=parameters,
    )
    history = tuple(reversed(_sessions(session, run.signal_session, history=True)))
    future = _sessions(session, run.signal_session, history=False)
    if len(history) != 252 or len(future) != 2:
        raise ShadowEvidenceError("Shadow replay lacks exact history/activation calendar.")
    cutoff = datetime.fromisoformat(str(run.starting_ledger_snapshot["as_of"]))
    symbols, buckets, universe_version, originals, candidate_hashes = (
        _authoritative_population(
            session=session,
            program=program,
            run=run,
            cutoff=cutoff,
        )
    )
    expected_hashes = dict(run.sensor_bar_hashes)
    for symbol, hashes in candidate_hashes.items():
        if symbol in expected_hashes and expected_hashes[symbol] != hashes:
            raise ShadowEvidenceError(
                "Shadow candidate and sensor lineage disagree for the same symbol."
            )
        expected_hashes[symbol] = hashes
    source = FrozenDailyBarsSource(
        session=session,
        as_of=cutoff,
        expected_hashes=expected_hashes,
    )
    collector = ShadowPlanningCollector(
        program=program,
        cohort=run.cohort,
        parameter_hash=release.parameter_hash,
        source_evaluations=originals,
        universe_buckets=buckets,
        universe_release_hash=run.universe_release_hash,
        market_calendar_hash=program.market_calendar_hash,
        planning_policy_hash=program.planning_policy_hash,
        commitments=ledger,
    )
    # Shadow sizing is pinned to the research policy (W-24 never applies here).
    ChampionDailyWorkflow(
        source, collector, release=release, sizing_policy=RESEARCH_SIZING_POLICY
    ).run(
        symbols=symbols,
        universe_version=universe_version,
        universe_buckets=buckets,
        history_sessions=history,
        activation_sessions=(future[0], future[1]),
        portfolio=PortfolioSnapshot(
            equity=RESEARCH_STARTING_CAPITAL,
            settled_unreserved_cash=RESEARCH_STARTING_CAPITAL,
        ),
        portfolio_selection_seed=PortfolioSelectionSeed(
            active_plan_count=ledger.active_plan_count,
            committed_risk=ledger.committed_risk,
            committed_notional=ledger.committed_notional,
            equity=ledger.equity,
            available_cash=ledger.available_cash,
            available_buying_power=ledger.available_buying_power,
            policy_evidence=ledger.policy_evidence,
        ),
        now=cutoff,
    )
    rebuilt_evaluations = {item.id: item for item in collector.evaluations.values()}
    if len(rebuilt_evaluations) != len(local) or any(
        item.id not in rebuilt_evaluations
        or rebuilt_evaluations[item.id].decision_hash != item.decision_hash
        or evidence_hash(rebuilt_evaluations[item.id].decision_snapshot)
        != evidence_hash(item.decision_snapshot)
        for item in local
    ):
        raise ShadowEvidenceError("Shadow strategy/priority/capacity decisions do not replay.")
    rebuilt_plans = sorted(collector.plans, key=lambda item: item.selection_rank)
    ordered_expected = sorted(expected_plans, key=lambda item: item.selection_rank)
    if rebuilt_plans != ordered_expected:
        raise ShadowEvidenceError("Shadow plan geometry/sizing/selection order does not replay.")


def _authoritative_population(
    *,
    session: Session,
    program: FrozenShadowProgram,
    run: ShadowPlanningRun,
    cutoff: datetime,
) -> tuple[
    tuple[str, ...],
    dict[str, str],
    str,
    dict[str, ShadowSourceEvaluation],
    dict[str, tuple[str, ...]],
]:
    """Rebuild the planning population from production authority, not Shadow rows."""
    from swing_trading_assistant.strategy.shadow_qualification import (
        ShadowEvidenceError,
        evidence_hash,
    )

    release = (
        session.execute(
            text("""
        SELECT policy_version, signal_session, base_universe_version, target_size,
               core_count, dynamic_count, decision_hash, selection_snapshot,
               paper_authority, live_authority, complete, operational_usable, created_at
        FROM paper_universe_releases
        WHERE signal_session=:signal_session AND decision_hash=:decision_hash
    """),
            {
                "signal_session": run.signal_session,
                "decision_hash": run.universe_release_hash,
            },
        )
        .mappings()
        .one_or_none()
    )
    if release is None:
        raise ShadowEvidenceError("Authoritative Paper universe release is unavailable.")
    snapshot = release["selection_snapshot"]
    dynamic = snapshot.get("dynamic_members") if isinstance(snapshot, dict) else None
    core = snapshot.get("core_symbols") if isinstance(snapshot, dict) else None
    dynamic_symbols = tuple(
        item.get("symbol") for item in dynamic if isinstance(item, dict)
    ) if isinstance(dynamic, list) else ()
    members = (*tuple(core or ()), *dynamic_symbols)
    if (
        not isinstance(snapshot, dict)
        or not isinstance(core, list)
        or not isinstance(dynamic, list)
        or release["policy_version"] != snapshot.get("policy_version")
        or snapshot.get("schema_version") != "1.0"
        or snapshot.get("paper_authority") is not True
        or snapshot.get("live_authority") is not False
        or release["signal_session"].isoformat() != snapshot.get("signal_session")
        or release["base_universe_version"] != snapshot.get("base_universe_version")
        or release["target_size"] != snapshot.get("target_size")
        or release["core_count"] != len(core)
        or len(dynamic_symbols) != len(dynamic)
        or release["dynamic_count"] != len(dynamic_symbols)
        or release["core_count"] + release["dynamic_count"] != len(members)
        or len(set(members)) != len(members)
        # Full population of the release's own policy (legacy: exactly 100;
        # W-34 wide: its complete-release rule, which re-derives the tiers).
        or not research_population_complete(release)
        or any(
            not isinstance(symbol, str) or symbol != symbol.strip().upper()
            for symbol in members
        )
        or evidence_hash(snapshot) != release["decision_hash"]
        or release["decision_hash"] != run.universe_release_hash
        or release["paper_authority"] is not True
        or release["live_authority"] is not False
        or not research_release_complete(release)
        or release["created_at"] > cutoff
    ):
        raise ShadowEvidenceError("Authoritative Paper universe release does not reproduce.")

    rows = (
        session.execute(
            text("""
        SELECT evaluation.id, evaluation.instrument_id, evaluation.input_hash,
               evaluation.decision_hash,
               evaluation.decision_snapshot, evaluation.status, evaluation.created_at,
               instrument.symbol, strategy.code_hash
        FROM strategy_evaluations evaluation
        JOIN strategy_versions strategy ON strategy.id=evaluation.strategy_version_id
        JOIN instruments instrument ON instrument.id=evaluation.instrument_id
        WHERE strategy.strategy_id=:strategy_id AND strategy.version=:version
          AND strategy.parameter_hash=:parameter_hash
          AND evaluation.signal_session=:signal_session
        ORDER BY instrument.symbol
    """),
            {
                "strategy_id": program.strategy_id,
                "version": program.base_strategy_version,
                "parameter_hash": program.base_parameter_hash,
                "signal_session": run.signal_session,
            },
        )
        .mappings()
        .all()
    )
    expected_symbols = tuple(sorted(members))
    if len(rows) != len(members) or tuple(row["symbol"] for row in rows) != expected_symbols:
        raise ShadowEvidenceError("Authoritative strategy population is not exact.")
    buckets: dict[str, str] = {}
    originals: dict[str, ShadowSourceEvaluation] = {}
    hashes_by_symbol: dict[str, tuple[str, ...]] = {}
    versions: set[str] = set()
    dynamic_set = set(dynamic_symbols)
    for row in rows:
        snapshot = row["decision_snapshot"]
        features = snapshot.get("features") if isinstance(snapshot, dict) else None
        universe = features.get("universe") if isinstance(features, dict) else None
        hashes = snapshot.get("bar_content_hashes") if isinstance(snapshot, dict) else None
        symbol = str(row["symbol"])
        if (
            row["status"] == "QUARANTINED"
            or row["created_at"] > cutoff
            or not isinstance(universe, dict)
            or not isinstance(hashes, list)
            or len(hashes) != 252
            or any(not isinstance(value, str) or len(value) != 64 for value in hashes)
            or evidence_hash(snapshot) != row["decision_hash"]
            or snapshot.get("status") != row["status"]
            or snapshot.get("strategy_id") != program.strategy_id
            or snapshot.get("strategy_version") != program.base_strategy_version
            or snapshot.get("parameter_hash") != program.base_parameter_hash
            or snapshot.get("code_hash") != row["code_hash"]
            or row["input_hash"]
            != evidence_hash(
                {
                    "bar_content_hashes": hashes,
                    "effective_regime": snapshot.get("effective_regime"),
                    "strategy_id": program.strategy_id,
                    "strategy_version": program.base_strategy_version,
                }
            )
            or not isinstance(universe.get("version"), str)
            or not isinstance(universe.get("bucket"), str)
            or (symbol in dynamic_set) != (universe.get("bucket") == "dynamic_candidate")
        ):
            raise ShadowEvidenceError("Authoritative strategy evaluation does not reproduce.")
        buckets[symbol] = universe["bucket"]
        versions.add(universe["version"])
        originals[symbol] = ShadowSourceEvaluation(
            evaluation_id=row["id"],
            instrument_id=row["instrument_id"],
            decision_hash=row["decision_hash"],
        )
        hashes_by_symbol[symbol] = tuple(hashes)
    expected_version = f"{release['policy_version']}:{release['decision_hash'][:12]}"
    if versions != {expected_version}:
        raise ShadowEvidenceError("Authoritative universe version is inconsistent.")
    return expected_symbols, buckets, expected_version, originals, hashes_by_symbol


def _sessions(session: Session, signal: date, *, history: bool) -> tuple[MarketSession, ...]:
    sql = (
        "SELECT * FROM market_sessions WHERE session_date<=:signal "
        "ORDER BY session_date DESC LIMIT 252"
        if history
        else "SELECT * FROM market_sessions WHERE session_date>:signal "
        "ORDER BY session_date LIMIT 2"
    )
    return tuple(
        MarketSession(
            session_date=row["session_date"],
            open_at=row["open_at"],
            close_at=row["close_at"],
            source=row["source"],
            calendar_version=row["calendar_version"],
        )
        for row in session.execute(text(sql), {"signal": signal}).mappings()
    )


class FrozenDailyBarsSource:
    """Recover exact per-bar payloads, never make a provider/network request."""

    def __init__(
        self,
        *,
        session: Session,
        as_of: datetime,
        expected_hashes: dict[str, tuple[str, ...]],
    ) -> None:
        self._session = session
        self._as_of = as_of
        self._expected = expected_hashes
        self._payloads: dict[object, dict[str, dict[str, Any]]] = {}

    def daily_bars_response(self, symbol: str, start: date, end: date) -> MassiveDailyBarsResponse:
        from swing_trading_assistant.strategy.shadow_qualification import ShadowEvidenceError

        expected = self._expected.get(symbol)
        rows = (
            self._session.execute(
                text("""
            WITH available AS (
              SELECT instrument_id, session_date, raw_content_hash, raw_payload_id,
                     ingested_at AS source_at, provider, adjustment_basis
              FROM daily_bars WHERE quality_status='VALID' AND is_complete=true
              UNION ALL
              SELECT instrument_id, session_date, raw_content_hash, raw_payload_id,
                     observed_at AS source_at, provider, adjustment_basis FROM daily_bar_revisions
            )
            SELECT DISTINCT ON (bar.session_date) bar.*
            FROM available bar JOIN instruments instrument ON instrument.id=bar.instrument_id
            WHERE instrument.symbol=:symbol AND bar.provider='massive'
              AND bar.adjustment_basis='split-adjusted-dividend-unadjusted'
              AND bar.source_at<=:as_of AND bar.session_date BETWEEN :start AND :end
              AND (:exact=false OR bar.raw_content_hash=ANY(:hashes))
            ORDER BY bar.session_date, bar.source_at DESC, bar.raw_content_hash DESC
        """),
                {
                    "symbol": symbol,
                    "as_of": self._as_of,
                    "start": start,
                    "end": end,
                    "exact": expected is not None,
                    "hashes": list(expected or ()),
                },
            )
            .mappings()
            .all()
        )
        hashes = tuple(row["raw_content_hash"] for row in rows)
        if len(rows) != 252 or (expected is not None and hashes != expected):
            raise ShadowEvidenceError("Exact 252-bar Shadow source revisions are unavailable.")
        results = []
        for row in rows:
            payload_id = row["raw_payload_id"]
            if payload_id not in self._payloads:
                payload = self._session.execute(
                    text(
                        "SELECT payload FROM raw_provider_payloads "
                        "WHERE id=:id AND provider='massive' AND retrieved_at<=:as_of"
                    ),
                    {"id": payload_id, "as_of": self._as_of},
                ).scalar_one_or_none()
                response = payload.get("response") if isinstance(payload, dict) else None
                request = payload.get("request") if isinstance(payload, dict) else None
                if (
                    not isinstance(response, dict)
                    or not isinstance(response.get("results"), list)
                    or not isinstance(request, dict)
                    or request.get("symbol") != symbol
                    or request.get("adjusted") is not True
                ):
                    raise ShadowEvidenceError("Original Massive raw payload is missing.")
                self._payloads[payload_id] = {
                    hashlib.sha256(
                        json.dumps(item, sort_keys=True, separators=(",", ":")).encode()
                    ).hexdigest(): item
                    for item in response["results"]
                }
            raw = self._payloads[payload_id].get(row["raw_content_hash"])
            if raw is None:
                raise ShadowEvidenceError("Shadow daily-bar source hash cannot be reconstructed.")
            results.append(raw)
        return MassiveDailyBarsResponse(
            symbol=symbol,
            status="OK",
            results=tuple(results),
            raw_payload={"ticker": symbol, "status": "OK", "results": results},
        )
