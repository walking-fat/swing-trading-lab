"""CP1-3 a/b diagnostics (read plan 2026-12-14, AGREED): synthetic fixtures only.

Test names carry the plan's section-4 fixture number: ``test_f01_*`` .. ``test_f16_*``.
``test_fail_closed_*`` and ``test_constants_*`` cover the run contract (manifest, schema).
Every row is built here: synthetic symbols, synthetic prices, no database and no network.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from scripts import cp13_diagnostics as cd
from scripts import cp13_schema as sc
from swing_trading_assistant import paper_universe
from swing_trading_assistant.paper_universe_coverage import LEGACY_UNIVERSE_POLICY
from swing_trading_assistant.strategy.champion_v1.identity import STRATEGY_ID
from swing_trading_assistant.strategy.champion_v1.indicators import (
    effective_regime,
    regime_observations,
)
from swing_trading_assistant.strategy.champion_v1.models import DailyBar, SignalCandidate
from swing_trading_assistant.strategy.champion_v1.ranking import priority_values

NY = ZoneInfo("America/New_York")
HOLIDAYS = {
    date(2025, 7, 4), date(2025, 9, 1), date(2025, 11, 27), date(2025, 12, 25),
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
    date(2026, 11, 26), date(2026, 12, 25),
}


def _dates() -> list[date]:
    out, day = [], date(2025, 6, 2)
    while day <= sc.OUTCOME_CUTOFF:
        if day.weekday() < 5 and day not in HOLIDAYS:
            out.append(day)
        day += timedelta(days=1)
    first = out.index(sc.WINDOW_START) - sc.PRE_WINDOW_SESSIONS
    return out[first:]


DATES = _dates()
IDX = {d: i for i, d in enumerate(DATES)}
WINDOW = [d for d in DATES if sc.WINDOW_START <= d <= sc.WINDOW_END]
IDENTITY = (STRATEGY_ID, "1.0.0", "p" * 16, "c" * 16)  # F1: the registered Champion id
OTHER_IDENTITY = (STRATEGY_ID, "1.0.1", "p" * 16, "d" * 16)
RELEASE_KEY = f"{LEGACY_UNIVERSE_POLICY}:{'a' * 12}"


def S(k: int) -> date:
    return WINDOW[k]


def uid(*parts: object) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "cp13-test:" + ":".join(map(str, parts))))


def at(d: date, hour: int, minute: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=UTC)


def canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def sha(value: Any) -> str:
    return hashlib.sha256(canon(value).encode()).hexdigest()


def ms(d: date) -> int:
    return int(datetime.combine(d, time(0), NY).timestamp() * 1000)


def raw_bar(d: date, close: float, volume: float = 1_000_000) -> dict[str, Any]:
    return {
        "t": ms(d), "o": close, "h": round(close + 1, 6), "l": round(close - 1, 6),
        "c": close, "v": volume,
    }


def daily(raw: dict[str, Any], d: date) -> DailyBar:
    return DailyBar(d, *(Decimal(str(raw[k])) for k in ("o", "h", "l", "c", "v")))


def default_sensor(symbol: str) -> Callable[[date], float]:
    base, step = {"SPY": (400.0, 0.5), "QQQ": (300.0, 0.4), "XLK": (150.0, 0.2)}[symbol]
    return lambda d: round(base + step * IDX[d], 2)


def complete_release(dynamic: int = 40) -> dict[str, Any]:
    return {
        "policy_version": LEGACY_UNIVERSE_POLICY, "decision_hash": "a" * 64, "complete": True,
        "operational_usable": True, "core_count": 60, "dynamic_count": dynamic,
        "target_size": 100, "selection_snapshot": {},
    }


@dataclass
class Cand:
    symbol: str
    growth: float = 0.05
    status: str = "ACCEPTED"
    rank: int | None = None
    reason_codes: list[str] | None = field(default_factory=list)
    confirmations: int = 2
    maximum_entry: str = "105.00"
    initial_stop: str = "100.00"
    volume: float = 2_000_000
    closes: list[float] | None = None
    priority: Any = "computed"
    outcome_return: str = "0.0100"
    outcomes: bool = True
    sector: Any = "default"
    raw_retained: bool = True
    eid: str | None = None


class Export:
    def __init__(self) -> None:
        self.calendar = list(DATES)
        self.sensor_close = {s: default_sensor(s) for s in sc.SENSORS}
        self.rows: dict[str, list[dict[str, Any]]] = {name: [] for name in sc.FILES}
        self.edits: list[Callable[[dict[str, list[dict[str, Any]]]], None]] = []

    # ---------------------------------------------------------------- sensors
    def payload(
        self, symbol: str, t: date, *, retrieved: datetime | None = None,
        start: date | None = None, purpose: str | None = None,
        close: Callable[[date], float] | None = None, drop: date | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        close = close or self.sensor_close[symbol]
        sessions = DATES[IDX[t] - 251 : IDX[t] + 1]
        request: dict[str, Any] = {
            "symbol": symbol, "start": (start or sessions[0]).isoformat(),
            "end": t.isoformat(), "adjusted": True,
        }
        if purpose:
            request["purpose"] = purpose
        response = {
            "ticker": symbol, "status": "OK",
            "results": [raw_bar(d, close(d)) for d in sessions if d != drop], **(extra or {}),
        }
        envelope = {"request": request, "response": response}
        content = sha(envelope)
        row = {
            "payload_id": uid("payload", content), "provider": "massive",
            "endpoint": "/v2/aggs/ticker", "content_hash": content,
            "retrieved_at": retrieved or at(t, 22), "symbol": symbol, "payload": envelope,
        }
        self.rows["e4_sensor_payloads.jsonl"].append(row)
        return row

    def bars_of(self, symbol: str, t: date, count: int) -> list[DailyBar]:
        close = self.sensor_close[symbol]
        return [daily(raw_bar(d, close(d)), d) for d in DATES[IDX[t] - count + 1 : IDX[t] + 1]]

    def regime_record(self, t: date) -> tuple[list[dict[str, Any]], str | None]:
        spy, qqq, xlk = (self.bars_of(s, t, 210) for s in sc.SENSORS)
        history = [
            {"session": o.session.isoformat(), "predicates": list(o.predicates),
             "score": o.score, "raw_regime": o.raw_regime.value}
            for o in regime_observations(spy, qqq, xlk)
        ]
        regime = effective_regime(spy, qqq, xlk)
        return history, None if regime is None else regime.value

    # ---------------------------------------------------------------- sessions
    def evaluation(
        self, t: date, symbol: str, eid: str, *, candidate: bool, status: str,
        created: datetime, identity: tuple[str, str, str, str],
        regime: tuple[list[dict[str, Any]], str | None],
    ) -> dict[str, Any]:
        row = {
            "signal_session": t, "evaluation_id": eid, "instrument_id": uid("instrument", symbol),
            "symbol": symbol, "strategy_id": identity[0], "strategy_version": identity[1],
            "parameter_hash": identity[2], "code_hash": identity[3], "status": status,
            "created_at": created, "candidate_present": candidate,
            "effective_regime": regime[1], "regime_history": regime[0],
        }
        self.rows["e5_evaluations.jsonl"].append(row)
        return row

    def add_session(
        self, t: date, cands: list[Cand], *, others: tuple[str, ...] = ("ZZNONE",),
        expected: Any = "auto", identity: tuple[str, str, str, str] = IDENTITY,
        created: datetime | None = None, sensors: bool = True,
        regime: Any = "auto", release: Any = "complete",
    ) -> dict[str, str]:
        created = created or at(t, 23)
        if sensors:
            for symbol in sc.SENSORS:
                self.payload(symbol, t)
        record = self.regime_record(t) if regime == "auto" else regime
        members = [c.symbol for c in cands] + list(others)
        for symbol in sorted(set(members if expected == "auto" else expected)):
            self.rows["e5_expected_members.jsonl"].append({"signal_session": t, "symbol": symbol})
        if release is not None:
            obj = complete_release() if release == "complete" else release
            self.rows["e5_session_releases.jsonl"].append(
                {"signal_session": t, "release_key": RELEASE_KEY, "release": obj}
            )
        for number, symbol in enumerate(others):
            self.evaluation(
                t, symbol, uid("eval", t, symbol, "other", number), candidate=False,
                status="REJECTED", created=created, identity=identity, regime=record,
            )
        ids = {}
        for number, cand in enumerate(cands):
            ids[cand.symbol if cand.symbol not in ids else f"{cand.symbol}#{number}"] = (
                self.add_candidate(t, cand, number, created, identity, record)
            )
        return ids

    def add_candidate(
        self, t: date, c: Cand, number: int, created: datetime,
        identity: tuple[str, str, str, str], record: Any,
    ) -> str:
        eid = c.eid or uid("eval", t, c.symbol, number)
        self.evaluation(
            t, c.symbol, eid, candidate=True, status=c.status, created=created,
            identity=identity, regime=record,
        )
        sessions = DATES[IDX[t] - 20 : IDX[t] + 1]
        closes = c.closes or [round(100 * (1 + c.growth * i / 20), 4) for i in range(21)]
        raws = [raw_bar(d, cl, c.volume) for d, cl in zip(sessions, closes, strict=True)]
        hashes = [sha(r) for r in raws]
        padding = [sha(("pad", i)) for i in range(231)]
        for d, raw, digest in zip(sessions, raws, hashes, strict=True):
            self.rows["e6_candidate_bars.jsonl"].append({
                "evaluation_id": eid, "session_date": d, "version_kind": "daily_bars",
                "version_id": uid("bar", eid, d), "provider": "massive",
                "adjustment_basis": sc.BAR_ADJUSTMENT_BASIS, "quality_status": "VALID",
                "is_complete": True, "raw_content_hash": digest, "raw_payload_id": uid("p", eid),
                "version_at": at(d, 22),
                "open": Decimal(str(raw["o"])).quantize(Decimal("0.00000001")),
                "high": Decimal(str(raw["h"])).quantize(Decimal("0.00000001")),
                "low": Decimal(str(raw["l"])).quantize(Decimal("0.00000001")),
                "close": Decimal(str(raw["c"])).quantize(Decimal("0.00000001")),
                "volume": Decimal(str(raw["v"])).quantize(Decimal("0.0001")),
                "raw_bar": raw if c.raw_retained else None,
                "payload_retrieved_at": at(d, 22) if c.raw_retained else None,
            })
        if c.priority == "computed":
            values = priority_values(
                symbol=c.symbol,
                bars=[daily(r, d) for r, d in zip(raws, sessions, strict=True)],
                qqq_bars=self.bars_of("QQQ", t, 21),
                candidate=SignalCandidate(
                    t, t, Decimal(1), Decimal(1), Decimal(0), Decimal(0), c.confirmations,
                    (False, False, False), Decimal(c.maximum_entry), Decimal(c.maximum_entry),
                    Decimal(c.initial_stop),
                ),
            )
            priority: Any = {
                "excess_return_vs_qqq_20": str(values[0]), "confirmation_count": values[1],
                "stop_distance_fraction": str(values[2]),
                "median_dollar_volume_20": str(values[3]), "symbol": values[4],
            }
        else:
            priority = c.priority
        sector = c.sector
        if sector == "default":
            sector = (
                {"policy_version": "s1", "canonical_sector": "information_technology",
                 "status": "CLASSIFIED"}
                if t >= sc.SECTOR_STORED_FROM else None
            )
        self.rows["e1_candidates.jsonl"].append({
            "evaluation_id": eid, "instrument_id": uid("instrument", c.symbol),
            "symbol": c.symbol, "signal_session": t, "created_at": created,
            "strategy_version_id": uid("sv", *identity), "strategy_id": identity[0],
            "strategy_version": identity[1], "parameter_hash": identity[2],
            "code_hash": identity[3], "input_hash": sha(("in", eid)),
            "decision_hash": sha(("dec", eid)), "status": c.status, "priority": priority,
            "candidate_confirmation_count": c.confirmations,
            "candidate_entry_trigger": Decimal("104"),
            "candidate_maximum_entry": Decimal(c.maximum_entry),
            "candidate_initial_stop": Decimal(c.initial_stop),
            "bar_content_hashes": padding + hashes, "reason_codes": c.reason_codes,
            "selection_rank": c.rank, "rejection_reasons": [],
            "universe_version": RELEASE_KEY, "universe_bucket": "core", "universe_tier": None,
            "sector": sector,
        })
        for k in range(1, 11):
            if IDX[t] + k >= len(DATES):
                break
            d = DATES[IDX[t] + k]
            self.rows["e6_forward_bars.jsonl"].append(
                {"evaluation_id": eid, "forward_index": k, "session_date": d,
                 "valid_complete_bar": True}
            )
            self.rows["e6_membership.jsonl"].append(
                {"evaluation_id": eid, "session_date": d, "is_member": True}
            )
        if c.outcomes and c.status in cd.OUTCOME_ELIGIBLE_STATUSES:
            for h in sc.HORIZONS:
                self.outcome(eid, t, h, Decimal(c.outcome_return))
        return eid

    def outcome(
        self, eid: str, t: date, h: int, value: Decimal, *, observed: date | None = None,
        basis: str = sc.OUTCOME_BASIS, tag: str = "",
    ) -> None:
        through = observed or DATES[IDX[t] + h]
        self.rows["e2_outcomes.jsonl"].append({
            "outcome_id": uid("out", eid, h, tag), "evaluation_id": eid, "basis": basis,
            "signal_session": t, "horizon_sessions": h, "close_return": value,
            "signal_close": Decimal("100"), "horizon_close": Decimal("101"),
            "observed_through_session": through, "created_at": at(through, 23),
            "source_bar_hashes": None,
        })

    # ---------------------------------------------------------------- writing
    def finalize(self) -> dict[str, list[dict[str, Any]]]:
        rows = copy.deepcopy(self.rows)
        rows["e3_calendar.jsonl"] = [
            {"session_date": d, "open_at": at(d, 13, 30), "close_at": at(d, 20)}
            for d in self.calendar
        ]
        newest: dict[date, datetime] = {}
        for row in rows["e5_evaluations.jsonl"]:
            d = row["signal_session"]
            newest[d] = max(newest.get(d, row["created_at"]), row["created_at"])
        counts = []
        for t in WINDOW:
            start = DATES[IDX[t] - 251].isoformat()
            for symbol in sc.SENSORS:
                matching = [
                    p for p in rows["e4_sensor_payloads.jsonl"]
                    if p["symbol"] == symbol
                    and p["payload"]["request"] == {
                        "symbol": symbol, "start": start, "end": t.isoformat(), "adjusted": True
                    }
                ]
                eligible = [p for p in matching if t in newest and p["retrieved_at"] <= newest[t]]
                counts.append({
                    "signal_session": t, "symbol": symbol,
                    "matching_request_payloads": len(matching), "eligible_by_cut": len(eligible),
                })
        rows["e4_sensor_request_counts.jsonl"] = counts
        released = {r["signal_session"] for r in rows["e5_session_releases.jsonl"]}
        rows["e5_session_releases.jsonl"] += [
            {"signal_session": t, "release_key": None, "release": None}
            for t in WINDOW if t not in released
        ]
        rows["e5_activation.jsonl"] = [
            {"signal_session": t, "activation_event_id": uid("activation", t),
             "operating_state": "ACTIVE", "reason_codes": []}
            for t in WINDOW
        ]
        rows["b_e3_calendar.jsonl"] = [
            dict(r) for r in rows["e3_calendar.jsonl"] if r["session_date"] <= sc.WINDOW_END
        ]
        projected = []
        for p in rows["e4_sensor_payloads.jsonl"]:
            end = date.fromisoformat(p["payload"]["request"]["end"])
            if end in newest and sc.WINDOW_START <= end <= sc.WINDOW_END and (
                p["retrieved_at"] <= newest[end]
            ):
                projected.append(p)
        rows["b_e4_sensor_payloads.jsonl"] = copy.deepcopy(projected)
        rows["b_e4_sensor_request_counts.jsonl"] = copy.deepcopy(counts)
        rows["b_e5_evaluations.jsonl"] = copy.deepcopy(rows["e5_evaluations.jsonl"])
        rows["b_e5_sensor_evaluations.jsonl"] = copy.deepcopy(
            rows["e5_sensor_evaluations.jsonl"]
        )
        for edit in self.edits:
            edit(rows)
        return rows

    def write(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        files = {}
        for name, rows in self.finalize().items():
            spec = sc.FILES[name]
            ordered = sorted(rows, key=lambda r: tuple(r[k] for k in spec.sort_key))
            data = "".join(json.dumps(encode(r)) + "\n" for r in ordered).encode()
            (directory / name).write_bytes(data)
            files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "rows": len(ordered)}
        manifest = {
            "schema_version": sc.SCHEMA_VERSION, "snapshot_utc": "2026-12-29T03:00:00Z",
            "planned_extraction_utc": "2026-12-29T03:00:00Z", "query_commit": "f" * 40,
            "files": files,
        }
        (directory / sc.MANIFEST_NAME).write_text(json.dumps(manifest))
        return directory


def encode(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode(v) for v in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    return value


def read_a(exp: Export, tmp_path: Path) -> cd.ReadA:
    directory = exp.write(tmp_path / "export")
    _, files = sc.load_export(directory, sc.READ_A_FILES)
    return cd.build_read_a(files)


def read_b(exp: Export, tmp_path: Path) -> cd.ReadB:
    directory = exp.write(tmp_path / "export")
    _, files = sc.load_export(directory, sc.READ_B_FILES)
    return cd.build_read_b(files)


def calendar() -> cd.Calendar:
    return cd.Calendar(
        [{"session_date": d, "open_at": at(d, 13, 30), "close_at": at(d, 20)} for d in DATES]
    )


def groups_by_symbol(read: cd.ReadA, ids: dict[str, str], t: date) -> dict[str, str]:
    return {symbol: read.sessions[t].groups[eid] for symbol, eid in ids.items()}


def observation(
    session: date, value: str | None, *, state: str = cd.PRESENT, status: str = "ACCEPTED",
    group: str | None = None, horizon: int = 1,
) -> cd.Observation:
    return cd.Observation(
        evaluation_id=uid("obs", session, value, status, group), session=session,
        horizon=horizon, state=state,
        close_return=None if value is None else Decimal(value), status=status,
        status_label=status, group=group, sector="x", sign=cd.NONNEGATIVE,
        period=cd.LEGACY, completeness=cd.COMPLETE,
    )


def ranked(growths: dict[str, float]) -> list[Cand]:
    """Candidates whose priority order is by growth, with consistent selection ranks."""
    order = sorted(growths, key=lambda s: -growths[s])
    return [Cand(s, growth=growths[s], rank=order.index(s) + 1) for s in growths]


# =============================================================================== constants


def test_constants_match_production_dates() -> None:
    assert sc.SECTOR_STORED_FROM == paper_universe.SECTOR_POLICY_EFFECTIVE_SESSION
    assert sc.WIDE_PERIOD_FROM == paper_universe.WIDE_UNIVERSE_EFFECTIVE_SESSION
    assert DATES[IDX[sc.WINDOW_END] + 10] == sc.OUTCOME_CUTOFF  # synthetic calendar check


# =============================================================== fixture 1: thirds formula


def test_f01_group_formula_and_zero_candidate_session(tmp_path: Path) -> None:
    assert [cd.priority_group(r, 3) for r in (1, 2, 3)] == [0, 1, 2]
    assert [cd.priority_group(r, 7) for r in range(1, 8)] == [0, 0, 0, 1, 1, 2, 2]
    exp = Export()
    two = exp.add_session(S(0), ranked({"AA": 0.10, "AB": 0.05}))
    three = exp.add_session(S(1), ranked({"BA": 0.02, "BB": 0.09, "BC": 0.05}))
    seven = exp.add_session(
        S(2), ranked({f"C{i}": g for i, g in enumerate((0.01, 0.07, 0.03, 0.06, 0.02, 0.05, 0.04))})
    )
    exp.add_session(S(3), [])
    read = read_a(exp, tmp_path)
    assert groups_by_symbol(read, two, S(0)) == {"AA": "n below 3", "AB": "n below 3"}
    assert groups_by_symbol(read, three, S(1)) == {
        "BB": "third 0", "BC": "third 1", "BA": "third 2"
    }
    by_growth = ["C1", "C3", "C5", "C6", "C2", "C4", "C0"]  # 0.07 .. 0.01
    expected = [0, 0, 0, 1, 1, 2, 2]
    assert groups_by_symbol(read, seven, S(2)) == {
        s: f"third {g}" for s, g in zip(by_growth, expected, strict=True)
    }
    assert all(read.sessions[S(k)].verified for k in range(4))
    assert read.coverage["sessions_with_zero_candidates"] == 1
    assert read.coverage["sessions_by_candidate_count"] == {"0": 1, "1-2": 1, "3+": 2}
    assert read.coverage["sessions_without_evaluation"] == len(WINDOW) - 4


# ========================================================== fixture 2: symbol tie-break


def test_f02_symbol_decides_equal_keys(tmp_path: Path) -> None:
    exp = Export()
    ids = exp.add_session(S(0), [Cand("BBB", rank=2), Cand("AAA", rank=1), Cand("CCC", rank=3)])
    reversed_ids = exp.add_session(S(1), [Cand("AAA", rank=2), Cand("BBB", rank=1)])
    read = read_a(exp, tmp_path)
    keys = {r["symbol"]: r["priority"] for r in exp.rows["e1_candidates.jsonl"]
            if r["signal_session"] == S(0)}
    assert len({tuple(v for k, v in p.items() if k != "symbol") for p in keys.values()}) == 1
    assert groups_by_symbol(read, ids, S(0)) == {
        "AAA": "third 0", "BBB": "third 1", "CCC": "third 2"
    }
    assert reversed_ids and not read.sessions[S(1)].verified
    assert read.sessions[S(1)].reason == cd.R_RANK


# ============================================ fixture 3: cleared rank, gaps, one rank only


def test_f03_cleared_rank_gaps_and_uninformative_check(tmp_path: Path) -> None:
    exp = Export()
    exp.add_session(S(0), [
        Cand("A1", growth=0.09, rank=1),
        Cand("A2", growth=0.08, rank=None, status="CAPACITY_SKIPPED",
             reason_codes=["SAME_SYMBOL_ACTIVE_PLAN"]),
        Cand("A3", growth=0.07, rank=3),
        Cand("A4", growth=0.06, rank=5),
    ])
    exp.add_session(S(1), [
        Cand("B1", growth=0.09, rank=None, status="CAPACITY_SKIPPED"),
        Cand("B2", growth=0.08, rank=4),
        Cand("B3", growth=0.07, rank=None, status="CAPACITY_SKIPPED"),
    ])
    read = read_a(exp, tmp_path)
    assert read.sessions[S(0)].verified and read.sessions[S(0)].rank_check == "consistent"
    assert read.sessions[S(1)].verified and read.sessions[S(1)].rank_check == "uninformative"
    assert read.coverage["order"]["rank_check_uninformative"] == 1


# ====================================== fixture 4: ranks contradict the key: not verified


def test_f04_contradicting_ranks_excluded_from_third_tables(tmp_path: Path) -> None:
    exp = Export()
    exp.add_session(S(0), ranked({"V1": 0.09, "V2": 0.06, "V3": 0.03}))
    exp.add_session(S(1), [
        Cand("N1", growth=0.09, rank=3), Cand("N2", growth=0.06, rank=2),
        Cand("N3", growth=0.03, rank=1),
    ])
    read = read_a(exp, tmp_path)
    assert read.sessions[S(1)].reason == cd.R_RANK
    assert read.coverage["order"]["not_verified_by_first_reason"] == {cd.R_RANK: 1}
    assert read.coverage["order"]["candidates_in_not_verified_sessions"] == 3
    assert all(o.group is None for o in read.observations if o.session == S(1))
    tables = cd.tables_a(read)
    for name in ("T1_priority_group", "T3_priority_group_by_admission_status"):
        assert sum(c["candidates"] for c in tables[name] if c["horizon"] == 1) == 3
    t6 = [c for c in tables["T6_paired_third0_minus_third2"] if c["horizon"] == 1]
    assert sum(c["paired_sessions"] + c["one_sided_sessions"] for c in t6) == 1
    t2 = [c for c in tables["T2_admission_status"] if c["horizon"] == 1]
    assert sum(c["candidates"] for c in t2) == 6  # status reporting keeps them


# ==================================== fixture 5: duplicate symbol; two strategy identities


def test_f05_duplicate_symbol_and_two_identities(tmp_path: Path) -> None:
    exp = Export()
    exp.add_session(S(0), [Cand("DUP", growth=0.09, rank=1), Cand("DUP", growth=0.05)])
    exp.add_session(S(1), ranked({"I1": 0.09}))
    exp.evaluation(
        S(1), "I2", uid("other-identity"), candidate=False, status="REJECTED",
        created=at(S(1), 23), identity=OTHER_IDENTITY, regime=exp.regime_record(S(1)),
    )
    exp.rows["e5_expected_members.jsonl"].append({"signal_session": S(1), "symbol": "I2"})
    read = read_a(exp, tmp_path)
    assert not read.sessions[S(0)].verified
    assert read.sessions[S(0)].reason == cd.R_ROSTER
    assert read.sessions[S(1)].reason == cd.R_IDENTITY
    assert read.coverage["candidates_total"] == 3


# ========================================== fixture 6: missing priority key: retained


def test_f06_missing_priority_key_retained_not_verified(tmp_path: Path) -> None:
    exp = Export()
    ids = exp.add_session(S(0), [
        Cand("K1", growth=0.09, rank=1), Cand("K2", priority=None, rank=2),
    ])
    read = read_a(exp, tmp_path)
    assert read.sessions[S(0)].reason == cd.R_KEY
    assert read.coverage["candidates_total"] == 2
    assert read.recompute[ids["K2"]] == dict.fromkeys(cd.COMPONENTS, cd.NO_STORED_VALUE)
    assert {o.evaluation_id for o in read.observations} == set(ids.values())


# ========================== fixture 7: expected member lost to a persistence quarantine


def test_f07_quarantined_member_without_evaluation(tmp_path: Path) -> None:
    exp = Export()
    exp.add_session(
        S(0), ranked({"Q1": 0.09, "Q2": 0.05}), expected=["Q1", "Q2", "QLOST", "ZZNONE"]
    )
    exp.rows["e5_conflict_events.jsonl"].append({
        "event_id": "ev-1", "action": sc.DAILY_BAR_CONFLICT, "occurred_at": at(S(0), 23),
        "entity_id": uid("instrument", "QLOST"), "evaluation_key": None, "symbol": "QLOST",
        "session": S(0),
    })
    read = read_a(exp, tmp_path)
    assert read.sessions[S(0)].reason == cd.R_ROSTER
    assert read.coverage["candidates_total"] == 2
    assert read.sessions[S(0)].candidates == 2


# ===================================================== fixture 8: conflict timing (C3)


def _input_conflict(t: date, symbol: str, when: datetime, event: str) -> dict[str, Any]:
    return {
        "event_id": event, "action": sc.EVALUATION_INPUT_CONFLICT, "occurred_at": when,
        "entity_id": uid("instrument", symbol),
        "evaluation_key": f"{IDENTITY[0]}:{IDENTITY[1]}:{symbol}:{t.isoformat()}",
        "symbol": None, "session": None,
    }


def test_f08_conflict_timing(tmp_path: Path) -> None:
    exp = Export()
    for k in range(4):
        exp.add_session(S(k), ranked({f"X{k}A": 0.09, f"X{k}B": 0.05}))
    newest = at(S(0), 23)
    exp.rows["e5_conflict_events.jsonl"] += [
        _input_conflict(S(0), "X0A", newest + timedelta(microseconds=1), "later"),
        _input_conflict(S(1), "X1A", at(S(1), 23), "equal"),
        {
            "event_id": "bar-later", "action": sc.DAILY_BAR_CONFLICT,
            "occurred_at": at(S(2), 23) + timedelta(days=5),
            "entity_id": uid("instrument", "X2B"), "evaluation_key": None, "symbol": "X2B",
            "session": DATES[IDX[S(2)] - 100],
        },
        {  # outside the 252 used sessions: does not block
            "event_id": "bar-old", "action": sc.DAILY_BAR_CONFLICT,
            "occurred_at": at(S(3), 1), "entity_id": uid("instrument", "X3B"),
            "evaluation_key": None, "symbol": "X3B", "session": DATES[IDX[S(3)] - 252],
        },
    ]
    read = read_a(exp, tmp_path)
    assert read.sessions[S(0)].verified and read.sessions[S(0)].later_conflicts == 1
    assert read.coverage["order"]["verified_with_later_evaluation_input_conflict_reported"] == 1
    assert read.sessions[S(1)].reason == cd.R_CONFLICT
    assert read.sessions[S(2)].reason == cd.R_CONFLICT
    assert read.sessions[S(3)].verified


# ======================== fixture 9: incomplete research population, reconciled roster


def test_f09_incomplete_population_verified_and_apart(tmp_path: Path) -> None:
    exp = Export()
    exp.add_session(S(0), ranked({"P1": 0.09, "P2": 0.06, "P3": 0.03}))
    exp.add_session(S(1), ranked({"R1": 0.09, "R2": 0.06, "R3": 0.03}),
                    release=complete_release(dynamic=30))
    exp.add_session(S(2), ranked({"U1": 0.09}), release=None)
    read = read_a(exp, tmp_path)
    assert read.sessions[S(1)].verified
    assert read.completeness == {**read.completeness, S(0): cd.COMPLETE, S(1): cd.INCOMPLETE,
                                 S(2): cd.COMPLETENESS_UNKNOWN}
    assert read.coverage["research_population_by_period"]["legacy"] == {
        "complete": 1, "incomplete": 1, "unknown": 1
    }
    t1 = [c for c in cd.tables_a(read)["T1_priority_group"] if c["horizon"] == 1]
    assert {(c["completeness"], c["priority_group"]) for c in t1} == {
        ("complete", "third 0"), ("complete", "third 1"), ("complete", "third 2"),
        ("incomplete", "third 0"), ("incomplete", "third 1"), ("incomplete", "third 2"),
        ("unknown", "n below 3"),
    }


# ===================================================== fixture 10: outcome states (P6)


def test_f10_outcome_states_faults_and_forward_evidence(tmp_path: Path) -> None:
    exp = Export()
    ids = exp.add_session(S(0), [
        Cand("O1", growth=0.09, rank=1),
        Cand("O2", growth=0.06, outcomes=False),
        Cand("O3", growth=0.03, outcomes=False),
        Cand("O4", growth=0.02, status="ENTRY_AUTHORITY_DISABLED", outcomes=False),
    ])
    # O2: h1 present, h3 absent with a missing intermediate forward bar, h5 duplicate,
    # h10 at the wrong date; an outcome observed after the cutoff is ignored.
    exp.outcome(ids["O2"], S(0), 1, Decimal("0.02"))
    exp.outcome(ids["O2"], S(0), 5, Decimal("0.02"))
    exp.outcome(ids["O2"], S(0), 5, Decimal("0.03"), tag="dup")
    exp.outcome(ids["O2"], S(0), 10, Decimal("0.02"), observed=DATES[IDX[S(0)] + 9])
    exp.outcome(ids["O3"], S(0), 10, Decimal("0.02"), observed=date(2026, 12, 29), tag="late")

    def missing_bar(rows: dict[str, list[dict[str, Any]]]) -> None:
        for row in rows["e6_forward_bars.jsonl"]:
            if row["evaluation_id"] == ids["O2"] and row["forward_index"] == 2:
                row["valid_complete_bar"] = False

    exp.edits.append(missing_bar)
    read = read_a(exp, tmp_path)
    state = {(o.evaluation_id, o.horizon): o.state for o in read.observations}
    assert state[(ids["O1"], 1)] == cd.PRESENT
    assert state[(ids["O2"], 1)] == cd.PRESENT
    assert state[(ids["O2"], 3)] == cd.UNAVAILABLE
    assert state[(ids["O2"], 5)] == cd.DATA_FAULT
    assert state[(ids["O2"], 10)] == cd.DATA_FAULT
    assert state[(ids["O3"], 10)] == cd.UNAVAILABLE
    assert state[(ids["O4"], 1)] == cd.NOT_APPLICABLE
    cov = read.coverage
    assert cov["outcome_rows_ignored_after_cutoff"] == 1
    assert cov["outcome_data_faults_by_reason"] == {"duplicate outcome rows": 1, "wrong session": 1}
    assert cov["forward_evidence_by_horizon"]["3"]["UNAVAILABLE"][
        "missing valid complete forward bar"] == 1
    assert cov["forward_evidence_by_horizon"]["1"]["PRESENT"].get(
        "missing valid complete forward bar", 0) == 0
    # The shortened-calendar case is now test_a_* below: an unresolved horizon session is a
    # DATA FAULT, never IMMATURE (GPT implementation review, item 2).


def _calendar_of(dates: list[date]) -> cd.Calendar:
    return cd.Calendar(
        [{"session_date": d, "open_at": at(d, 13, 30), "close_at": at(d, 20)} for d in dates]
    )


def test_a_unresolved_horizon_session_is_data_fault_not_immature() -> None:
    short = _calendar_of([d for d in DATES if d <= date(2026, 12, 24)])
    late = {"status": "ACCEPTED", "signal_session": sc.WINDOW_END}
    state = cd.outcome_state(late, 10, [], short)
    assert (state.state, state.fault) == (cd.DATA_FAULT, cd.UNRESOLVED_CALENDAR)
    assert cd.outcome_state(late, 3, [], short).state == cd.UNAVAILABLE


def test_a_genuinely_immature_horizon_session() -> None:
    extended = _calendar_of([*DATES, date(2026, 12, 29), date(2026, 12, 30), date(2026, 12, 31)])
    after_window = DATES[IDX[sc.WINDOW_END] + 1]
    candidate = {"status": "ACCEPTED", "signal_session": after_window}
    assert extended.after(after_window, 10) == date(2026, 12, 29)  # resolved, after the cutoff
    assert cd.outcome_state(candidate, 10, [], extended).state == cd.IMMATURE
    assert cd.outcome_state(candidate, 5, [], extended).state == cd.UNAVAILABLE
    row = {"basis": sc.OUTCOME_BASIS}
    assert cd.outcome_state(candidate, 10, [row], extended).fault == (
        "outcome row for an immature horizon"
    )


def test_a_interior_missing_calendar_session_stops_read_a(tmp_path: Path) -> None:
    interior = date(2026, 12, 21)
    assert interior in IDX and sc.OUTCOME_CUTOFF in IDX
    holed = [d for d in DATES if d != interior]  # 2026-12-28 still present
    late = {"status": "ACCEPTED", "signal_session": sc.WINDOW_END}
    state = cd.outcome_state(late, 10, [], _calendar_of(holed))
    assert (state.state, state.fault) == (cd.DATA_FAULT, cd.UNRESOLVED_CALENDAR)
    exp = _full(Export())
    exp.calendar = holed
    with pytest.raises(sc.ExportError, match="tenth session after 2026-12-11 must be 2026-12-28"):
        read_a(exp, tmp_path)


# =================================================== fixture 11: QQQ sign and C1 precision


def test_f11_qqq_sign_original_input_decides(tmp_path: Path) -> None:
    exp = Export()
    exp.add_session(S(0), ranked({"S1": 0.09}))
    falling = lambda d: round(1000.0 - IDX[d], 2)  # noqa: E731
    exp.payload("QQQ", S(0), retrieved=at(S(0), 23) + timedelta(hours=1), close=falling)
    for kind, close, when in (("daily_bars", "300", at(S(0), 22)),
                              ("daily_bar_revisions", "1", at(S(0) + timedelta(days=3), 1))):
        exp.rows["e4_sensor_bars.jsonl"].append({
            "symbol": "QQQ", "instrument_id": uid("instrument", "QQQ"), "session_date": S(0),
            "version_kind": kind, "version_id": uid(kind), "provider": "massive",
            "adjustment_basis": sc.BAR_ADJUSTMENT_BASIS, "quality_status": None,
            "is_complete": None, "raw_content_hash": sha(kind), "raw_payload_id": None,
            "version_at": when, "open": Decimal(close), "high": Decimal(close),
            "low": Decimal(close), "close": Decimal(close), "volume": Decimal(1),
        })
    start = DATES[IDX[S(0)] - 20]
    exp.rows["e4_sensor_bars.jsonl"].append({
        "symbol": "QQQ", "instrument_id": uid("instrument", "QQQ"), "session_date": start,
        "version_kind": "daily_bars", "version_id": uid("start"), "provider": "massive",
        "adjustment_basis": sc.BAR_ADJUSTMENT_BASIS, "quality_status": "VALID",
        "is_complete": True, "raw_content_hash": sha("start"), "raw_payload_id": None,
        "version_at": at(start, 22), "open": Decimal(200), "high": Decimal(200),
        "low": Decimal(200), "close": Decimal(200), "volume": Decimal(1),
    })
    read = read_a(exp, tmp_path)
    assert read.signs[S(0)] == cd.NONNEGATIVE  # the later, falling response does not decide
    assert read.coverage["qqq_sign_differs_across_stored_versions"]["sessions_sign_differs"] == 1


def _attribution(exp: Export, t: date, *, hashes: Any = ()) -> cd.Attribution:
    return cd.attribute_sensor(
        symbol="QQQ", session=t, calendar=calendar(),
        payloads=[p for p in exp.rows["e4_sensor_payloads.jsonl"] if p["symbol"] == "QQQ"],
        newest_evaluation=at(t, 23), sensor_hashes=hashes,
    )


def test_f11_qqq_sign_opposite_inputs_unknown_and_zero_nonnegative() -> None:
    t = S(5)
    exp = Export()
    exp.payload("QQQ", t)
    exp.payload("QQQ", t, close=lambda d: round(1000.0 - IDX[d], 2), retrieved=at(t, 22, 30))
    two = _attribution(exp, t)
    assert len(two.histories) == 2 and cd.qqq_return_sign(two) == cd.UNKNOWN
    flat = Export()
    flat.payload("QQQ", t, close=lambda d: 250.0)
    assert cd.qqq_return_sign(_attribution(flat, t)) == cd.NONNEGATIVE
    none = Export()
    assert cd.qqq_return_sign(_attribution(none, t)) == cd.UNKNOWN


def test_f11_raw_precision_decides_and_missing_raw_is_input_unknown(tmp_path: Path) -> None:
    exp = Export()
    precise = [round(100 + i * 1.123456789123, 9) for i in range(21)]
    ids = exp.add_session(S(0), [
        Cand("PR", closes=precise, volume=1234567.891234, rank=1),
        Cand("NR", growth=0.01, raw_retained=False, rank=2),
    ])
    read = read_a(exp, tmp_path)
    assert read.recompute[ids["PR"]] == dict.fromkeys(cd.COMPONENTS, cd.MATCH)
    stored = next(r["priority"] for r in exp.rows["e1_candidates.jsonl"] if r["symbol"] == "PR")
    rounded = [r for r in exp.rows["e6_candidate_bars.jsonl"] if r["evaluation_id"] == ids["PR"]]
    from_database = Decimal(median(r["close"] * r["volume"] for r in rounded[-20:]))
    assert from_database != Decimal(stored["median_dollar_volume_20"])  # rounding alone differs
    assert read.recompute[ids["NR"]] == {
        "excess_return_vs_qqq_20": cd.INPUT_UNKNOWN, "confirmation_count": cd.MATCH,
        "stop_distance_fraction": cd.MATCH, "median_dollar_volume_20": cd.INPUT_UNKNOWN,
    }
    assert read.coverage["priority_recomputation"]["median_dollar_volume_20"][cd.MISMATCH] == 0


def test_f11_wrong_stored_value_is_mismatch(tmp_path: Path) -> None:
    exp = Export()
    ids = exp.add_session(S(0), [Cand("MM", rank=1)])
    exp.rows["e1_candidates.jsonl"][0]["priority"]["stop_distance_fraction"] = "0.5"
    read = read_a(exp, tmp_path)
    assert read.recompute[ids["MM"]]["stop_distance_fraction"] == cd.MISMATCH
    assert read.sessions[S(0)].verified  # a mismatch never replaces the stored key


# ================================================= fixture 12: sector and reason groups


def test_f12_sector_not_stored_unknown_kept_empty_reason_group(tmp_path: Path) -> None:
    before = max(d for d in WINDOW if d < sc.SECTOR_STORED_FROM)
    after = min(d for d in WINDOW if d >= sc.SECTOR_STORED_FROM)
    exp = Export()
    exp.add_session(before, [Cand("E1", rank=1, sector={"canonical_sector": "energy"})])
    exp.add_session(after, [
        Cand("E2", growth=0.09, rank=1,
             sector={"canonical_sector": "unknown", "status": "UNCLASSIFIED"}),
        Cand("E3", growth=0.05, status="CAPACITY_SKIPPED", reason_codes=[]),
        Cand("E4", growth=0.04, status="CAPACITY_SKIPPED", reason_codes=["CAP_A", "CAP_B"]),
    ])
    read = read_a(exp, tmp_path)
    sectors = {o.evaluation_id: o.sector for o in read.observations}
    rows = {r["symbol"]: r for r in exp.rows["e1_candidates.jsonl"]}
    assert sectors[rows["E1"]["evaluation_id"]] == cd.NOT_STORED
    assert sectors[rows["E2"]["evaluation_id"]] == "unknown"
    labels = {c["admission_status"] for c in cd.tables_a(read)["T2_admission_status"]}
    assert labels == {"ACCEPTED", "CAPACITY_SKIPPED: no reason code", "CAPACITY_SKIPPED: CAP_A"}
    t4 = {c["sector"] for c in cd.tables_a(read)["T4_sector"]}
    assert t4 == {cd.NOT_STORED, "unknown", "information_technology"}


# ============================================== fixture 13: floor of ten; paired tables


def test_f13_floor_and_paired_statistics() -> None:
    sessions = WINDOW[:12]
    nine = [observation(sessions[0], "0.01") for _ in range(9)]
    cell = cd.cell_statistics([*nine, observation(sessions[0], None, state=cd.UNAVAILABLE)])
    assert cell["statistics"] == "counts only (fewer than 10 PRESENT)"
    assert cell[cd.PRESENT] == 9 and cell[cd.UNAVAILABLE] == 1 and cell["candidates"] == 10
    ten = [observation(sessions[i % 2], v) for i, v in enumerate(
        ["0.01", "0.02", "0.03", "-0.01", "0", "0.05", "0.04", "0.02", "0.01", "0.03"])]
    stats = cd.cell_statistics(ten)["statistics"]
    assert stats["candidate_weighted_mean"] == Decimal("0.02")
    assert stats["candidate_weighted_median"] == Decimal("0.02")
    assert stats["share_above_zero"] == Decimal("0.8")
    # session means: s0 = (0.01+0.03+0+0.04+0.01)/5 = 0.018, s1 = (0.02-0.01+0.05+0.02+0.03)/5
    assert stats["session_weighted_mean"] == (Decimal("0.018") + Decimal("0.022")) / 2
    assert stats["session_weighted_sessions"] == 2

    accepted = lambda o: o.status == "ACCEPTED"  # noqa: E731
    skipped = lambda o: o.status == "CAPACITY_SKIPPED"  # noqa: E731
    many: list[cd.Observation] = []
    for s in sessions[:9]:
        many += [observation(s, "0.02") for _ in range(3)]
        many += [observation(s, "0.01", status="CAPACITY_SKIPPED") for _ in range(3)]
    many.append(observation(sessions[9], "0.05"))  # one side only
    paired = cd.paired_statistics(many, accepted, skipped)
    assert paired["paired_sessions"] == 9 and paired["one_sided_sessions"] == 1
    assert paired["statistics"] == "counts only (fewer than 10 paired sessions)"
    differences = ["0.01", "0.02", "0.03", "0.04", "0.05", "0.06", "0.07", "0.08", "0", "0.54"]
    ten_pairs: list[cd.Observation] = []
    for s, d in zip(sessions[:10], differences, strict=True):
        base = Decimal("0.10")
        ten_pairs += [
            observation(s, str(base + Decimal(d) + Decimal("0.01"))),
            observation(s, str(base + Decimal(d) - Decimal("0.01"))),
            observation(s, str(base), status="CAPACITY_SKIPPED"),
        ]
    ten_pairs.append(observation(sessions[10], "0.02", status="CAPACITY_SKIPPED"))
    result = cd.paired_statistics(ten_pairs, accepted, skipped)
    assert result["paired_sessions"] == 10
    assert (result["positive"], result["zero"], result["negative"]) == (9, 1, 0)
    assert result["one_sided_sessions"] == 1
    assert result["statistics"] == {"mean": Decimal("0.09"), "median": Decimal("0.045")}


def test_f13_paired_table_through_read_a(tmp_path: Path) -> None:
    exp = Export()
    for k in range(10):
        exp.add_session(S(k), [
            Cand(f"A{k}", growth=0.09, rank=1, outcome_return="0.03"),
            Cand(f"B{k}", growth=0.05, status="CAPACITY_SKIPPED", outcome_return="0.01"),
            Cand(f"C{k}", growth=0.02, status="CAPACITY_SKIPPED", outcome_return="0.01"),
        ])
    read = read_a(exp, tmp_path)
    tables = cd.tables_a(read)
    t5 = [c for c in tables["T5_paired_accepted_minus_capacity_skipped"] if c["horizon"] == 1]
    assert len(t5) == 1 and t5[0]["statistics"] == {"mean": Decimal("0.02"),
                                                    "median": Decimal("0.02")}
    t6 = [c for c in tables["T6_paired_third0_minus_third2"] if c["horizon"] == 1]
    assert t6[0]["paired_sessions"] == 10 and t6[0]["statistics"]["mean"] == Decimal("0.02")
    t1 = [c for c in tables["T1_priority_group"] if c["horizon"] == 1]
    assert [c["statistics"]["candidate_weighted_mean"] for c in t1] == [
        Decimal("0.03"), Decimal("0.01"), Decimal("0.01")
    ]


# ======================================================== fixture 14: regime (P8, C2)


def _paths(seed: int) -> dict[str, Callable[[date], float]]:
    def path(base: float, amplitude: float, period: float, trend: float, phase: float):
        return lambda d: round(
            base + amplitude * math.sin(IDX[d] / period + phase) + trend * IDX[d], 2
        )

    return {
        "SPY": path(400, 40 + seed, 9 + seed % 7, 0.05 * (seed % 3 - 1), seed),
        "QQQ": path(300, 30 + seed % 5, 11 + seed % 5, 0.04 * (seed % 4 - 2), seed / 2),
        "XLK": path(150, 15, 6 + seed % 9, -0.02 * (seed % 2), seed / 3),
    }


def test_f14_r1_parity_with_production_effective_regime() -> None:
    seen: set[str | None] = set()
    t = S(20)
    for seed in range(40):
        exp = Export()
        exp.sensor_close = _paths(seed)
        spy, qqq, xlk = (exp.bars_of(s, t, 210) for s in sc.SENSORS)
        raw = [o.raw_regime.value for o in regime_observations(spy, qqq, xlk)]
        production = effective_regime(spy, qqq, xlk)
        expected = None if production is None else production.value
        assert cd.r1_effective(raw) == expected
        seen.add(expected)
    assert len(seen) >= 3  # the synthetic histories exercise several outcomes
    for raw, expected in (
        (["GREEN"] * 11, "GREEN"),
        (["RED", "GREEN"] * 5 + ["RED"], None),
        (["RED", "RED", "YELLOW", "GREEN", "GREEN", "YELLOW"] + ["RED"] * 5, "RED"),
        (["YELLOW", "YELLOW", "GREEN", "YELLOW", "GREEN", "GREEN"] + ["GREEN"] * 5, "GREEN"),
    ):
        assert cd.r1_effective(raw) == expected


def test_f14_regime_stored_r1_r2_and_attribution(tmp_path: Path) -> None:
    exp = Export()
    exp.sensor_close = _paths(3)
    exp.add_session(S(0), [Cand("G1", rank=1)])  # R1 and R2 equal stored
    history, effective = exp.regime_record(S(1))
    other = next(r for r in REGIME_ORDER if r != effective)
    exp.add_session(S(1), [], regime=(history, other))  # R1 differs from stored effective
    # Ambiguous SPY response (R2 UNKNOWN); plus backfill responses that C2 excludes.
    exp.add_session(S(2), [])
    exp.payload("SPY", S(2), close=lambda d: round(500.0 + IDX[d], 2), retrieved=at(S(2), 21))
    exp.payload("XLK", S(2), purpose="history-backfill", close=lambda d: 1.5 + IDX[d])
    exp.payload("XLK", S(2), start=DATES[IDX[S(2)] - 260], close=lambda d: 2.5 + IDX[d])
    # Two eligible responses with identical normalized values (unambiguous).
    exp.add_session(S(3), [])
    exp.payload("QQQ", S(3), extra={"request_id": "second"}, retrieved=at(S(3), 22, 30))
    # A sensor evaluation's ordered hashes resolve an otherwise ambiguous QQQ request.
    # Fixture consistency: QQQ's own ordinary evaluation exists (e5_evaluations, expected
    # member) with the same id and time as its sensor-evaluation row.
    exp.add_session(S(4), [], others=("ZZNONE", "QQQ"))
    qqq_evaluation = next(r for r in exp.rows["e5_evaluations.jsonl"]
                          if r["signal_session"] == S(4) and r["symbol"] == "QQQ")
    exp.payload("QQQ", S(4), close=lambda d: round(700.0 + IDX[d], 2), retrieved=at(S(4), 21))
    resolved = next(p for p in exp.rows["e4_sensor_payloads.jsonl"]
                    if p["symbol"] == "QQQ" and p["payload"]["request"]["end"] == S(4).isoformat())
    results = resolved["payload"]["response"]["results"]
    exp.rows["e5_sensor_evaluations.jsonl"].append({
        "signal_session": S(4), "symbol": "QQQ",
        "evaluation_id": qqq_evaluation["evaluation_id"],
        "created_at": qqq_evaluation["created_at"],
        "bar_content_hashes": [sha(r) for r in results],
    })
    # No eligible XLK evidence.
    exp.add_session(S(5), [], sensors=False)
    exp.payload("SPY", S(5))
    exp.payload("QQQ", S(5))
    # S(6): no evaluation. S(7): two evaluations disagree.
    exp.add_session(S(7), [], others=("D1", "D2"))
    exp.edits.append(lambda rows: _disagree(rows, S(7)))
    read = read_b(exp, tmp_path)
    assert read.stored[S(0)].status == "VALID"
    assert read.r1[S(0)] == read.stored[S(0)].effective
    assert read.r2[S(0)].history == read.stored[S(0)].history
    assert read.r2[S(0)].effective == read.stored[S(0)].effective
    assert read.r1[S(1)] == effective != read.stored[S(1)].effective
    assert read.r2[S(2)].history is None and "SPY: ambiguous" in read.r2[S(2)].unknown_reason
    xlk = read.attributions[S(2)]["XLK"]
    assert (xlk.matching, xlk.eligible, len(xlk.histories)) == (1, 1, 1)
    qqq3 = read.attributions[S(3)]["QQQ"]
    assert (qqq3.eligible, len(qqq3.histories)) == (2, 1) and read.r2[S(3)].history is not None
    qqq4 = read.attributions[S(4)]["QQQ"]
    assert (qqq4.eligible, len(qqq4.histories)) == (2, 1)
    assert qqq4.histories[0][-1].bar.close == Decimal(str(exp.sensor_close["QQQ"](S(4))))
    assert read.r2[S(4)].history == read.stored[S(4)].history
    assert read.r2[S(5)].unknown_reason == "XLK: no admissible payload"
    assert read.stored[S(6)].status == "NO EVALUATION"
    assert read.stored[S(7)].status == "DISAGREEMENT"
    summary = cd.summary_b(read)
    disagreements = summary["disagreements"]
    assert disagreements["within_session_stored"]["sessions"] == 1
    assert disagreements["r1_vs_stored_effective"]["sessions"] == 1
    assert disagreements["r2_vs_stored"]["sessions"] == 1  # S(1): stored effective altered
    assert disagreements["r2_vs_stored"]["effective_differs"] == 1
    assert disagreements["r2_vs_stored"]["comparable_sessions"] == 4  # S(0), S(1), S(3), S(4)
    assert summary["c2_counts"]["XLK"]["sessions_where_eligible_count_differs"] == 0
    rows = {r["signal_session"]: r for r in read.rows}
    assert rows[S(6)]["effective_regime"] == cd.UNKNOWN and rows[S(6)]["evaluations"] == 0
    assert rows[S(5)]["c2"]["XLK"]["eligible_by_cut"] == 0


REGIME_ORDER = ("GREEN", "YELLOW", "RED")


def _disagree(rows: dict[str, list[dict[str, Any]]], t: date) -> None:
    for name in ("e5_evaluations.jsonl", "b_e5_evaluations.jsonl"):
        for row in rows[name]:
            if row["signal_session"] == t and row["symbol"] == "D2":
                row["effective_regime"] = "RED" if row["effective_regime"] != "RED" else "GREEN"


# ==================================================== fixture 15: running high (P9)


def test_f15_running_high_bounds_missing_bar_and_pre_window_high() -> None:
    t = S(10)
    anchor_index = IDX[sc.RUNNING_HIGH_ANCHOR]
    base = default_sensor("QQQ")
    high_day, low_day = DATES[anchor_index + 3], t

    def version_b(d: date) -> float:
        return base(d) + (50.0 if d == high_day else -3.0 if d == low_day else 0.0)

    exp = Export()
    exp.payload("QQQ", t)
    exp.payload("QQQ", t, close=version_b, retrieved=at(t, 21))
    draw = cd.qqq_drawdown(_attribution(exp, t), t)
    a = {d: Decimal(str(base(d))) for d in DATES[anchor_index : IDX[t] + 1]}
    b = {d: Decimal(str(version_b(d))) for d in a}
    low = {d: min(a[d], b[d]) for d in a}
    up = {d: max(a[d], b[d]) for d in a}
    prior = [d for d in a if d < t]
    lower = low[t] / max(low[t], max(up[d] for d in prior)) - 1
    upper = up[t] / max(up[t], max(low[d] for d in prior)) - 1
    assert (draw.lower, draw.upper, draw.point) == (lower, upper, None)
    assert lower < upper

    missing = Export()
    missing.payload("QQQ", t, drop=DATES[IDX[t] - 5])
    unknown = cd.qqq_drawdown(_attribution(missing, t), t)
    assert unknown.lower is None and unknown.unknown_reason == "no admissible payload"

    spike = Export()
    pre_window = DATES[anchor_index - 5]
    spike.payload("QQQ", t, close=lambda d: 9999.0 if d == pre_window else base(d) - IDX[d] / 2)
    point = cd.qqq_drawdown(_attribution(spike, t), t)
    closes = {d: Decimal(str(base(d) - IDX[d] / 2)) for d in a}
    assert point.point == closes[t] / max(closes.values()) - 1
    assert point.point > Decimal("-0.5")  # the 9999 pre-window close never entered


# ============================================= fixture 16: snapshot, projection, scope


def _full(exp: Export) -> Export:
    exp.add_session(S(0), ranked({"F1": 0.09, "F2": 0.05, "F3": 0.02}))
    exp.add_session(S(1), [])
    return exp


def test_f16_full_snapshot_and_projection_run(tmp_path: Path) -> None:
    exp = _full(Export())
    directory = exp.write(tmp_path / "export")
    calendar_rows = (directory / "e3_calendar.jsonl").read_text().splitlines()
    assert json.loads(calendar_rows[-1])["session_date"] == sc.OUTCOME_CUTOFF.isoformat()
    for name in ("e1_candidates.jsonl", "e2_outcomes.jsonl", "e6_candidate_bars.jsonl",
                 "e6_forward_bars.jsonl", "e6_membership.jsonl"):
        (directory / name).unlink()  # the (b) runner never needs them
    opened: list[str] = []
    real = Path.read_bytes

    def spy_read(self: Path) -> bytes:
        opened.append(self.name)
        return real(self)

    original_open = Path.open

    def spy_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        opened.append(self.name)
        return original_open(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "read_bytes", spy_read)
        patch.setattr(Path, "open", spy_open)
        json_path, md_path = cd.run_read_b(directory, tmp_path / "out")
    assert not any(name.startswith(("e1_", "e2_", "e6_")) for name in opened)
    assert {name for name in opened if name.endswith(".jsonl")} == set(sc.READ_B_FILES)
    result = json.loads(json_path.read_text())
    assert result["summary"]["calendar_sessions_in_window"] == len(WINDOW)
    assert "F1" not in md_path.read_text()
    with pytest.raises(sc.ExportError, match="one read only"):
        cd.run_read_b(directory, tmp_path / "out")


def test_f16_read_a_requires_the_cutoff_session(tmp_path: Path) -> None:
    exp = _full(Export())
    exp.calendar = [d for d in DATES if d < sc.OUTCOME_CUTOFF]
    with pytest.raises(sc.ExportError, match="must include 2026-12-28"):
        read_a(exp, tmp_path)


@pytest.mark.parametrize("injection,message", [
    ("calendar_after_cutoff", "out-of-scope session after 2026-12-11"),
    ("evaluation_after_cutoff", "b_e5_evaluations.jsonl: out-of-scope signal session"),
    ("payload_after_cut", "payload retrieved after its cut"),
    ("payload_end_after_cutoff", "out-of-scope payload end session"),
    ("payload_bar_after_cutoff", "sensor observation after cutoff"),
    ("count_after_cutoff", "b_e4_sensor_request_counts.jsonl: out-of-scope signal session"),
    ("payload_without_evaluation", "out-of-scope payload end session"),
])
def test_f16_out_of_scope_projection_row_refused(
    tmp_path: Path, injection: str, message: str
) -> None:
    exp = _full(Export())
    later = DATES[IDX[sc.WINDOW_END] + 1]

    def inject(rows: dict[str, list[dict[str, Any]]]) -> None:
        payloads = rows["b_e4_sensor_payloads.jsonl"]
        if injection == "calendar_after_cutoff":
            rows["b_e3_calendar.jsonl"].append(
                {"session_date": later, "open_at": at(later, 13, 30), "close_at": at(later, 20)}
            )
        elif injection == "evaluation_after_cutoff":
            row = dict(rows["b_e5_evaluations.jsonl"][0], signal_session=later,
                       evaluation_id=uid("late"))
            rows["b_e5_evaluations.jsonl"].append(row)
        elif injection == "payload_after_cut":
            payloads.append(dict(payloads[0], payload_id=uid("late-payload"),
                                 retrieved_at=at(S(0), 23) + timedelta(seconds=1)))
        elif injection == "payload_end_after_cutoff":
            envelope = json.loads(json.dumps(payloads[0]["payload"]))
            envelope["request"]["end"] = later.isoformat()
            payloads.append(dict(payloads[0], payload_id=uid("end"), payload=envelope))
        elif injection == "payload_bar_after_cutoff":
            envelope = json.loads(json.dumps(payloads[0]["payload"]))
            envelope["response"]["results"].append(raw_bar(later, 300.0))
            payloads.append(dict(payloads[0], payload_id=uid("bar"), payload=envelope))
        elif injection == "count_after_cutoff":
            rows["b_e4_sensor_request_counts.jsonl"].append(
                dict(rows["b_e4_sensor_request_counts.jsonl"][0], signal_session=later)
            )
        else:
            envelope = json.loads(json.dumps(payloads[0]["payload"]))
            envelope["request"]["end"] = S(2).isoformat()
            payloads.append(dict(payloads[0], payload_id=uid("noeval"), payload=envelope))

    exp.edits.append(inject)
    directory = exp.write(tmp_path / "export")
    with pytest.raises(sc.ExportError, match=message):
        cd.run_read_b(directory, tmp_path / "out")
    assert not (tmp_path / "out").exists()


# ========================================================= fail closed (sections 4, 5)


def test_fail_closed_end_to_end_read_a_writes_aggregates_only(tmp_path: Path) -> None:
    exp = _full(Export())
    directory = exp.write(tmp_path / "export")
    json_path, md_path = cd.run_read_a(directory, tmp_path / "out")
    text = md_path.read_text() + json_path.read_text()
    assert all(symbol not in text for symbol in ("F1", "F2", "F3", "ZZNONE"))
    result = json.loads(json_path.read_text())
    assert list(result["tables"]) == [
        "T1_priority_group", "T2_admission_status", "T3_priority_group_by_admission_status",
        "T4_sector", "T5_paired_accepted_minus_capacity_skipped",
        "T6_paired_third0_minus_third2",
    ]
    assert md_path.read_text().index("## Coverage") < md_path.read_text().index("## T1")
    again = tmp_path / "out2"
    cd.run_read_a(directory, again)
    assert (again / "cp13_a_result.json").read_bytes() == json_path.read_bytes()


def _corrupt(tmp_path: Path, how: str) -> Path:
    directory = _full(Export()).write(tmp_path / "export")
    path = directory / "e1_candidates.jsonl"
    if how == "hash_mismatch":
        path.write_bytes(path.read_bytes().replace(b'"F', b'"G', 1))
        return directory
    lines = path.read_text().splitlines()
    first = json.loads(lines[0])
    if how == "missing_column":
        del first["selection_rank"]
    elif how == "unparseable_value":
        first["candidate_maximum_entry"] = "abc"
    elif how == "number_for_decimal":
        first["candidate_maximum_entry"] = 105.0
    lines[0] = json.dumps(first)
    data = ("\n".join(lines) + "\n").encode()
    path.write_bytes(data)
    manifest = json.loads((directory / sc.MANIFEST_NAME).read_text())
    manifest["files"][path.name]["sha256"] = hashlib.sha256(data).hexdigest()
    if how == "row_count":
        manifest["files"][path.name]["rows"] += 1
    (directory / sc.MANIFEST_NAME).write_text(json.dumps(manifest))
    return directory


@pytest.mark.parametrize("how,message", [
    ("missing_column", "missing columns"),
    ("unparseable_value", "unparseable decimal"),
    ("number_for_decimal", "expected a decimal string"),
    ("hash_mismatch", "SHA-256 does not match"),
    ("row_count", "row count"),
])
def test_fail_closed_stops_before_any_table(tmp_path: Path, how: str, message: str) -> None:
    directory = _corrupt(tmp_path, how)
    with pytest.raises(sc.ExportError, match=message):
        cd.run_read_a(directory, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_fail_closed_cli_exits_with_message(tmp_path: Path) -> None:
    directory = _corrupt(tmp_path, "missing_column")
    with pytest.raises(SystemExit, match="stopped before any table"):
        cd.main(["a", "--export", str(directory), "--out", str(tmp_path / "out")])


def test_fail_closed_unsorted_and_inconsistent_export(tmp_path: Path) -> None:
    exp = _full(Export())
    exp.edits.append(lambda rows: rows["e2_outcomes.jsonl"].append(
        dict(rows["e2_outcomes.jsonl"][0], outcome_id="x", evaluation_id=uid("stranger"))
    ))
    with pytest.raises(sc.ExportError, match="outside E1"):
        read_a(exp, tmp_path)
    spec = sc.FILES["e3_calendar.jsonl"]
    lines = [json.dumps(encode(r)).encode() for r in (
        {"session_date": S(1), "open_at": at(S(1), 13), "close_at": at(S(1), 20)},
        {"session_date": S(0), "open_at": at(S(0), 13), "close_at": at(S(0), 20)},
    )]
    with pytest.raises(sc.ExportError, match="not sorted"):
        sc.parse_rows(spec, lines)


def test_fail_closed_raw_bar_hash_round_trips_through_jsonl(tmp_path: Path) -> None:
    exp = Export()
    precise = [round(100 + i * 0.000123456789, 12) for i in range(21)]
    exp.add_session(S(0), [Cand("RT", closes=precise, volume=1e-05 + 7, rank=1)])
    directory = exp.write(tmp_path / "export")
    _, files = sc.load_export(directory, ("e6_candidate_bars.jsonl",))
    for row in files["e6_candidate_bars.jsonl"]:
        assert sha(row["raw_bar"]) == row["raw_content_hash"]


# ======================== GPT implementation review fixes (regressions, synthetic rows only)


def _e1(exp: Export, eid: str) -> dict[str, Any]:
    return next(r for r in exp.rows["e1_candidates.jsonl"] if r["evaluation_id"] == eid)


def test_b_incomplete_key_with_valid_components_still_compared(tmp_path: Path) -> None:
    exp = Export()
    incomplete = exp.add_session(S(0), [Cand("K1", rank=1)])
    invalid = exp.add_session(S(1), [Cand("K2", rank=1)])
    del _e1(exp, incomplete["K1"])["priority"]["symbol"]  # incomplete key
    _e1(exp, invalid["K2"])["priority"]["stop_distance_fraction"] = "abc"  # one invalid part
    read = read_a(exp, tmp_path)
    assert read.sessions[S(0)].reason == cd.R_KEY  # rank eligibility unchanged
    assert read.sessions[S(1)].reason == cd.R_KEY
    assert read.recompute[incomplete["K1"]] == dict.fromkeys(cd.COMPONENTS, cd.MATCH)
    assert read.recompute[invalid["K2"]] == {
        "excess_return_vs_qqq_20": cd.MATCH, "confirmation_count": cd.MATCH,
        "stop_distance_fraction": cd.NO_STORED_VALUE, "median_dollar_volume_20": cd.MATCH,
    }


def test_c_qqq_sign_uses_pairs_within_one_history() -> None:
    t = S(5)
    start = DATES[IDX[t] - 20]
    exp = Export()
    exp.payload("QQQ", t, close=lambda d: 101.0 if d == t else 100.0)
    exp.payload("QQQ", t, close=lambda d: 121.0 if d == t else 120.0, retrieved=at(t, 21))
    attribution = _attribution(exp, t)
    pairs = {(h[-21].bar.close, h[-1].bar.close) for h in attribution.histories}
    assert pairs == {(Decimal("100.0"), Decimal("101.0")), (Decimal("120.0"), Decimal("121.0"))}
    assert attribution.histories[0][-21].bar.session == start
    assert Decimal("101.0") / Decimal("120.0") - 1 < 0  # the cross pairing would be negative
    assert cd.qqq_return_sign(attribution) == cd.NONNEGATIVE
    assert cd.qqq_priority_bars(attribution) is None  # C1 still needs a unique pair


def test_d_late_matching_payload_projected_out_no_false_disagreement(tmp_path: Path) -> None:
    exp = _full(Export())
    exp.payload("QQQ", S(0), retrieved=at(S(0), 23) + timedelta(hours=1),
                extra={"request_id": "late"})
    rows = exp.finalize()
    count = next(r for r in rows["e4_sensor_request_counts.jsonl"]
                 if r["signal_session"] == S(0) and r["symbol"] == "QQQ")
    assert (count["matching_request_payloads"], count["eligible_by_cut"]) == (2, 1)
    read = read_b(exp, tmp_path)
    c2 = next(r for r in read.rows if r["signal_session"] == S(0))["c2"]["QQQ"]
    assert c2["projected_matching_request_payloads"] == 1 and c2["eligible_by_cut"] == 1
    assert c2["eligible_count_differs"] is False
    assert c2["matching_payloads_not_in_projection"] == 1
    summary = cd.summary_b(read)["c2_counts"]["QQQ"]
    assert summary["sessions_where_eligible_count_differs"] == 0
    assert summary["matching_payloads_not_in_projection"] == 1
    assert summary["sessions_with_matching_payloads_not_in_projection"] == 1
    a = read_a(exp, tmp_path / "a")
    assert a.coverage["qqq_c2_counts"]["sessions_where_matching_count_differs"] == 0
    assert a.coverage["qqq_c2_counts"]["sessions_where_eligible_count_differs"] == 0

    def genuine(rows: dict[str, list[dict[str, Any]]]) -> None:
        for row in rows["b_e4_sensor_request_counts.jsonl"]:
            if row["signal_session"] == S(0) and row["symbol"] == "QQQ":
                row["eligible_by_cut"] = 2

    exp.edits.append(genuine)
    differs = cd.summary_b(read_b(exp, tmp_path / "b2"))["c2_counts"]["QQQ"]
    assert differs["sessions_where_eligible_count_differs"] == 1


@pytest.mark.parametrize("name", [
    "e1_candidates.jsonl", "e5_evaluations.jsonl", "b_e5_evaluations.jsonl",
])
def test_f1_foreign_strategy_id_stops_the_run(tmp_path: Path, name: str) -> None:
    exp = _full(Export())

    def foreign(rows: dict[str, list[dict[str, Any]]]) -> None:
        rows[name][0]["strategy_id"] = "some_other_strategy"

    exp.edits.append(foreign)
    message = f"{name}: strategy_id is not {STRATEGY_ID}"
    with pytest.raises(sc.ExportError, match=message):
        (read_b if name.startswith("b_") else read_a)(exp, tmp_path)


def test_f2_sensor_hash_mismatch_not_admitted_counted_and_unknown(tmp_path: Path) -> None:
    exp = Export()
    ids = exp.add_session(S(0), [Cand("H1", rank=1)])
    qqq = next(p for p in exp.rows["e4_sensor_payloads.jsonl"] if p["symbol"] == "QQQ")
    qqq["content_hash"] = sha("tampered")  # the retained envelope no longer matches its hash
    read = read_a(exp, tmp_path / "a")
    assert read.signs[S(0)] == cd.UNKNOWN
    counts = read.coverage["qqq_c2_counts"]
    assert counts["integrity_failures"] == 1 and counts["integrity_failures_by_session"] == {
        S(0): 1
    }
    assert counts["eligible_by_cut"] == 1 and counts["normalized"] == 0
    assert read.recompute[ids["H1"]]["excess_return_vs_qqq_20"] == cd.INPUT_UNKNOWN
    b = read_b(exp, tmp_path / "b")
    assert b.r2[S(0)].history is None and b.r2[S(0)].unknown_reason == (
        "QQQ: no admissible payload"
    )
    assert b.drawdowns[S(0)].lower is None
    row = next(r for r in b.rows if r["signal_session"] == S(0))
    assert row["c2"]["QQQ"]["integrity_failures"] == 1
    assert row["c2"]["SPY"]["integrity_failures"] == 0
    summary = cd.summary_b(b)
    assert summary["c2_counts"]["QQQ"]["integrity_failures"] == 1
    assert summary["c2_integrity_failures_total"] == 1


def test_f2_writer_hash_mirror_parity_with_production(tmp_path: Path) -> None:
    pytest.importorskip("sqlalchemy")
    from swing_trading_assistant.persistence.champion import _hash_json, _json_safe

    values: list[Any] = [
        {"request": {"symbol": "QQQ", "start": "2025-09-02", "end": "2026-09-10",
                     "adjusted": True},
         "response": {"status": "OK", "results": [{"t": 1, "c": 1.25, "v": 1e-05}],
                      "note": "café"}},
        {"d": Decimal("1.50"), "t": datetime(2026, 9, 10, 9, 30, tzinfo=NY),
         "s": date(2026, 9, 10), "tuple": (1, 2.5, None), 7: [True, {"n": -0.0}]},
    ]
    for value in values:
        assert cd._writer_json_safe(value) == _json_safe(value)
        assert cd.writer_content_hash(value) == _hash_json(value)
    # The loader's parsed envelope reproduces the writer's hash after the JSONL round trip.
    exp = _full(Export())
    _, files = sc.load_export(exp.write(tmp_path / "export"), ("e4_sensor_payloads.jsonl",))
    assert all(
        cd.writer_content_hash(r["payload"]) == r["content_hash"]
        for r in files["e4_sensor_payloads.jsonl"]
    )


def test_f2_jsonb_exponent_float_edge_is_an_integrity_failure() -> None:
    written = {"request": {"symbol": "QQQ"}, "response": {"v": 1e16}}
    stored_hash = cd.writer_content_hash(written)  # what the writer stored
    as_read = json.loads('{"request": {"symbol": "QQQ"}, "response": {"v": 10000000000000000}}')
    assert cd.writer_content_hash(as_read) != stored_hash  # counted, never repaired


def test_e_missing_t20_original_keeps_dollar_volume_comparison(tmp_path: Path) -> None:
    exp = Export()
    ids = exp.add_session(S(0), [Cand("E1", rank=1), Cand("E2", growth=0.01, rank=2)])
    first = DATES[IDX[S(0)] - 20]
    middle = DATES[IDX[S(0)] - 7]

    def drop(rows: dict[str, list[dict[str, Any]]]) -> None:
        for row in rows["e6_candidate_bars.jsonl"]:
            if (row["evaluation_id"], row["session_date"]) in (
                (ids["E1"], first), (ids["E2"], middle)
            ):
                row["raw_bar"] = None
                row["payload_retrieved_at"] = None

    exp.edits.append(drop)
    read = read_a(exp, tmp_path)
    assert read.recompute[ids["E1"]] == {
        "excess_return_vs_qqq_20": cd.INPUT_UNKNOWN, "confirmation_count": cd.MATCH,
        "stop_distance_fraction": cd.MATCH, "median_dollar_volume_20": cd.MATCH,
    }
    assert read.recompute[ids["E2"]] == {
        "excess_return_vs_qqq_20": cd.MATCH, "confirmation_count": cd.MATCH,
        "stop_distance_fraction": cd.MATCH, "median_dollar_volume_20": cd.INPUT_UNKNOWN,
    }
    assert read.coverage["priority_input_unknown_reasons"] == {
        "candidate bars: raw bar object not retained by the cut": 2
    }


def test_f3_t4_includes_unverified_sessions_t1_t3_t6_do_not(tmp_path: Path) -> None:
    exp = Export()
    exp.add_session(S(0), ranked({"V1": 0.09, "V2": 0.06, "V3": 0.03}))
    exp.add_session(S(1), [
        Cand("N1", growth=0.09, rank=3), Cand("N2", growth=0.06, rank=2),
        Cand("N3", growth=0.03, rank=1),
    ])
    read = read_a(exp, tmp_path)
    assert not read.sessions[S(1)].verified
    tables = cd.tables_a(read)

    def candidates(name: str) -> int:
        return sum(c["candidates"] for c in tables[name] if c["horizon"] == 1)

    assert candidates("T4_sector") == 6  # stored attributes, no rank: all observations
    assert candidates("T1_priority_group") == 3
    assert candidates("T3_priority_group_by_admission_status") == 3
    t6 = [c for c in tables["T6_paired_third0_minus_third2"] if c["horizon"] == 1]
    assert sum(c["first_side_observations"]["total"] + c["second_side_observations"]["total"]
               for c in t6) == 2  # V1 and V3 only
    assert read.coverage["order_by_period"]["legacy"]["verified"] == 1
    assert read.coverage["order_by_period"]["legacy"]["not_verified_by_first_reason"] == {
        cd.R_RANK: 1
    }
    assert read.coverage["order_by_period"]["wide"]["sessions_with_evaluations"] == 0


def test_f4_capacity_skipped_overlap_and_unknown_membership(tmp_path: Path) -> None:
    exp = Export()
    skipped = dict(status="CAPACITY_SKIPPED", reason_codes=["CAP"])
    ids = exp.add_session(S(0), [
        Cand("A1", growth=0.09, rank=1),
        Cand("K1", growth=0.08, **skipped), Cand("K2", growth=0.07, **skipped),
        Cand("K3", growth=0.06, **skipped), Cand("K4", growth=0.05, **skipped),
    ])
    forward_session = {k: DATES[IDX[S(0)] + k] for k in range(1, 11)}

    def evidence(rows: dict[str, list[dict[str, Any]]]) -> None:
        for row in rows["e6_forward_bars.jsonl"]:
            if (row["evaluation_id"], row["forward_index"]) in (
                (ids["K1"], 2), (ids["K4"], 7), (ids["A1"], 1)
            ):
                row["valid_complete_bar"] = False
        for row in rows["e6_membership.jsonl"]:
            key = (row["evaluation_id"], row["session_date"])
            if key in ((ids["K1"], forward_session[2]), (ids["K3"], forward_session[4])):
                row["is_member"] = False
            if key == (ids["K2"], forward_session[1]):
                row["is_member"] = None  # present record, unresolved evidence

    exp.edits.append(evidence)
    read = read_a(exp, tmp_path)
    by_horizon = read.coverage["capacity_skipped_forward_evidence_by_horizon"]

    def counts(h: int) -> tuple[int, ...]:
        c = by_horizon[str(h)]["PRESENT"]
        return (c["observations"], c[cd.MISSING_BAR], c[cd.DEPARTURE], c[cd.BOTH],
                c[cd.UNRESOLVED_MEMBERSHIP])

    assert counts(1) == (4, 0, 0, 0, 1)
    assert counts(3) == (4, 1, 1, 1, 1)
    assert counts(5) == (4, 1, 2, 1, 1)
    assert counts(10) == (4, 2, 2, 1, 1)
    mature = read.coverage["forward_evidence_by_horizon"]["1"]["PRESENT"]
    assert mature[cd.MISSING_BAR] == 1  # A1 is in the all-status evidence, not the skipped one


@pytest.mark.parametrize("damage,message", [
    ("drop_forward", "e6_forward_bars.jsonl: forward records do not match"),
    ("redate_forward", "e6_forward_bars.jsonl: forward records do not match"),
    ("drop_membership", "e6_membership.jsonl: membership records do not match"),
])
def test_f4_missing_or_mismatched_forward_record_stops(
    tmp_path: Path, damage: str, message: str
) -> None:
    exp = _full(Export())

    def edit(rows: dict[str, list[dict[str, Any]]]) -> None:
        if damage == "drop_forward":
            rows["e6_forward_bars.jsonl"].pop(3)
        elif damage == "redate_forward":
            row = rows["e6_forward_bars.jsonl"][3]
            row["session_date"] = DATES[IDX[row["session_date"]] + 1]
        else:
            rows["e6_membership.jsonl"].pop(3)

    exp.edits.append(edit)
    with pytest.raises(sc.ExportError, match=message):
        read_a(exp, tmp_path)


def test_f5_paired_side_counts_and_one_sided_split() -> None:
    a, b, c = WINDOW[:3]
    observations = [
        observation(a, "0.02"),
        observation(a, None, state=cd.UNAVAILABLE, status="CAPACITY_SKIPPED"),
        observation(b, "0.01", status="CAPACITY_SKIPPED"),
        observation(b, None, state=cd.UNAVAILABLE),
        observation(b, None, state=cd.UNAVAILABLE, status="CAPACITY_SKIPPED"),
        observation(c, "0.03"),
        observation(c, "0.01", status="CAPACITY_SKIPPED"),
    ]
    cell = cd.paired_statistics(
        observations, lambda o: o.status == "ACCEPTED", lambda o: o.status == "CAPACITY_SKIPPED"
    )
    assert cell["paired_sessions"] == 1 and cell["one_sided_sessions"] == 2
    assert cell["one_sided_sessions_second_side_missing"] == 1  # session a
    assert cell["one_sided_sessions_first_side_missing"] == 1  # session b
    first, second = cell["first_side_observations"], cell["second_side_observations"]
    assert (first["total"], first[cd.PRESENT], first[cd.UNAVAILABLE]) == (3, 2, 1)
    assert (second["total"], second[cd.PRESENT], second[cd.UNAVAILABLE]) == (4, 2, 2)
