"""CP1-3 a/b export (``scripts.cp13_export``) on PostgreSQL, synthetic rows only.

Seeds a small dataset in a disposable schema whose tables are created ``LIKE`` the migrated
real tables (columns, defaults, checks and unique keys; the append-only journals are not
touched), runs the export through one REPEATABLE READ READ ONLY transaction, and loads the
result with the diagnostics' own loader (``cp13_schema.load_export``) and both builders.

Covered: a noncandidate evaluation, conflict events in and out of scope, a session with no
sensor payload (explicit zero C2 counts), sensor payloads of every purpose (planner, late,
backfill, after the window), raw bars recovered from retained payloads at original precision,
the read-(b) cutoff 2026-12-11, the refusal of a non-empty output directory, the session
release rule (a missing or mixed universe stamp gives no dated member set) and the Champion
scope (a foreign strategy's rows on the same sessions and symbols change no file).

The ``_session_release`` unit tests need no database; every other test skips without one.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row
from test_cp13_diagnostics import DATES, IDX, at, raw_bar

from scripts import cp13_diagnostics as cd
from scripts import cp13_export as ce
from scripts import cp13_schema as sc
from swing_trading_assistant.paper_universe_coverage import LEGACY_UNIVERSE_POLICY
from swing_trading_assistant.strategy.champion_v1.identity import STRATEGY_ID

TABLES = (
    "market_sessions", "instruments", "raw_provider_payloads", "daily_bars",
    "daily_bar_revisions", "strategy_versions", "strategy_evaluations",
    "shadow_candidate_outcomes", "paper_universe_releases", "audit_events",
    "paper_strategy_activation_events", "planner_runtime_state",
)
NS = uuid.UUID("5d1c2f0e-8a8e-4c55-9d43-0c1f3c0b7a11")
BASIS = sc.BAR_ADJUSTMENT_BASIS
STRATEGY = (STRATEGY_ID, "1.2.2", "p" * 64, "c" * 64)
FOREIGN = ("foreign_breakout", "0.1.0", "f" * 64, "e" * 64)
T = sc.WINDOW_END  # 2026-12-11, the last signal session and the read-(b) cutoff
S0 = sc.WINDOW_START
F1 = DATES[IDX[T] + 1]  # 2026-12-14, after the window
EXTRA_BEFORE = (date(2025, 8, 26), date(2025, 8, 27), date(2025, 8, 28))
EXTRA_AFTER = date(2026, 12, 29)
COMMIT = "0123456789abcdef0123456789abcdef01234567"
PRECISE_CLOSE = 100.1234567891  # more decimals than NUMERIC(20,8) keeps


def uid(*parts: object) -> str:
    return str(uuid.uuid5(NS, ":".join(map(str, parts))))


def canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def sha(value: Any) -> str:
    return hashlib.sha256(canon(value).encode()).hexdigest()


# ===================================================================================== seeding


@dataclass
class Payload:
    id: str
    results: list[dict[str, Any]]
    hashes: list[str]
    retrieved: datetime


class Seed:
    def __init__(self, connection: psycopg.Connection[Any]) -> None:
        self.c = connection
        self.release_keys: dict[date, str] = {}

    def x(self, query: str, params: dict[str, Any]) -> None:
        self.c.execute(query, params)

    def calendar(self) -> None:
        for d in (*EXTRA_BEFORE, *DATES, EXTRA_AFTER):
            self.x(
                "INSERT INTO market_sessions VALUES (%(d)s, %(o)s, %(c)s, 'test', 'v1', %(i)s)",
                {"d": d, "o": at(d, 14, 30), "c": at(d, 21), "i": at(d, 22)},
            )

    def instrument(self, symbol: str, kind: str = "EQUITY_OR_ETF") -> str:
        iid = uid("instrument", symbol)
        self.x(
            "INSERT INTO instruments VALUES (%(id)s, %(s)s, %(k)s, 'US', 'USD', true, %(t)s)",
            {"id": iid, "s": symbol, "k": kind, "t": at(DATES[0], 12)},
        )
        return iid

    def payload(
        self, symbol: str, end: date, retrieved: datetime, *, purpose: str | None = None,
        close: Any = None, sessions: int = sc.PLANNER_SESSIONS,
    ) -> Payload:
        days = DATES[IDX[end] - sessions + 1 : IDX[end] + 1]
        close = close or (lambda d: round(100 + 0.25 * IDX[d], 2))
        results = [raw_bar(d, close(d)) for d in days]
        request: dict[str, Any] = {
            "symbol": symbol, "start": days[0].isoformat(), "end": end.isoformat(),
            "adjusted": True,
        }
        if purpose is not None:
            request["purpose"] = purpose
        envelope = {"request": request, "response": {"ticker": symbol, "status": "OK",
                                                     "results": results}}
        content = sha(envelope)
        pid = uid("payload", content)
        self.x(
            "INSERT INTO raw_provider_payloads VALUES"
            " (%(id)s, 'massive', '/v2/aggs/ticker', %(h)s, %(r)s, CAST(%(p)s AS jsonb))",
            {"id": pid, "h": content, "r": retrieved, "p": canon(envelope)},
        )
        return Payload(pid, results, [sha(item) for item in results], retrieved)

    def bar(
        self, instrument: str, d: date, item: dict[str, Any], payload: str | None,
        at_: datetime, *, revision: bool = False, quality: str = "VALID",
    ) -> None:
        values = {
            "inst": instrument, "d": d, "o": item["o"], "h": item["h"], "l": item["l"],
            "c": item["c"], "v": item["v"], "pt": at(d, 21), "at": at_, "hash": sha(item),
            "p": payload,
        }
        if revision:
            values["id"] = uid("revision", instrument, d, sha(item))
            self.x(
                "INSERT INTO daily_bar_revisions VALUES (%(id)s, %(inst)s, %(d)s, 'massive',"
                f" '{BASIS}', %(o)s, %(h)s, %(l)s, %(c)s, %(v)s, %(pt)s, %(hash)s, %(p)s, %(at)s)",
                values,
            )
        else:
            values["id"] = uid("bar", instrument, d)
            values["q"] = quality
            self.x(
                "INSERT INTO daily_bars VALUES (%(id)s, %(inst)s, %(d)s, %(o)s, %(h)s, %(l)s,"
                f" %(c)s, %(v)s, 'massive', '{BASIS}', %(pt)s, %(at)s, %(hash)s, %(p)s, %(q)s,"
                " true)",
                values,
            )

    def strategy(self, identity: tuple[str, str, str, str] = STRATEGY) -> str:
        sid = uid("strategy", *identity)
        self.x(
            "INSERT INTO strategy_versions VALUES (%(id)s, %(a)s, %(b)s, %(c)s, %(d)s,"
            " 'ACTIVE', %(t)s)",
            {"id": sid, "a": identity[0], "b": identity[1], "c": identity[2], "d": identity[3],
             "t": at(DATES[0], 12)},
        )
        if identity != STRATEGY:
            return sid
        self.x(
            "INSERT INTO paper_strategy_activation_events VALUES (%(id)s, %(sv)s, NULL, NULL,"
            " 'BASELINE', CAST(%(r)s AS jsonb), %(k)s, true, false, %(t)s)",
            {"id": uid("activation"), "sv": sid, "r": '["RESEARCH_12_POLICY_BOUND"]',
             "k": "strategy-baseline", "t": at(S0 - timedelta(days=1), 12)},
        )
        return sid

    def release(self, d: date, core: list[str]) -> str:
        decision = sha(("release", d.isoformat()))
        snapshot = {"policy_version": LEGACY_UNIVERSE_POLICY, "core_symbols": core,
                    "dynamic_members": []}
        self.x(
            "INSERT INTO paper_universe_releases VALUES (%(id)s, %(p)s, %(d)s, 'core-v1', 100,"
            " %(n)s, 0, %(h)s, CAST(%(s)s AS jsonb), true, false, true, %(t)s, true)",
            {"id": uid("release", d), "p": LEGACY_UNIVERSE_POLICY, "d": d, "n": len(core),
             "h": decision, "s": canon(snapshot), "t": at(d, 21, 30)},
        )
        self.release_keys[d] = f"{LEGACY_UNIVERSE_POLICY}:{decision[:12]}"
        return self.release_keys[d]

    def evaluation(
        self, strategy: str, symbol: str, d: date, *, status: str, hashes: list[str],
        candidate: dict[str, Any] | None = None, priority: dict[str, Any] | None = None,
        selection: dict[str, Any] | None = None, universe: str | None = "environment-legacy",
        created: datetime | None = None, identity: tuple[str, str, str, str] = STRATEGY,
    ) -> str:
        """``universe=None`` writes no ``features.universe`` (a missing universe stamp)."""
        features: dict[str, Any] = {
            "regime_history": [
                {"session": day.isoformat(), "predicates": [True] * 5, "score": 5,
                 "raw_regime": "GREEN"}
                for day in DATES[IDX[d] - sc.REGIME_OBSERVATIONS + 1 : IDX[d] + 1]
            ],
        }
        if universe is not None:
            features["universe"] = {"version": universe, "bucket": "core"}
        if priority is not None:
            features["priority"] = priority
        snapshot: dict[str, Any] = {
            "schema_version": "1.0", "strategy_id": identity[0], "strategy_version": identity[1],
            "parameter_hash": identity[2], "code_hash": identity[3], "status": status,
            "effective_regime": "GREEN", "bar_content_hashes": hashes, "features": features,
            "candidate": candidate,
            "rejection_reasons": [] if candidate else ["NO_PULLBACK"],
        }
        if selection is not None:
            snapshot["portfolio_selection"] = selection
        eid = uid("evaluation", symbol, d, *(() if identity == STRATEGY else identity[:2]))
        self.x(
            "INSERT INTO strategy_evaluations VALUES (%(id)s, %(i)s, %(sv)s, %(d)s, %(ih)s,"
            " %(dh)s, %(st)s, NULL, CAST(%(rr)s AS jsonb), CAST(%(ds)s AS jsonb), %(t)s)",
            {"id": eid, "i": uid("instrument", symbol), "sv": strategy, "d": d,
             "ih": sha(("input", eid)), "dh": sha(snapshot), "st": status,
             "rr": canon(snapshot["rejection_reasons"]), "ds": canon(snapshot),
             "t": created or at(d, 23)},
        )
        return eid

    def audit(
        self, action: str, key: str, entity: str, data: dict[str, Any], when: datetime,
        entity_type: str = "instrument",
    ) -> str:
        event_id = uid("audit", key)
        self.x(
            "INSERT INTO audit_events VALUES (%(id)s, 'system:test', %(a)s, %(et)s, %(e)s,"
            " CAST(%(d)s AS jsonb), %(t)s, %(k)s)",
            {"id": event_id, "a": action, "et": entity_type, "e": entity, "d": canon(data),
             "t": when, "k": key},
        )
        return event_id


def _candidate(maximum_entry: str = "105.00", stop: str = "100.00") -> dict[str, Any]:
    return {"pivot_session": T.isoformat(), "signal_session": T.isoformat(),
            "pivot_high": "106", "pullback_low": "99", "pullback_depth": "0.05", "atr14": "1.5",
            "confirmation_count": 2, "confirmation_predicates": [True, True, False],
            "entry_trigger": "104.50", "maximum_entry": maximum_entry, "initial_stop": stop}


def _priority(symbol: str) -> dict[str, Any]:
    return {"excess_return_vs_qqq_20": "0.0123", "confirmation_count": 2,
            "stop_distance_fraction": "0.0476", "median_dollar_volume_20": "125000000",
            "symbol": symbol}


@dataclass
class World:
    ids: dict[str, str]
    payloads: dict[str, Payload]
    conflicts_in_scope: set[str]


def seed(connection: psycopg.Connection[Any]) -> World:
    s = Seed(connection)
    s.calendar()
    for symbol in sc.SENSORS:
        s.instrument(symbol, "MARKET_SENSOR")
    aaa, bbb, _ = (s.instrument(symbol) for symbol in ("AAA", "BBB", "CCC"))
    strategy = s.strategy()
    key_t = s.release(T, ["AAA", "BBB", "CCC", "QQQ"])
    key_f1 = s.release(F1, ["AAA", "CCC"])

    # Sensors at T: the planner's payloads (retrieved before the cut at 23:00), their bars.
    p: dict[str, Payload] = {}
    for symbol in sc.SENSORS:
        p[symbol] = s.payload(symbol, T, at(T, 22))
        for item, d in zip(p[symbol].results[-2:], DATES[IDX[T] - 1 : IDX[T] + 1], strict=True):
            s.bar(uid("instrument", symbol), d, item, p[symbol].id, at(T, 22))
    # QQQ: the same request answered again after the cut (matching, not eligible, not in b),
    # whose T bar is a stored revision; a payload ending after the window (E4 only).
    p["QQQ-late"] = s.payload("QQQ", T, at(T, 23, 30), close=lambda d: 300.0 + IDX[d] % 7)
    s.bar(uid("instrument", "QQQ"), T, p["QQQ-late"].results[-1], p["QQQ-late"].id,
          at(T, 23, 30), revision=True)
    p["QQQ-F1"] = s.payload("QQQ", F1, at(F1, 22))
    # SPY: a history backfill of the same end session (not matching; in b scope).
    p["SPY-backfill"] = s.payload("SPY", T, at(T, 21), purpose="history-backfill",
                                  sessions=300)

    # AAA: candidate with retained raw bars, one at more precision than the database keeps.
    closes = {d: round(100 + 0.1 * IDX[d], 4) for d in DATES}
    closes[T] = PRECISE_CLOSE
    p["AAA"] = s.payload("AAA", T, at(T, 22), close=lambda d: closes[d])
    for item, d in zip(p["AAA"].results[-25:], DATES[IDX[T] - 24 : IDX[T] + 1], strict=True):
        s.bar(aaa, d, item, p["AAA"].id, at(d, 22))
    p["AAA-rev"] = s.payload("AAA", T, at(T, 22, 30), close=lambda d: closes[d] + 0.5)
    s.bar(aaa, DATES[IDX[T] - 1], p["AAA-rev"].results[-2], p["AAA-rev"].id, at(T, 22, 30),
          revision=True)
    s.bar(aaa, F1, raw_bar(F1, 110.0), None, at(F1, 22))  # forward: only F1 is valid
    # BBB: candidate whose bars have no retained payload.
    p["BBB"] = s.payload("BBB", T, at(T, 22), close=lambda d: 50.0 + 0.01 * IDX[d])
    for item, d in zip(p["BBB"].results[-21:], DATES[IDX[T] - 20 : IDX[T] + 1], strict=True):
        s.bar(bbb, d, item, None, at(d, 22))

    ids = {
        "AAA": s.evaluation(
            strategy, "AAA", T, status="ACCEPTED", hashes=p["AAA"].hashes,
            candidate=_candidate(), priority=_priority("AAA"), universe=key_t,
            selection={"selection_rank": 1, "reason_codes": [], "selected": True},
        ),
        "BBB": s.evaluation(
            strategy, "BBB", T, status="CAPACITY_SKIPPED", hashes=p["BBB"].hashes,
            candidate=_candidate("52.00", "49.00"), priority=_priority("BBB"), universe=key_t,
            selection={"selection_rank": None, "reason_codes": ["PORTFOLIO_SLOTS_FULL"],
                       "selected": False},
        ),
        "CCC": s.evaluation(
            strategy, "CCC", T, status="REJECTED", hashes=p["BBB"].hashes, universe=key_t,
        ),
        "QQQ": s.evaluation(
            strategy, "QQQ", T, status="REJECTED", hashes=p["QQQ"].hashes, universe=key_t,
        ),
        "CCC-S0": s.evaluation(
            strategy, "CCC", S0, status="REJECTED", hashes=p["BBB"].hashes,
        ),
        "AAA-F1": s.evaluation(
            strategy, "AAA", F1, status="ACCEPTED", hashes=p["AAA"].hashes,
            candidate=_candidate(), priority=_priority("AAA"), universe=key_f1,
        ),
    }
    _outcomes(s, ids["AAA"])

    sensor_conflict_key = f"{STRATEGY[0]}:{STRATEGY[1]}:BBB:{T.isoformat()}"
    in_scope = {
        s.audit(sc.EVALUATION_INPUT_CONFLICT, f"evaluation-conflict:{sensor_conflict_key}:x",
                bbb, {"evaluation_key": sensor_conflict_key, "new_decision_hash": "d" * 64},
                at(T, 23, 45)),
        s.audit(sc.DAILY_BAR_CONFLICT, "bar-conflict:AAA:old", aaa,
                {"symbol": "AAA", "session": DATES[IDX[T] - 5].isoformat()}, at(T, 22)),
    }
    s.audit(sc.EVALUATION_INPUT_CONFLICT, "evaluation-conflict:later", aaa,
            {"evaluation_key": f"{STRATEGY[0]}:{STRATEGY[1]}:AAA:{F1.isoformat()}",
             "new_decision_hash": "e" * 64}, at(F1, 23))
    s.audit(sc.DAILY_BAR_CONFLICT, "bar-conflict:AAA:later", aaa,
            {"symbol": "AAA", "session": F1.isoformat()}, at(F1, 23))
    s.audit("CHAMPION_HOLDINGS_POLICY_FROZEN",
            f"champion-holdings-policy:{STRATEGY[0]}:{STRATEGY[1]}:{T.isoformat()}",
            uid("frozen", T), {"held": []}, at(T, 22, 50), entity_type="champion_signal_session")
    s.x(
        "INSERT INTO planner_runtime_state VALUES (%(k)s, 'SUCCESS', %(u)s, %(u)s, %(d)s, true,"
        " %(d)s, %(s)s, %(f)s)",
        {"k": "a" * 64, "u": at(T, 23, 10), "d": T, "s": at(T, 21, 45), "f": at(T, 23, 5)},
    )
    return World(ids, p, in_scope)


def _outcomes(s: Seed, evaluation: str, tag: str = "") -> None:
    for horizon, through in ((1, F1), (3, DATES[IDX[T] + 3])):
        s.x(
            "INSERT INTO shadow_candidate_outcomes VALUES (%(id)s, %(e)s, %(h)s,"
            " 'SIGNAL_CLOSE_MARK_TO_MARKET', %(s)s, %(o)s, 100.12345679, 101.5, 102, 99,"
            " 0.01378421, 0.02, -0.01, CAST(%(src)s AS jsonb), %(oh)s, %(t)s)",
            {"id": uid("outcome", tag, horizon) if tag else uid("outcome", horizon),
             "e": evaluation, "h": horizon, "s": T, "o": through,
             "src": canon(["a" * 64] * (horizon + 1)),
             "oh": sha(("outcome", tag, horizon) if tag else ("outcome", horizon)),
             "t": at(through, 23)},
        )


def seed_foreign(connection: psycopg.Connection[Any], world: World) -> dict[str, str]:
    """Another strategy's rows on the Champion's sessions and symbols.

    Each would change an unscoped export: a candidate (E1, E2, E6), evaluations created after
    the Champion's cut on T (the C2 eligible count and the read-(b) payload projection), a
    window session with no Champion evaluation (C2 cut, activation cut), a mixed universe stamp
    on T and a missing one on F1 (E5 release and members, E6 membership), a sensor evaluation
    (E5 sensor rows) and an evaluation conflict event (E5 conflicts).
    """
    s = Seed(connection)
    foreign = s.strategy(FOREIGN)
    d1 = DATES[IDX[T] - 1]
    ids = {
        "AAA": s.evaluation(
            foreign, "AAA", T, status="ACCEPTED", hashes=world.payloads["AAA"].hashes,
            candidate=_candidate(), priority=_priority("AAA"), created=at(T, 23, 40),
            selection={"selection_rank": 1, "reason_codes": [], "selected": True},
            identity=FOREIGN,
        ),
        "QQQ": s.evaluation(
            foreign, "QQQ", T, status="REJECTED", hashes=world.payloads["QQQ"].hashes,
            created=at(T, 23, 40), identity=FOREIGN,
        ),
        "CCC-S0": s.evaluation(
            foreign, "CCC", S0, status="REJECTED", hashes=world.payloads["BBB"].hashes,
            universe="foreign-universe", identity=FOREIGN,
        ),
        "CCC-D1": s.evaluation(
            foreign, "CCC", d1, status="REJECTED", hashes=world.payloads["BBB"].hashes,
            identity=FOREIGN,
        ),
        "BBB-F1": s.evaluation(
            foreign, "BBB", F1, status="ACCEPTED", hashes=world.payloads["BBB"].hashes,
            candidate=_candidate("52.00", "49.00"), priority=_priority("BBB"), universe=None,
            identity=FOREIGN,
        ),
    }
    _outcomes(s, ids["AAA"], "foreign")
    key = f"{FOREIGN[0]}:{FOREIGN[1]}:AAA:{T.isoformat()}"
    s.audit(sc.EVALUATION_INPUT_CONFLICT, f"evaluation-conflict:{key}:x", uid("instrument", "AAA"),
            {"evaluation_key": key, "new_decision_hash": "d" * 64}, at(T, 23, 50))
    return ids


# ===================================================================================== fixtures


@dataclass
class Database:
    url: str
    schema: str

    def connect(self, *, read_only: bool = True) -> psycopg.Connection[dict[str, Any]]:
        options = f"-c search_path={self.schema}"
        if read_only:
            options += " -c default_transaction_read_only=on"
        return psycopg.connect(self.url, autocommit=True, row_factory=dict_row, options=options)


@pytest.fixture
def database() -> Iterator[Database]:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("requires PostgreSQL")
    url = ce.libpq_url(os.environ["DATABASE_URL"])
    schema = "cp13x_" + uuid.uuid4().hex[:12]
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{schema}"')
        try:
            for table in TABLES:
                admin.execute(
                    f'CREATE TABLE "{schema}".{table} (LIKE public.{table} INCLUDING ALL)'
                )
            yield Database(url, schema)
        finally:
            admin.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def exported(database: Database, tmp_path: Path) -> tuple[World, Path, ce.ExportResult]:
    with database.connect(read_only=False) as connection:
        world = seed(connection)
    out = tmp_path / "export"
    with database.connect() as connection:
        result = ce.export(
            connection, out, query_commit=COMMIT,
            planned_extraction_utc=datetime(2026, 12, 29, 3, tzinfo=UTC),
        )
    return world, out, result


def rows(out: Path, name: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (out / name).read_text().splitlines()]


def run_export(database: Database, out: Path) -> ce.ExportResult:
    with database.connect() as connection:
        return ce.export(connection, out, query_commit=COMMIT, planned_extraction_utc=None)


# ======================================================================================= tests


def test_export_validates_with_the_loader_and_both_builders(
    exported: tuple[World, Path, ce.ExportResult],
) -> None:
    _, out, result = exported
    manifest, files = sc.load_export(out, tuple(sc.FILES))
    assert manifest["query_commit"] == COMMIT
    assert manifest["planned_extraction_utc"] == datetime(2026, 12, 29, 3, tzinfo=UTC)
    assert manifest["snapshot_utc"] == result.snapshot_utc
    assert set(manifest["files"]) == set(sc.FILES)
    assert {name: entry["rows"] for name, entry in manifest["files"].items()} == result.rows
    assert ":" in result.transaction_snapshot  # pg_current_snapshot() xmin:xmax:xip
    # The analysis code accepts it end to end (cross-file consistency included).
    _, a_files = sc.load_export(out, sc.READ_A_FILES)
    read_a = cd.build_read_a(a_files)
    assert read_a.sessions[T].evaluations == 4
    _, b_files = sc.load_export(out, sc.READ_B_FILES)
    read_b = cd.build_read_b(b_files)
    assert read_b.stored[T].status == "VALID"


def test_population_noncandidates_and_window(exported: tuple[World, Path, ce.ExportResult]) -> None:
    world, out, _ = exported
    e1 = rows(out, "e1_candidates.jsonl")
    assert [r["symbol"] for r in e1] == sorted(["AAA", "BBB"], key=lambda s: world.ids[s])
    aaa = next(r for r in e1 if r["symbol"] == "AAA")
    assert aaa["priority"] == _priority("AAA")
    assert aaa["reason_codes"] == [] and aaa["selection_rank"] == 1
    assert aaa["candidate_initial_stop"] == "100.00" and aaa["candidate_confirmation_count"] == 2
    assert aaa["strategy_version"] == STRATEGY[1] and aaa["universe_bucket"] == "core"
    bbb = next(r for r in e1 if r["symbol"] == "BBB")
    assert bbb["reason_codes"] == ["PORTFOLIO_SLOTS_FULL"] and bbb["selection_rank"] is None
    e5 = {r["evaluation_id"]: r for r in rows(out, "e5_evaluations.jsonl")}
    assert set(e5) == {world.ids[k] for k in ("AAA", "BBB", "CCC", "QQQ", "CCC-S0")}
    assert e5[world.ids["CCC"]]["candidate_present"] is False
    assert e5[world.ids["CCC"]]["status"] == "REJECTED"
    assert world.ids["AAA-F1"] not in e5  # signal session after the window
    sensors = rows(out, "e5_sensor_evaluations.jsonl")
    assert [(r["symbol"], r["bar_content_hashes"]) for r in sensors] == [
        ("QQQ", world.payloads["QQQ"].hashes)
    ]
    assert {r["outcome_id"] for r in rows(out, "e2_outcomes.jsonl")} == {
        uid("outcome", 1), uid("outcome", 3)
    }
    outcome = rows(out, "e2_outcomes.jsonl")[0]
    assert outcome["signal_close"] == "100.12345679" and outcome["close_return"] == "0.013784210000"
    releases = {r["signal_session"]: r for r in rows(out, "e5_session_releases.jsonl")}
    assert releases[T.isoformat()]["release"]["core_count"] == 4
    assert releases[S0.isoformat()] == {
        "signal_session": S0.isoformat(), "release_key": "environment-legacy", "release": None
    }
    assert {r["symbol"] for r in rows(out, "e5_expected_members.jsonl")} == {
        "AAA", "BBB", "CCC", "QQQ"
    }
    activation = rows(out, "e5_activation.jsonl")
    assert len(activation) == len([d for d in DATES if S0 <= d <= T])
    assert {r["operating_state"] for r in activation} == {"BASELINE"}


def test_conflict_events_linked_to_window_sessions(
    exported: tuple[World, Path, ce.ExportResult],
) -> None:
    world, out, _ = exported
    events = rows(out, "e5_conflict_events.jsonl")
    assert {r["event_id"] for r in events} == world.conflicts_in_scope
    evaluation = next(r for r in events if r["action"] == sc.EVALUATION_INPUT_CONFLICT)
    assert evaluation["evaluation_key"].endswith(T.isoformat())
    assert evaluation["symbol"] is None and evaluation["session"] is None
    bar = next(r for r in events if r["action"] == sc.DAILY_BAR_CONFLICT)
    assert bar["symbol"] == "AAA" and bar["entity_id"] == uid("instrument", "AAA")
    kinds = {r["cut_kind"].split(":")[0] for r in rows(out, "e3_cut_times.jsonl")}
    assert kinds == {
        "planner_runtime_state.last_cut_started_at",
        "planner_runtime_state.last_cut_finished_at",
        "paper_universe_releases.created_at",
        "audit_events.CHAMPION_HOLDINGS_POLICY_FROZEN",
    }


def test_sensor_payloads_and_explicit_zero_counts(
    exported: tuple[World, Path, ce.ExportResult], database: Database,
) -> None:
    world, out, _ = exported
    payloads = rows(out, "e4_sensor_payloads.jsonl")
    sensor_ids = {k: v.id for k, v in world.payloads.items() if k.split("-")[0] in sc.SENSORS}
    assert {r["payload_id"] for r in payloads} == set(sensor_ids.values())
    backfill = next(r for r in payloads if r["payload_id"] == sensor_ids["SPY-backfill"])
    assert backfill["payload"]["request"]["purpose"] == "history-backfill"
    # Stored JSON is written byte for byte as jsonb::text.
    with database.connect() as connection:
        stored = connection.execute(
            "SELECT payload::text AS t FROM raw_provider_payloads WHERE id = %(id)s",
            {"id": sensor_ids["QQQ"]},
        ).fetchone()
    assert stored is not None
    line = next(
        line for line in (out / "e4_sensor_payloads.jsonl").read_text().splitlines()
        if sensor_ids["QQQ"] in line
    )
    assert f'"payload":{stored["t"]}' in line

    counts = {(r["signal_session"], r["symbol"]): r for r in rows(
        out, "e4_sensor_request_counts.jsonl")}
    window = [d for d in DATES if S0 <= d <= T]
    assert len(counts) == 3 * len(window)
    assert counts[(T.isoformat(), "QQQ")]["matching_request_payloads"] == 2
    assert counts[(T.isoformat(), "QQQ")]["eligible_by_cut"] == 1
    assert counts[(T.isoformat(), "SPY")]["matching_request_payloads"] == 1  # backfill excluded
    assert counts[(S0.isoformat(), "XLK")] == {
        "signal_session": S0.isoformat(), "symbol": "XLK",
        "matching_request_payloads": 0, "eligible_by_cut": 0,
    }
    bars = rows(out, "e4_sensor_bars.jsonl")
    assert {r["version_kind"] for r in bars if r["symbol"] == "QQQ"} == {
        "daily_bars", "daily_bar_revisions"
    }
    revision = next(r for r in bars if r["version_kind"] == "daily_bar_revisions")
    assert revision["quality_status"] is None and revision["is_complete"] is None


def test_read_b_projection_stops_at_the_signal_cutoff(
    exported: tuple[World, Path, ce.ExportResult],
) -> None:
    world, out, _ = exported
    calendar_a = rows(out, "e3_calendar.jsonl")
    calendar_b = rows(out, "b_e3_calendar.jsonl")
    assert calendar_a[0]["session_date"] == DATES[0].isoformat()  # 251 sessions before S0
    assert calendar_a[-1]["session_date"] == sc.OUTCOME_CUTOFF.isoformat()
    assert calendar_b[-1]["session_date"] == "2026-12-11"
    assert calendar_b == calendar_a[: len(calendar_b)]
    projected = {r["payload_id"] for r in rows(out, "b_e4_sensor_payloads.jsonl")}
    assert projected == {
        world.payloads[k].id for k in ("SPY", "QQQ", "XLK", "SPY-backfill")
    }  # not the late QQQ response, not the payload ending 2026-12-14
    assert rows(out, "b_e4_sensor_request_counts.jsonl") == rows(
        out, "e4_sensor_request_counts.jsonl")
    assert rows(out, "b_e5_evaluations.jsonl") == rows(out, "e5_evaluations.jsonl")
    assert rows(out, "b_e5_sensor_evaluations.jsonl") == rows(
        out, "e5_sensor_evaluations.jsonl")


def test_read_b_eligible_count_matches_the_export_and_late_responses_are_projected_out(
    exported: tuple[World, Path, ce.ExportResult],
) -> None:
    """Two matching QQQ responses at T, one eligible by the cut (GPT implementation review D)."""
    _, out, _ = exported
    counts = {(r["signal_session"], r["symbol"]): r
              for r in rows(out, "e4_sensor_request_counts.jsonl")}
    qqq = counts[(T.isoformat(), "QQQ")]
    assert (qqq["matching_request_payloads"], qqq["eligible_by_cut"]) == (2, 1)
    read = cd.build_read_b(sc.load_export(out, sc.READ_B_FILES)[1])
    row = next(r for r in read.rows if r["signal_session"] == T)["c2"]["QQQ"]
    assert row["eligible_by_cut"] == 1 and row["eligible_count_differs"] is False
    assert row["matching_payloads_not_in_projection"] == 1  # the late response
    assert row["integrity_failures"] == 0  # the fixture's hashes are the writer's
    summary = cd.summary_b(read)["c2_counts"]
    for symbol in sc.SENSORS:
        assert summary[symbol]["sessions_where_eligible_count_differs"] == 0, symbol
        assert summary[symbol]["integrity_failures"] == 0, symbol
    assert summary["QQQ"]["matching_payloads_not_in_projection"] == 1
    assert summary["QQQ"]["sessions_with_matching_payloads_not_in_projection"] == 1


def test_candidate_bars_keep_the_raw_object_and_its_hash(
    exported: tuple[World, Path, ce.ExportResult],
) -> None:
    world, out, _ = exported
    bars = rows(out, "e6_candidate_bars.jsonl")
    aaa = [r for r in bars if r["evaluation_id"] == world.ids["AAA"]]
    assert len({r["session_date"] for r in aaa}) == sc.PRIORITY_SESSIONS
    assert len(aaa) == sc.PRIORITY_SESSIONS + 1  # one stored revision
    for row in aaa:
        assert row["raw_bar"] is not None
        assert sha(row["raw_bar"]) == row["raw_content_hash"]
    signal = next(r for r in aaa if r["session_date"] == T.isoformat())
    assert signal["raw_bar"]["c"] == PRECISE_CLOSE  # original precision from the payload
    assert signal["close"] != repr(PRECISE_CLOSE)  # the numeric column is rounded
    assert signal["payload_retrieved_at"] == at(T, 22).isoformat()
    revision = next(r for r in aaa if r["version_kind"] == "daily_bar_revisions")
    assert revision["raw_payload_id"] == world.payloads["AAA-rev"].id
    bbb = [r for r in bars if r["evaluation_id"] == world.ids["BBB"]]
    assert len(bbb) == sc.PRIORITY_SESSIONS
    assert all(r["raw_bar"] is None and r["payload_retrieved_at"] is None for r in bbb)

    forward = [r for r in rows(out, "e6_forward_bars.jsonl")
               if r["evaluation_id"] == world.ids["AAA"]]
    assert [r["forward_index"] for r in forward] == list(range(1, 11))
    assert forward[-1]["session_date"] == sc.OUTCOME_CUTOFF.isoformat()
    assert [r["valid_complete_bar"] for r in forward] == [True] + [False] * 9
    membership = {(r["evaluation_id"], r["session_date"]): r["is_member"]
                  for r in rows(out, "e6_membership.jsonl")}
    assert membership[(world.ids["AAA"], F1.isoformat())] is True
    assert membership[(world.ids["BBB"], F1.isoformat())] is False
    assert membership[(world.ids["AAA"], DATES[IDX[T] + 2].isoformat())] is None


def test_refuses_a_non_empty_output_directory(database: Database, tmp_path: Path) -> None:
    out = tmp_path / "export"
    out.mkdir()
    (out / "left-over").write_text("x")
    with database.connect() as connection, pytest.raises(sc.ExportError, match="not an empty"):
        ce.export(connection, out, query_commit=COMMIT, planned_extraction_utc=None)
    assert sorted(p.name for p in out.iterdir()) == ["left-over"]


def test_refuses_a_bad_commit_and_a_connection_without_autocommit(
    database: Database, tmp_path: Path,
) -> None:
    with database.connect() as connection, pytest.raises(sc.ExportError, match="40 lowercase"):
        ce.export(connection, tmp_path / "a", query_commit="HEAD", planned_extraction_utc=None)
    with psycopg.connect(
        database.url, row_factory=dict_row, options=f"-c search_path={database.schema}"
    ) as connection, pytest.raises(sc.ExportError, match="autocommit"):
        ce.read_snapshot(connection)
    assert not (tmp_path / "a").exists()


# ================================================================ session release (11.2 item 4)


def _release_row(session: date, decision: str) -> dict[str, Any]:
    return {"signal_session": session, "policy_version": LEGACY_UNIVERSE_POLICY,
            "decision_hash": decision}


def test_session_release_needs_one_non_null_stamp_and_one_matching_release() -> None:
    one = _release_row(T, "a" * 64)
    key = ce._release_key(one)
    twin = _release_row(T, "a" * 12 + "b" * 52)  # same key, a second row
    other = _release_row(T, "c" * 64)
    assert ce._session_release(T, [one, other], {key}) == ce.SessionRelease(key, one)
    # A missing stamp on any evaluation, alone or beside a valid key: no dated evidence.
    assert ce._session_release(T, [one], {key, None}) == ce.SessionRelease(None, None)
    assert ce._session_release(T, [one], {None}) == ce.SessionRelease(None, None)
    # Mixed non-null stamps, even when each matches a release.
    assert ce._session_release(T, [one, other], {key, ce._release_key(other)}) == (
        ce.SessionRelease(None, None)
    )
    # Ambiguous or absent matching release.
    assert ce._session_release(T, [one, twin], {key}) == ce.SessionRelease(key, None)
    assert ce._session_release(T, [other], {key}) == ce.SessionRelease(key, None)
    # environment-legacy never matches a release; no substitute roster.
    assert ce._session_release(T, [one], {"environment-legacy"}) == (
        ce.SessionRelease("environment-legacy", None)
    )


def test_session_release_without_evaluations_takes_only_a_sole_release() -> None:
    one = _release_row(T, "a" * 64)
    assert ce._session_release(T, [one], set()) == ce.SessionRelease(ce._release_key(one), one)
    assert ce._session_release(T, [one, _release_row(T, "c" * 64)], set()) == (
        ce.SessionRelease(None, None)
    )
    assert ce._session_release(T, [], set()) == ce.SessionRelease(None, None)


def test_missing_or_mixed_universe_stamps_give_no_dated_member_set(
    database: Database, tmp_path: Path,
) -> None:
    d1, d2 = DATES[IDX[T] - 1], DATES[IDX[T] - 2]
    with database.connect(read_only=False) as connection:
        world = seed(connection)
        s = Seed(connection)
        strategy = uid("strategy", *STRATEGY)
        hashes = world.payloads["BBB"].hashes
        # d1: {valid key, missing stamp}; d2: {valid key, environment-legacy}.
        for d, second in ((d1, None), (d2, "environment-legacy")):
            key = s.release(d, ["AAA", "CCC"])
            s.evaluation(strategy, "CCC", d, status="REJECTED", hashes=hashes, universe=key)
            s.evaluation(strategy, "AAA", d, status="REJECTED", hashes=hashes, universe=second)
        # F1 (a forward session of the T candidates): {key_f1, missing stamp}.
        s.evaluation(strategy, "CCC", F1, status="REJECTED", hashes=hashes, universe=None)
    out = tmp_path / "export"
    run_export(database, out)
    releases = {r["signal_session"]: r for r in rows(out, "e5_session_releases.jsonl")}
    for d in (d1, d2):
        assert releases[d.isoformat()] == {
            "signal_session": d.isoformat(), "release_key": None, "release": None
        }
    members = {r["signal_session"] for r in rows(out, "e5_expected_members.jsonl")}
    assert members == {T.isoformat()}  # not d1 or d2
    membership = [r for r in rows(out, "e6_membership.jsonl")
                  if r["session_date"] == F1.isoformat()]
    assert {r["evaluation_id"] for r in membership} == {world.ids["AAA"], world.ids["BBB"]}
    assert all(r["is_member"] is None for r in membership)
    # The analysis accepts it end to end.
    cd.build_read_a(sc.load_export(out, sc.READ_A_FILES)[1])


# ======================================================================= Champion scope (F1)


def test_a_foreign_strategy_changes_no_file_and_no_count(
    database: Database, tmp_path: Path,
) -> None:
    with database.connect(read_only=False) as connection:
        world = seed(connection)
    before = run_export(database, tmp_path / "before")
    with database.connect(read_only=False) as connection:
        foreign = seed_foreign(connection, world)
    with database.connect() as connection:
        stored = connection.execute(
            "SELECT count(*) AS n FROM strategy_evaluations WHERE id = ANY(%(ids)s::uuid[])",
            {"ids": list(foreign.values())},
        ).fetchone()
    assert stored is not None and stored["n"] == len(foreign)
    after = run_export(database, tmp_path / "after")
    assert after.rows == before.rows
    for name in sc.FILES:
        text = (tmp_path / "after" / name).read_bytes()
        assert text == (tmp_path / "before" / name).read_bytes(), name
        assert not any(eid.encode() in text for eid in foreign.values()), name
        assert FOREIGN[0].encode() not in text, name
    manifests = [json.loads((tmp_path / d / sc.MANIFEST_NAME).read_text())
                 for d in ("before", "after")]
    assert manifests[0]["files"] == manifests[1]["files"]
