"""PS-075: Shadow catch-up planning rebuilds the exact published Champion cut."""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from test_champion_workflow import FakeSource, _candidate_response, _sensor_response, _sessions

from swing_trading_assistant.ingestion import normalize_massive_daily_bars
from swing_trading_assistant.persistence import PostgresChampionRepository
from swing_trading_assistant.planning import PortfolioSnapshot
from swing_trading_assistant.providers import MassiveDailyBarsResponse
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.strategy.shadow_qualification import ShadowEvidenceError
from swing_trading_assistant.strategy.shadow_runtime import PublishedChampionCutSource
from swing_trading_assistant.workflows.champion_daily import SENSORS, ChampionDailyWorkflow

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires isolated migrated PostgreSQL",
)


def _revised(response: MassiveDailyBarsResponse) -> MassiveDailyBarsResponse:
    rows = [dict(item) for item in response.results]
    rows[-1]["c"] = str(Decimal(str(rows[-1]["c"])) + Decimal("1.25"))
    rows[-1]["h"] = str(Decimal(str(rows[-1]["h"])) + Decimal("1.25"))
    return MassiveDailyBarsResponse(
        response.symbol, "OK", tuple(rows), {"status": "OK", "results": rows},
    )


def test_ps_075_published_cut_ignores_provider_revisions_after_publication():
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
            repository = PostgresChampionRepository(factory)
            sessions = _sessions(267)
            history = sessions[:252]
            published = history[-1].close_at + timedelta(minutes=20)
            original = {symbol: _sensor_response(symbol, history) for symbol in SENSORS}
            original["XYZ"] = _candidate_response("XYZ", history)
            run = {
                "symbols": ("XYZ",), "universe_version": "test-published-cut",
                "universe_buckets": {"XYZ": "core_technology"}, "history_sessions": history,
                "activation_sessions": (sessions[252], sessions[253]),
                "portfolio": PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            }
            ChampionDailyWorkflow(FakeSource(dict(original)), repository).run(
                **run, now=published,
            )
            window = (history[0].session_date, history[-1].session_date)

            def hashes(response: MassiveDailyBarsResponse) -> list[str]:
                return [item.raw_content_hash for item in normalize_massive_daily_bars(
                    response, expected_sessions=history, ingested_at=published,
                )]

            def rebuilt(symbols: tuple[str, ...] = ("XYZ",)) -> PublishedChampionCutSource:
                return PublishedChampionCutSource(
                    factory=factory, release=BASELINE_RELEASE, symbols=symbols,
                    history_sessions=history,
                )

            cut = rebuilt()
            for symbol in ("XYZ", *SENSORS):
                assert hashes(cut.daily_bars_response(symbol, *window)) == hashes(
                    original[symbol]
                )
            cut.close()

            # Production shape: the provider revises the signal-session bars after
            # publication and a recompute stores the revisions and a conflict audit.
            revised = {symbol: _revised(response) for symbol, response in original.items()}
            summary = ChampionDailyWorkflow(FakeSource(revised), repository).run(
                **run, now=published + timedelta(hours=2),
            )
            assert summary.quarantined == 1
            assert repository.champion_output_status(
                signal_session=window[1], symbols=("XYZ",),
            ) == "PUBLISHED_WITH_LATER_INPUT_CONFLICT"
            cut = rebuilt()
            for symbol in ("XYZ", *SENSORS):
                rebuilt_hashes = hashes(cut.daily_bars_response(symbol, *window))
                assert rebuilt_hashes == hashes(original[symbol])
                assert rebuilt_hashes != hashes(revised[symbol])
            cut.close()

            # An incomplete population, another release or a different window
            # never yields bars.
            with pytest.raises(ShadowEvidenceError, match="incomplete"):
                rebuilt(("XYZ", "MISSING")).daily_bars_response("XYZ", *window)
            with pytest.raises(ShadowEvidenceError, match="outside"):
                rebuilt().daily_bars_response("XYZ", window[0] + timedelta(days=1), window[1])
            with pytest.raises(ShadowEvidenceError):
                PublishedChampionCutSource(
                    factory=factory, release=replace(BASELINE_RELEASE, version="other"),
                    symbols=("XYZ",), history_sessions=history,
                ).daily_bars_response("XYZ", *window)
            transaction.rollback()
    finally:
        engine.dispose()
