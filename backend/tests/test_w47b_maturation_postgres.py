"""W-47 Part B on PostgreSQL: outcome states, split evidence, passes and forward bars.

Fixtures b03-b03d, b04a, b05a, b11a-b11j and b12 of the B3 fixture map, the 18.8 fixtures
1-6 and GPT's deadline-skip fixture (18.9). Real dates (w47b_support: signal session
2026-11-27, the switch pinned to it). Every test rolls back.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from w47b_runner import universe_arguments
from w47b_support import (
    FUTURE,
    KILL,
    PAUSE,
    SESSIONS,
    SIGNAL,
    VERSION_ID,
    database,
    freeze,
    ny_noon,
    postgres,
    publication_binding,
    seed_baseline,
    store_market_sessions,
    switch_on,
)

from swing_trading_assistant import shadow_outcome_states as sos
from swing_trading_assistant.deployed_revision import REVISION_ENVIRONMENT_KEY
from swing_trading_assistant.history_backfill import (
    HistoryBackfillConfig,
    PostgresHistoryBackfillRepository,
    run_history_backfill,
)
from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.persistence import PostgresChampionRepository, champion
from swing_trading_assistant.persistence import split_reference as sr
from swing_trading_assistant.persistence.champion import _id
from swing_trading_assistant.providers import MassiveDailyBarsResponse
from swing_trading_assistant.providers.massive import MassiveError, MassiveReferencePages

pytestmark = postgres

H = {h: FUTURE[h - 1].session_date for h in (1, 3, 5, 10)}
F = [session.session_date for session in FUTURE]
REVISION = "a" * 40


# --- seeding ------------------------------------------------------------------------------


def _hash(*parts: object) -> str:
    return hashlib.sha256(":".join(str(part) for part in parts).encode()).hexdigest()


def _instrument(connection, symbol: str) -> uuid.UUID:  # type: ignore[no-untyped-def]
    identifier = _id(f"instrument:{symbol}")
    connection.execute(text("""
        INSERT INTO instruments (id, symbol, asset_type, exchange, currency, is_active,
                                 created_at)
        VALUES (:id, :symbol, 'EQUITY_OR_ETF', 'US', 'USD', true, :at)
        ON CONFLICT (symbol) DO NOTHING
    """), {"id": identifier, "symbol": symbol, "at": ny_noon(SIGNAL)})
    return identifier


def _bar(connection, instrument, day: date, close: str, stored: datetime,  # type: ignore[no-untyped-def]
         digest: str | None = None) -> str:
    digest = digest or _hash(instrument, day, close)
    value = Decimal(close)
    connection.execute(text("""
        INSERT INTO daily_bars
          (id, instrument_id, session_date, open, high, low, close, volume, provider,
           adjustment_basis, provider_timestamp, ingested_at, raw_content_hash,
           quality_status, is_complete)
        VALUES (:id, :instrument, :day, :v, :v, :v, :v, 1000000, 'massive',
                'split-adjusted-dividend-unadjusted', :ts, :stored, :hash, 'VALID', true)
    """), {"id": uuid.uuid4(), "instrument": instrument, "day": day, "v": value,
           "ts": ny_noon(day), "stored": stored, "hash": digest})
    return digest


def _revision(connection, instrument, day: date, close: str, observed: datetime,  # type: ignore[no-untyped-def]
              digest: str | None = None) -> str:
    digest = digest or _hash("revision", instrument, day, close, observed)
    payload = uuid.uuid4()
    connection.execute(text("""
        INSERT INTO raw_provider_payloads (id, provider, endpoint, content_hash, retrieved_at,
                                           payload)
        VALUES (:id, 'massive', '/v2/aggs/ticker', :hash, :at, '{}'::jsonb)
    """), {"id": payload, "hash": _hash("payload", payload), "at": observed})
    value = Decimal(close)
    connection.execute(text("""
        INSERT INTO daily_bar_revisions
          (id, instrument_id, session_date, open, high, low, close, volume, provider,
           adjustment_basis, provider_timestamp, raw_content_hash, raw_payload_id, observed_at)
        VALUES (:id, :instrument, :day, :v, :v, :v, :v, 1000000, 'massive',
                'split-adjusted-dividend-unadjusted', :ts, :hash, :payload, :observed)
    """), {"id": uuid.uuid4(), "instrument": instrument, "day": day, "v": value,
           "ts": ny_noon(day), "hash": digest, "payload": payload, "observed": observed})
    return digest


def _evaluation(connection, instrument, *, status: str = "ENTRY_AUTHORITY_DISABLED",  # type: ignore[no-untyped-def]
                signal_bar_hash: str, signal_session: date = SIGNAL) -> uuid.UUID:
    identifier = uuid.uuid4()
    snapshot = {"status": status, "bar_content_hashes": [signal_bar_hash],
                "candidate": None if status == "REJECTED" else {"entry_trigger": "101"}}
    connection.execute(text("""
        INSERT INTO strategy_evaluations
          (id, instrument_id, strategy_version_id, signal_session, input_hash, decision_hash,
           status, rejection_reasons, decision_snapshot, created_at)
        VALUES (:id, :instrument, :version, :session, :input, :decision, :status, '[]'::jsonb,
                CAST(:snapshot AS jsonb), :at)
    """), {"id": identifier, "instrument": instrument, "version": VERSION_ID,
           "session": signal_session, "input": _hash("input", identifier),
           "decision": _hash("decision", identifier), "status": status,
           "snapshot": json.dumps(snapshot), "at": ny_noon(signal_session)})
    return identifier


class Splits:
    """A fake split-reference adapter (the MassiveReferencePages shape)."""

    def __init__(self, dates: tuple[date, ...] = (), *, pages: int = 1, results_key: bool = True,
                 fail: bool = False) -> None:
        self.dates, self.pages, self.results_key, self.fail = dates, pages, results_key, fail
        self.calls: list[str] = []

    def reference_splits(self, symbol: str) -> MassiveReferencePages:
        self.calls.append(symbol)
        if self.fail:
            raise MassiveError("Massive splits request failed with HTTP 503.")
        records = [{"ticker": symbol, "execution_date": day.isoformat(), "split_from": 1,
                    "split_to": 2} for day in self.dates]
        raw_pages: list[dict[str, Any]] = []
        for index in range(self.pages):
            chunk = records if index == self.pages - 1 else []
            page: dict[str, Any] = {"status": "OK"}
            if self.results_key or chunk:
                page["results"] = chunk
            if index < self.pages - 1:
                page["next_url"] = f"https://api.massive.com/v3/reference/splits?cursor={index}"
            raw_pages.append(page)
        return MassiveReferencePages(symbol, "/v3/reference/splits", tuple(records),
                                     tuple(raw_pages))


def _lookup(factory, symbol, instrument, splits, at: datetime, *, contract: bool = True):  # type: ignore[no-untyped-def]
    return sr.record_split_lookup(factory, symbol=symbol, instrument_id=instrument,
                                  source=splits, clock=lambda: at,
                                  empty_contract_established=contract)


def _window(  # type: ignore[no-untyped-def]
    connection, symbol: str, closes: list[str], *, stored: dict[int, datetime] | None = None,
    signal_close: str = "100",
) -> tuple[uuid.UUID, uuid.UUID, str]:
    """Signal bar plus ``closes`` for FUTURE[0..]; each stored on its own session's evening."""
    instrument = _instrument(connection, symbol)
    signal_hash = _bar(connection, instrument, SIGNAL, signal_close, ny_noon(SIGNAL)
                       + timedelta(hours=5))
    for index, close in enumerate(closes):
        when = (stored or {}).get(index, ny_noon(F[index]) + timedelta(hours=5))
        _bar(connection, instrument, F[index], close, when)
    evaluation = _evaluation(connection, instrument, signal_bar_hash=signal_hash)
    return instrument, evaluation, signal_hash


def _states(connection, evaluation) -> dict[int, dict[str, Any]]:  # type: ignore[no-untyped-def]
    return {
        row["horizon_sessions"]: dict(row) for row in connection.execute(text("""
            SELECT * FROM shadow_candidate_outcome_states WHERE evaluation_id = :id
        """), {"id": evaluation}).mappings()
    }


def _outcomes(connection, evaluation) -> dict[int, dict[str, Any]]:  # type: ignore[no-untyped-def]
    return {
        row["horizon_sessions"]: dict(row) for row in connection.execute(text("""
            SELECT * FROM shadow_candidate_outcomes WHERE evaluation_id = :id
        """), {"id": evaluation}).mappings()
    }


def _mature(factory, at: datetime) -> tuple[int, int]:  # type: ignore[no-untyped-def]
    """The post-refresh maturation at ``at``, every stored lookup made by this pass."""
    with factory() as session:
        instruments = session.execute(text(
            "SELECT DISTINCT instrument_id FROM split_reference_lookups")).scalars().all()
    completed = max(s.session_date for s in SESSIONS if s.close_at <= at)
    return PostgresChampionRepository(factory)._mature(
        pass_clock_at=at, refresh=sos.PostRefreshEvidence(completed, frozenset(instruments)))


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    switch_on(monkeypatch)
    monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, REVISION)
    with database() as (connection, factory):
        seed_baseline(connection)
        store_market_sessions(connection, SESSIONS)
        yield connection, factory


LATE = ny_noon(F[-1]) + timedelta(hours=6)  # every horizon closed, coverage reaches it
TEN = ["100"] * 10


# --- b11: splits never give a mixed-basis return ------------------------------------------


def test_b11a_two_for_one_split_is_unavailable_never_minus_50(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "SPLT", ["100", "100"] + ["50"] * 8)
    _lookup(factory, "SPLT", instrument, Splits((F[2],)), LATE)
    _mature(factory, LATE)
    states, outcomes = _states(connection, evaluation), _outcomes(connection, evaluation)
    assert states[1]["state"] == "MATURED" and outcomes[1]["close_return"] == 0
    for horizon in (3, 5, 10):
        assert states[horizon]["state"] == "UNAVAILABLE"
        assert states[horizon]["reason"] == "SPLIT_IN_WINDOW"
        assert horizon not in outcomes
    assert all(row["close_return"] != Decimal("-0.5") for row in outcomes.values())
    snapshot = connection.execute(text(
        "SELECT decision_snapshot FROM strategy_evaluations WHERE id = :id"),
        {"id": evaluation}).scalar_one()
    assert snapshot["candidate"] == {"entry_trigger": "101"}  # signal-time snapshot unchanged


def test_b11b_reverse_split_never_plus_100(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "RVRS", ["100"] + ["200"] * 9)
    _lookup(factory, "RVRS", instrument, Splits((F[1],)), LATE)
    _mature(factory, LATE)
    states, outcomes = _states(connection, evaluation), _outcomes(connection, evaluation)
    assert {h: states[h]["reason"] for h in (3, 5, 10)} == dict.fromkeys(
        (3, 5, 10), "SPLIT_IN_WINDOW")
    assert all(row["close_return"] != Decimal("1") for row in outcomes.values())


def test_b11c_split_with_genuine_move_is_neither_zero_nor_minus_45(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "MOVE", ["100"] + ["55"] * 9)
    _lookup(factory, "MOVE", instrument, Splits((F[1],)), LATE)
    _mature(factory, LATE)
    outcomes = _outcomes(connection, evaluation)
    assert set(outcomes) == {1}
    assert all(row["close_return"] not in (Decimal("0"), Decimal("-0.45"))
               for horizon, row in outcomes.items() if horizon > 1)
    assert _states(connection, evaluation)[10]["reason"] == "SPLIT_IN_WINDOW"


def test_b11d_ordinary_close_correction_keeps_the_stored_outcome(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "CORR", TEN)
    _revision(connection, instrument, F[1], "101", ny_noon(F[3]))  # a later corrected close
    _lookup(factory, "CORR", instrument, Splits(), LATE)
    _mature(factory, LATE)
    states, outcomes = _states(connection, evaluation), _outcomes(connection, evaluation)
    assert {h: states[h]["state"] for h in (1, 3, 5, 10)} == dict.fromkeys(
        (1, 3, 5, 10), "MATURED")
    assert outcomes[3]["close_return"] == 0  # the stored daily_bars close, never the revision
    assert states[1]["close_revision_count"] == 0
    assert states[3]["close_revision_count"] == 1


def test_b11e_original_only_bar_counts_zero(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "ORIG", TEN)
    _lookup(factory, "ORIG", instrument, Splits(), LATE)
    _mature(factory, LATE)
    assert {row["close_revision_count"] for row in _states(connection, evaluation).values()} == {0}


def test_b11f_first_revision_is_compared_with_the_daily_bars_original(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "REVS", TEN)
    _revision(connection, instrument, F[0], "102", ny_noon(F[1]))  # changes the close: 1
    _revision(connection, instrument, F[0], "102", ny_noon(F[2]),
              digest=_hash("same close other payload"))  # same close: not counted
    _revision(connection, instrument, F[0], "103", LATE + timedelta(days=1))  # after cutoff
    _lookup(factory, "REVS", instrument, Splits(), LATE)
    _mature(factory, LATE)
    assert _states(connection, evaluation)[1]["close_revision_count"] == 1


def test_b11g_split_on_the_signal_session_leaves_the_outcome_available(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "SIGS", TEN)
    _lookup(factory, "SIGS", instrument, Splits((SIGNAL,)), LATE)
    _mature(factory, LATE)
    assert {row["state"] for row in _states(connection, evaluation).values()} == {"MATURED"}


def test_b11h_split_on_the_horizon_session_is_in_window(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "HORZ", TEN)
    _lookup(factory, "HORZ", instrument, Splits((H[1],)), LATE)
    _mature(factory, LATE)
    states = _states(connection, evaluation)
    assert states[1]["reason"] == "SPLIT_IN_WINDOW"
    assert states[10]["reason"] == "SPLIT_IN_WINDOW"


def test_b11i_failed_or_incomplete_lookup_follows_the_retry_policy(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    failed_instrument, failed, _ = _window(connection, "FAIL", TEN)
    incomplete_instrument, incomplete, _ = _window(connection, "INCP", TEN)
    early = ny_noon(F[2]) + timedelta(hours=6)  # horizon 1 closed, < 3 sessions after it
    _lookup(factory, "FAIL", failed_instrument, Splits(fail=True), early)
    _lookup(factory, "INCP", incomplete_instrument, Splits(results_key=False), early,
            contract=False)
    _mature(factory, early)
    assert _states(connection, failed) == {} and _states(connection, incomplete) == {}
    # Three completed sessions after horizon 1: terminal with its own reason.
    later = ny_noon(F[4]) + timedelta(hours=6)
    _mature(factory, later)
    assert _states(connection, failed)[1]["reason"] == "SPLIT_COVERAGE_FAILED"
    assert _states(connection, incomplete)[1]["reason"] == "SPLIT_COVERAGE_INCOMPLETE"
    assert 3 not in _states(connection, failed)  # horizon 3 still retried
    # Unavailable is kept apart from immature, and maturation no longer targets it.
    assert _outcomes(connection, failed) == {}
    from swing_trading_assistant.persistence.champion import _MATURATION_CANDIDATES_SQL

    targeted = connection.execute(text(_MATURATION_CANDIDATES_SQL)).mappings().all()
    # The later horizons end on a lookup made after their own close (section 23.2).
    _lookup(factory, "FAIL", failed_instrument, Splits(fail=True), LATE)
    _lookup(factory, "INCP", incomplete_instrument, Splits(results_key=False), LATE,
            contract=False)
    _mature(factory, LATE + timedelta(days=5))
    targeted_after = {row["evaluation_id"] for row in connection.execute(
        text(_MATURATION_CANDIDATES_SQL)).mappings()}
    assert failed in {row["evaluation_id"] for row in targeted}
    assert failed not in targeted_after and incomplete not in targeted_after


def test_b11j_post_horizon_split_before_a_late_intermediate_backfill(db) -> None:  # type: ignore[no-untyped-def]
    """Both endpoints stored before a split after the horizon; an intermediate bar first
    stored after it: ADJUSTMENT_BASIS_UNVERIFIED (14.1 item 3, the added b11j case)."""
    connection, factory = db
    split_day = F[5]
    late_store = ny_noon(F[6]) + timedelta(hours=5)
    instrument, evaluation, _ = _window(connection, "LATE", TEN, stored={1: late_store})
    _lookup(factory, "LATE", instrument, Splits((split_day,)), LATE)
    _mature(factory, LATE)
    states = _states(connection, evaluation)
    assert states[1]["state"] == "MATURED"  # its window does not hold the late bar
    assert states[3]["reason"] == "ADJUSTMENT_BASIS_UNVERIFIED"
    assert states[3]["bars_first_stored_through"] == F[6]
    assert states[10]["reason"] == "SPLIT_IN_WINDOW"  # the first condition takes precedence
    assert 3 not in _outcomes(connection, evaluation)


def test_unverified_lookups_fail_closed_without_f5(db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """18.3: with F5 not established no lookup is verified, so every state is UNAVAILABLE."""
    connection, factory = db
    monkeypatch.setattr(sr, "F5_EMPTY_CONTRACT_ESTABLISHED", False)
    instrument, evaluation, _ = _window(connection, "PREF", TEN)
    sr.record_split_lookup(factory, symbol="PREF", instrument_id=instrument, source=Splits(),
                           clock=lambda: LATE)
    _mature(factory, LATE)
    assert {row["reason"] for row in _states(connection, evaluation).values()} == {
        "SPLIT_COVERAGE_INCOMPLETE"}


# --- b04a, b05a: a signal before the freeze matures during it -----------------------------


@pytest.mark.parametrize("reasons", [(PAUSE,), KILL], ids=["b04a_pause", "b05a_kill"])
def test_b04a_b05a_signal_before_freeze_matures_during_it(db, reasons, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    monkeypatch.setattr(sr, "F5_EMPTY_CONTRACT_ESTABLISHED", True)
    instrument = _instrument(connection, "PRE")
    signal_hash = _bar(connection, instrument, SIGNAL, "100", ny_noon(SIGNAL))
    for index in range(10):
        _bar(connection, instrument, F[index], "110", ny_noon(F[index]) + timedelta(hours=5))
    evaluation = _evaluation(connection, instrument, status="ACCEPTED",
                             signal_bar_hash=signal_hash)
    freeze(connection, reasons=reasons, at=ny_noon(F[1]))  # FROZEN at signal + 2
    before = connection.execute(text(
        "SELECT count(*) FROM paper_strategy_activation_events")).scalar_one()
    record = PostgresChampionRepository(factory).run_maturation_pass(
        refresh_started_at=LATE, pass_kind="UPKEEP", refresh_targets=0,
        refresh_failed_targets=0, clock=lambda: LATE,
        split_source=Splits(),
    )
    assert record is not None
    outcomes = _outcomes(connection, evaluation)
    assert set(outcomes) == {1, 3, 5, 10}
    assert outcomes[10]["close_return"] == Decimal("0.1")
    assert connection.execute(text(
        "SELECT count(*) FROM paper_strategy_activation_events")).scalar_one() == before


def test_split_lookup_uses_the_pass_source_once_per_symbol(db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    monkeypatch.setattr(sr, "F5_EMPTY_CONTRACT_ESTABLISHED", True)
    _window(connection, "ONCE", TEN)
    splits = Splits()
    record = PostgresChampionRepository(factory).run_maturation_pass(
        refresh_started_at=LATE, pass_kind="UPKEEP", refresh_targets=0,
        refresh_failed_targets=0, clock=lambda: LATE, split_source=splits,
    )
    assert splits.calls == ["ONCE"]
    assert record is not None and record.states_written == 4 and record.outcomes_written == 4
    # A verified lookup reaching today is reused: no second provider call.
    PostgresChampionRepository(factory).run_maturation_pass(
        refresh_started_at=LATE, pass_kind="UPKEEP", refresh_targets=0,
        refresh_failed_targets=0, clock=lambda: LATE, split_source=splits,
    )
    assert splits.calls == ["ONCE"]


# --- 18.8 item 4: the split lookup record --------------------------------------------------


def test_18_8_4_split_lookup_storage(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument = _instrument(connection, "LKUP")

    def lookup(splits, contract):  # type: ignore[no-untyped-def]
        identifier = _lookup(factory, "LKUP", instrument, splits, LATE, contract=contract)
        return dict(connection.execute(text(
            "SELECT * FROM split_reference_lookups WHERE id = :id"),
            {"id": identifier}).mappings().one())

    verified = lookup(Splits((F[3],), pages=3), True)
    assert verified["outcome"] == "OK" and verified["all_pages_read"]
    assert verified["page_count"] == 3 and verified["record_count"] == 1
    assert verified["coverage_scope"] == "FULL_SYMBOL_HISTORY"
    assert verified["coverage_through"] == sos.new_york_date(LATE)
    assert verified["request_params_sha256"] == sr.request_params_sha256("LKUP")
    absent = lookup(Splits(results_key=False), True)  # an absent results field
    assert absent["empty_contract_established"] is False and absent["coverage_scope"] is None
    failed = lookup(Splits(fail=True), True)
    assert failed["outcome"] == "FAILED" and failed["failure"] == "MassiveError"
    events = connection.execute(text(
        "SELECT execution_date FROM split_reference_events WHERE lookup_id = :id"),
        {"id": verified["id"]}).scalars().all()
    assert events == [F[3]]


class _PageShape(Splits):
    """One provider answer with the given raw page and no split record."""

    def __init__(self, page: dict[str, Any]) -> None:
        super().__init__()
        self.page = page

    def reference_splits(self, symbol: str) -> MassiveReferencePages:
        self.calls.append(symbol)
        return MassiveReferencePages(symbol, "/v3/reference/splits", (), (self.page,))


@pytest.mark.parametrize("splits,outcome,verified", [
    (Splits(), "OK", True),                                          # results: []
    (Splits((F[3],), pages=3), "OK", True),                          # past one page
    (Splits(results_key=False), "OK", False),                        # results absent
    (Splits(pages=2, results_key=False), "OK", False),               # absent on every page
    (_PageShape({"status": "OK", "results": None}), "OK", False),
    (_PageShape({"status": "OK", "results": {}}), "OK", False),
    (Splits(fail=True), "FAILED", False),                            # HTTP 503
], ids=["empty_list", "three_pages", "absent", "absent_two_pages", "null", "not_a_list",
        "http_failure"])
def test_f5_shipped_flag_verifies_only_a_results_list(  # type: ignore[no-untyped-def]
    db, splits, outcome, verified,
) -> None:
    """F5 as released (no override): an empty ``results`` list is a verified answer; an
    absent or non-list ``results`` and an HTTP failure never are. Only a verified lookup
    after the latest close takes the symbol off the needs list."""
    connection, factory = db
    assert sr.F5_EMPTY_CONTRACT_ESTABLISHED is True
    instrument, _evaluation_id, _ = _window(connection, "FLAG", TEN)

    def needs(at: datetime) -> list[str]:
        with factory() as session:
            return [row["symbol"] for row in champion._split_lookup_needs(session, at)]

    evening = ny_noon(F[10]) + timedelta(hours=6)
    assert needs(evening) == ["FLAG"]
    identifier = sr.record_split_lookup(
        factory, symbol="FLAG", instrument_id=instrument, source=splits, clock=lambda: evening)
    row = connection.execute(text("SELECT * FROM split_reference_lookups WHERE id = :id"),
                             {"id": identifier}).mappings().one()
    assert row["outcome"] == outcome
    assert row["empty_contract_established"] is verified
    assert row["coverage_scope"] == ("FULL_SYMBOL_HISTORY" if verified else None)
    assert row["coverage_through"] == (F[10] if verified else None)
    with factory() as session:
        covering = sr.covering_lookup(
            session, instrument_id=instrument, required_through=F[10],
            retrieved_from=evening)
    assert (covering is not None and covering.verified) is verified
    assert needs(evening) == ([] if verified else ["FLAG"])
    # Enough until the next session closes (section 23.2), then a new lookup is needed.
    assert needs(FUTURE[11].close_at - timedelta(seconds=1)) == ([] if verified else ["FLAG"])
    assert needs(FUTURE[11].close_at) == ["FLAG"]


# --- 18.8 item 5: signal-bar lineage -------------------------------------------------------


def test_18_8_5_signal_bar_lineage(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument, evaluation, original = _window(connection, "LINE", TEN)
    first = _revision(connection, instrument, SIGNAL, "100.5", ny_noon(F[0]))
    _revision(connection, instrument, SIGNAL, "100.7", LATE + timedelta(days=1))  # after cutoff
    # The evaluation hashed the revision (it was recorded in the same transaction, 18.6).
    connection.execute(text("""
        UPDATE strategy_evaluations SET decision_snapshot =
          jsonb_set(decision_snapshot, '{bar_content_hashes}', CAST(:hashes AS jsonb))
        WHERE id = :id
    """), {"hashes": json.dumps([first]), "id": evaluation})
    _lookup(factory, "LINE", instrument, Splits(), LATE)
    _mature(factory, LATE)
    state = _states(connection, evaluation)[1]
    assert state["signal_bar_lineage_hashes"] == [original, first]
    assert state["source_bar_hashes"][0] == original
    lineage, skipped = sos.signal_bar_lineage(
        sos.BarVersion(Decimal(1), original, None),
        [sos.BarVersion(Decimal(1), first, LATE, "a"), sos.BarVersion(Decimal(1), first, LATE,
                                                                       "b")],
        evidence_cutoff=LATE,
    )
    assert lineage == (original, first) and skipped == 1


# --- 18.8 item 6: deployed revision --------------------------------------------------------


@pytest.mark.parametrize("value,stored", [
    (REVISION, REVISION), (None, None), ("not-a-revision", None), ("A" * 40, None),
])
def test_18_8_6_deployed_revision(db, monkeypatch, value, stored) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    if value is None:
        monkeypatch.delenv(REVISION_ENVIRONMENT_KEY, raising=False)
    else:
        monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, value)
    instrument, evaluation, _ = _window(connection, "DREV", TEN)
    _lookup(factory, "DREV", instrument, Splits(), LATE)
    _mature(factory, LATE)
    assert _states(connection, evaluation)[1]["deployed_revision_at_materialisation"] == stored


# --- 18.8 items 1 and 2: pass rows and the cut-completion criterion -----------------------


def _pass(factory, *, started: datetime, clock: datetime | None = None):  # type: ignore[no-untyped-def]
    return PostgresChampionRepository(factory).run_maturation_pass(
        refresh_started_at=started, pass_kind="UPKEEP", refresh_targets=2,
        refresh_failed_targets=1, clock=lambda: clock or started,
    )


def test_18_8_1_zero_write_pass_and_crash_before_the_pass_row(db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    record = _pass(factory, started=LATE)
    assert record is not None and record.outcomes_written == record.states_written == 0
    rows = connection.execute(text("SELECT * FROM shadow_maturation_passes")).mappings().all()
    assert len(rows) == 1 and rows[0]["refresh_failed_targets"] == 1
    assert rows[0]["completed_session"] == F[-1]
    repository = PostgresChampionRepository(factory)

    def crash(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("crash after the maturation commit")

    original = repository._factory.begin
    calls = {"n": 0}

    def begin_then_crash():  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 2:  # the pass-row transaction
            raise RuntimeError("crash")
        return original()

    monkeypatch.setattr(repository._factory, "begin", begin_then_crash)
    with pytest.raises(RuntimeError):
        repository.run_maturation_pass(
            refresh_started_at=LATE, pass_kind="UPKEEP", refresh_targets=0,
            refresh_failed_targets=0, clock=lambda: LATE)
    monkeypatch.setattr(repository._factory, "begin", original)
    assert connection.execute(text(
        "SELECT count(*) FROM shadow_maturation_passes")).scalar_one() == 1
    _pass(factory, started=LATE + timedelta(minutes=30))  # the next upkeep writes it
    assert connection.execute(text(
        "SELECT count(*) FROM shadow_maturation_passes")).scalar_one() == 2


def test_18_8_2_cut_completion_criterion(db) -> None:  # type: ignore[no-untyped-def]
    from scripts.docs27_export import maturation_completion

    connection, factory = db
    cut = F[5]
    close = FUTURE[5].close_at
    assert maturation_completion(factory(), cut) is None  # no pass: no completion evidence
    # Refresh started before the close, completed after it: never qualifies.
    _pass(factory, started=close - timedelta(minutes=5), clock=close + timedelta(minutes=30))
    with factory() as session:
        assert maturation_completion(session, cut) is None
    first = _pass(factory, started=close + timedelta(minutes=21),
                  clock=close + timedelta(minutes=40))
    _pass(factory, started=close + timedelta(hours=2))
    with factory() as session:
        completion = maturation_completion(session, cut)
    assert completion == {
        "criterion": "w47b-post-refresh-maturation-v1",
        "maturation_completed_utc": first.completed_at.isoformat(),
    }
    # completed_session follows refresh_started_at, not a later clock.
    assert first.completed_session == cut


# --- 18.8 item 3 and 18.4: late materialisation and the chronology rule -------------------


def test_18_8_3_late_backfill_is_materialised_at_its_real_time(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    backfilled = ny_noon(F[3]) + timedelta(days=2)  # F[0] first stored two days late
    instrument, evaluation, _ = _window(connection, "BKFL", TEN, stored={0: backfilled})
    _lookup(factory, "BKFL", instrument, Splits(), LATE)
    early_now = ny_noon(F[1])  # the cycle's earlier now
    assert _mature(factory, early_now) == (0, 0)  # 18.4 guard: nothing before first storage
    _mature(factory, backfilled + timedelta(minutes=1))
    state = _states(connection, evaluation)[1]
    outcome = _outcomes(connection, evaluation)[1]
    assert state["recorded_at"] == outcome["created_at"] == backfilled + timedelta(minutes=1)
    assert state["bars_first_stored_through"] == sos.new_york_date(backfilled)
    assert sos.new_york_date(state["recorded_at"]) >= state["bars_first_stored_through"]


class _SessionCalendar:
    def calendar(self, start, end):  # type: ignore[no-untyped-def]
        return [{"date": s.session_date.isoformat(), "open": "09:30", "close": "16:00"}
                for s in SESSIONS if start <= s.session_date <= end]


class _Bars:
    """A fake provider serving every synthetic session with one close."""

    def __init__(self, close: str = "110") -> None:
        self.close = Decimal(close)
        self.requests: list[tuple[str, date, date]] = []

    def daily_bars_response(self, symbol, start, end):  # type: ignore[no-untyped-def]
        from test_champion_workflow import _raw

        self.requests.append((symbol, start, end))
        rows = tuple(_raw(s, self.close, self.close, self.close, self.close)
                     for s in SESSIONS if start <= s.session_date <= end)
        return MassiveDailyBarsResponse(symbol, "OK", rows, {"status": "OK",
                                                              "results": list(rows)})


def _backfill(factory, provider, *, now=LATE, monotonic=None):  # type: ignore[no-untyped-def]
    values = {} if monotonic is None else {"monotonic": monotonic}
    return run_history_backfill(
        calendar_source=_SessionCalendar(), massive_factory=lambda: provider,
        repository=PostgresHistoryBackfillRepository(factory), now=now,
        config=HistoryBackfillConfig(symbols_per_cycle=1, max_seconds=600,
                                     target_sessions=len(SESSIONS)),
        **values,
    )


def _departed(connection, symbol: str) -> uuid.UUID:  # type: ignore[no-untyped-def]
    """A setup-qualified candidate with only its history stored; in no later release."""
    instrument = _instrument(connection, symbol)
    for session in SESSIONS[:252]:
        _bar(connection, instrument, session.session_date, "100",
             session.close_at + timedelta(minutes=20))
    signal_hash = connection.execute(text(
        "SELECT raw_content_hash FROM daily_bars WHERE instrument_id = :i AND session_date = :d"),
        {"i": instrument, "d": SIGNAL}).scalar_one()
    return _evaluation(connection, instrument, signal_bar_hash=signal_hash)


def test_b03_b12_departed_candidate_gets_ten_sessions_in_the_same_cycle(db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Fixture 3: the pending-outcome target stores bars to session 10 and all four horizons
    mature through the cut with no further signal session; b12: the bars fetched by this
    cycle's refresh mature in this same cycle's second pass."""
    connection, factory = db
    monkeypatch.setattr(sr, "F5_EMPTY_CONTRACT_ESTABLISHED", True)
    evaluation = _departed(connection, "GONE")
    provider = _Bars()
    started = LATE
    result = _backfill(factory, provider)
    assert result.refresh_completed and result.pending_targets == 1
    assert ("GONE", F[0], F[9]) in provider.requests
    record = PostgresChampionRepository(factory).run_maturation_pass(
        refresh_started_at=started, pass_kind="CUT_SECOND_PASS",
        refresh_targets=result.pending_targets, refresh_failed_targets=result.pending_failed,
        clock=lambda: started + timedelta(minutes=1), split_source=Splits(),
    )
    outcomes = _outcomes(connection, evaluation)
    assert set(outcomes) == {1, 3, 5, 10} and record is not None
    assert {row["created_at"] for row in outcomes.values()} == {record.pass_clock_at}
    assert outcomes[10]["observed_through_session"] == F[9]


def test_b03_twin_without_part_b_stores_no_forward_bars(db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The control: before the switch no pending target exists, so a departed candidate
    gets no forward bar (the fixture is load-bearing)."""
    connection, factory = db
    switch_on(monkeypatch, SIGNAL + timedelta(days=1))
    evaluation = _departed(connection, "TWIN")
    provider = _Bars()
    result = _backfill(factory, provider)
    assert result.pending_targets == 0
    assert not any(request[0] == "TWIN" for request in provider.requests)
    assert _outcomes(connection, evaluation) == {}


def test_b03b_leaves_right_after_its_signal_and_appears_in_no_later_release(  # type: ignore[no-untyped-def]
    db, monkeypatch,
) -> None:
    """Fixture 3 (Q12): a member of the signal session's release only. The next session's
    real release does not hold it, so only its pending-outcome target asks for its bars;
    all ten sessions are stored and every horizon matures."""
    connection, factory = db
    monkeypatch.setattr(sr, "F5_EMPTY_CONTRACT_ESTABLISHED", True)
    evaluation = _departed(connection, "LEFT")
    repository = PostgresChampionRepository(factory)
    later = [session.session_date for session in FUTURE[:2]]
    for day, core in ((SIGNAL, ("LEFT", "STAY")), *((day, ("STAY",)) for day in later)):
        at = ny_noon(day) + timedelta(hours=6)
        repository.resolve_paper_research_universe(**universe_arguments(
            signal_session=day, core_symbols=core, recorded_at=at,
            core_buckets=tuple((symbol, "core_technology") for symbol in core),
            **publication_binding(repository, day, at)))
    held_in = connection.execute(text("""
        SELECT signal_session FROM paper_universe_releases
        WHERE selection_snapshot->'core_symbols' ? 'LEFT'
    """)).scalars().all()
    assert held_in == [SIGNAL]
    provider = _Bars()
    _result, record = _both_passes(factory, provider, Splits())
    assert ("LEFT", F[0], F[9]) in provider.requests
    outcomes = _outcomes(connection, evaluation)
    assert set(outcomes) == {1, 3, 5, 10}
    assert outcomes[10]["observed_through_session"] == F[9]
    assert {row["created_at"] for row in outcomes.values()} == {record.pass_clock_at}


def test_b03c_missing_intermediate_session_is_filled_by_a_bounded_request(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument = _instrument(connection, "HOLE")
    signal_hash = _bar(connection, instrument, SIGNAL, "100", ny_noon(SIGNAL))
    kept = {_bar(connection, instrument, F[0], "110", ny_noon(F[0]) + timedelta(hours=5)),
            _bar(connection, instrument, F[2], "110", ny_noon(F[2]) + timedelta(hours=5))}
    _evaluation(connection, instrument, signal_bar_hash=signal_hash)
    provider = _Bars()
    _backfill(factory, provider)
    assert ("HOLE", F[1], F[1]) in provider.requests  # the gap only
    rows = connection.execute(text("""
        SELECT session_date, raw_content_hash FROM daily_bars WHERE instrument_id = :i
        ORDER BY session_date
    """), {"i": instrument}).mappings().all()
    dates = [row["session_date"] for row in rows]
    assert F[1] in dates and dates == sorted(set(dates))
    assert kept <= {row["raw_content_hash"] for row in rows}  # stored bars never overwritten


def test_deadline_skipped_pending_target_blocks_the_pass(db) -> None:  # type: ignore[no-untyped-def]
    """GPT (18.9): a pending target skipped by the deadline means the refresh did not run
    to its end (no shadow_maturation_passes row may follow); the result says so instead of
    reading COMPLETE."""
    connection, factory = db
    _departed(connection, "SKIP")
    ticks = iter([0.0] + [10_000.0] * 1000)
    result = _backfill(factory, _Bars(), monotonic=lambda: next(ticks))
    assert result.pending_targets == 1
    assert result.pending_skipped == 1 and result.refresh_completed is False
    assert connection.execute(text(
        "SELECT count(*) FROM shadow_maturation_passes")).scalar_one() == 0


# --- the v3 analysis reads what Part B wrote (18.8 items 3 and 6) ------------------------


def _observe(factory, evaluation, signal_hash, horizon, tmp_path, *, materialisation=REVISION,  # type: ignore[no-untyped-def]
             override=None):
    from test_docs27_analysis import registration

    from scripts import docs27_analysis as da
    from scripts import docs27_schema as sc
    from scripts.docs27_export import outcome_rows, render_file, state_rows

    with factory() as session:
        _outcomes_rows, meta = outcome_rows(session, [str(evaluation)])
        states = state_rows(session, [str(evaluation)])
    meta = [row for row in meta if row["horizon_sessions"] == horizon]
    states = [row for row in states if row["horizon_sessions"] == horizon]
    if override:
        for row in (*meta, *states):
            for key, value in override.items():
                if key in row:
                    row[key] = value
    parsed_meta = sc.parse_rows(sc.FILES["outcome_meta.jsonl"],
                                render_file("outcome_meta.jsonl", meta).splitlines())
    parsed_states = sc.parse_rows(sc.FILES["outcome_states.jsonl"],
                                  render_file("outcome_states.jsonl", states).splitlines())
    data = registration(
        window_first_signal_session=SIGNAL.isoformat(),
        equivalent_revisions={"signal": {"s" * 40: "synthetic"},
                              "materialisation": {materialisation: "synthetic"}},
    )
    path = tmp_path / "registration.json"
    path.write_text(json.dumps(data))
    reg = da.load_registration(path)
    calendar_rows = [{"session_date": s.session_date, "position": i + 1, "close_at": s.close_at}
                     for i, s in enumerate((SESSIONS[251], *FUTURE))]
    calendar = da.Calendar(calendar_rows, reg, F[-1])
    return da.observe({"signal_session": SIGNAL, "signal_bar_hash": signal_hash}, horizon,
                      parsed_meta[0] if parsed_meta else None,
                      parsed_states[0] if parsed_states else None, calendar, reg)


def test_18_8_3_v3_reads_late_materialisation_present_and_early_stamps_invalid(  # type: ignore[no-untyped-def]
    db, tmp_path,
) -> None:
    connection, factory = db
    backfilled = ny_noon(F[3]) + timedelta(days=2)
    instrument, evaluation, signal_hash = _window(connection, "LATR", TEN, stored={0: backfilled})
    _lookup(factory, "LATR", instrument, Splits(), LATE)
    _mature(factory, backfilled + timedelta(minutes=1))
    present = _observe(factory, evaluation, signal_hash, 1, tmp_path)
    assert present.state == "PRESENT", present
    # The same rows stamped with the cycle's earlier now read INVALID.
    early = ny_noon(F[1])
    invalid = _observe(factory, evaluation, signal_hash, 1, tmp_path,
                       override={"recorded_at": early, "created_at": early})
    assert (invalid.state, invalid.reason) == ("INVALID", "FIRST_STORED_DATES_INCONSISTENT")


def test_18_8_6_v3_reads_a_null_materialisation_revision_invalid(db, monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    monkeypatch.delenv(REVISION_ENVIRONMENT_KEY, raising=False)
    instrument, evaluation, signal_hash = _window(connection, "NREV", TEN)
    _lookup(factory, "NREV", instrument, Splits(), LATE)
    _mature(factory, LATE)
    observation = _observe(factory, evaluation, signal_hash, 1, tmp_path)
    assert (observation.state, observation.reason) == (
        "INVALID", "MATERIALISATION_REVISION_UNVERIFIED")


def test_fix1_symbol_with_a_pre_switch_candidate_gets_its_lookup_and_states(  # type: ignore[no-untyped-def]
    db, monkeypatch,
) -> None:
    """Fix round 1, item 1: an earlier (pre-switch) qualified evaluation of the same symbol,
    which never gets a state, must not hide the symbol from the split lookup."""
    connection, factory = db
    monkeypatch.setattr(sr, "F5_EMPTY_CONTRACT_ESTABLISHED", True)
    instrument, evaluation, _ = _window(connection, "BOTH", TEN)
    earlier = SESSIONS[240].session_date
    old_hash = _bar(connection, instrument, earlier, "90", ny_noon(earlier))
    _evaluation(connection, instrument, status="ACCEPTED", signal_bar_hash=old_hash,
                signal_session=earlier)
    splits = Splits()
    record = PostgresChampionRepository(factory).run_maturation_pass(
        refresh_started_at=LATE, pass_kind="UPKEEP", refresh_targets=0,
        refresh_failed_targets=0, clock=lambda: LATE, split_source=splits,
    )
    assert splits.calls == ["BOTH"]
    assert record is not None
    assert {row["state"] for row in _states(connection, evaluation).values()} == {"MATURED"}
    assert len(_states(connection, evaluation)) == 4


def test_fix4_universe_symbols_is_inert_at_the_placeholder_and_survives_errors(  # type: ignore[no-untyped-def]
    db, monkeypatch,
) -> None:
    """Fix round 1, item 4: before the switch universe_symbols issues exactly the old
    query; from it, an error in the evidence path never aborts the backfill's session."""
    from sqlalchemy import event

    import swing_trading_assistant.evaluation_only as evaluation_only
    from swing_trading_assistant.strategy import shadow_generation_store

    connection, factory = db
    repository = PostgresHistoryBackfillRepository(factory)
    statements: list[str] = []

    def count(_conn, _cursor, statement, *_args):  # type: ignore[no-untyped-def]
        statements.append(statement)

    event.listen(connection, "before_cursor_execute", count)
    monkeypatch.setattr(evaluation_only, "EVALUATION_ONLY_EFFECTIVE_SESSION", date(2099, 1, 1))
    assert repository.universe_symbols() == ()
    reads = [s for s in statements if "SELECT" in s.upper()]
    assert len(reads) == 1 and "paper_universe_releases" in reads[0]
    assert not any("paper_research_universe_evidence" in s or "activation_events" in s
                   for s in statements)
    event.remove(connection, "before_cursor_execute", count)

    switch_on(monkeypatch, date(2000, 1, 3))

    def broken(session):  # type: ignore[no-untyped-def]
        session.execute(text("SELECT 1/0"))  # aborts the session's transaction

    monkeypatch.setattr(shadow_generation_store, "load_open_generation_programs", broken)
    assert repository.universe_symbols() == ()  # the error is contained
    instrument = _instrument(connection, "LIVE")
    _bar(connection, instrument, SIGNAL, "100", ny_noon(SIGNAL))
    assert repository.latest_stored(symbols=("LIVE",), window_end=SIGNAL) == {"LIVE": SIGNAL}


# --- 20.8.2 item 2 (D1): terminal states only after the cycle's refresh --------------------


class _LastBar(_Bars):
    """Serves every session; ``fail_symbol`` makes that symbol's fetch genuinely fail."""

    def __init__(self, fail_symbol: str | None = None) -> None:
        super().__init__()
        self.fail_symbol = fail_symbol

    def daily_bars_response(self, symbol, start, end):  # type: ignore[no-untyped-def]
        response = super().daily_bars_response(symbol, start, end)
        if symbol == self.fail_symbol:
            raise MassiveError("Massive daily-bars request failed with HTTP 503.")
        return response


def _both_passes(factory, provider, splits, *, at: datetime = LATE):  # type: ignore[no-untyped-def]
    """One cycle's maturation: the pre-refresh pass (the end of the Champion run), the
    real forward refresh, then the post-refresh pass."""
    repository = PostgresChampionRepository(factory)
    repository.persist_matured_shadow_outcomes(recorded_at=at)
    result = _backfill(factory, provider, now=at)
    assert result.refresh_completed
    record = repository.run_maturation_pass(
        refresh_started_at=at, pass_kind="CUT_SECOND_PASS",
        refresh_targets=result.pending_targets, refresh_failed_targets=result.pending_failed,
        clock=lambda: at + timedelta(minutes=1), split_source=splits,
    )
    assert record is not None
    return result, record


@pytest.mark.parametrize("fetch_fails", [False, True], ids=["final_bar", "control_failed_fetch"])
def test_d1_nine_bars_plus_the_final_bar_through_both_passes(db, monkeypatch, fetch_fails) -> None:  # type: ignore[no-untyped-def]
    """A departed candidate with nine stored forward bars at the export cut: the refresh
    asks for the tenth session and the horizon matures. Control: when that fetch fails,
    the horizon is MISSING_HORIZON_BAR, decided by the post-refresh pass at the cut."""
    connection, factory = db
    monkeypatch.setattr(sr, "F5_EMPTY_CONTRACT_ESTABLISHED", True)
    monkeypatch.setattr(sos, "DOCS27_EXPORT_CUT_SESSION", F[9])
    instrument, evaluation, _ = _window(connection, "NINE", ["110"] * 9)
    _lookup(factory, "NINE", instrument, Splits(), ny_noon(F[8]) + timedelta(hours=6))
    provider = _LastBar(fail_symbol="NINE" if fetch_fails else None)
    at = ny_noon(F[9]) + timedelta(hours=6)  # the export-cut session has closed
    result, record = _both_passes(factory, provider, Splits(), at=at)
    assert ("NINE", F[9], F[9]) in provider.requests and result.pending_targets == 1
    states, outcomes = _states(connection, evaluation), _outcomes(connection, evaluation)
    assert {states[h]["state"] for h in (1, 3, 5)} == {"MATURED"}
    if fetch_fails:
        assert result.pending_failed == 1
        assert states[10]["reason"] == "MISSING_HORIZON_BAR" and 10 not in outcomes
    else:
        assert states[10]["state"] == "MATURED"
        assert outcomes[10]["observed_through_session"] == F[9]
    assert states[10]["recorded_at"] == record.pass_clock_at


def test_d1_a_pass_whose_refresh_began_before_the_cut_closed_ends_nothing(  # type: ignore[no-untyped-def]
    db, monkeypatch,
) -> None:
    """The applicable cut follows the refresh's start: a pass clock past the close does not
    make a bar missing that the refresh could not have asked for."""
    connection, factory = db
    monkeypatch.setattr(sos, "DOCS27_EXPORT_CUT_SESSION", F[9])
    _instrument_id, evaluation, _ = _window(connection, "EDGE", ["110"] * 9)
    close = FUTURE[9].close_at
    for started, reason in ((close - timedelta(minutes=5), None),
                            (close + timedelta(minutes=21), "MISSING_HORIZON_BAR")):
        PostgresChampionRepository(factory).run_maturation_pass(
            refresh_started_at=started, pass_kind="UPKEEP", refresh_targets=1,
            refresh_failed_targets=1, clock=lambda: close + timedelta(minutes=30))
        assert _states(connection, evaluation).get(10, {}).get("reason") == reason


@pytest.mark.parametrize("retry_fails", [False, True], ids=["retry_succeeds", "control_fails"])
def test_d1_failed_split_lookup_is_retried_before_it_is_exhausted(  # type: ignore[no-untyped-def]
    db, monkeypatch, retry_fails,
) -> None:
    """An earlier failed lookup, past the three retry sessions: the pre-refresh pass leaves
    it pending, this cycle's retry decides. Control: the retry fails too."""
    connection, factory = db
    monkeypatch.setattr(sr, "F5_EMPTY_CONTRACT_ESTABLISHED", True)
    instrument, evaluation, _ = _window(connection, "RTRY", TEN)
    _lookup(factory, "RTRY", instrument, Splits(fail=True), ny_noon(F[0]) + timedelta(hours=6))
    splits = Splits(fail=retry_fails)
    at = ny_noon(F[9]) + timedelta(hours=6)
    _both_passes(factory, _Bars(), splits, at=at)
    assert splits.calls == ["RTRY"]
    states = _states(connection, evaluation)
    if retry_fails:  # horizons 1, 3 and 5 are past their retry sessions, 10 is not
        assert {h: states[h]["reason"] for h in states} == dict.fromkeys(
            (1, 3, 5), "SPLIT_COVERAGE_FAILED")
    else:
        assert {h: states[h]["state"] for h in states} == dict.fromkeys(
            (1, 3, 5, 10), "MATURED")


def test_d1_definitive_split_findings_stay_immediate_before_the_refresh(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    split, split_evaluation, _ = _window(connection, "SPLT", TEN)
    _lookup(factory, "SPLT", split, Splits((F[0],)), LATE)
    late_store = ny_noon(F[6]) + timedelta(hours=5)
    basis, basis_evaluation, _ = _window(connection, "BASE", TEN, stored={1: late_store})
    _lookup(factory, "BASE", basis, Splits((F[5],)), LATE)
    PostgresChampionRepository(factory).persist_matured_shadow_outcomes(recorded_at=LATE)
    assert {row["reason"] for row in _states(connection, split_evaluation).values()} == {
        "SPLIT_IN_WINDOW"}
    basis_states = _states(connection, basis_evaluation)
    assert basis_states[3]["reason"] == "ADJUSTMENT_BASIS_UNVERIFIED"
    assert basis_states[1]["state"] == "MATURED"


# --- 20.4: the split lookups' time bound inside the cycle ---------------------------------


def test_split_lookups_skipped_by_the_deadline_stay_pending(db, monkeypatch, caplog) -> None:  # type: ignore[no-untyped-def]
    """Three symbols with an old failed lookup (past the retry sessions), time for one
    lookup per pass: the least recently looked-up goes first, the skipped ones get no
    terminal state and are taken by the next passes, and each pass logs its call volume.
    The pass row (the cut's completion evidence) is withheld until every symbol had its
    lookup, while each pass's own maturation is stored (21.2)."""
    connection, factory = db
    # Migration tests run alembic's fileConfig, which disables existing loggers.
    monkeypatch.setattr(champion._LOGGER, "disabled", False)
    monkeypatch.setattr(sr, "F5_EMPTY_CONTRACT_ESTABLISHED", True)
    evaluations = {}
    for hours, symbol in enumerate(("CCC", "BBB", "AAA")):  # CCC's lookup is the oldest
        instrument, evaluations[symbol], _ = _window(connection, symbol, TEN)
        _lookup(factory, symbol, instrument, Splits(fail=True),
                ny_noon(F[0]) + timedelta(hours=hours))
    ticks = {"now": 0.0}

    class Slow(Splits):
        requests_made = 0

        def reference_splits(self, symbol):  # type: ignore[no-untyped-def]
            ticks["now"] += 100.0
            self.requests_made += 4  # one page read with three retries
            return super().reference_splits(symbol)

    splits = Slow(fail=True)

    def run(minutes: int):  # type: ignore[no-untyped-def]
        at = LATE + timedelta(minutes=minutes)
        return PostgresChampionRepository(factory).run_maturation_pass(
            refresh_started_at=at, pass_kind="UPKEEP", refresh_targets=0,
            refresh_failed_targets=0, clock=lambda: at, split_source=splits,
            split_lookup_max_seconds=60.0, monotonic=lambda: ticks["now"])

    def pass_rows() -> int:
        return int(connection.execute(text(
            "SELECT count(*) FROM shadow_maturation_passes")).scalar_one())

    def exhausted() -> set[str]:
        return {symbol for symbol, evaluation in evaluations.items()
                if _states(connection, evaluation)}

    with caplog.at_level("INFO"):
        assert run(0) is None and pass_rows() == 0
    assert splits.calls == ["CCC"] and exhausted() == {"CCC"}
    assert ("SPLIT_LOOKUPS needed=3 made=1 skipped_by_deadline=2 http_requests=4 seconds=100.0"
            in caplog.text)
    assert "MATURATION_PASS_ROW_WITHHELD" in caplog.text
    assert "symbols_without_lookup=2; outcomes=0 states=4 were stored" in caplog.text
    assert run(15) is None and pass_rows() == 0
    assert splits.calls == ["CCC", "BBB"] and exhausted() == {"BBB", "CCC"}
    record = run(30)
    assert record is not None and record.completed_session == F[-1] and pass_rows() == 1
    assert splits.calls == ["CCC", "BBB", "AAA"] and exhausted() == {"AAA", "BBB", "CCC"}


def test_a_made_but_failed_lookup_counts_as_the_sessions_attempt(db) -> None:  # type: ignore[no-untyped-def]
    """Both symbols stay on the needs list (their failed lookups are inside the retry
    sessions), and only one lookup fits a pass. An attempt since the completed session
    closed counts whatever its outcome and whichever pass made it, so the second pass
    writes the row; one from before that close does not count."""
    connection, factory = db
    evaluations = []
    for symbol in ("ONE", "TWO"):
        instrument, evaluation, _ = _window(connection, symbol, TEN[:1])
        evaluations.append(evaluation)
        _lookup(factory, symbol, instrument, Splits(fail=True),
                FUTURE[0].close_at - timedelta(hours=1))
    ticks = {"now": 0.0}

    class Slow(Splits):
        def reference_splits(self, symbol):  # type: ignore[no-untyped-def]
            ticks["now"] += 100.0
            return super().reference_splits(symbol)

    splits = Slow(fail=True)
    records = []
    for minutes in (21, 36):
        at = FUTURE[0].close_at + timedelta(minutes=minutes)
        records.append(PostgresChampionRepository(factory).run_maturation_pass(
            refresh_started_at=at, pass_kind="UPKEEP", refresh_targets=2,
            refresh_failed_targets=0, clock=lambda at=at: at, split_source=splits,
            split_lookup_max_seconds=60.0, monotonic=lambda: ticks["now"]))
    assert splits.calls == ["ONE", "TWO"]
    assert records[0] is None and records[1] is not None
    assert records[1].completed_session == F[0]
    assert [_states(connection, evaluation) for evaluation in evaluations] == [{}, {}]


# --- the host health check for a session without its pass row (section 22) ----------------


def _missing(connection) -> str:  # type: ignore[no-untyped-def]
    """The host check's own query (the database half of cloud_healthcheck)."""
    from scripts.cloud_healthcheck import MATURATION_PASS_QUERY

    return str(connection.exec_driver_sql(MATURATION_PASS_QUERY).scalar_one())


def _cut_starts(factory, *days: date) -> None:  # type: ignore[no-untyped-def]
    """The planner's own reservation at each cut's start (none before the switch)."""
    for day in days:
        publication_binding(PostgresChampionRepository(factory), day,
                            ny_noon(day) + timedelta(hours=5))


def _cut_pass(factory, day: date, split_source):  # type: ignore[no-untyped-def]
    at = ny_noon(day) + timedelta(hours=6)
    return PostgresChampionRepository(factory).run_maturation_pass(
        refresh_started_at=at, pass_kind="CUT_SECOND_PASS", refresh_targets=0,
        refresh_failed_targets=0, clock=lambda: at, split_source=split_source)


def test_health_a_withheld_pass_row_is_reported_from_the_next_cut_start(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    _window(connection, "WAIT", TEN)
    _cut_starts(factory, SIGNAL)
    assert _missing(connection) == "NONE"
    _cut_starts(factory, F[0])
    assert _missing(connection) == "NONE"  # nothing was waiting when SIGNAL closed
    assert _cut_pass(factory, F[0], None) is None  # no lookup attempt: the row is withheld
    assert _missing(connection) == "NONE"  # the next cut has not started
    _cut_starts(factory, F[1])
    assert _missing(connection) == F[0].isoformat()
    # A row whose refresh began before the close is not completion evidence (18.2).
    before_close = FUTURE[0].close_at - timedelta(minutes=5)
    connection.execute(text("""
        INSERT INTO shadow_maturation_passes
          (id, refresh_started_at, completed_session, pass_kind, criterion_id, pass_clock_at,
           completed_at, refresh_targets, refresh_failed_targets, outcomes_written,
           states_written)
        VALUES (:id, :at, :day, 'UPKEEP', :criterion, :at, :at, 0, 0, 0, 0)
    """), {"id": uuid.uuid4(), "at": before_close, "day": F[0],
           "criterion": sos.MATURATION_CRITERION})
    assert _missing(connection) == F[0].isoformat()
    # The following session has its row: the report clears when its successor's cut starts.
    assert _cut_pass(factory, F[1], Splits()) is not None
    _cut_starts(factory, F[2])
    assert _missing(connection) == "NONE"


def test_health_a_qualifying_pass_row_is_silent(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    _window(connection, "GOOD", TEN)
    _cut_starts(factory, SIGNAL, F[0])
    assert _cut_pass(factory, F[0], Splits()) is not None
    _cut_starts(factory, F[1])
    assert _missing(connection) == "NONE"


def test_health_is_silent_while_part_b_is_dormant(db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    switch_on(monkeypatch, date(2099, 1, 1))
    _window(connection, "DORM", TEN)
    _cut_starts(factory, SIGNAL, F[0], F[1])
    assert connection.execute(text(
        "SELECT count(*) FROM evaluation_cut_markers")).scalar_one() == 0
    assert _missing(connection) == "NONE"


def test_rollback_after_the_switch_leaves_outcomes_that_never_get_a_state(  # type: ignore[no-untyped-def]
    db, monkeypatch,
) -> None:
    """The switch release's rollback note, section 3: a revision whose date is later (2099)
    matures Part B evaluations without states and writes no pass row; stored states stay, and
    switching back on never fills the hole. The health check does not report it."""
    connection, factory = db
    _, evaluation, _ = _window(connection, "BACK", TEN)
    _cut_starts(factory, SIGNAL, F[0])
    assert _cut_pass(factory, F[0], Splits()) is not None
    _cut_starts(factory, F[1])
    assert set(_states(connection, evaluation)) == set(_outcomes(connection, evaluation)) == {1}

    switch_on(monkeypatch, date(2099, 1, 1))  # the rolled-back revision
    repository = PostgresChampionRepository(factory)
    third = ny_noon(F[2]) + timedelta(hours=6)
    assert repository.persist_matured_shadow_outcomes(recorded_at=third) > 0
    assert 3 in _outcomes(connection, evaluation)
    assert set(_states(connection, evaluation)) == {1}
    assert _missing(connection) == "NONE"

    switch_on(monkeypatch)  # rolled forward again
    lost = set(_outcomes(connection, evaluation)) - {1}
    _lookup(factory, "BACK", connection.execute(text(
        "SELECT instrument_id FROM strategy_evaluations WHERE id = :id"),
        {"id": evaluation}).scalar_one(), Splits(), LATE)
    _mature(factory, LATE)
    assert not lost & set(_states(connection, evaluation))


def test_health_is_silent_for_evaluations_before_the_effective_session(db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    switch_on(monkeypatch, F[0])
    _window(connection, "PRIO", TEN)  # signal session before the switch: never gets a state
    _cut_starts(factory, SIGNAL, F[0], F[1], F[2])
    assert _missing(connection) == "NONE"


@pytest.mark.parametrize("case,expected", [
    ("rejected", "NONE"), ("all_states_stored", "NONE"), ("still_waiting", F[10].isoformat()),
])
def test_health_reports_only_a_session_that_required_a_pass(db, case, expected) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    if case == "rejected":
        instrument = _instrument(connection, "REJD")
        signal_hash = _bar(connection, instrument, SIGNAL, "100", ny_noon(SIGNAL))
        _evaluation(connection, instrument, status="REJECTED", signal_bar_hash=signal_hash)
    else:
        instrument, evaluation, _ = _window(connection, "DONE", TEN)
        if case == "all_states_stored":
            at = ny_noon(F[9]) + timedelta(hours=6)
            _lookup(factory, "DONE", instrument, Splits(), at)
            _mature(factory, at)
            assert len(_states(connection, evaluation)) == 4
    _cut_starts(factory, SIGNAL, F[11])
    assert _missing(connection) == expected


# --- section 23.2: a lookup verifies only what already existed when it was retrieved ------


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return ny_noon(day) + timedelta(hours=hour - 12, minutes=minute)


def _run_pass(factory, at: datetime, splits):  # type: ignore[no-untyped-def]
    return PostgresChampionRepository(factory).run_maturation_pass(
        refresh_started_at=at, pass_kind="UPKEEP", refresh_targets=0,
        refresh_failed_targets=0, clock=lambda: at, split_source=splits)


def _lookup_times(connection) -> dict[Any, datetime]:  # type: ignore[no-untyped-def]
    return {row["id"]: row["retrieved_at"] for row in connection.execute(text(
        "SELECT id, retrieved_at FROM split_reference_lookups")).mappings()}


@pytest.mark.parametrize("late_split", [False, True], ids=["empty", "split_dated_p"])
def test_r1_a_lookup_from_before_the_close_never_verifies_that_day(db, late_split) -> None:  # type: ignore[no-untyped-def]
    """The audit's fixture, through run_maturation_pass. P = F[2], the third horizon day."""
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "DAWN", ["100", "100"])
    dawn, evening = _at(F[2], 0, 20), _at(F[2], 16, 25)
    early = Splits()
    assert _run_pass(factory, dawn, early) is not None
    assert early.calls == ["DAWN"]
    assert set(_states(connection, evaluation)) == {1}
    _bar(connection, instrument, F[2], "50", _at(F[2], 16, 21))
    # The cut's pre-refresh pass, then a post-refresh pass without a split source.
    PostgresChampionRepository(factory).persist_matured_shadow_outcomes(recorded_at=evening)
    assert set(_states(connection, evaluation)) == {1}
    # Item 3: the lookup before the close is not the session's attempt, so no pass row.
    assert _run_pass(factory, evening, None) is None
    assert set(_states(connection, evaluation)) == {1}
    after = Splits((F[2],) if late_split else ())
    record = _run_pass(factory, evening + timedelta(minutes=1), after)
    assert after.calls == ["DAWN"]
    assert record is not None and record.completed_session == F[2]
    state = _states(connection, evaluation)[3]
    if late_split:
        assert (state["state"], state["reason"]) == ("UNAVAILABLE", "SPLIT_IN_WINDOW")
        assert 3 not in _outcomes(connection, evaluation)
    else:
        assert state["state"] == "MATURED" and 3 in _outcomes(connection, evaluation)
    assert _lookup_times(connection)[state["split_lookup_id"]] == evening + timedelta(minutes=1)


@pytest.mark.parametrize("bar_day", [2, 6], ids=["same_evening", "past_the_retry_sessions"])
def test_r1_a_bar_stored_after_the_evening_lookup_waits_one_session(db, bar_day) -> None:  # type: ignore[no-untyped-def]
    """Item 1: the wait is one session (accepted by the audit), it leaves no state row, and
    it alone never ends the horizon, even when the three retry sessions are already over."""
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "TARD", ["100", "100"])
    for index in range(2, bar_day + 1):
        assert _run_pass(factory, _at(F[index], 16, 25), Splits()) is not None
    _bar(connection, instrument, F[2], "100", _at(F[bar_day], 22))
    again = Splits()
    for at in (_at(F[bar_day], 22, 5), _at(F[bar_day + 1], 2), _at(F[bar_day + 1], 15, 59)):
        assert _run_pass(factory, at, again) is not None
        assert set(_states(connection, evaluation)) == {1}
    assert again.calls == []  # no repeated lookups while it waits
    # Even a pass that claims the symbol's retry cannot exhaust it on the older lookup.
    _mature(factory, _at(F[bar_day + 1], 15, 59))
    assert set(_states(connection, evaluation)) == {1}
    after = _at(F[bar_day + 1], 16, 25)
    assert _run_pass(factory, after, again) is not None and again.calls == ["TARD"]
    state = _states(connection, evaluation)[3]
    assert state["state"] == "MATURED"
    assert _lookup_times(connection)[state["split_lookup_id"]] == after


@pytest.mark.parametrize("recovers", [False, True])
def test_r1_failures_after_an_early_verified_lookup_use_the_normal_retries(db, recovers) -> None:  # type: ignore[no-untyped-def]
    """Item 2: the early verified lookup neither verifies nor ends the horizon; only lookups
    made after the close count, with the agreed three sessions."""
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "RETR", ["100", "100"])
    assert _run_pass(factory, _at(F[2], 0, 20), Splits()) is not None
    _bar(connection, instrument, F[2], "100", _at(F[2], 16, 21))
    for index in (2, 3, 4):
        _run_pass(factory, _at(F[index], 16, 25), Splits(fail=True))
        assert set(_states(connection, evaluation)) == {1}
    _run_pass(factory, _at(F[5], 16, 25), Splits(fail=not recovers))
    state = _states(connection, evaluation)[3]
    assert (state["state"], state["reason"]) == (
        ("MATURED", None) if recovers else ("UNAVAILABLE", "SPLIT_COVERAGE_FAILED"))


def test_r1_a_split_listed_before_the_close_is_still_evidence(db) -> None:  # type: ignore[no-untyped-def]
    """Item 4: the early lookup lists P's split and the one after the close fails."""
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "ERLY", ["100", "100"])
    dawn = _at(F[2], 0, 20)
    assert _run_pass(factory, dawn, Splits((F[2],))) is not None
    _bar(connection, instrument, F[2], "50", _at(F[2], 16, 21))
    _run_pass(factory, _at(F[2], 16, 25), Splits(fail=True))
    state = _states(connection, evaluation)[3]
    assert state["reason"] == "SPLIT_IN_WINDOW"
    assert _lookup_times(connection)[state["split_lookup_id"]] == dawn


def test_r2_a_split_listed_once_counts_for_every_horizon(db) -> None:  # type: ignore[no-untyped-def]
    """GPT's reproduction (section 23.7): the lookup after session 1 lists a split dated
    session 1 and every later one answers with an empty list. No horizon may mature."""
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "ONCE", [])
    for index in range(10):
        _bar(connection, instrument, F[index], "50", _at(F[index], 16, 21))
        splits = Splits((F[0],) if index == 0 else ())
        assert _run_pass(factory, _at(F[index], 16, 25), splits) is not None
        assert splits.calls == ["ONCE"]
    states = _states(connection, evaluation)
    assert {horizon: (row["state"], row["reason"]) for horizon, row in states.items()} == (
        dict.fromkeys((1, 3, 5, 10), ("UNAVAILABLE", "SPLIT_IN_WINDOW")))
    assert _outcomes(connection, evaluation) == {}
    times = _lookup_times(connection)
    assert {times[row["split_lookup_id"]] for row in states.values()} == {_at(F[0], 16, 25)}


@pytest.mark.parametrize("day", [SIGNAL - timedelta(days=30), SIGNAL, F[4]],
                         ids=["before_signal", "signal_session", "after_the_window"])
def test_r2_a_listed_split_outside_the_window_and_stored_range_is_ignored(db, day) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument, evaluation, _ = _window(connection, "ELSE", ["100", "100", "100"])
    first, second = _at(F[1], 17, 30), _at(F[2], 17, 30)
    _lookup(factory, "ELSE", instrument, Splits((day,)), first)
    assert _run_pass(factory, second, Splits()) is not None
    with factory() as session:  # the listing lookup was read as evidence, and ruled out
        assert len(sr.listing_lookups(
            session, instrument_id=instrument, evidence_cutoff=second)) == 1
    states = _states(connection, evaluation)
    assert {horizon: row["state"] for horizon, row in states.items()} == {
        1: "MATURED", 3: "MATURED"}


def test_r2_a_lookup_after_the_evidence_cutoff_is_not_listed(db) -> None:  # type: ignore[no-untyped-def]
    connection, factory = db
    instrument = _instrument(connection, "PAST")
    retrieved = _at(F[0], 16, 25)
    identifier = _lookup(factory, "PAST", instrument, Splits((F[0],)), retrieved)
    with factory() as session:
        def listed(cutoff: datetime) -> list[object]:
            return [lookup.id for lookup in sr.listing_lookups(
                session, instrument_id=instrument, evidence_cutoff=cutoff)]

        assert listed(retrieved - timedelta(seconds=1)) == []
        assert listed(retrieved) == [identifier]


def test_r1_holiday_early_close_and_weekend_follow_the_stored_close(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Item 5, the real calendar: Wed 2026-11-25 signal, Thanksgiving, Fri 11-27 closing at
    13:00, the weekend, Mon 11-30 closing at 16:00, Tue 12-01."""
    signal = date(2026, 11, 25)
    friday, monday, tuesday = date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1)
    switch_on(monkeypatch, signal)
    monkeypatch.setenv(REVISION_ENVIRONMENT_KEY, REVISION)
    calendar = tuple(
        MarketSession(day, _at(day, 9, 30), _at(day, 13 if day == friday else 16))
        for day in (signal, friday, monday, tuesday))
    with database() as (connection, factory):
        seed_baseline(connection)
        store_market_sessions(connection, calendar)
        instrument = _instrument(connection, "HOLI")
        signal_hash = _bar(connection, instrument, signal, "100", _at(signal, 16, 21))
        evaluation = _evaluation(connection, instrument, signal_bar_hash=signal_hash,
                                 signal_session=signal)

        def needed(at: datetime) -> bool:
            with factory() as session:
                return bool(champion._split_lookup_needs(session, at))

        assert not needed(_at(date(2026, 11, 26), 17))  # the holiday closes nothing
        assert not needed(_at(friday, 12, 59))
        _lookup(factory, "HOLI", instrument, Splits(), _at(friday, 12, 59))
        assert needed(_at(friday, 13))  # the early close, hours before 16:00
        _bar(connection, instrument, friday, "100", _at(friday, 13, 21))
        assert _run_pass(factory, _at(friday, 13, 25), None) is None
        assert _states(connection, evaluation) == {}
        splits = Splits()
        record = _run_pass(factory, _at(friday, 13, 26), splits)
        assert record is not None and record.completed_session == friday
        assert _states(connection, evaluation)[1]["state"] == "MATURED"
        # Horizon 3 waits: Friday's lookup lasts through the weekend to Monday's close.
        for at in (_at(date(2026, 11, 28), 12), _at(date(2026, 11, 29), 23), _at(monday, 0, 20),
                   _at(monday, 15, 59)):
            assert _run_pass(factory, at, splits) is not None
        assert splits.calls == ["HOLI"]
        assert needed(_at(monday, 16))


def test_health_session_options_take_effect() -> None:
    """The host check's two session options, applied by PostgreSQL itself."""
    import os

    from sqlalchemy import create_engine
    from sqlalchemy.exc import DBAPIError

    from scripts.cloud_healthcheck import MATURATION_PASS_QUERY, MATURATION_PASS_SESSION_OPTIONS

    engine = create_engine(os.environ["DATABASE_URL"],
                           connect_args={"options": MATURATION_PASS_SESSION_OPTIONS})
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SHOW statement_timeout")).scalar_one() == "5s"
            assert connection.exec_driver_sql(MATURATION_PASS_QUERY).scalar_one() == "NONE"
            with pytest.raises(DBAPIError, match="read-only transaction"):
                connection.execute(text("CREATE TABLE health_must_not_write (id integer)"))
    finally:
        engine.dispose()
