"""docs/27 stop-distance learning study: analysis code on synthetic exports only.

Test names carry the docs/27 section 3.3 fixture number where one applies
(``test_fixture01_*`` .. ``test_fixture09_*``), or GPT's implementation review round 1 finding
(``test_b1_*`` .. ``test_b4_*``, ``docs/reviews/2026-12-15-docs27-analysis-build.md`` section 6);
the rest name the rule they pin. Every row is built here: synthetic symbols, synthetic prices,
no database, no network, no real export.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest

from scripts import docs27_analysis as da
from scripts import docs27_schema as ds
from swing_trading_assistant.strategy.evidence_stats import (
    circular_block_plan,
    nearest_rank_quantile,
    resample_indices,
)

# ================================================================================ fixtures


def _weekdays(start: date, count: int) -> list[date]:
    out: list[date] = []
    day = start
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


DATES = _weekdays(date(2027, 1, 4), 126 + 14)
WINDOW = DATES[:126]
MATURITY = DATES[125 + 10]
IDENTITY = ("champion-v1", "research-conditional-hold-v1", "p" * 16, "c" * 16)
POLICY = "synthetic-wide-policy-v1"
TIER_POLICY = "paper-origin-tier-v1"
DECISION_HASH = "d" * 64
BASIS = "split-adjusted-dividend-unadjusted"
EXCLUDED = ("QQQ", "SPY")
EXCLUSION = {
    "policy_version": "benchmark-sensor-exclusion-v1",
    "reason_code": "BENCHMARK_OR_SENSOR_SYMBOL_EXCLUDED",
    "effective_signal_session": "2026-10-05",
}
CRITERION = "synthetic-cut-complete-after-maturation-upkeep-v1"
SIGNAL_REVISION = "rev-a"
MATERIALISATION_REVISION = "rev-b"
QUERY_BLOB = "1" * 40
COMPLETENESS_BLOB = "b" * 40


def uid(*parts: object) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "docs27-test:" + ":".join(map(str, parts))))


def ts(day: date, hour: int = 21) -> str:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC).isoformat()


def after(day: date, steps: int) -> date:
    return DATES[DATES.index(day) + steps]


def bar_hash(symbol: str, day: date) -> str:
    return hashlib.sha256(f"bar:{symbol}:{day.isoformat()}".encode()).hexdigest()


def bar_hashes(symbol: str, day: date, steps: int) -> list[str]:
    return [bar_hash(symbol, after(day, k)) for k in range(steps + 1)]


def pins(**over: str) -> dict[str, str]:
    actual = {name: da.git_blob_id(path) for name, path in da.implementation_files().items()}
    data = {**actual, "completeness_module": COMPLETENESS_BLOB, "export_query": QUERY_BLOB}
    data.update(over)
    return data


@dataclass
class C:
    """One setup-qualified candidate. ``outcomes`` per horizon:

    a decimal string (MATURED state plus an outcome row on the exact session), None (no rows),
    ("UNAVAILABLE", reason) (state row only), or ("THROUGH", steps, value) (MATURED plus an
    outcome row observed through ``steps`` sessions after the signal).
    """

    symbol: str
    stop: str
    trigger: str = "100"
    status: str = "ACCEPTED"
    outcomes: dict[int, Any] = field(default_factory=dict)
    reason_codes: list[str] = field(default_factory=list)
    selection_rank: int | None = 1
    priority_stop_distance: str | None = None
    identity: tuple[str, str, str, str] = IDENTITY
    atr14: str = "2"
    signal_close: str | None = "100"
    pullback_low: str = "97"
    excess: str = "0.01"
    sector: str | None = "Technology"
    tier: str = "dynamic"
    plan_state: str = "NOT_PUBLISHED"
    realized_r: str | None = None


def six(g0: str = "0.03", g1: str = "0.00", g2: str = "0.01") -> list[C]:
    """Six candidates, distances 1% .. 6%: A, B narrowest (group 0), E, F widest (group 2)."""
    values = [g0, g0, g1, g1, g2, g2]
    return [
        C(symbol, stop=str(100 - k - 1), outcomes={h: values[k] for h in (1, 3, 5, 10)})
        for k, symbol in enumerate("ABCDEF")
    ]


@dataclass
class S:
    candidates: list[C] = field(default_factory=six)
    rejected: list[str] = field(default_factory=lambda: ["REJ"])
    overrides: dict[str, Any] = field(default_factory=dict)
    extra_evaluations: list[dict[str, Any]] = field(default_factory=list)


def registration(**over: Any) -> dict[str, Any]:
    data = {
        "registration_version": "docs27-registration-v3",
        "registration_commit": "e" * 40,
        "strategy_id": IDENTITY[0],
        "strategy_version": IDENTITY[1],
        "parameter_hash": IDENTITY[2],
        "code_hash": IDENTITY[3],
        "universe_policy_version": POLICY,
        "origin_tier_policy_version": TIER_POLICY,
        "candidate_exclusion": {**EXCLUSION, "excluded_symbols": list(EXCLUDED)},
        "adjustment_basis": BASIS,
        "window_first_signal_session": WINDOW[0].isoformat(),
        "terminal_data_cut": {"cut_id": "terminal", "cut_session": MATURITY.isoformat()},
        "cut_completion_criterion": CRITERION,
        "equivalent_revisions": {
            "signal": {SIGNAL_REVISION: "docs/reviews/synthetic-assessment-signal-a"},
            "materialisation": {
                MATERIALISATION_REVISION: "docs/reviews/synthetic-assessment-materialisation-b"
            },
        },
        "implementation_pins": pins(),
    }
    data.update(over)
    return data


class Export:
    def __init__(self) -> None:
        self.sessions: dict[date, S] = {day: S() for day in WINDOW}
        self.cut = MATURITY
        self.cut_id = "terminal"
        self.terminal = True
        self.registration = registration()
        self.qqq: dict[date, str | None] = {d: str(300 + i) for i, d in enumerate(DATES)}
        self.snapshot: str | None = None  # default: 23:00 UTC on the cut session
        self.completion: Any = "default"  # default: maturation completed 22:00 UTC on the cut
        self.calendar_sessions: int | None = None  # an interim prefix of DATES
        self.query_blob = QUERY_BLOB
        self.omit: set[str] = set()  # files neither written nor listed in the manifest

    # ------------------------------------------------------------------ rows
    def _evaluation(self, day: date, c: C | None, symbol: str, status: str) -> dict[str, Any]:
        identity = c.identity if c else IDENTITY
        priority = None
        if c is not None:
            priority = {
                "excess_return_vs_qqq_20": c.excess,
                "confirmation_count": 2,
                "stop_distance_fraction": c.priority_stop_distance or "0.5",
                "median_dollar_volume_20": "1000000",
                "symbol": symbol,
            }
        excluded = symbol in EXCLUDED
        return {
            "evaluation_id": uid(day, symbol, *identity),
            "signal_session": day.isoformat(),
            "instrument_id": uid("instrument", symbol),
            "symbol": symbol,
            "created_at": ts(day),
            "strategy_id": identity[0],
            "strategy_version": identity[1],
            "parameter_hash": identity[2],
            "code_hash": identity[3],
            "status": status,
            "candidate_present": c is not None,
            "entry_trigger": c.trigger if c else None,
            "initial_stop": c.stop if c else None,
            "maximum_entry": "101" if c else None,
            "pullback_low": c.pullback_low if c else None,
            "atr14": c.atr14 if c else None,
            "signal_close": c.signal_close if c else "50",
            "signal_bar_hash": bar_hash(symbol, day),
            "priority": priority,
            "universe_version": f"{POLICY}:{DECISION_HASH[:12]}",
            "universe_bucket": c.tier if c else "core",
            "universe_origin": {
                "tier": c.tier if c else "core",
                "tier_policy_version": TIER_POLICY,
                "universe_policy_version": POLICY,
                "universe_decision_hash": DECISION_HASH,
            },
            "sector": None if c is None or c.sector is None else {"canonical_sector": c.sector},
            "candidate_exclusion": EXCLUSION if excluded else None,
            "selected": (c.status == "ACCEPTED") if c else None,
            "selection_rank": c.selection_rank if c else None,
            "reason_codes": c.reason_codes if c else None,
            "rejection_reasons": [] if c else ["NO_SETUP"],
        }

    def calendar_dates(self) -> list[date]:
        return DATES if self.calendar_sessions is None else DATES[: self.calendar_sessions]

    def rows(self) -> dict[str, list[dict[str, Any]]]:
        files: dict[str, list[dict[str, Any]]] = {name: [] for name in ds.FILES}
        for day in self.calendar_dates():
            position = WINDOW.index(day) + 1 if day in WINDOW else None
            files["calendar.jsonl"].append(
                {"session_date": day.isoformat(), "position": position, "close_at": ts(day)}
            )
            files["qqq_closes.jsonl"].append(
                {
                    "session_date": day.isoformat(),
                    "close": self.qqq.get(day),
                    "raw_content_hash": None,
                    "first_stored_at": None,
                }
            )
        for position, day in enumerate(WINDOW, start=1):
            if day > self.cut:
                continue
            spec = self.sessions[day]
            symbols = sorted(
                {c.symbol for c in spec.candidates}
                | set(spec.rejected)
                | {e["symbol"] for e in spec.extra_evaluations}
            )
            session = {
                "signal_session": day.isoformat(),
                "position": position,
                "operating_state": "ACTIVE",
                "activation_event_id": "act-1",
                "activation_reason_codes": [],
                "cut_mode": "PUBLICATION",
                "deployed_revision_at_signal": SIGNAL_REVISION,
                "cut_provenance_demonstrated": True,
                "release_source": "paper_universe_releases",
                "release_policy_version": POLICY,
                "release_decision_hash": DECISION_HASH,
                "release_dual_source_conflict": False,
                "release_decision_hash_verified": True,
                "release_membership_verified": True,
                "research_population_complete": True,
                "required_member_count": len(symbols),
                "quarantined_member_count": 0,
                "study_session_complete": True,
                "completeness_failures": [],
                "completeness_module_blob": COMPLETENESS_BLOB,
            }
            session.update(spec.overrides)
            files["sessions.jsonl"].append(session)
            for symbol in symbols:
                files["members.jsonl"].append(
                    {
                        "signal_session": day.isoformat(),
                        "symbol": symbol,
                        "bucket": "dynamic",
                        "tier": "dynamic",
                    }
                )
            for symbol in spec.rejected:
                files["evaluations.jsonl"].append(self._evaluation(day, None, symbol, "REJECTED"))
            files["evaluations.jsonl"].extend(spec.extra_evaluations)
            for c in spec.candidates:
                row = self._evaluation(day, c, c.symbol, c.status)
                files["evaluations.jsonl"].append(row)
                eid = row["evaluation_id"]
                files["plans.jsonl"].append(
                    {
                        "evaluation_id": eid,
                        "plan_state": c.plan_state,
                        "plan_id": None if c.plan_state == "NOT_PUBLISHED" else uid("plan", eid),
                        "realized_r": c.realized_r,
                    }
                )
                for horizon, spec_value in c.outcomes.items():
                    self._outcome(files, eid, c.symbol, day, horizon, spec_value)
        return files

    def _outcome(
        self,
        files: dict[str, list[dict[str, Any]]],
        eid: str,
        symbol: str,
        day: date,
        horizon: int,
        value: Any,
    ) -> None:
        if value is None or after(day, horizon) > self.cut:
            return
        horizon_day = after(day, horizon)
        state = {
            "evaluation_id": eid,
            "horizon_sessions": horizon,
            "state": "MATURED",
            "reason": None,
            "adjustment_basis": BASIS,
            "split_lookup_id": uid("split-lookup", symbol),
            "split_lookup_verified": True,
            "split_coverage_scope": None,
            "split_coverage_from": day.isoformat(),
            "split_coverage_through": horizon_day.isoformat(),
            "bars_first_stored_from": day.isoformat(),
            "bars_first_stored_through": horizon_day.isoformat(),
            "required_coverage_through": horizon_day.isoformat(),
            "adjustment_vintage_verified": True,
            "source_bar_hashes": bar_hashes(symbol, day, horizon),
            "signal_bar_lineage_hashes": [bar_hash(symbol, day)],
            "close_revision_count": 0,
            "evidence_cutoff": ts(horizon_day, 22),
            "deployed_revision_at_materialisation": MATERIALISATION_REVISION,
            "recorded_at": ts(horizon_day, 22),
        }
        steps = horizon
        if isinstance(value, tuple) and value[0] == "UNAVAILABLE":
            files["outcome_states.jsonl"].append(
                {**state, "state": "UNAVAILABLE", "reason": value[1]}
            )
            return
        if isinstance(value, tuple) and value[0] == "THROUGH":
            _, steps, value = value
        files["outcome_states.jsonl"].append(state)
        meta = {
            "outcome_id": uid("outcome", eid, horizon),
            "evaluation_id": eid,
            "horizon_sessions": horizon,
            "basis": "SIGNAL_CLOSE_MARK_TO_MARKET",
            "signal_session": day.isoformat(),
            "observed_through_session": after(day, steps).isoformat(),
            "created_at": ts(after(day, steps), 22),
            "source_bar_hashes": bar_hashes(symbol, day, steps),
        }
        files["outcome_meta.jsonl"].append(meta)
        files["outcomes.jsonl"].append(
            {
                **meta,
                "signal_close": "100",
                "horizon_close": str(Decimal(100) * (1 + Decimal(value))),
                "close_return": value,
            }
        )

    # ------------------------------------------------------------------ files
    def manifest_extras(self) -> dict[str, Any]:
        completion = self.completion
        if completion == "default":
            completion = {"criterion": CRITERION, "maturation_completed_utc": ts(self.cut, 22)}
        return {
            "snapshot_utc": self.snapshot or ts(self.cut, 23),
            "export_query_blob": self.query_blob,
            "completion": completion,
        }

    def write(self, directory: Path, *, mutate: Any = None) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        files = self.rows()
        if mutate is not None:
            mutate(files)
        manifest_files = {}
        for name, rows in files.items():
            if name in self.omit:
                continue
            spec = ds.FILES[name]
            rows = sorted(rows, key=lambda r: tuple(r[c] for c in spec.sort_key))
            data = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows).encode()
            (directory / name).write_bytes(data)
            manifest_files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "rows": len(rows)}
        extras = self.manifest_extras()
        manifest = {
            "schema_version": ds.SCHEMA_VERSION,
            "snapshot_utc": extras["snapshot_utc"],
            "planned_extraction_utc": None,
            "query_commit": "f" * 40,
            "export_query_blob": extras["export_query_blob"],
            "data_cut": {
                "cut_id": self.cut_id,
                "cut_session": self.cut.isoformat(),
                "terminal": self.terminal,
                "completion": extras["completion"],
            },
            "files": manifest_files,
        }
        (directory / ds.MANIFEST_NAME).write_text(json.dumps(manifest))
        (directory / "registration.json").write_text(json.dumps(self.registration))
        return directory

    def load(
        self, tmp: Path, *, mutate: Any = None
    ) -> tuple[da.Calendar, dict[str, Any], da.Registration]:
        directory = self.write(tmp / "export", mutate=mutate)
        manifest, files = ds.load_export(directory, ds.ALL_FILES)
        reg = da.load_registration(directory / "registration.json")
        calendar = da.validate_export(manifest, files, reg, full=False)
        return calendar, files, reg

    def sessions_result(
        self, tmp: Path, *, with_values: bool = True, mutate: Any = None
    ) -> list[da.SessionResult]:
        calendar, files, reg = self.load(tmp, mutate=mutate)
        return da.build_sessions(calendar, files, reg, with_values=with_values)


def run_full(export: Export, tmp: Path, *, mutate: Any = None) -> dict[str, Any]:
    directory = export.write(tmp / "export", mutate=mutate)
    json_path, _ = da.run(
        directory, directory / "registration.json", tmp / "out", coverage_only=False
    )
    return cast(dict[str, Any], json.loads(json_path.read_text()))


def run_coverage(directory: Path, out: Path) -> dict[str, Any]:
    json_path, _ = da.run(directory, directory / "registration.json", out, coverage_only=True)
    return cast(dict[str, Any], json.loads(json_path.read_text()))


def first(results: list[da.SessionResult]) -> da.SessionResult:
    return results[0]


def forty() -> Export:
    """Forty usable sessions (positions 1..40), constant difference 0.02: a LEARNING SIGNAL."""
    export = Export()
    for k, day in enumerate(WINDOW):
        export.sessions[day] = S(candidates=six() if k < 40 else six()[:5])
    return export


def mutate_state(day: date, symbol: str, horizon: int, **changes: Any) -> Any:
    eid = uid(day, symbol, *IDENTITY)

    def mutate(files: dict[str, list[dict[str, Any]]]) -> None:
        rows = [
            r
            for r in files["outcome_states.jsonl"]
            if r["evaluation_id"] == eid and r["horizon_sessions"] == horizon
        ]
        assert len(rows) == 1
        rows[0].update(changes)

    return mutate


def observation(results: list[da.SessionResult], position: int, symbol: str) -> da.Observation:
    s = results[position - 1]
    return next(c for c in s.candidates if c.symbol == symbol).observations[10]


# ============================================================ docs/27 section 3.3 fixtures


def test_fixture01_accepted_and_capacity_skipped_keep_prices_and_outcomes(tmp_path: Path) -> None:
    export = Export()
    cands = six()
    cands[0].status = "ACCEPTED"
    cands[5].status = "CAPACITY_SKIPPED"
    cands[5].selection_rank = 7
    export.sessions[WINDOW[0]] = S(candidates=cands)
    s = first(export.sessions_result(tmp_path))
    assert s.usable and s.candidate_count == 6
    by_symbol = {c.symbol: c for c in s.candidates}
    assert by_symbol["A"].row["status"] == "ACCEPTED"
    assert by_symbol["F"].row["status"] == "CAPACITY_SKIPPED"
    assert by_symbol["F"].distance == Fraction(6, 100)
    assert by_symbol["F"].row["initial_stop"] == Decimal("94")
    for symbol in "AF":
        assert by_symbol[symbol].observations[10].state == da.PRESENT
    assert by_symbol["F"].observations[10].value == Fraction("0.01")
    assert s.difference == Fraction("0.03") - Fraction("0.01")


def test_fixture02_holdings_blocked_and_same_symbol_held_stay_in_population(
    tmp_path: Path,
) -> None:
    export = Export()
    cands = six()
    cands[1].status = "CAPACITY_SKIPPED"
    cands[1].reason_codes = ["PORTFOLIO_HOLDINGS_POLICY_BLOCKED", "SECTOR_LIMIT"]
    cands[1].selection_rank = None
    cands[4].status = "CAPACITY_SKIPPED"
    cands[4].reason_codes = ["SAME_SYMBOL_ACTIVE_PLAN"]
    cands[4].selection_rank = None
    export.sessions[WINDOW[0]] = S(candidates=cands)
    s = first(export.sessions_result(tmp_path))
    assert s.usable and s.candidate_count == 6
    groups = {c.symbol: c.group for c in s.candidates}
    assert groups == {"A": 0, "B": 0, "C": 1, "D": 1, "E": 2, "F": 2}
    assert {c.symbol: c.row["reason_codes"] for c in s.candidates}["B"] == (
        "PORTFOLIO_HOLDINGS_POLICY_BLOCKED",
        "SECTOR_LIMIT",
    )


def test_entry_authority_disabled_candidates_are_in_the_population(tmp_path: Path) -> None:
    export = Export()
    cands = six()
    for c in cands:
        c.status = "ENTRY_AUTHORITY_DISABLED"
        c.selection_rank = None
    export.sessions[WINDOW[0]] = S(
        candidates=cands,
        overrides={"operating_state": "TIMED_PAUSE", "cut_mode": "EVALUATION_ONLY"},
    )
    s = first(export.sessions_result(tmp_path))
    assert s.usable and s.candidate_count == 6 and s.operating_state == "TIMED_PAUSE"


@pytest.mark.parametrize(
    ("outcome", "state", "reason"),
    [
        (("UNAVAILABLE", "MISSING_HORIZON_BAR"), da.UNAVAILABLE, "MISSING_HORIZON_BAR"),
        (("THROUGH", 11, "0.05"), da.INVALID, "WRONG_MATURITY_SESSION"),
        (None, da.NO_STATE, "UNKNOWN"),
    ],
)
def test_fixture06_tenth_session_missing_eleventh_never_substitutes(
    tmp_path: Path, outcome: Any, state: str, reason: str
) -> None:
    export = Export()
    cands = six()
    cands[0].outcomes[10] = outcome  # narrowest group
    export.sessions[WINDOW[0]] = S(candidates=cands)
    s = first(export.sessions_result(tmp_path))
    a = next(c for c in s.candidates if c.symbol == "A")
    assert a.observations[10] == da.Observation(state, reason)
    assert not s.usable and s.primary_reason == da.R_OUTCOME and s.difference is None


def test_fixture07_widest_member_without_outcome_unavailable_without_regrouping(
    tmp_path: Path,
) -> None:
    export = Export()
    cands = six()
    cands[5].outcomes = {}  # F, widest group, no outcome at any horizon
    export.sessions[WINDOW[0]] = S(candidates=cands)
    s = first(export.sessions_result(tmp_path))
    assert not s.usable and s.reasons == [da.R_OUTCOME]
    # groups are those of the complete six-candidate population, never re-formed on five
    assert {c.symbol: c.group for c in s.candidates} == {
        "A": 0,
        "B": 0,
        "C": 1,
        "D": 1,
        "E": 2,
        "F": 2,
    }
    assert len(s.candidates) == 6


def test_fixture08_missing_middle_outcome_leaves_pair_unchanged(tmp_path: Path) -> None:
    complete = first(Export().sessions_result(tmp_path / "a"))
    export = Export()
    cands = six()
    cands[2].outcomes = {}
    cands[3].outcomes[10] = ("UNAVAILABLE", "SPLIT_IN_WINDOW")
    export.sessions[WINDOW[0]] = S(candidates=cands)
    s = first(export.sessions_result(tmp_path / "b"))
    assert s.usable and complete.usable
    assert s.difference == complete.difference == Fraction("0.02")
    row = da.coverage([s])["sessions"][0]
    assert row["middle_group_missing_outcomes"] == 2


def test_fixture09_incomplete_release_excluded(tmp_path: Path) -> None:
    export = Export()
    export.sessions[WINDOW[0]] = S(
        overrides={
            "research_population_complete": False,
            "study_session_complete": False,
            "completeness_failures": ["RESEARCH_POPULATION_INCOMPLETE"],
        }
    )
    s = first(export.sessions_result(tmp_path))
    assert not s.usable and not s.grouped
    assert s.primary_reason == da.R_RESEARCH
    assert s.reasons == [da.R_RESEARCH, da.R_MODULE]


@pytest.mark.parametrize("position", [0, 1, 2, 3])
def test_fixture09_changed_identity_field_excluded(tmp_path: Path, position: int) -> None:
    export = Export()
    cands = six()
    changed = list(IDENTITY)
    changed[position] = changed[position] + "-changed"
    cands[2].identity = tuple(changed)  # type: ignore[assignment]
    export.sessions[WINDOW[0]] = S(candidates=cands)
    s = first(export.sessions_result(tmp_path))
    assert not s.usable and s.primary_reason == da.R_IDENTITY
    assert s.identity_mismatches == 1
    assert da.R_MISSING_EVALUATION in s.reasons  # the member has no registered evaluation


# =============================================================================== grouping


@pytest.mark.parametrize(
    ("n", "groups"),
    [
        (6, [0, 0, 1, 1, 2, 2]),
        (7, [0, 0, 0, 1, 1, 2, 2]),
        (8, [0, 0, 0, 1, 1, 1, 2, 2]),
        (10, [0, 0, 0, 0, 1, 1, 1, 2, 2, 2]),
    ],
)
def test_group_formula(n: int, groups: list[int]) -> None:
    assert [da.group_of(r, n) for r in range(1, n + 1)] == groups


def test_ties_by_ticker_and_distance_from_entry_trigger_not_priority(tmp_path: Path) -> None:
    export = Export()
    cands = [
        C("ZED", stop="98", trigger="100", priority_stop_distance="0.0001"),  # 2 %
        C("ABE", stop="49", trigger="50", priority_stop_distance="0.9"),  # 2 %, ties: ABE first
        C("MID", stop="97", trigger="100"),
        C("LOW", stop="99.5", trigger="100", priority_stop_distance="0.9"),  # 0.5 %
        C("WID", stop="90", trigger="100", priority_stop_distance="0.0001"),
        C("WID2", stop="180", trigger="200"),
    ]
    for c in cands:
        c.outcomes = {h: "0.01" for h in (1, 3, 5, 10)}
    export.sessions[WINDOW[0]] = S(candidates=cands)
    s = first(export.sessions_result(tmp_path))
    order = [c.symbol for c in sorted(s.candidates, key=lambda c: c.rank)]
    assert order == ["LOW", "ABE", "ZED", "MID", "WID", "WID2"]
    assert next(c for c in s.candidates if c.symbol == "ABE").distance == Fraction(1, 50)
    assert da.planned_distance(Decimal("100"), Decimal("95")) == Fraction(1, 20)


def test_invalid_stop_makes_session_unavailable(tmp_path: Path) -> None:
    export = Export()
    cands = six()
    cands[3].stop = "100"  # stop == trigger
    export.sessions[WINDOW[0]] = S(candidates=cands)
    s = first(export.sessions_result(tmp_path))
    assert not s.grouped and s.primary_reason == da.R_PRICES


# ======================================================================= primary statistic


def test_hand_computed_statistic_and_small_sessions_keep_calendar_place(tmp_path: Path) -> None:
    export = Export()
    for day in WINDOW:
        export.sessions[day] = S(candidates=six()[:5])  # five candidates: unusable
    export.sessions[WINDOW[0]] = S(candidates=six("0.03", "0", "0.01"))  # +0.02
    export.sessions[WINDOW[50]] = S(candidates=six("-0.01", "0", "0.02"))  # -0.03
    export.sessions[WINDOW[125]] = S(candidates=six("0.10", "0", "0.00"))  # +0.10
    result = run_full(export, tmp_path)
    primary = result["primary"]
    assert primary["usable_sessions"] == 3
    assert primary["statistic_exact"] == "3/100"  # (0.02 - 0.03 + 0.10) / 3
    assert primary["statistic"] == "0.030000000000000"
    assert primary["classification"] == da.INCOMPLETE
    sessions = result["coverage"]["sessions"]
    assert len(sessions) == 126
    assert sessions[1]["primary_reason"] == da.R_FEW and sessions[1]["usable"] is False
    assert sessions[50]["paired_difference"] == "-0.030000000000000"


def test_full_read_is_deterministic(tmp_path: Path) -> None:
    export = Export()
    a = export.write(tmp_path / "x")
    out = []
    for name in ("o1", "o2"):
        json_path, text_path = da.run(
            a, a / "registration.json", tmp_path / name, coverage_only=False
        )
        out.append((json_path.read_bytes(), text_path.read_bytes()))
    assert out[0] == out[1]


# ================================================================================ bootstrap


def reference_bound(values: list[Fraction | None], observed: Fraction) -> tuple[int, Fraction]:
    """Independent few-line reimplementation through resample_indices."""
    plan = circular_block_plan(126, 21, resamples=10_000, seed=61022026)
    defined: list[Fraction] = []
    undefined = 0
    for r in range(plan.resamples):
        picked = [v for i in resample_indices(plan, r) if (v := values[i]) is not None]
        if picked:
            defined.append(sum(picked, Fraction(0)) / len(picked))
        else:
            undefined += 1
    quantile = nearest_rank_quantile(cast("list[float]", defined), Fraction(95, 100))
    return undefined, 2 * observed - Fraction(quantile)


def test_bootstrap_plan_is_six_blocks_of_21_and_reproducible() -> None:
    plan = circular_block_plan(126, 21, resamples=10_000, seed=61022026)
    assert plan.blocks_per_resample == 6 and plan.last_block_length == 21
    assert len(resample_indices(plan, 0)) == 126
    values: list[Fraction | None] = [
        Fraction(i % 7 - 3, 100) if i % 3 else None for i in range(126)
    ]
    observed = da._mean([v for v in values if v is not None])
    first_run = da.masked_bootstrap(values, observed)
    assert first_run == da.masked_bootstrap(values, observed)
    undefined, bound = reference_bound(values, observed)
    assert first_run.undefined == undefined == 0
    assert first_run.lower_bound == bound
    assert first_run.defined == 10_000


def test_bootstrap_undefined_resamples_counted_not_redrawn() -> None:
    values: list[Fraction | None] = [None] * 126
    values[10] = Fraction(1, 100)  # one usable session: most resamples miss it
    result = da.masked_bootstrap(values, Fraction(1, 100))
    undefined, bound = reference_bound(values, Fraction(1, 100))
    assert result.undefined == undefined > 0
    assert result.defined + result.undefined == 10_000
    assert result.lower_bound == bound == Fraction(1, 100)  # every defined mean is 0.01


def test_bootstrap_no_defined_resample_gives_no_bound() -> None:
    result = da.masked_bootstrap([None] * 126, None)
    assert result.defined == 0 and result.undefined == 10_000 and result.lower_bound is None


@pytest.mark.parametrize("length", [125, 127, 0])
def test_bootstrap_rejects_calendar_not_126(length: int) -> None:
    with pytest.raises(ValueError, match="126"):
        da.masked_bootstrap([Fraction(0)] * length, Fraction(0))


# =========================================================================== classification


def test_classification_boundaries() -> None:
    one = Fraction(1, 100)
    assert da.classify(39, one, one) == da.INCOMPLETE
    assert da.classify(40, one, one) == da.LEARNING_SIGNAL
    assert da.classify(40, Fraction(0), one) == da.NO_LEARNING_SIGNAL
    assert da.classify(40, one, Fraction(0)) == da.NO_LEARNING_SIGNAL
    assert da.classify(40, None, one) == da.INCOMPLETE
    assert da.classify(40, one, None) == da.INCOMPLETE
    assert da.classify(126, -one, -one) == da.NO_LEARNING_SIGNAL


@pytest.mark.parametrize(("usable", "expected"), [(39, da.INCOMPLETE), (40, da.LEARNING_SIGNAL)])
def test_classification_39_vs_40_end_to_end(tmp_path: Path, usable: int, expected: str) -> None:
    export = Export()
    for k, day in enumerate(WINDOW):
        export.sessions[day] = S(candidates=six() if k < usable else six()[:5])
    primary = run_full(export, tmp_path)["primary"]
    assert primary["usable_sessions"] == usable
    assert primary["statistic_exact"] == "1/50"
    assert primary["lower_bound_exact"] == "1/50"  # constant difference: every resample 0.02
    assert primary["classification"] == expected


# =========================================================================== descriptive


def _usable(day: date, difference: Fraction) -> da.SessionResult:
    return da.SessionResult(1, day, "ACTIVE", None, [], 6, 0, [], True, True, difference, True)


def test_strongest_week_removal_and_tie_rule() -> None:
    w1 = [WINDOW[0], WINDOW[1]]  # 2027-W01
    w2 = [WINDOW[5]]  # 2027-W02
    w3 = [WINDOW[10]]  # 2027-W03
    sessions = [
        _usable(w1[0], Fraction(3)),
        _usable(w1[1], Fraction(3)),
        _usable(w2[0], Fraction(1)),
        _usable(w3[0], Fraction(5)),
    ]
    # remove W01 -> (1+5)/2 = 3; remove W02 -> 11/3; remove W03 -> 7/3 (smallest)
    result = da.strongest_week_removal(sessions)
    assert result["removed_week"] == "2027-W03" and result["statistic"] == _n(Fraction(7, 3))
    tie = [_usable(w1[0], Fraction(2)), _usable(w2[0], Fraction(2))]
    assert da.strongest_week_removal(tie)["removed_week"] == "2027-W01"
    assert result["label"] == da.DESCRIPTIVE


def _n(value: Fraction) -> str:
    out = da._num(value)
    assert out is not None
    return out


def test_qqq_sign_split_zero_is_nonnegative(tmp_path: Path) -> None:
    export = Export()
    for k, day in enumerate(WINDOW):
        export.sessions[day] = S(candidates=six() if k < 3 else six()[:5])
    export.qqq[WINDOW[0]], export.qqq[after(WINDOW[0], 10)] = "300", "300"  # exactly zero
    export.qqq[WINDOW[1]], export.qqq[after(WINDOW[1], 10)] = "300", "299"  # negative
    export.qqq[WINDOW[2]] = None  # unknown
    split = run_full(export, tmp_path)["descriptive"]["qqq_forward_sign"]
    assert split["NONNEGATIVE"]["sessions"] == 1
    assert split["NEGATIVE"]["sessions"] == 1
    assert split["UNKNOWN"]["sessions"] == 1


def test_descriptive_blocks_labelled_and_other_horizons_exclude_20(tmp_path: Path) -> None:
    export = Export()
    cands = six()
    cands[0].plan_state, cands[0].realized_r = "FILLED_CLOSED", "1.5"
    cands[1].plan_state = "FILLED_OPEN"
    cands[2].sector = None
    export.sessions[WINDOW[0]] = S(candidates=cands)
    result = run_full(export, tmp_path)
    desc = result["descriptive"]
    for key, block in desc.items():
        if key != "label":
            assert block["label"].startswith(da.DESCRIPTIVE), key
    assert set(desc["other_horizons"]) == {"label", "horizon_1", "horizon_3", "horizon_5"}
    g0 = desc["filled_trades"]["group_0"]
    assert g0["candidates"] == 126 * 2 and g0["filled_plans"] == 2
    assert g0["closed_with_valid_r"] == 1 and g0["open"] == 1
    assert g0["candidate_to_fill"] == {
        "numerator": 2,
        "denominator": 252,
        "share": _n(Fraction(2, 252)),
    }
    assert g0["mean_realized_r_closed_only"] == "1.500000000000000"
    sectors = {row["category"] for row in desc["by_category"]["sector"]}
    assert "UNKNOWN" in sectors
    chars = desc["characteristics"]["atr14_over_signal_close"]["group_0"]
    assert chars["mean_of_session_means"] == "0.020000000000000"
    assert desc["diversity"]["distinct_symbols"] == 6
    assert desc["diversity"]["largest_single_symbol_share"]["denominator"] == 756


# ============================================================== outcome states and members


def test_unavailable_and_immature_kept_distinct(tmp_path: Path) -> None:
    export = Export()
    export.cut, export.cut_id, export.terminal = WINDOW[20], "interim", False
    cands = six()
    cands[0].outcomes[10] = ("UNAVAILABLE", "SPLIT_IN_WINDOW")
    export.sessions[WINDOW[0]] = S(candidates=cands)
    results = export.sessions_result(tmp_path, with_values=False)
    early = results[0]
    a = next(c for c in early.candidates if c.symbol == "A")
    assert a.observations[10] == da.Observation(da.UNAVAILABLE, "SPLIT_IN_WINDOW")
    late = results[15]  # tenth session after 15 is 25 > cut 20
    assert {c.observations[10].state for c in late.candidates} == {da.IMMATURE}
    assert late.reasons == [da.R_OUTCOME]
    assert results[21].reasons == [da.R_AFTER_CUT]
    assert all(c.observations[1].value is None for c in early.candidates)


def test_duplicate_evaluation_invalidates_session(tmp_path: Path) -> None:
    export = Export()
    dup = Export()._evaluation(WINDOW[0], six()[0], "A", "ACCEPTED")
    dup["evaluation_id"] = uid("duplicate")
    export.sessions[WINDOW[0]] = S(extra_evaluations=[dup])
    s = first(export.sessions_result(tmp_path))
    assert not s.usable and s.primary_reason == da.R_DUPLICATE


def test_quarantined_member_invalidates_session(tmp_path: Path) -> None:
    export = Export()
    export.sessions[WINDOW[0]] = S(
        overrides={
            "quarantined_member_count": 1,
            "study_session_complete": False,
            "completeness_failures": ["QUARANTINED_MEMBER"],
        }
    )
    quarantined = Export()._evaluation(WINDOW[1], None, "QQ1", "QUARANTINED")
    export.sessions[WINDOW[1]] = S(extra_evaluations=[quarantined])
    results = export.sessions_result(tmp_path)
    assert results[0].reasons == [da.R_MODULE, da.R_QUARANTINED] and not results[0].usable
    assert results[1].reasons == [da.R_QUARANTINED] and not results[1].usable
    assert results[2].usable


def test_universe_version_and_exclusion_checks(tmp_path: Path) -> None:
    export = Export()
    missing_field = Export()._evaluation(WINDOW[0], None, "QQQ", "REJECTED")
    missing_field["candidate_exclusion"] = None  # an excluded symbol must carry the field
    export.sessions[WINDOW[0]] = S(extra_evaluations=[missing_field])
    excluded = Export()._evaluation(WINDOW[1], None, "QQQ", "REJECTED")
    export.sessions[WINDOW[1]] = S(extra_evaluations=[excluded])
    stray = Export()._evaluation(WINDOW[2], None, "ZZZ", "REJECTED")
    stray["candidate_exclusion"] = EXCLUSION  # present on a symbol that is not excluded
    export.sessions[WINDOW[2]] = S(extra_evaluations=[stray])
    wrong_version = Export()._evaluation(WINDOW[3], None, "REJ", "REJECTED")
    wrong_version["universe_version"] = f"{POLICY}:{'0' * 12}"
    export.sessions[WINDOW[3]] = S(rejected=[], extra_evaluations=[wrong_version])
    wrong_origin = Export()._evaluation(WINDOW[4], None, "REJ", "REJECTED")
    wrong_origin["universe_origin"]["universe_decision_hash"] = "0" * 64
    export.sessions[WINDOW[4]] = S(rejected=[], extra_evaluations=[wrong_origin])
    results = export.sessions_result(tmp_path)
    assert results[0].reasons == [da.R_EXCLUSION]
    assert results[1].usable
    assert results[2].reasons == [da.R_EXCLUSION]
    assert results[3].reasons == [da.R_UNIVERSE_VERSION]
    assert results[4].reasons == [da.R_ORIGIN]


def _set_state_basis(symbol: str, horizon: int, basis: str | None) -> Any:
    eid = uid(WINDOW[0], symbol, *IDENTITY)

    def mutate(files: dict[str, list[dict[str, Any]]]) -> None:
        rows = [
            r
            for r in files["outcome_states.jsonl"]
            if r["evaluation_id"] == eid and r["horizon_sessions"] == horizon
        ]
        assert len(rows) == 1
        rows[0]["adjustment_basis"] = basis

    return mutate


def _results(export: Export, tmp: Path, mutate: Any) -> list[da.SessionResult]:
    directory = export.write(tmp / "export", mutate=mutate)
    manifest, files = ds.load_export(directory, ds.ALL_FILES)
    reg = da.load_registration(directory / "registration.json")
    calendar = da.validate_export(manifest, files, reg, full=False)
    return da.build_sessions(calendar, files, reg, with_values=True)


@pytest.mark.parametrize("basis", [None, "unadjusted", BASIS])
def test_unavailable_state_keeps_stored_reason_whatever_its_basis(
    tmp_path: Path, basis: str | None
) -> None:
    export = Export()
    cands = six()
    cands[0].outcomes[10] = ("UNAVAILABLE", "ADJUSTMENT_BASIS_UNVERIFIED")
    export.sessions[WINDOW[0]] = S(candidates=cands)
    s = _results(export, tmp_path, _set_state_basis("A", 10, basis))[0]
    a = next(c for c in s.candidates if c.symbol == "A")
    assert a.observations[10] == da.Observation(da.UNAVAILABLE, "ADJUSTMENT_BASIS_UNVERIFIED")
    row = da.coverage([s])["sessions"][0]
    assert row["ten_session_outcome_states_by_group"]["group_0"] == {
        "PRESENT": 1,
        "UNAVAILABLE:ADJUSTMENT_BASIS_UNVERIFIED": 1,
    }


@pytest.mark.parametrize("basis", [None, "unadjusted"])
def test_matured_state_with_null_or_wrong_basis_is_invalid(
    tmp_path: Path, basis: str | None
) -> None:
    s = _results(Export(), tmp_path, _set_state_basis("F", 10, basis))[0]
    f = next(c for c in s.candidates if c.symbol == "F")
    assert f.observations[10] == da.Observation(da.INVALID, "ADJUSTMENT_BASIS_MISMATCH")
    assert not s.usable and s.reasons == [da.R_OUTCOME]


@pytest.mark.parametrize(
    ("overrides", "reasons"),
    [
        ({"deployed_revision_at_signal": None}, [da.R_CUT_MARKER]),
        ({"cut_provenance_demonstrated": None}, [da.R_CUT_PROVENANCE]),
        ({"cut_mode": None}, [da.R_CUT_MARKER]),
        ({"cut_provenance_demonstrated": False}, [da.R_CUT_PROVENANCE]),
        (
            {
                "deployed_revision_at_signal": None,
                "cut_provenance_demonstrated": None,
                "cut_mode": None,
            },
            [da.R_CUT_MARKER, da.R_CUT_PROVENANCE],
        ),
    ],
)
def test_cut_marker_missing_or_provenance_not_true_is_unavailable(
    tmp_path: Path, overrides: dict[str, Any], reasons: list[str]
) -> None:
    export = Export()
    export.sessions[WINDOW[0]] = S(overrides=overrides)
    results = export.sessions_result(tmp_path)
    assert results[0].reasons == reasons
    assert not results[0].usable and not results[0].grouped
    assert results[1].usable
    assert da.R_CUT_MARKER in da.STRUCTURAL_REASONS
    assert da.REASON_ORDER.index(da.R_CUT_MARKER) + 1 == da.REASON_ORDER.index(da.R_CUT_PROVENANCE)


def test_release_policy_and_cut_provenance(tmp_path: Path) -> None:
    export = Export()
    export.sessions[WINDOW[0]] = S(overrides={"release_policy_version": "other-policy"})
    export.sessions[WINDOW[1]] = S(overrides={"cut_provenance_demonstrated": False})
    export.sessions[WINDOW[2]] = S(
        overrides={
            "release_source": None,
            "release_policy_version": None,
            "release_decision_hash": None,
            "research_population_complete": False,
            "study_session_complete": False,
            "completeness_failures": ["NO_RELEASE"],
        }
    )
    export.sessions[WINDOW[2]].candidates = []
    export.sessions[WINDOW[2]].rejected = []
    results = export.sessions_result(tmp_path)
    assert da.R_POLICY in results[0].reasons and not results[0].usable
    assert results[1].reasons == [da.R_CUT_PROVENANCE]
    assert results[2].primary_reason == da.R_NO_RELEASE
    assert results[2].reasons == [da.R_NO_RELEASE, da.R_RESEARCH, da.R_MODULE, da.R_FEW]


# ========================================================== coverage-only and refusals


def _keys(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [k for k in value] + [k2 for v in value.values() for k2 in _keys(v)]
    if isinstance(value, list):
        return [k for v in value for k in _keys(v)]
    return []


def test_coverage_only_leaks_no_return_bearing_number(tmp_path: Path) -> None:
    export = Export()
    export.cut, export.cut_id, export.terminal = WINDOW[60], "interim-60", False
    export.registration = registration(terminal_data_cut=None)
    for day in WINDOW:
        export.sessions[day] = S(candidates=six("0.0712345", "0.0412345", "0.0312345"))
    directory = export.write(tmp_path / "export")
    # coverage-only never opens the QQQ or plan files: corrupt them on disk
    (directory / "plans.jsonl").write_text("not json\n")
    (directory / "qqq_closes.jsonl").write_text("not json\n")
    json_path, text_path = da.run(
        directory, directory / "registration.json", tmp_path / "out", coverage_only=True
    )
    text = json_path.read_text() + text_path.read_text()
    for digits in ("712345", "412345", "312345", "0.04", "0.03"):
        assert digits not in text
    data = json.loads(json_path.read_text())
    constants = data["provenance"].pop("constants")  # registered design constants, not results
    assert set(constants) >= {"seed", "block_length"}
    keys = [k.lower() for k in _keys(data)]
    for part in (
        "mean",
        "difference",
        "bound",
        "statistic",
        "quantile",
        "classification",
        "realized",
        "win_rate",
        "close_return",
    ):
        assert not any(part in k for k in keys), part
    assert "primary" not in data and "descriptive" not in data
    assert set(data["provenance"]["files_opened"]) == set(ds.COVERAGE_FILES)
    assert data["coverage"]["usable_sessions"] == 51  # sessions 1..51 matured by session 61
    assert data["coverage"]["sessions_by_primary_reason"][da.R_AFTER_CUT] == 65


def test_non_terminal_cut_refuses_full_read(tmp_path: Path) -> None:
    export = Export()
    export.terminal = False
    directory = export.write(tmp_path / "export")
    with pytest.raises(SystemExit) as stop:
        da.main(
            [
                "--export",
                str(directory),
                "--registration",
                str(directory / "registration.json"),
                "--out",
                str(tmp_path / "out"),
            ]
        )
    assert stop.value.code not in (0, None) and "refused" in str(stop.value.code)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "change",
    [
        lambda e: setattr(e, "registration", registration(terminal_data_cut=None)),
        lambda e: setattr(e, "cut_id", "other-cut"),
        lambda e: setattr(e, "cut", DATES[134]),  # before the maturity session
    ],
)
def test_full_read_refused_unless_registered_terminal_cut(tmp_path: Path, change: Any) -> None:
    export = Export()
    change(export)
    if export.cut != MATURITY:
        export.registration = registration(
            terminal_data_cut={"cut_id": "terminal", "cut_session": export.cut.isoformat()}
        )
    directory = export.write(tmp_path / "export")
    with pytest.raises(da.RefusedError):
        da.run(directory, directory / "registration.json", tmp_path / "out", coverage_only=False)
    assert not (tmp_path / "out").exists()


def test_pending_registration_pin_refused(tmp_path: Path) -> None:
    export = Export()
    export.registration = registration(parameter_hash="pending registration")
    directory = export.write(tmp_path / "export")
    with pytest.raises(ds.ExportError, match="parameter_hash"):
        da.run(directory, directory / "registration.json", tmp_path / "out", coverage_only=True)


# ============================================================================ data faults


def _main_stops(directory: Path, out: Path, *extra: str) -> None:
    with pytest.raises(SystemExit) as stop:
        da.main(
            [
                "--export",
                str(directory),
                "--registration",
                str(directory / "registration.json"),
                "--out",
                str(out),
                *extra,
            ]
        )
    assert stop.value.code not in (0, None)
    assert not out.exists()


@pytest.mark.parametrize("coverage_only", [False, True])
def test_manifest_hash_mismatch_stops_and_writes_nothing(
    tmp_path: Path, coverage_only: bool
) -> None:
    directory = Export().write(tmp_path / "export")
    path = directory / "evaluations.jsonl"
    path.write_bytes(path.read_bytes().replace(b'"0.01"', b'"0.02"', 1))
    _main_stops(directory, tmp_path / "out", *(["--coverage-only"] if coverage_only else []))


def _rewrite(directory: Path, name: str, transform: Any) -> None:
    path = directory / name
    data = transform(path.read_bytes())
    path.write_bytes(data)
    manifest = json.loads((directory / ds.MANIFEST_NAME).read_text())
    manifest["files"][name] = {
        "sha256": hashlib.sha256(data).hexdigest(),
        "rows": data.count(b"\n"),
    }
    (directory / ds.MANIFEST_NAME).write_text(json.dumps(manifest))


@pytest.mark.parametrize(
    ("name", "transform"),
    [
        (
            "evaluations.jsonl",
            lambda b: b.replace(b'"entry_trigger": "100"', b'"entry_trigger": 100', 1),
        ),
        ("sessions.jsonl", lambda b: b.replace(b'"ACTIVE"', b'"RUNNING"', 1)),
        ("outcome_meta.jsonl", lambda b: b.split(b"\n")[0] + b"\n" + b),  # duplicate row
        ("outcome_states.jsonl", lambda b: b.replace(b'"adjustment_basis": ', b'"basis": ', 1)),
    ],
)
def test_schema_violation_stops_and_writes_nothing(
    tmp_path: Path, name: str, transform: Any
) -> None:
    directory = Export().write(tmp_path / "export")
    _rewrite(directory, name, transform)
    _main_stops(directory, tmp_path / "out")
    _main_stops(directory, tmp_path / "out2", "--coverage-only")


def test_return_bearing_schema_violation_stops_only_the_terminal_read(tmp_path: Path) -> None:
    """B4: coverage mode never parses outcomes.jsonl, so its faults stop only the full read."""
    directory = Export().write(tmp_path / "export")
    _rewrite(directory, "outcomes.jsonl", lambda b: b.split(b"\n")[0] + b"\n" + b)
    _main_stops(directory, tmp_path / "out")
    assert run_coverage(directory, tmp_path / "out2")["coverage"]["usable_sessions"] == 126


def test_cross_file_fault_stops(tmp_path: Path) -> None:
    def drop_session(files: dict[str, list[dict[str, Any]]]) -> None:
        files["sessions.jsonl"].pop(3)

    directory = Export().write(tmp_path / "export", mutate=drop_session)
    _main_stops(directory, tmp_path / "out")


def test_existing_result_is_never_overwritten(tmp_path: Path) -> None:
    directory = Export().write(tmp_path / "export")
    da.run(directory, directory / "registration.json", tmp_path / "out", coverage_only=False)
    with pytest.raises(ds.ExportError, match="never overwritten"):
        da.run(directory, directory / "registration.json", tmp_path / "out", coverage_only=False)


def test_schema_describe_lists_every_file_and_part_b_columns() -> None:
    described = {entry["file"]: entry for entry in ds.describe()}
    assert set(described) == set(ds.FILES)
    notes = " ".join(c["note"] for c in described["sessions.jsonl"]["columns"])
    assert ds.PART_B in notes


# ================================================= B1: terminal cut completion (GPT round 1)


def _garble_return_bearing(directory: Path) -> None:
    """Replace the return-bearing files with garbage (manifest hashes then no longer match)."""
    for name in ds.RETURN_BEARING_FILES:
        (directory / name).write_text("garbage, never to be opened\n")


def test_b1_reproduction_snapshot_before_registered_cut_refused(tmp_path: Path) -> None:
    """GPT's reproduction: 40 usable sessions, the registered cut is the maturity session, but
    the snapshot was taken three sessions earlier. v1 classified LEARNING SIGNAL."""
    good = run_full(forty(), tmp_path / "good")["primary"]
    assert (good["usable_sessions"], good["classification"]) == (40, da.LEARNING_SIGNAL)
    export = forty()
    export.snapshot = ts(DATES[132], 23)
    export.completion = {"criterion": CRITERION, "maturation_completed_utc": ts(DATES[132], 22)}
    directory = export.write(tmp_path / "export")
    _garble_return_bearing(directory)  # refused before a return-bearing file is opened
    with pytest.raises(da.RefusedError, match="SNAPSHOT_BEFORE_CUT_CLOSE"):
        da.run(directory, directory / "registration.json", tmp_path / "out", coverage_only=False)
    assert not (tmp_path / "out").exists()


def test_b1_preceding_session_as_cut_refused(tmp_path: Path) -> None:
    export = forty()
    export.cut = DATES[134]  # the session before the maturity session
    export.registration = registration(
        terminal_data_cut={"cut_id": "terminal", "cut_session": DATES[134].isoformat()}
    )
    directory = export.write(tmp_path / "export")
    _garble_return_bearing(directory)
    with pytest.raises(da.RefusedError, match="tenth session"):
        da.run(directory, directory / "registration.json", tmp_path / "out", coverage_only=False)


@pytest.mark.parametrize(
    ("snapshot", "completion", "match"),
    [
        # the correct cut date, but the snapshot before that session's close
        (
            ts(MATURITY, 20),
            {"criterion": CRITERION, "maturation_completed_utc": ts(MATURITY, 20)},
            "SNAPSHOT_BEFORE_CUT_CLOSE",
        ),
        # maturation step "completed" before the cut session closed
        (
            ts(MATURITY, 23),
            {"criterion": CRITERION, "maturation_completed_utc": ts(MATURITY, 20)},
            "MATURATION_COMPLETED_BEFORE_CUT_CLOSE",
        ),
        # snapshot after the close but before the maturation step completed
        (
            ts(MATURITY, 22),
            {"criterion": CRITERION, "maturation_completed_utc": ts(MATURITY, 23)},
            "SNAPSHOT_BEFORE_MATURATION_COMPLETED",
        ),
        # no completion evidence at all
        (ts(MATURITY, 23), None, "no completion evidence"),
        # evidence under another criterion than the one frozen at registration
        (
            ts(MATURITY, 23),
            {"criterion": "other", "maturation_completed_utc": ts(MATURITY, 22)},
            "registered criterion",
        ),
    ],
)
def test_b1_cut_not_complete_at_snapshot_refused(
    tmp_path: Path, snapshot: str, completion: Any, match: str
) -> None:
    export = forty()
    export.snapshot, export.completion = snapshot, completion
    directory = export.write(tmp_path / "export")
    _garble_return_bearing(directory)
    with pytest.raises(da.RefusedError, match=match):
        da.run(directory, directory / "registration.json", tmp_path / "out", coverage_only=False)
    assert not (tmp_path / "out").exists()


def test_b1_completed_cut_with_missing_outcomes_is_accepted(tmp_path: Path) -> None:
    """Missing outcomes never delay the cut: the completed cut is read as it stands."""
    export = forty()
    late = six()
    late[5].outcomes = {}  # widest member of the 41st session: no outcome at the cut
    export.sessions[WINDOW[40]] = S(candidates=late)
    unavailable = six()
    unavailable[0].outcomes[10] = ("UNAVAILABLE", "MISSING_HORIZON_BAR")
    export.sessions[WINDOW[125]] = S(candidates=unavailable)
    export.completion = {"criterion": CRITERION, "maturation_completed_utc": ts(MATURITY, 22)}
    export.snapshot = ts(MATURITY, 22)  # boundary: completion == snapshot
    result = run_full(export, tmp_path)
    assert result["primary"]["usable_sessions"] == 40
    assert result["primary"]["classification"] == da.LEARNING_SIGNAL
    assert result["coverage"]["cut_completion"] == "COMPLETE"
    assert result["coverage"]["sessions"][40]["primary_reason"] == da.R_OUTCOME


def test_b1_coverage_reports_completion_status(tmp_path: Path) -> None:
    export = Export()
    export.cut, export.cut_id, export.terminal = WINDOW[30], "interim", False
    export.completion = None
    directory = export.write(tmp_path / "export")
    assert run_coverage(directory, tmp_path / "out")["coverage"]["cut_completion"] == (
        "NO_COMPLETION_EVIDENCE"
    )


def test_b1_calendar_close_at_must_be_on_its_new_york_date(tmp_path: Path) -> None:
    def shift(files: dict[str, list[dict[str, Any]]]) -> None:
        files["calendar.jsonl"][3]["close_at"] = ts(DATES[3] + timedelta(days=1), 5)

    directory = Export().write(tmp_path / "export", mutate=shift)
    _main_stops(directory, tmp_path / "out", "--coverage-only")


# ======================================== B2: implementation equivalence enforced (GPT round 1)


def test_b2_reproduction_missing_materialisation_revision(tmp_path: Path) -> None:
    """GPT's reproduction: removing the materialisation revision from a primary-group outcome
    of the fortieth session. v1 counted it as UNKNOWN and still found 40 usable sessions."""
    mutate = mutate_state(WINDOW[39], "A", 10, deployed_revision_at_materialisation=None)
    primary = run_full(forty(), tmp_path, mutate=mutate)["primary"]
    assert primary["usable_sessions"] == 39
    assert primary["classification"] == da.INCOMPLETE
    results = forty().sessions_result(tmp_path / "s", mutate=mutate)
    assert observation(results, 40, "A") == da.Observation(da.INVALID, da.O_REVISION)
    assert results[39].reasons == [da.R_OUTCOME]


@pytest.mark.parametrize("revision", ["rev-unlisted", "UNKNOWN", SIGNAL_REVISION])
def test_b2_unverified_materialisation_revision_is_not_present(
    tmp_path: Path, revision: str
) -> None:
    """Absent from equivalent_revisions.materialisation: unverified. A revision documented only
    on the signal side does not verify a materialisation (the two stay distinct)."""
    mutate = mutate_state(WINDOW[0], "F", 10, deployed_revision_at_materialisation=revision)
    results = Export().sessions_result(tmp_path, mutate=mutate)
    assert observation(results, 1, "F") == da.Observation(da.INVALID, da.O_REVISION)
    assert not results[0].usable


def test_b2_unverified_materialisation_revision_on_unavailable_state_keeps_reason(
    tmp_path: Path,
) -> None:
    export = Export()
    cands = six()
    cands[0].outcomes[10] = ("UNAVAILABLE", "SPLIT_IN_WINDOW")
    export.sessions[WINDOW[0]] = S(candidates=cands)
    mutate = mutate_state(WINDOW[0], "A", 10, deployed_revision_at_materialisation=None)
    results = export.sessions_result(tmp_path, mutate=mutate)
    assert observation(results, 1, "A") == da.Observation(da.UNAVAILABLE, "SPLIT_IN_WINDOW")


@pytest.mark.parametrize("revision", ["rev-unlisted", "UNKNOWN", MATERIALISATION_REVISION])
def test_b2_unverified_signal_revision_makes_session_unavailable(
    tmp_path: Path, revision: str
) -> None:
    export = Export()
    export.sessions[WINDOW[0]] = S(overrides={"deployed_revision_at_signal": revision})
    results = export.sessions_result(tmp_path)
    assert results[0].reasons == [da.R_SIGNAL_REVISION]
    assert not results[0].grouped and results[1].usable
    assert da.R_SIGNAL_REVISION in da.STRUCTURAL_REASONS


def test_b2_unrelated_deployment_with_documented_equivalence_stays_eligible(
    tmp_path: Path,
) -> None:
    export = forty()
    export.registration = registration(
        equivalent_revisions={
            "signal": {SIGNAL_REVISION: "assessment-a", "rev-c": "assessment-c-signal"},
            "materialisation": {
                MATERIALISATION_REVISION: "assessment-b",
                "rev-c": "assessment-c-outcome",
            },
        }
    )
    for day in WINDOW[20:40]:
        export.sessions[day].overrides = {"deployed_revision_at_signal": "rev-c"}

    def later_materialisation(files: dict[str, list[dict[str, Any]]]) -> None:
        for row in files["outcome_states.jsonl"]:
            if row["recorded_at"] >= ts(WINDOW[30]):
                row["deployed_revision_at_materialisation"] = "rev-c"

    result = run_full(export, tmp_path, mutate=later_materialisation)
    assert result["primary"]["usable_sessions"] == 40
    assert result["primary"]["classification"] == da.LEARNING_SIGNAL
    revisions = result["coverage"]["deployed_revisions_at_signal"]
    assert revisions["rev-c"] == {"sessions": 20, "equivalence_documented": True}
    assert result["coverage"]["deployed_revisions_at_materialisation"]["rev-c"][
        "equivalence_documented"
    ]


@pytest.mark.parametrize(
    "revisions",
    [
        {"signal": {"UNKNOWN": "x"}, "materialisation": {}},
        {"signal": {"rev-a": ""}, "materialisation": {}},
        {"signal": {"rev-a": "pending registration"}, "materialisation": {}},
        {"signal": {}},
        {"signal": [], "materialisation": {}},
    ],
)
def test_b2_registration_rejects_malformed_equivalence_map(tmp_path: Path, revisions: Any) -> None:
    path = tmp_path / "registration.json"
    path.write_text(json.dumps(registration(equivalent_revisions=revisions)))
    with pytest.raises(ds.ExportError, match="equivalent_revisions"):
        da.load_registration(path)


@pytest.mark.parametrize(
    "implementation",
    [
        {k: v for k, v in pins().items() if k != "export_query"},
        {**pins(), "extra_module": "2" * 40},
        {**pins(), "evidence_stats": "pending registration"},
    ],
)
def test_b2_registration_rejects_malformed_pins(tmp_path: Path, implementation: Any) -> None:
    path = tmp_path / "registration.json"
    path.write_text(json.dumps(registration(implementation_pins=implementation)))
    with pytest.raises(ds.ExportError, match="implementation_pins"):
        da.load_registration(path)


def test_b2_git_blob_id_matches_git(tmp_path: Path) -> None:
    path = tmp_path / "hello"
    path.write_bytes(b"hello\n")
    assert da.git_blob_id(path) == "ce013625030ba8dba906f756967f9e9ca394464a"


@pytest.mark.parametrize("name", ["evidence_stats", "docs27_analysis", "docs27_schema"])
def test_b2_executed_code_must_match_its_pin(tmp_path: Path, name: str) -> None:
    export = Export()
    export.registration = registration(implementation_pins=pins(**{name: "0" * 40}))
    directory = export.write(tmp_path / "export")
    with pytest.raises(da.RefusedError, match=name):
        da.run(directory, directory / "registration.json", tmp_path / "out", coverage_only=False)
    if name in da.COVERAGE_SELF_CHECK:
        with pytest.raises(da.RefusedError, match=name):
            run_coverage(directory, tmp_path / "out2")
    else:  # the bootstrap is not executed by coverage mode: reported, not refused
        checks = run_coverage(directory, tmp_path / "out2")["coverage"]["implementation_checks"]
        assert checks["executed"][name]["match"] is False
        assert checks["executed"]["docs27_analysis"]["match"] is True


def test_b2_export_query_and_completeness_module_pins(tmp_path: Path) -> None:
    export = Export()
    export.query_blob = "3" * 40
    directory = export.write(tmp_path / "a")
    with pytest.raises(da.RefusedError, match="export query"):
        da.run(directory, directory / "registration.json", tmp_path / "o1", coverage_only=False)
    checks = run_coverage(directory, tmp_path / "o2")["coverage"]["implementation_checks"]
    assert checks["export_query"]["match"] is False

    export = Export()
    export.sessions[WINDOW[7]].overrides = {"completeness_module_blob": "4" * 40}
    directory = export.write(tmp_path / "b")
    _garble_return_bearing(directory)
    with pytest.raises(da.RefusedError, match="pinned module"):
        da.run(directory, directory / "registration.json", tmp_path / "o3", coverage_only=False)
    checks = run_coverage(directory, tmp_path / "o4")["coverage"]["implementation_checks"]
    assert checks["completeness_module"] == {
        "pinned": COMPLETENESS_BLOB,
        "sessions_matching": 125,
        "sessions_not_matching": 1,
    }


# ===================================== B3: adjustment evidence verified, not labelled (GPT round 1)


def test_b3_reproduction_null_lookup_and_short_coverage(tmp_path: Path) -> None:
    """GPT's reproduction: a primary MATURED row with no split lookup and verified coverage
    ending one session before the horizon. v1 accepted it on its basis label."""
    day = WINDOW[39]
    mutate = mutate_state(
        day, "F", 10, split_lookup_id=None, split_coverage_through=after(day, 9).isoformat()
    )
    primary = run_full(forty(), tmp_path, mutate=mutate)["primary"]
    assert (primary["usable_sessions"], primary["classification"]) == (39, da.INCOMPLETE)
    results = forty().sessions_result(tmp_path / "s", mutate=mutate)
    assert observation(results, 40, "F") == da.Observation(da.INVALID, da.O_LOOKUP_MISSING)
    # the lookup alone restored: the short coverage still refuses it
    only_short = mutate_state(day, "F", 10, split_coverage_through=after(day, 9).isoformat())
    results = forty().sessions_result(tmp_path / "t", mutate=only_short)
    assert observation(results, 40, "F") == da.Observation(da.INVALID, da.O_COVERAGE_SHORT)


D0 = WINDOW[0]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"split_lookup_id": None}, da.O_LOOKUP_MISSING),
        ({"split_lookup_verified": None}, da.O_LOOKUP_UNVERIFIED),
        ({"split_lookup_verified": False}, da.O_LOOKUP_UNVERIFIED),
        ({"adjustment_vintage_verified": None}, da.O_VINTAGE_UNVERIFIED),
        ({"adjustment_vintage_verified": False}, da.O_VINTAGE_UNVERIFIED),
        ({"split_coverage_from": None}, da.O_EVIDENCE_MISSING),
        ({"split_coverage_through": None}, da.O_EVIDENCE_MISSING),
        ({"bars_first_stored_from": None}, da.O_EVIDENCE_MISSING),
        ({"bars_first_stored_through": None}, da.O_EVIDENCE_MISSING),
        ({"required_coverage_through": None}, da.O_EVIDENCE_MISSING),
        ({"source_bar_hashes": None}, da.O_EVIDENCE_MISSING),
        ({"close_revision_count": None}, da.O_EVIDENCE_MISSING),
        ({"evidence_cutoff": None}, da.O_EVIDENCE_MISSING),
        ({"close_revision_count": -1}, da.O_REVISION_COUNT),
        ({"source_bar_hashes": bar_hashes("F", D0, 9)}, da.O_BAR_EVIDENCE_INCOMPLETE),
        # a first-stored date before the signal session, or a latest one before the horizon
        ({"bars_first_stored_from": after(D0, 0).replace(day=1).isoformat()}, da.O_FIRST_STORED),
        ({"bars_first_stored_through": after(D0, 9).isoformat()}, da.O_FIRST_STORED),
        ({"required_coverage_through": after(D0, 9).isoformat()}, da.O_REQUIRED_UNDERSTATED),
        ({"split_coverage_from": after(D0, 1).isoformat()}, da.O_COVERAGE_START),
        ({"split_coverage_through": after(D0, 9).isoformat()}, da.O_COVERAGE_SHORT),
        ({"recorded_at": ts(after(D0, 10), 20)}, da.O_RECORDED_EARLY),
        ({"source_bar_hashes": bar_hashes("E", D0, 10)}, da.O_BAR_MISMATCH),
    ],
)
def test_b3_missing_or_contradictory_verification_is_invalid(
    tmp_path: Path, changes: dict[str, Any], reason: str
) -> None:
    results = Export().sessions_result(tmp_path, mutate=mutate_state(D0, "F", 10, **changes))
    assert observation(results, 1, "F") == da.Observation(da.INVALID, reason)
    assert not results[0].usable and results[0].reasons == [da.R_OUTCOME]
    assert results[1].usable


def test_b3_signal_bar_must_be_present_and_match_the_evaluation(tmp_path: Path) -> None:
    def wrong_signal_bar(files: dict[str, list[dict[str, Any]]]) -> None:
        for row in files["evaluations.jsonl"]:
            if row["signal_session"] == D0.isoformat() and row["symbol"] == "F":
                row["signal_bar_hash"] = bar_hash("F", WINDOW[1])
            if row["signal_session"] == WINDOW[1].isoformat() and row["symbol"] == "F":
                row["signal_bar_hash"] = None  # absent on the evaluation: membership unproven

    results = Export().sessions_result(tmp_path, mutate=wrong_signal_bar)
    assert observation(results, 1, "F") == da.Observation(da.INVALID, da.O_SIGNAL_BAR_MISMATCH)
    # GPT round 3 (P5): a null evaluation hash is no longer exempt from the lineage check
    assert observation(results, 2, "F") == da.Observation(da.INVALID, da.O_SIGNAL_BAR_MISMATCH)
    assert not results[0].usable and results[0].reasons == [da.R_OUTCOME]
    assert not results[1].usable and results[1].reasons == [da.R_OUTCOME]
    assert results[2].usable


def test_b3_late_intermediate_backfill_pushes_the_requirement_out(tmp_path: Path) -> None:
    """W-47 14.1 item 3: a bar first stored after the horizon moves the required coverage."""
    late = after(D0, 13).isoformat()
    insufficient = mutate_state(
        D0, "F", 10, bars_first_stored_through=late, required_coverage_through=late
    )
    results = Export().sessions_result(tmp_path / "a", mutate=insufficient)
    assert observation(results, 1, "F") == da.Observation(da.INVALID, da.O_COVERAGE_SHORT)
    understated = mutate_state(D0, "F", 10, bars_first_stored_through=late)
    results = Export().sessions_result(tmp_path / "b", mutate=understated)
    assert observation(results, 1, "F") == da.Observation(da.INVALID, da.O_REQUIRED_UNDERSTATED)
    # v3 (GPT round 2, B3): the v2 "covered" case kept recorded_at, evidence_cutoff and
    # created_at at the horizon session while the latest first-stored date is session 13. That
    # chronology is impossible, so it is now a negative case.
    contradictory = late_backfill(D0, "F")
    results = Export().sessions_result(tmp_path / "c", mutate=contradictory)
    assert observation(results, 1, "F") == da.Observation(da.INVALID, da.O_FIRST_STORED)
    assert not results[0].usable and results[0].reasons == [da.R_OUTCOME]
    # Timestamped at the actual late materialisation (both outcome projections and the state).
    covered = late_backfill(D0, "F", retime_state=True, retime_outcome=True)
    results = Export().sessions_result(tmp_path / "d", mutate=covered)
    assert observation(results, 1, "F") == da.Observation(da.PRESENT, None, Fraction("0.01"))
    assert results[0].usable


def late_backfill(
    day: date,
    symbol: str,
    steps: int = 13,
    *,
    retime_state: bool = False,
    retime_outcome: bool = False,
    at: str | None = None,
) -> Any:
    """A ten-session outcome whose latest source bar was first stored ``steps`` sessions after
    the signal (coverage and requirement pushed out to match). ``retime_state`` moves the
    state's recorded_at and evidence_cutoff, ``retime_outcome`` the created_at of both outcome
    projections, to ``at`` (default 22:00 UTC on that late session)."""
    late_day = after(day, steps)
    late, stamp = late_day.isoformat(), at or ts(late_day, 22)
    eid = uid(day, symbol, *IDENTITY)

    def mutate(files: dict[str, list[dict[str, Any]]]) -> None:
        for name in ("outcome_states.jsonl", "outcome_meta.jsonl", "outcomes.jsonl"):
            rows = [
                r for r in files[name] if r["evaluation_id"] == eid and r["horizon_sessions"] == 10
            ]
            assert len(rows) == 1
            row = rows[0]
            if name == "outcome_states.jsonl":
                row["bars_first_stored_through"] = late
                row["required_coverage_through"] = late
                row["split_coverage_through"] = late
                if retime_state:
                    row["recorded_at"] = row["evidence_cutoff"] = stamp
            elif retime_outcome:
                row["created_at"] = stamp

    return mutate


@pytest.mark.parametrize(
    ("retime_state", "retime_outcome", "at", "expected"),
    [
        (False, False, None, da.Observation(da.INVALID, da.O_FIRST_STORED)),
        (True, False, None, da.Observation(da.INVALID, da.O_FIRST_STORED)),  # outcome too early
        (False, True, None, da.Observation(da.INVALID, da.O_FIRST_STORED)),  # state too early
        (True, True, None, da.Observation(da.PRESENT, None, Fraction("0.01"))),
        # 03:00 UTC on the late session is still the previous New York date: too early
        (True, True, "late-03", da.Observation(da.INVALID, da.O_FIRST_STORED)),
        # 05:00 UTC on the late session is 00:00 New York on that date: the boundary passes
        (True, True, "late-05", da.Observation(da.PRESENT, None, Fraction("0.01"))),
    ],
)
def test_b3_round2_outcome_cannot_predate_a_source_bar(
    tmp_path: Path,
    retime_state: bool,
    retime_outcome: bool,
    at: str | None,
    expected: da.Observation,
) -> None:
    late_day = after(D0, 13)
    stamp = None if at is None else ts(late_day, int(at.split("-")[1]))
    mutate = late_backfill(
        D0, "F", retime_state=retime_state, retime_outcome=retime_outcome, at=stamp
    )
    results = Export().sessions_result(tmp_path, mutate=mutate)
    assert observation(results, 1, "F") == expected
    assert results[0].usable is (expected.state == da.PRESENT)


def test_b3_round2_reproduction_fortieth_session(tmp_path: Path) -> None:
    """GPT round 2 reproduction: a primary-group (narrowest) observation of the fortieth
    session whose latest first-stored date is session 13 while its outcome and state remain
    recorded at session 10. v2 read 40 usable sessions and LEARNING SIGNAL."""
    day = WINDOW[39]
    contradictory = late_backfill(day, "A")
    result = run_full(forty(), tmp_path / "bad", mutate=contradictory)
    primary = result["primary"]
    assert (primary["usable_sessions"], primary["classification"]) == (39, da.INCOMPLETE)
    assert result["coverage"]["sessions"][39]["ten_session_outcome_states_by_group"]["group_0"] == {
        "PRESENT": 1,
        f"INVALID:{da.O_FIRST_STORED}": 1,
    }
    # coverage mode reads the same metadata and reaches the same count
    directory = forty().write(tmp_path / "bad-cov", mutate=contradictory)
    assert run_coverage(directory, tmp_path / "bad-cov-out")["coverage"]["usable_sessions"] == 39
    # the correctly timestamped late backfill stays eligible
    retimed = late_backfill(day, "A", retime_state=True, retime_outcome=True)
    primary = run_full(forty(), tmp_path / "good", mutate=retimed)["primary"]
    assert (primary["usable_sessions"], primary["classification"]) == (40, da.LEARNING_SIGNAL)
    # the moved timestamps still respect the snapshot gate (created_at, recorded_at <= snapshot)
    files = forty().rows()
    retimed(files)
    eid = uid(day, "A", *IDENTITY)
    snapshot = datetime.fromisoformat(ts(MATURITY, 23))
    for name, stamp in (
        ("outcome_states.jsonl", "recorded_at"),
        ("outcome_meta.jsonl", "created_at"),
        ("outcomes.jsonl", "created_at"),
    ):
        row = next(
            r for r in files[name] if r["evaluation_id"] == eid and r["horizon_sessions"] == 10
        )
        assert row[stamp] == ts(after(day, 13), 22)
        assert datetime.fromisoformat(row[stamp]) <= snapshot


def test_b3_round2_late_materialisation_after_the_snapshot_is_a_data_fault(
    tmp_path: Path,
) -> None:
    """A late backfill materialised after the snapshot cannot be retimed into the export."""
    day = WINDOW[125]  # 13 sessions later lies after the maturity session's snapshot
    for name, state_moved in (("state", True), ("outcome", False)):
        mutate = late_backfill(day, "A", retime_state=state_moved, retime_outcome=not state_moved)
        directory = Export().write(tmp_path / name, mutate=mutate)
        with pytest.raises(ds.ExportError, match="after the snapshot"):
            run_coverage(directory, tmp_path / f"{name}-out")


def test_b3_ordinary_close_correction_stays_present_with_stored_value(tmp_path: Path) -> None:
    corrected = mutate_state(D0, "F", 10, close_revision_count=3)
    results = Export().sessions_result(tmp_path / "a", mutate=corrected)
    f = observation(results, 1, "F")
    assert f == da.Observation(da.PRESENT, None, Fraction("0.01"))  # stored value, unchanged
    assert results[0].usable and results[0].difference == Fraction("0.02")


def test_b3_unavailable_keeps_reason_whatever_its_verification_columns(tmp_path: Path) -> None:
    export = Export()
    cands = six()
    cands[0].outcomes[10] = ("UNAVAILABLE", "SPLIT_COVERAGE_INCOMPLETE")
    export.sessions[D0] = S(candidates=cands)
    mutate = mutate_state(
        D0,
        "A",
        10,
        split_lookup_id=None,
        split_lookup_verified=False,
        adjustment_vintage_verified=None,
        split_coverage_through=None,
        source_bar_hashes=None,
        adjustment_basis=None,
    )
    results = export.sessions_result(tmp_path, mutate=mutate)
    assert observation(results, 1, "A") == da.Observation(
        da.UNAVAILABLE, "SPLIT_COVERAGE_INCOMPLETE"
    )


# ================================== round 2: P3 split-lookup coverage scope (FULL_SYMBOL_HISTORY)


FULL = ds.FULL_SYMBOL_HISTORY


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        # unfiltered lookup, explicit scope, no start date: meets the start requirement
        ({"split_coverage_scope": FULL, "split_coverage_from": None}, None),
        # explicit scope with a consistent start date
        ({"split_coverage_scope": FULL}, None),
        # explicit scope contradicted by a start after the signal session
        (
            {"split_coverage_scope": FULL, "split_coverage_from": after(D0, 1).isoformat()},
            da.O_COVERAGE_START,
        ),
        # no start and no scope: missing evidence, never a pass
        ({"split_coverage_scope": None, "split_coverage_from": None}, da.O_EVIDENCE_MISSING),
        # the coverage-through requirement is unchanged under the scope
        (
            {
                "split_coverage_scope": FULL,
                "split_coverage_from": None,
                "split_coverage_through": after(D0, 9).isoformat(),
            },
            da.O_COVERAGE_SHORT,
        ),
        (
            {
                "split_coverage_scope": FULL,
                "split_coverage_from": None,
                "split_coverage_through": None,
            },
            da.O_EVIDENCE_MISSING,
        ),
        # a verified lookup is still required under the scope
        (
            {
                "split_coverage_scope": FULL,
                "split_coverage_from": None,
                "split_lookup_verified": False,
            },
            da.O_LOOKUP_UNVERIFIED,
        ),
        (
            {
                "split_coverage_scope": FULL,
                "split_coverage_from": None,
                "split_lookup_verified": None,
            },
            da.O_LOOKUP_UNVERIFIED,
        ),
    ],
)
def test_p3_split_coverage_scope(
    tmp_path: Path, changes: dict[str, Any], expected: str | None
) -> None:
    results = Export().sessions_result(tmp_path, mutate=mutate_state(D0, "F", 10, **changes))
    if expected is None:
        assert observation(results, 1, "F") == da.Observation(da.PRESENT, None, Fraction("0.01"))
        assert results[0].usable
    else:
        assert observation(results, 1, "F") == da.Observation(da.INVALID, expected)
        assert results[0].reasons == [da.R_OUTCOME]


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("split_coverage_scope", "PARTIAL_HISTORY"),
        ("split_coverage_scope", "full_symbol_history"),
        ("split_coverage_scope", ""),
        ("split_coverage_scope", 1),
        ("split_coverage_scope", True),
        ("signal_bar_lineage_hashes", "a" * 64),
        ("signal_bar_lineage_hashes", ["A" * 64]),
        ("signal_bar_lineage_hashes", [None]),
        ("signal_bar_lineage_hashes", {"0": "a" * 64}),
    ],
)
def test_round2_new_columns_wrong_type_or_value_is_a_schema_error(
    tmp_path: Path, column: str, value: Any
) -> None:
    """Wrong types and unknown scope values stop both reads, as for every other column; the
    UNAVAILABLE row chosen here shows a stored reason does not shield a malformed column."""
    export = Export()
    cands = six()
    cands[0].outcomes[10] = ("UNAVAILABLE", "SPLIT_COVERAGE_FAILED")
    export.sessions[D0] = S(candidates=cands)
    for target in ("A", "F"):  # an UNAVAILABLE row, then a MATURED row
        mutate = mutate_state(D0, target, 10, **{column: value})
        directory = export.write(tmp_path / target, mutate=mutate)
        _main_stops(directory, tmp_path / f"{target}-out")
        _main_stops(directory, tmp_path / f"{target}-out2", "--coverage-only")


def test_round2_new_columns_are_in_the_contract() -> None:
    described = {entry["file"]: entry for entry in ds.describe()}
    columns = {c["name"]: c for c in described["outcome_states.jsonl"]["columns"]}
    assert columns["split_coverage_scope"]["kind"] == "text"
    assert columns["split_coverage_scope"]["nullable"] is True
    assert columns["split_coverage_scope"]["enum"] == ["FULL_SYMBOL_HISTORY"]
    assert columns["signal_bar_lineage_hashes"]["kind"] == "sha256_list"
    assert columns["signal_bar_lineage_hashes"]["nullable"] is True
    assert ds.SCHEMA_VERSION == "docs27-export-v3"
    assert ds.REGISTRATION_VERSION == "docs27-registration-v3"
    assert "outcome_states.jsonl" in ds.COVERAGE_FILES


# ========================================== round 2: P5 signal-bar lineage


def revised_hash(symbol: str, day: date, k: int = 1) -> str:
    return hashlib.sha256(f"bar-revision-{k}:{symbol}:{day.isoformat()}".encode()).hexdigest()


def signal_lineage(
    day: date,
    symbol: str,
    *,
    evaluation_hash: Any = ...,
    lineage: Any = ...,
    horizons: tuple[int, ...] = (1, 3, 5, 10),
) -> Any:
    """Set the evaluation's signal_bar_hash and/or the lineage on the named horizons' states."""
    eid = uid(day, symbol, *IDENTITY)

    def mutate(files: dict[str, list[dict[str, Any]]]) -> None:
        if evaluation_hash is not ...:
            row = next(r for r in files["evaluations.jsonl"] if r["evaluation_id"] == eid)
            row["signal_bar_hash"] = evaluation_hash
        if lineage is not ...:
            for row in files["outcome_states.jsonl"]:
                if row["evaluation_id"] == eid and row["horizon_sessions"] in horizons:
                    row["signal_bar_lineage_hashes"] = lineage

    return mutate


def test_p5_original_hash_is_present_and_not_counted(tmp_path: Path) -> None:
    results = Export().sessions_result(tmp_path)
    f = observation(results, 1, "F")
    assert f == da.Observation(da.PRESENT, None, Fraction("0.01"))
    assert f.revised_signal_payload is False
    assert da.coverage(results)["evaluations_with_revised_signal_payload"] == 0


def test_p5_recorded_revision_is_present_and_counted_once(tmp_path: Path) -> None:
    original, revised = bar_hash("F", D0), revised_hash("F", D0)
    mutate = signal_lineage(D0, "F", evaluation_hash=revised, lineage=[original, revised])
    results = Export().sessions_result(tmp_path / "a", mutate=mutate)
    f = next(c for c in results[0].candidates if c.symbol == "F")
    for horizon in (1, 3, 5, 10):  # four horizons, one evaluation
        assert f.observations[horizon] == da.Observation(
            da.PRESENT, None, Fraction("0.01"), revised_signal_payload=True
        )
    assert results[0].usable and results[0].difference == Fraction("0.02")
    assert da.coverage(results)["evaluations_with_revised_signal_payload"] == 1
    # a later revision in a longer lineage counts the same way
    later = revised_hash("F", D0, 2)
    mutate = signal_lineage(D0, "F", evaluation_hash=later, lineage=[original, revised, later])
    results = Export().sessions_result(tmp_path / "b", mutate=mutate)
    assert observation(results, 1, "F").revised_signal_payload is True
    assert da.coverage(results)["evaluations_with_revised_signal_payload"] == 1
    # the evaluation on the original hash with a revision on record: present, not counted
    mutate = signal_lineage(D0, "F", lineage=[original, revised])
    results = Export().sessions_result(tmp_path / "c", mutate=mutate)
    assert observation(results, 1, "F") == da.Observation(da.PRESENT, None, Fraction("0.01"))
    assert da.coverage(results)["evaluations_with_revised_signal_payload"] == 0


@pytest.mark.parametrize(
    ("evaluation_hash", "lineage", "reason"),
    [
        # in neither the original nor a recorded revision
        ("revision-2", ["original", "revision-1"], da.O_SIGNAL_BAR_MISMATCH),
        # lineage missing or empty
        ("original", None, da.O_SIGNAL_LINEAGE_MISSING),
        ("original", [], da.O_SIGNAL_LINEAGE_MISSING),
        ("revision-1", None, da.O_SIGNAL_LINEAGE_MISSING),
        # element 0 is not the outcome's first source-bar hash
        ("revision-1", ["revision-1"], da.O_SIGNAL_LINEAGE_NOT_ORIGINAL),
        ("revision-1", ["revision-1", "original"], da.O_SIGNAL_LINEAGE_NOT_ORIGINAL),
        ("original", ["other-symbol"], da.O_SIGNAL_LINEAGE_NOT_ORIGINAL),
        # a repeated hash
        ("original", ["original", "original"], da.O_SIGNAL_LINEAGE_DUPLICATE),
        ("revision-1", ["original", "revision-1", "revision-1"], da.O_SIGNAL_LINEAGE_DUPLICATE),
    ],
)
def test_p5_lineage_faults_are_invalid(
    tmp_path: Path, evaluation_hash: str, lineage: list[str] | None, reason: str
) -> None:
    names = {
        "original": bar_hash("F", D0),
        "revision-1": revised_hash("F", D0, 1),
        "revision-2": revised_hash("F", D0, 2),
        "other-symbol": bar_hash("E", D0),
    }
    mutate = signal_lineage(
        D0,
        "F",
        evaluation_hash=names[evaluation_hash],
        lineage=None if lineage is None else [names[n] for n in lineage],
    )
    results = Export().sessions_result(tmp_path, mutate=mutate)
    assert observation(results, 1, "F") == da.Observation(da.INVALID, reason)
    assert not results[0].usable and results[0].reasons == [da.R_OUTCOME]
    assert results[1].usable
    assert da.coverage(results)["evaluations_with_revised_signal_payload"] == 0


@pytest.mark.parametrize(
    ("lineage", "reason"),
    [
        # otherwise valid lineage (the fixture's [original]; and with a recorded revision)
        (..., da.O_SIGNAL_BAR_MISMATCH),
        (["original", "revision-1"], da.O_SIGNAL_BAR_MISMATCH),
        # missing or empty lineage
        (None, da.O_SIGNAL_LINEAGE_MISSING),
        ([], da.O_SIGNAL_LINEAGE_MISSING),
        # a repeated hash
        (["original", "original"], da.O_SIGNAL_LINEAGE_DUPLICATE),
        (["e", "e"], da.O_SIGNAL_LINEAGE_DUPLICATE),
    ],
)
def test_p5_null_evaluation_hash_is_invalid(tmp_path: Path, lineage: Any, reason: str) -> None:
    """GPT round 3 (P5): a null evaluation hash cannot be shown to lie in the recorded lineage,
    so it is INVALID; the lineage is still examined first, so its own faults are reported."""
    names = {
        "original": bar_hash("F", D0),
        "revision-1": revised_hash("F", D0, 1),
        "e": "e" * 64,
    }
    if isinstance(lineage, list):
        lineage = [names[n] for n in lineage]
    mutate = signal_lineage(D0, "F", evaluation_hash=None, lineage=lineage)
    results = Export().sessions_result(tmp_path, mutate=mutate)
    f = next(c for c in results[0].candidates if c.symbol == "F")
    for horizon in (1, 3, 5, 10):
        assert f.observations[horizon] == da.Observation(da.INVALID, reason)
    assert not results[0].usable and results[0].reasons == [da.R_OUTCOME]
    assert results[1].usable
    assert da.coverage(results)["evaluations_with_revised_signal_payload"] == 0


def test_p5_round3_reproduction_null_evaluation_hash_fortieth_session(tmp_path: Path) -> None:
    """GPT round 3 reproduction: a primary-group (narrowest) candidate of the fortieth session
    whose evaluation signal_bar_hash is null. v3 admitted it unexamined and read 40 usable
    sessions and LEARNING SIGNAL."""
    day = WINDOW[39]
    mutate = signal_lineage(day, "A", evaluation_hash=None)
    result = run_full(forty(), tmp_path / "bad", mutate=mutate)
    primary = result["primary"]
    assert (primary["usable_sessions"], primary["classification"]) == (39, da.INCOMPLETE)
    assert result["coverage"]["sessions"][39]["ten_session_outcome_states_by_group"]["group_0"] == {
        "PRESENT": 1,
        f"INVALID:{da.O_SIGNAL_BAR_MISMATCH}": 1,
    }
    assert result["coverage"]["evaluations_with_revised_signal_payload"] == 0
    # coverage mode reads the same metadata and reaches the same count
    directory = forty().write(tmp_path / "bad-cov", mutate=mutate)
    assert run_coverage(directory, tmp_path / "bad-cov-out")["coverage"]["usable_sessions"] == 39
    # the evaluation's hash restored: forty usable sessions again
    restored = signal_lineage(day, "A", evaluation_hash=bar_hash("A", day))
    primary = run_full(forty(), tmp_path / "good", mutate=restored)["primary"]
    assert (primary["usable_sessions"], primary["classification"]) == (40, da.LEARNING_SIGNAL)


@pytest.mark.parametrize(
    "changes",
    [
        {"signal_bar_lineage_hashes": None},
        {"signal_bar_lineage_hashes": []},
        {"signal_bar_lineage_hashes": ["e" * 64, "e" * 64]},
        {"signal_bar_lineage_hashes": [revised_hash("A", D0)]},
        {"split_coverage_scope": None, "split_coverage_from": None},
        {"split_coverage_scope": FULL, "split_coverage_from": after(D0, 3).isoformat()},
        {"bars_first_stored_through": after(D0, 13).isoformat()},
    ],
)
def test_round2_unavailable_keeps_stored_reason_whatever_the_new_fields(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    export = Export()
    cands = six()
    cands[0].outcomes[10] = ("UNAVAILABLE", "SPLIT_COVERAGE_FAILED")
    export.sessions[D0] = S(candidates=cands)
    results = export.sessions_result(tmp_path, mutate=mutate_state(D0, "A", 10, **changes))
    assert observation(results, 1, "A") == da.Observation(da.UNAVAILABLE, "SPLIT_COVERAGE_FAILED")


@pytest.mark.parametrize("lineage", [..., None, [], ["e" * 64, "e" * 64]])
def test_p5_unavailable_keeps_stored_reason_with_null_evaluation_hash(
    tmp_path: Path, lineage: Any
) -> None:
    """The null evaluation hash is checked only on MATURED rows: an UNAVAILABLE row keeps its
    stored reason, whatever its lineage holds."""
    export = Export()
    cands = six()
    cands[0].outcomes[10] = ("UNAVAILABLE", "SPLIT_COVERAGE_FAILED")
    export.sessions[D0] = S(candidates=cands)
    mutate = signal_lineage(D0, "A", evaluation_hash=None, lineage=lineage, horizons=(10,))
    results = export.sessions_result(tmp_path, mutate=mutate)
    assert observation(results, 1, "A") == da.Observation(da.UNAVAILABLE, "SPLIT_COVERAGE_FAILED")


def test_p5_revised_payload_count_in_both_modes(tmp_path: Path) -> None:
    """The count is a coverage count: the same in coverage mode and the terminal read, with no
    price or return attached; coverage mode still opens only COVERAGE_FILES."""
    export = forty()
    mutates = [
        signal_lineage(
            WINDOW[k],
            symbol,
            evaluation_hash=revised_hash(symbol, WINDOW[k]),
            lineage=[bar_hash(symbol, WINDOW[k]), revised_hash(symbol, WINDOW[k])],
        )
        for k, symbol in ((0, "A"), (0, "C"), (7, "F"), (50, "B"))  # 50: a five-candidate day
    ]

    def mutate(files: dict[str, list[dict[str, Any]]]) -> None:
        for m in mutates:
            m(files)

    directory = export.write(tmp_path / "export", mutate=mutate)
    full = da.run(directory, directory / "registration.json", tmp_path / "o1", coverage_only=False)
    full_result = json.loads(full[0].read_text())
    _garble_return_bearing(directory)
    cov_result = run_coverage(directory, tmp_path / "o2")
    # three grouped evaluations (the middle-group C included); the ungrouped day is not observed
    assert full_result["coverage"]["evaluations_with_revised_signal_payload"] == 3
    assert cov_result["coverage"]["evaluations_with_revised_signal_payload"] == 3
    assert full_result["primary"]["usable_sessions"] == 40
    assert set(cov_result["provenance"]["files_opened"]) == set(ds.COVERAGE_FILES)
    assert (
        "grouped evaluations with at least one PRESENT outcome on a revised signal payload: 3"
        in full[1].read_text()
    )
    for key in ("usable_sessions", "sessions_by_primary_reason", "grouped_sessions"):
        assert cov_result["coverage"][key] == full_result["coverage"][key]


# ========================================== B4: coverage mode reads no return-bearing row


def _interim() -> Export:
    export = Export()
    export.cut, export.cut_id, export.terminal = WINDOW[60], "interim-60", False
    export.registration = registration(terminal_data_cut=None)
    return export


def test_b4_coverage_without_return_bearing_files(tmp_path: Path) -> None:
    reference = run_coverage(_interim().write(tmp_path / "ref"), tmp_path / "o0")
    # (1) not written and not listed in the manifest
    export = _interim()
    export.omit = set(ds.RETURN_BEARING_FILES)
    absent = run_coverage(export.write(tmp_path / "absent"), tmp_path / "o1")
    # (2) listed in the manifest, absent on disk
    directory = _interim().write(tmp_path / "deleted")
    for name in ds.RETURN_BEARING_FILES:
        (directory / name).unlink()
    deleted = run_coverage(directory, tmp_path / "o2")
    # (3) present but garbage, so the manifest hashes do not match: never even hashed
    directory = _interim().write(tmp_path / "garbage")
    _garble_return_bearing(directory)
    garbage = run_coverage(directory, tmp_path / "o3")
    # (4) unreadable (a directory where the file should be)
    directory = _interim().write(tmp_path / "unreadable")
    for name in ds.RETURN_BEARING_FILES:
        (directory / name).unlink()
        (directory / name).mkdir()
    unreadable = run_coverage(directory, tmp_path / "o4")
    for result in (absent, deleted, garbage, unreadable):
        assert result["coverage"] == reference["coverage"]
        assert set(result["provenance"]["files_opened"]) == set(ds.COVERAGE_FILES)
    assert reference["coverage"]["usable_sessions"] == 51


def test_b4_terminal_read_needs_every_return_bearing_file(tmp_path: Path) -> None:
    export = Export()
    export.omit = {"plans.jsonl"}
    directory = export.write(tmp_path / "export")
    with pytest.raises(ds.ExportError, match="plans.jsonl: not listed"):
        da.run(directory, directory / "registration.json", tmp_path / "out", coverage_only=False)


def _meta_fault(kind: str) -> Any:
    eid = uid(D0, "A", *IDENTITY)

    def mutate(files: dict[str, list[dict[str, Any]]]) -> None:
        meta = files["outcome_meta.jsonl"]
        row = next(r for r in meta if r["evaluation_id"] == eid and r["horizon_sessions"] == 10)
        if kind == "drop":
            meta.remove(row)
        elif kind == "extra":
            files["outcomes.jsonl"].remove(
                next(
                    r
                    for r in files["outcomes.jsonl"]
                    if r["evaluation_id"] == eid and r["horizon_sessions"] == 10
                )
            )
        elif kind == "created":
            row["created_at"] = ts(after(D0, 10), 23)
        else:
            row["source_bar_hashes"] = bar_hashes("B", D0, 10)

    return mutate


@pytest.mark.parametrize("kind", ["drop", "extra", "created", "hashes"])
def test_b4_projection_disagreeing_with_outcomes_is_a_data_fault(tmp_path: Path, kind: str) -> None:
    directory = Export().write(tmp_path / "export", mutate=_meta_fault(kind))
    with pytest.raises(ds.ExportError, match="outcome_meta.jsonl"):
        da.run(directory, directory / "registration.json", tmp_path / "out", coverage_only=False)
    assert not (tmp_path / "out").exists()


def test_b4_projection_carries_no_price_or_return() -> None:
    described = {entry["file"]: entry for entry in ds.describe()}
    meta = {c["name"] for c in described["outcome_meta.jsonl"]["columns"]}
    outcome = {c["name"] for c in described["outcomes.jsonl"]["columns"]}
    assert meta < outcome
    assert outcome - meta == {"signal_close", "horizon_close", "close_return"}
    for name in ds.COVERAGE_FILES:
        assert described[name]["return_bearing"] is False
        columns = {c["name"] for c in described[name]["columns"]}
        assert not columns & {"close_return", "horizon_close", "realized_r", "close"}, name
    assert {n for n, e in described.items() if e["return_bearing"]} == set(ds.RETURN_BEARING_FILES)


# ============================================================ interim calendar prefix


def _prefix(k: int, cut: date) -> Export:
    export = Export()
    export.calendar_sessions = k
    export.cut, export.cut_id, export.terminal = cut, "interim", False
    export.registration = registration(terminal_data_cut=None)
    export.omit = set(ds.RETURN_BEARING_FILES)
    return export


def test_interim_calendar_prefix_is_accepted_by_coverage_only(tmp_path: Path) -> None:
    result = run_coverage(_prefix(42, WINDOW[30]).write(tmp_path / "export"), tmp_path / "out")
    cov = result["coverage"]
    assert cov["calendar_sessions_supplied"] == 42
    assert cov["sessions_not_yet_scheduled"] == 126 - 42
    assert cov["sessions_by_primary_reason"][da.R_NOT_SCHEDULED] == 84
    assert cov["sessions_by_primary_reason"][da.R_AFTER_CUT] == 42 - 31
    assert cov["usable_sessions"] == 31 - 10  # tenth session after 21..31 lies beyond the cut
    assert cov["sessions"][125]["signal_session"] is None
    # a horizon beyond the supplied calendar is immature, never invented
    states = cov["sessions"][30]["ten_session_outcome_states_by_group"]["group_0"]
    assert states == {da.IMMATURE: 2}


def test_interim_calendar_prefix_refused_by_the_terminal_read(tmp_path: Path) -> None:
    export = _prefix(42, WINDOW[30])
    export.omit = set()
    export.terminal, export.cut_id = True, "terminal"
    export.registration = registration(
        terminal_data_cut={"cut_id": "terminal", "cut_session": WINDOW[30].isoformat()}
    )
    directory = export.write(tmp_path / "export")
    _garble_return_bearing(directory)
    with pytest.raises(da.RefusedError, match="calendar"):
        da.run(directory, directory / "registration.json", tmp_path / "out", coverage_only=False)


@pytest.mark.parametrize("fault", ["cut_outside", "gap"])
def test_interim_calendar_prefix_must_be_contiguous_and_hold_the_cut(
    tmp_path: Path, fault: str
) -> None:
    export = _prefix(20, WINDOW[10])

    def mutate(files: dict[str, list[dict[str, Any]]]) -> None:
        if fault == "gap":
            files["calendar.jsonl"].pop(5)
        else:
            files["calendar.jsonl"][:] = files["calendar.jsonl"][:8]

    directory = export.write(tmp_path / "export", mutate=mutate)
    _main_stops(directory, tmp_path / "out", "--coverage-only")


# =============================================== signal close (nonblocking) and adversarial


def test_signal_close_missing_excludes_member_from_atr_characteristic(tmp_path: Path) -> None:
    export = Export()
    cands = six()
    cands[0].signal_close = None
    export.sessions[WINDOW[0]] = S(candidates=cands)
    chars = run_full(export, tmp_path)["descriptive"]["characteristics"]
    g0 = chars["atr14_over_signal_close"]["group_0"]
    assert g0["members_without_value"] == 1
    assert g0["mean_of_session_means"] == "0.020000000000000"


@pytest.mark.parametrize(
    ("name", "field_name"),
    [("outcome_states.jsonl", "recorded_at"), ("outcome_meta.jsonl", "created_at")],
)
def test_adversarial_row_stamped_after_the_snapshot_is_a_data_fault(
    tmp_path: Path, name: str, field_name: str
) -> None:
    def late(files: dict[str, list[dict[str, Any]]]) -> None:
        files[name][0][field_name] = ts(MATURITY + timedelta(days=30))

    directory = Export().write(tmp_path / "export", mutate=late)
    _main_stops(directory, tmp_path / "out", "--coverage-only")


def test_adversarial_completion_criterion_pin_cannot_be_pending(tmp_path: Path) -> None:
    path = tmp_path / "registration.json"
    path.write_text(json.dumps(registration(cut_completion_criterion="pending registration")))
    with pytest.raises(ds.ExportError, match="cut_completion_criterion"):
        da.load_registration(path)


def test_adversarial_outcome_row_for_an_immature_horizon_is_invalid(tmp_path: Path) -> None:
    export = _interim()
    export.omit = set()

    def premature(files: dict[str, list[dict[str, Any]]]) -> None:
        row = next(
            r
            for r in files["outcome_meta.jsonl"]
            if r["evaluation_id"] == uid(WINDOW[1], "A", *IDENTITY) and r["horizon_sessions"] == 10
        )
        clone = {**row, "evaluation_id": uid(WINDOW[55], "A", *IDENTITY)}
        files["outcome_meta.jsonl"].append(clone)

    results = export.sessions_result(tmp_path, with_values=False, mutate=premature)
    assert observation(results, 56, "A") == da.Observation(da.INVALID, "ROW_FOR_IMMATURE_HORIZON")


def test_adversarial_manifest_may_not_list_unknown_files(tmp_path: Path) -> None:
    directory = Export().write(tmp_path / "export")
    manifest = json.loads((directory / ds.MANIFEST_NAME).read_text())
    manifest["files"]["extra.jsonl"] = {"sha256": "0" * 64, "rows": 0}
    (directory / ds.MANIFEST_NAME).write_text(json.dumps(manifest))
    _main_stops(directory, tmp_path / "out", "--coverage-only")


def test_adversarial_close_at_before_any_possible_close_is_a_data_fault(tmp_path: Path) -> None:
    """A close_at labelled at 10:00 New York on the cut session would let a snapshot taken
    before the real close pass the completion chain."""

    def early(files: dict[str, list[dict[str, Any]]]) -> None:
        row = next(r for r in files["calendar.jsonl"] if r["session_date"] == MATURITY.isoformat())
        row["close_at"] = ts(MATURITY, 14)  # 10:00 New York (EDT)

    export = forty()
    export.snapshot = ts(MATURITY, 15)
    export.completion = {"criterion": CRITERION, "maturation_completed_utc": ts(MATURITY, 15)}
    directory = export.write(tmp_path / "export", mutate=early)
    _main_stops(directory, tmp_path / "out")
    # 13:00 New York (an early-close day) is a possible close
    assert da.EARLIEST_CLOSE_HOUR == 13
