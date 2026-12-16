"""docs/27 stop-distance learning study: analysis code on synthetic exports only.

Test names carry the docs/27 section 3.3 fixture number where one applies
(``test_fixture01_*`` .. ``test_fixture09_*``); the rest name the rule they pin. Every row is
built here: synthetic symbols, synthetic prices, no database, no network, no real export.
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
from typing import Any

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
    out, day = [], start
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


DATES = _weekdays(date(2027, 1, 4), 126 + 12)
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


def uid(*parts: object) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "docs27-test:" + ":".join(map(str, parts))))


def ts(day: date, hour: int = 21) -> str:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC).isoformat()


def after(day: date, steps: int) -> date:
    return DATES[DATES.index(day) + steps]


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
    signal_close: str = "100"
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
        "registration_version": "docs27-registration-v1",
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

    def rows(self) -> dict[str, list[dict[str, Any]]]:
        files: dict[str, list[dict[str, Any]]] = {name: [] for name in ds.FILES}
        for day in DATES:
            position = WINDOW.index(day) + 1 if day in WINDOW else None
            files["calendar.jsonl"].append({"session_date": day.isoformat(), "position": position})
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
                "deployed_revision_at_signal": "rev-a",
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
                "completeness_module_blob": "b" * 40,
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
                    self._outcome(files, eid, day, horizon, spec_value)
        return files

    def _outcome(
        self, files: dict[str, list[dict[str, Any]]], eid: str, day: date, horizon: int, value: Any
    ) -> None:
        if value is None or after(day, horizon) > self.cut:
            return
        state = {
            "evaluation_id": eid,
            "horizon_sessions": horizon,
            "state": "MATURED",
            "reason": None,
            "adjustment_basis": BASIS,
            "split_lookup_id": "lookup",
            "split_coverage_through": after(day, horizon).isoformat(),
            "close_revision_count": 0,
            "evidence_cutoff": ts(self.cut),
            "deployed_revision_at_materialisation": "rev-b",
            "recorded_at": ts(after(day, horizon), 22),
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
        files["outcomes.jsonl"].append(
            {
                "outcome_id": uid("outcome", eid, horizon),
                "evaluation_id": eid,
                "horizon_sessions": horizon,
                "basis": "SIGNAL_CLOSE_MARK_TO_MARKET",
                "signal_session": day.isoformat(),
                "observed_through_session": after(day, steps).isoformat(),
                "signal_close": "100",
                "horizon_close": str(Decimal(100) * (1 + Decimal(value))),
                "close_return": value,
                "created_at": ts(after(day, steps), 22),
                "source_bar_hashes": None,
            }
        )

    # ------------------------------------------------------------------ files
    def write(self, directory: Path, *, mutate: Any = None) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        files = self.rows()
        if mutate is not None:
            mutate(files)
        manifest_files = {}
        for name, rows in files.items():
            spec = ds.FILES[name]
            rows = sorted(rows, key=lambda r, k=spec.sort_key: tuple(r[c] for c in k))
            data = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows).encode()
            (directory / name).write_bytes(data)
            manifest_files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "rows": len(rows)}
        manifest = {
            "schema_version": ds.SCHEMA_VERSION,
            "snapshot_utc": ts(self.cut, 23),
            "planned_extraction_utc": None,
            "query_commit": "f" * 40,
            "data_cut": {
                "cut_id": self.cut_id,
                "cut_session": self.cut.isoformat(),
                "terminal": self.terminal,
            },
            "files": manifest_files,
        }
        (directory / ds.MANIFEST_NAME).write_text(json.dumps(manifest))
        (directory / "registration.json").write_text(json.dumps(self.registration))
        return directory

    def load(self, tmp: Path) -> tuple[da.Calendar, dict[str, Any], da.Registration]:
        directory = self.write(tmp / "export")
        manifest, files = ds.load_export(directory, ds.ALL_FILES)
        reg = da.load_registration(directory / "registration.json")
        calendar = da.validate_export(manifest, files, reg, full=False)
        return calendar, files, reg

    def sessions_result(self, tmp: Path, *, with_values: bool = True) -> list[da.SessionResult]:
        calendar, files, reg = self.load(tmp)
        return da.build_sessions(calendar, files, reg, with_values=with_values)


def run_full(export: Export, tmp: Path) -> dict[str, Any]:
    directory = export.write(tmp / "export")
    json_path, _ = da.run(
        directory, directory / "registration.json", tmp / "out", coverage_only=False
    )
    return json.loads(json_path.read_text())


def first(results: list[da.SessionResult]) -> da.SessionResult:
    return results[0]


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
    defined, undefined = [], 0
    for r in range(plan.resamples):
        picked = [values[i] for i in resample_indices(plan, r) if values[i] is not None]
        if picked:
            defined.append(sum(picked, Fraction(0)) / len(picked))
        else:
            undefined += 1
    return undefined, 2 * observed - nearest_rank_quantile(defined, Fraction(95, 100))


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
        ("outcomes.jsonl", lambda b: b.split(b"\n")[0] + b"\n" + b),  # duplicate row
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
