"""A real planner cycle on PostgreSQL with synthetic providers (W-47 Part B, 20.8.2).

The runner, workflow, repository and authority are the production classes; only Massive,
the Alpaca calendar and (by a subclass hook) a crash right after a commit are synthetic.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from typing import Any

from sqlalchemy.orm import Session, sessionmaker
from test_champion_workflow import _sensor_response
from test_plan_only_runtime import _settings
from w47b_support import HISTORY, SESSIONS, SIGNAL, _scaled, flat_response, ny_noon

from swing_trading_assistant.persistence import PostgresChampionRepository
from swing_trading_assistant.plan_only_runtime import DefaultWorkerRuntimeFactory
from swing_trading_assistant.providers import (
    MassiveDailyBarsResponse,
    MassiveFullMarketSnapshotResponse,
    MassiveTickerReferenceResponse,
)
from swing_trading_assistant.strategy.activation import PostgresPaperStrategyAuthority
from swing_trading_assistant.strategy.release import StrategyRelease
from swing_trading_assistant.workflows.champion_daily import ChampionDailyWorkflow

CORE = ("CAND", "FLAT")
NOMINATED = ("NOMA", "NOMB")
ENV = {
    "CORE_UNIVERSE_SYMBOLS": ",".join(CORE),
    "CHAMPION_PAPER_EQUITY": "20000",
    "CHAMPION_PAPER_SETTLED_CASH": "20000",
}


class Crash(RuntimeError):
    """The process died here: what was committed before stays, nothing after ran."""


class Massive:
    """Two nominations, both eligible; bars for every member and sensor."""

    def __init__(self, *, fail_snapshot: bool = False,
                 nominated: tuple[str, ...] = NOMINATED) -> None:
        self.fail_snapshot = fail_snapshot
        self.nominated = nominated

    def full_market_snapshot(self) -> MassiveFullMarketSnapshotResponse:
        if self.fail_snapshot:
            raise Crash("before any cut work")
        updated = int(ny_noon(SIGNAL).timestamp()) * 1_000_000_000
        names = [*self.nominated, *(f"X{index:04d}" for index in range(1000))]
        rows = tuple(
            {"ticker": name, "updated": updated,
             "day": {"c": 100, "v": 10_000_000 if name in self.nominated else 1}}
            for name in names
        )
        return MassiveFullMarketSnapshotResponse(
            status="OK", results=rows,
            raw_payload={"status": "OK", "count": len(rows), "tickers": list(rows)},
        )

    def ticker_reference_response(
        self, symbol: str, *, as_of: date,
    ) -> MassiveTickerReferenceResponse:
        result = {"ticker": symbol, "type": "CS", "active": True, "market": "stocks",
                  "locale": "us", "currency_name": "USD"}
        return MassiveTickerReferenceResponse(symbol, "OK", result, {"results": result})

    def daily_bars_response(
        self, symbol: str, start: date, end: date,
    ) -> MassiveDailyBarsResponse:
        from test_champion_workflow import _candidate_response

        if symbol in ("SPY", "QQQ", "XLK"):
            return _sensor_response(symbol, HISTORY)
        if symbol == "CAND":
            return _scaled(_candidate_response(symbol, HISTORY), symbol)
        return flat_response(symbol, HISTORY)

    def close(self) -> None:
        return None


class Calendar:
    def calendar(self, start: date, end: date) -> list[dict[str, Any]]:
        return [{"date": item.session_date.isoformat(), "open": "09:30", "close": "16:00"}
                for item in SESSIONS if start <= item.session_date <= end]

    def close(self) -> None:
        return None


class CrashingRepository(PostgresChampionRepository):
    """Dies right before or right after one durable write."""

    crash_before: str | None = None
    crash_after: str | None = None

    def _hook(self, name: str, call: Callable[[], Any]) -> Any:
        if self.crash_before == name:
            raise Crash(f"before {name}")
        result = call()
        if self.crash_after == name:
            raise Crash(f"after {name} committed")
        return result

    def persist_discovery(self, **values: Any) -> bool:
        return bool(self._hook("discovery", lambda: PostgresChampionRepository.persist_discovery(
            self, **values)))

    def persist_universe_assessment(self, **values: Any) -> bool:
        return bool(self._hook("enrichment", lambda: (
            PostgresChampionRepository.persist_universe_assessment(self, **values))))

    def resolve_paper_research_universe(self, **values: Any) -> Any:
        return self._hook("release", lambda: (
            PostgresChampionRepository.resolve_paper_research_universe(self, **values)))

    def resolve_evidence_research_universe(self, **values: Any) -> Any:
        return self._hook("release", lambda: (
            PostgresChampionRepository.resolve_evidence_research_universe(self, **values)))


class _Authority:
    def __init__(self, release: StrategyRelease) -> None:
        self._release = release

    def active_release(self) -> StrategyRelease:
        return self._release


def cycle(
    factory: sessionmaker[Session], *, now: datetime, crash_before: str | None = None,
    crash_after: str | None = None, fail_snapshot: bool = False,
    release: StrategyRelease | None = None,
    workflow_builder: Any = ChampionDailyWorkflow,
    shadow: Any = None, nominated: tuple[str, ...] = NOMINATED,
) -> Any:
    """One cycle of a cold planner process. ``release`` pins a synthetic active identity;
    otherwise the stored activation rows decide (a FROZEN latest row evaluates only)."""
    def repository(_settings: Any, *, release: StrategyRelease) -> CrashingRepository:
        built = CrashingRepository(factory, release=release)
        built.crash_before, built.crash_after = crash_before, crash_after
        return built

    runtime = DefaultWorkerRuntimeFactory(
        env=ENV,
        massive_builder=lambda *_args: Massive(  # type: ignore[arg-type,return-value]
            fail_snapshot=fail_snapshot, nominated=nominated),
        alpaca_builder=lambda *_args, **_kwargs: Calendar(),  # type: ignore[arg-type,return-value]
        repository_builder=repository,
        workflow_builder=workflow_builder,
        authority_builder=lambda _settings: (  # type: ignore[arg-type,return-value]
            PostgresPaperStrategyAuthority(factory) if release is None else _Authority(release)
        ),
        shadow_coordinator_builder=None if shadow is None else lambda _settings: shadow,
    )
    settings = replace(_settings(), universe_discovery_enabled=True)
    return runtime.create_plan_only(settings).run_cycle(now=now)


def universe_arguments(**overrides: Any) -> dict[str, Any]:
    """Resolver arguments of a core-only universe (no stored discovery needed)."""
    return {
        "signal_session": SIGNAL, "discovery_version": "test", "assessment_version": "test",
        "base_universe_version": "core-test-v1", "core_symbols": CORE,
        "core_buckets": tuple((symbol, "core_technology") for symbol in CORE), **overrides,
    }


__all__ = ["CORE", "Crash", "cycle", "universe_arguments"]
