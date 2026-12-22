"""Shared helpers for the W-47 Part B fixtures (PostgreSQL and unit).

Real dates (the standing rule): the signal session is 2026-11-27 (a real Friday session,
before the W-34 wide-universe switch, so the legacy 100-name policy applies) and Part B's
switch ``EVALUATION_ONLY_EFFECTIVE_SESSION`` is pinned to it by each test. The synthetic
calendar is consecutive days ending there, as in ``test_champion_workflow``.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from test_champion_workflow import (
    NEW_YORK,
    FakeSource,
    _candidate_response,
    _raw,
    _sensor_response,
    _sessions_ending,
)

import swing_trading_assistant.evaluation_only as evaluation_only
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.persistence import PostgresChampionRepository
from swing_trading_assistant.persistence.champion import _id, _store_sessions
from swing_trading_assistant.plan_only_runtime import _EvaluationOnlyChampionRepository
from swing_trading_assistant.planning import PortfolioSnapshot
from swing_trading_assistant.providers import MassiveDailyBarsResponse
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.workflows.champion_daily import ChampionDailyWorkflow

SIGNAL = date(2026, 11, 27)
SESSIONS = _sessions_ending(SIGNAL, count=252 + 25)
HISTORY = SESSIONS[:252]
FUTURE = SESSIONS[252:]
ACTIVATION = (FUTURE[0], FUTURE[1])
CUT = HISTORY[-1].close_at + timedelta(minutes=20)
PAUSE = "PAPER_RUNTIME_GUARD_TIMED_PAUSE"
KILL = ("CHECKPOINT_KILL_2_AVERAGE_R_BELOW_FLOOR", "CHAMPION_PAPER_IDLE_AFTER_KILL")
VERSION_ID = _id(f"strategy:{BASELINE_RELEASE.strategy_id}:{BASELINE_RELEASE.version}")

postgres = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="requires PostgreSQL",
)


def switch_on(monkeypatch: pytest.MonkeyPatch, session: date = SIGNAL) -> None:
    monkeypatch.setattr(evaluation_only, "EVALUATION_ONLY_EFFECTIVE_SESSION", session)


@contextmanager
def database() -> Iterator[tuple[Connection, sessionmaker[Session]]]:
    """One connection-level transaction, rolled back (append-only journals stay clean)."""
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                yield connection, sessionmaker(
                    bind=connection, join_transaction_mode="create_savepoint"
                )
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


@contextmanager
def throwaway_database() -> Iterator[sessionmaker[Session]]:
    """A migrated database of its own, dropped afterwards: for fixtures that need several
    real transactions, whose committed append-only rows could not be removed."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.engine import make_url

    shared = make_url(os.environ["DATABASE_URL"])
    name = "swing_w47b_" + uuid.uuid4().hex
    url = shared.set(database=name)
    admin = create_engine(shared, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
    engine = create_engine(url)
    try:
        with pytest.MonkeyPatch.context() as patched:
            patched.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
            command.upgrade(Config("alembic.ini"), "head")
        yield sessionmaker(bind=engine)
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()


def seed_baseline(connection: Connection, *, at: datetime = CUT - timedelta(days=30)) -> uuid.UUID:
    """The baseline version with the ids the publication path itself would use."""
    connection.execute(text("""
        INSERT INTO strategy_versions
          (id, strategy_id, version, parameter_hash, code_hash, status, activated_at)
        VALUES (:id, :strategy, :version, :hash, :code, 'ACTIVE', :at)
    """), {"id": VERSION_ID, "strategy": BASELINE_RELEASE.strategy_id,
           "version": BASELINE_RELEASE.version, "hash": BASELINE_RELEASE.parameter_hash,
           "code": BASELINE_RELEASE.code_hash, "at": at})
    connection.execute(text("""
        INSERT INTO strategy_parameter_sets
          (id, strategy_version_id, source_hypothesis_id, schema_version, family,
           parameter_hash, parameters, created_at)
        VALUES (:id, :version_id, NULL, 'trend-pullback-parameters-v1', 'trend_pullback_v1',
                :hash, CAST(:parameters AS jsonb), :at)
    """), {"id": _id(f"strategy-parameters:{BASELINE_RELEASE.strategy_id}:"
                     f"{BASELINE_RELEASE.version}"),
           "version_id": VERSION_ID, "hash": BASELINE_RELEASE.parameter_hash,
           "parameters": json.dumps(BASELINE_RELEASE.parameters.as_json_value()), "at": at})
    return activation(connection, action="BASELINE", reasons=("TEST_BASELINE",),
                      paper_authority=True, at=at)


def activation(
    connection: Connection, *, action: str, reasons: tuple[str, ...], paper_authority: bool,
    at: datetime,
) -> uuid.UUID:
    identifier = uuid.uuid4()
    connection.execute(text("""
        INSERT INTO paper_strategy_activation_events
          (id, strategy_version_id, prior_strategy_version_id, trial_id, action,
           reason_codes, idempotency_key, paper_authority, live_authority, occurred_at)
        VALUES (:id, :version_id, NULL, NULL, :action, CAST(:reasons AS jsonb), :key,
                :authority, false, :at)
    """), {"id": identifier, "version_id": VERSION_ID, "action": action,
           "reasons": json.dumps(list(reasons)), "key": f"test-activation:{identifier}",
           "authority": paper_authority, "at": at})
    return identifier


def freeze(connection: Connection, *, reasons: tuple[str, ...] = (PAUSE,),
           at: datetime = CUT - timedelta(days=1)) -> uuid.UUID:
    return activation(connection, action="FROZEN", reasons=reasons, paper_authority=False,
                      at=at)


def counts(connection: Connection) -> dict[str, int]:
    """Fixture 10's invariant: authority tables the Part B path must never write."""
    return {
        table: int(connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one())
        for table in ("paper_strategy_activation_events", "trade_plans", "order_intents",
                      "paper_universe_releases", "strategy_versions")
    }


def publication_binding(
    repository: PostgresChampionRepository, signal_session: date, at: datetime,
) -> dict[str, Any]:
    """The resolver's marker argument as the planner passes it: from the switch on, the
    cut's own reserved marker (a release without one is refused); before it, none."""
    if not evaluation_only.evaluation_only_effective(signal_session):
        return {}
    return {"binding_marker": repository.reserve_evaluation_cut(
        signal_session=signal_session, mode=evaluation_only.CUT_MODE_PUBLICATION,
        activation_event_id=None, reserved_at=at)}


def _factor(symbol: str) -> Decimal:
    """A per-symbol price scale: bars (and so decision hashes) differ between symbols."""
    import hashlib

    digest = int(hashlib.sha256(symbol.encode()).hexdigest(), 16)
    return Decimal(1) + Decimal(digest % 999_983) / Decimal(10_000_000)


def _scaled(response: MassiveDailyBarsResponse, symbol: str) -> MassiveDailyBarsResponse:
    factor = _factor(symbol)
    rows = tuple(
        {**row, **{key: str((Decimal(str(row[key])) * factor).quantize(Decimal("0.00000001")))
                   for key in ("o", "h", "l", "c")}}
        for row in response.results
    )
    return MassiveDailyBarsResponse(symbol, "OK", rows, {"status": "OK", "results": list(rows)})


def flat_response(symbol: str, sessions: tuple[MarketSession, ...]) -> MassiveDailyBarsResponse:
    """A liquid non-candidate (REJECTED: no setup)."""
    rows = tuple(_raw(session, Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"),
                      Decimal("10000000")) for session in sessions)
    return _scaled(
        MassiveDailyBarsResponse(symbol, "OK", rows, {"status": "OK", "results": list(rows)}),
        symbol,
    )


def source(candidates: tuple[str, ...], rejected: tuple[str, ...] = ()) -> FakeSource:
    responses: dict[str, MassiveDailyBarsResponse] = {
        name: _sensor_response(name, HISTORY) for name in ("SPY", "QQQ", "XLK")
    }
    for symbol in candidates:
        responses[symbol] = _scaled(_candidate_response(symbol, HISTORY), symbol)
    for symbol in rejected:
        responses[symbol] = flat_response(symbol, HISTORY)
    return FakeSource(responses)


def run_evaluation_only(
    factory: sessionmaker[Session], *, activation_event_id: uuid.UUID,
    symbols: tuple[str, ...], feed: FakeSource, buckets: dict[str, str] | None = None,
    universe_version: str = "test-evidence", held: frozenset[str] = frozenset(),
    now: datetime = CUT, publish: bool = False,
) -> Any:
    repository = PostgresChampionRepository(factory)
    target = (
        _EvaluationOnlyChampionRepository(repository, activation_event_id=activation_event_id)
        if not publish else repository
    )
    return ChampionDailyWorkflow(feed, target).run(
        symbols=symbols,
        universe_version=universe_version,
        universe_buckets=buckets or {symbol: "core_technology" for symbol in symbols},
        history_sessions=HISTORY,
        activation_sessions=ACTIVATION,
        portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
        now=now,
        held_symbols=held,
        holdings_policy=repository,
        publish=publish,
    )


def store_market_sessions(connection: Connection, sessions: tuple[MarketSession, ...]) -> None:
    factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
    with factory.begin() as session:
        _store_sessions(session, sessions, sessions[-1].close_at)


def ny_noon(day: date) -> datetime:
    return datetime.combine(day, time(12), NEW_YORK).astimezone(UTC)
