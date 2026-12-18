"""W-47 Part A unit tests: the CP1-4 Kill 2 evaluator, population and governor cases.

Fixtures k01-k15 of docs/reviews/2026-12-14-w47-kill-record-design.md A7, plus the
governor's case table (A4) and 14.1 item 1 with fakes. Synthetic data only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from swing_trading_assistant import scorecard
from swing_trading_assistant.exit_comparison import (
    CLOSED_TRADE_FILLS_SQL,
    collect_exit_comparison,
)
from swing_trading_assistant.strategy import checkpoint_kill as ck
from swing_trading_assistant.strategy import paper_autopilot, promotion

D = Decimal
T0 = datetime(2055, 3, 1, 15, tzinfo=UTC)
V1 = "00000000-0000-0000-0000-0000000000a1"
V2 = "00000000-0000-0000-0000-0000000000a2"


def _pid(number: int) -> str:
    return str(uuid.UUID(int=number + 1000))


def _rows(values: list[Decimal | None], *, start: int = 0, version: str = V1,
          reasons: tuple[str, ...] = ("PAPER_PERFORMANCE_NO_EXIT_FILLS",)) -> list[ck.Kill2Row]:
    return [
        ck.Kill2Row(_pid(start + index), T0 + timedelta(minutes=start + index), version, value,
                    () if value is not None else reasons)
        for index, value in enumerate(values)
    ]


# --- the evaluator -----------------------------------------------------------------


def test_k01_equality_at_minus_0_10_does_not_trigger() -> None:
    assessment = ck.assess_kill2(_rows([D("-0.1")] * 100))
    assert assessment.reading_100 is not None
    assert assessment.reading_100.status == ck.PASS
    assert assessment.reading_100.average_r == D("-0.1")
    assert assessment.first_breach is None and assessment.current == ck.PASS


def test_k02_strictly_below_at_100_triggers() -> None:
    values = [D("-0.1")] * 99 + [D("-0.100000000001")]
    assessment = ck.assess_kill2(_rows(values))
    assert assessment.first_breach is not None and assessment.first_breach.n == 100
    assert assessment.reading_100 is not None and assessment.reading_100.status == ck.BREACH
    # Full precision: never rounded before the comparison.
    assert assessment.first_breach.cumulative_r == D("-10.000000000001")
    assert assessment.first_breach.average_r < D("-0.10")
    assert assessment.current == ck.BREACH


def test_k03_ninety_nine_closes_never_assessed() -> None:
    assessment = ck.assess_kill2(_rows([D("-1")] * 99))
    assert assessment.current == ck.BELOW_THRESHOLD
    assert assessment.reading_100 is None and assessment.reading_100_unknown is None
    assert assessment.first_breach is None


def test_k04_first_breach_kept_inside_a_batch() -> None:
    values = [D("-0.1")] * 102 + [D("-0.2"), D("1"), D("1"), D("1")]
    rows = _rows(values[:100])
    rows += _rows(values[100:], start=100, version=V2)  # 101-106 arrive in one cycle
    assessment = ck.assess_kill2(rows)
    breach = assessment.first_breach
    assert breach is not None and breach.n == 103
    assert breach.plan_id == _pid(102)
    assert breach.closed_at == T0 + timedelta(minutes=102)
    assert breach.strategy_version_id == V2
    # Recovered by 106, the breach stands.
    assert assessment.latest is not None and assessment.latest.n == 106
    assert assessment.latest.status == ck.PASS and assessment.current == ck.BREACH


def test_k05_tie_on_closed_at_breaks_by_plan_id() -> None:
    rows = _rows([D("-0.1")] * 98)
    tied = [ck.Kill2Row(_pid(500), T0 + timedelta(days=1), V1, D("-0.6")),
            ck.Kill2Row(_pid(400), T0 + timedelta(days=1), V1, D("0.3"))]
    one = ck.assess_kill2(rows + tied)
    other = ck.assess_kill2(rows + tied[::-1])
    assert one == other
    # Plan 400 sorts first (99th), plan 500 is trade 100 and breaches.
    assert one.rows[98].plan_id == _pid(400)
    assert one.first_breach is not None and one.first_breach.plan_id == _pid(500)
    assert one.prefix_hash(100) == other.prefix_hash(100)


def test_k06_later_profits_do_not_erase() -> None:
    values = [D("-0.1")] * 99 + [D("-0.2")]
    breached = ck.assess_kill2(_rows(values))
    later = ck.assess_kill2(_rows(values + [D("5")] * 10))
    assert breached.first_breach == later.first_breach
    assert later.current == ck.BREACH and later.latest is not None
    assert later.latest.status == ck.PASS
    # The persisted row is append-only (Postgres: k06 in test_w47_kill2_postgres).


def _fill_rows(plan: str, fills: list[tuple[str, str, str, int]], *, stop: str = "95",
               closed: datetime = T0, version: str = V1,
               broker_order_filled: bool | None = None) -> list[dict[str, Any]]:
    """fills: (purpose, quantity, price, minute offset)."""
    if not fills:
        return [{"plan_id": plan, "initial_stop": stop, "strategy_version_id": version,
                 "lifecycle_closed_at": closed, "fill_id": None, "broker": None,
                 "quantity": None, "price": None, "executed_at": None, "purpose": None,
                 "broker_order_filled": bool(broker_order_filled)}]
    return [
        {"plan_id": plan, "initial_stop": stop, "strategy_version_id": version,
         "lifecycle_closed_at": closed, "fill_id": f"{plan}-{index}", "broker": "ALPACA_PAPER",
         "quantity": quantity, "price": price,
         "executed_at": closed - timedelta(days=1) + timedelta(minutes=offset),
         "purpose": purpose,
         "broker_order_filled": True if broker_order_filled is None else broker_order_filled}
        for index, (purpose, quantity, price, offset) in enumerate(fills)
    ]


def test_k07_partial_fill_counts_once() -> None:
    rows = _fill_rows(_pid(1), [
        ("ENTRY", "5", "100", 0),
        ("ENSURE_PROTECTIVE_STOP", "2", "95", 10),
        ("EXIT_SUBMIT_MARKET_SELL", "3", "110", 20),
    ])
    population = ck.population_from_rows(rows)
    assert len(population.rows) == 1
    # (2 x -5 + 3 x 10) / (5 x 5) = 0.8 R
    assert population.rows[0].r == D("0.800000000000")


def test_k08_population_spans_versions_and_stores_both_identities() -> None:
    rows = _fill_rows(_pid(1), [("ENTRY", "10", "100", 0), ("EXIT_SUBMIT_MARKET_SELL",
                                                              "10", "99", 5)], version=V1)
    rows += _fill_rows(_pid(2), [("ENTRY", "10", "100", 0), ("EXIT_SUBMIT_MARKET_SELL",
                                                              "10", "99", 5)], version=V2,
                       closed=T0 + timedelta(hours=1))
    population = ck.population_from_rows(rows)
    assert [row.strategy_version_id for row in population.rows] == [V1, V2]
    # The active identity (latest activation row) is stored beside the triggering
    # plan's own version.
    session = _RecordingSession()
    active = {"strategy_version_id": uuid.UUID(V2), "version": "v2", "parameter_hash": "p" * 64,
              "activation_event_id": uuid.uuid4()}
    reading = ck.assess_kill2(population.rows).latest
    assert reading is not None
    ck._insert_record(session, active=active, now=T0, kind=ck.KIND_READING_100,
                      reading=reading, status=ck.PASS, unknown_reasons=(), key="k")
    params = session.params[-1]
    assert params["triggering_version"] == uuid.UUID(V2)
    assert params["strategy_version_id"] == uuid.UUID(V2)
    assert params["strategy_version"] == "v2"
    assert params["detected_at"] == T0 and params["closed_at"].tzinfo is not None


def _population_values(count: int, value: str, *, missing_at: int | None = None,
                       ) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for index in range(count):
        exit_price = str(D("100") + D("5") * D(value))
        fills = [("ENTRY", "10", "100", 0)]
        if index != missing_at:
            fills.append(("EXIT_SUBMIT_MARKET_SELL", "10", exit_price, 5))
        rows += _fill_rows(_pid(index), fills, closed=T0 + timedelta(minutes=index))
    return rows


def test_k09_missing_exit_fill_is_unknown_not_skipped() -> None:
    population = ck.population_from_rows(_population_values(120, "0.2", missing_at=49))
    assert len(population.rows) == 120 and not population.never_filled
    assessment = ck.assess_kill2(population.rows)
    gap = assessment.first_gap
    assert gap is not None and gap.position == 50 and gap.plan_id == _pid(49)
    assert gap.reasons == ("PAPER_PERFORMANCE_NO_EXIT_FILLS",)
    assert gap.missing_plan_ids == (_pid(49),)
    # The mean is not computed over the rest: UNKNOWN, no resolved 100-trade reading.
    assert assessment.current == ck.UNKNOWN and assessment.reading_100 is None
    assert assessment.reading_100_unknown is not None
    assert assessment.latest is not None and assessment.latest.n == 49


def test_k10_counterfactual_failure_does_not_drop_the_plan() -> None:
    fills = [
        {"plan_id": _pid(1), "symbol": "AAA", "initial_stop": "95", "exit_policy": None,
         "fixed_atr14": "2", "quantity": "10", "price": "100",
         "executed_at": (T0 - timedelta(days=1)).isoformat(), "purpose": "ENTRY"},
        {"plan_id": _pid(1), "symbol": "AAA", "initial_stop": "95", "exit_policy": None,
         "fixed_atr14": "2", "quantity": "10", "price": "105",
         "executed_at": T0.isoformat(), "purpose": "EXIT_SUBMIT_MARKET_SELL"},
    ]

    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        return fills if sql == CLOSED_TRADE_FILLS_SQL else []  # no bars: replay fails

    assert collect_exit_comparison(run, as_of=T0).excluded == 1
    population = ck.population_from_rows(_fill_rows(_pid(1), [
        ("ENTRY", "10", "100", 0), ("EXIT_SUBMIT_MARKET_SELL", "10", "105", 5)]))
    assert [row.r for row in population.rows] == [D("1.000000000000")]


def test_k11_constants_shared_with_scorecard() -> None:
    assert ck.AVERAGE_R_FLOOR is scorecard.AVERAGE_R_FLOOR == D("-0.10")
    assert ck.AVERAGE_R_FLOOR_TRADES is scorecard.AVERAGE_R_FLOOR_TRADES == 100
    assert scorecard.NO_EDGE_TRADES == 150
    value = {"b": [1, D("2.5")], "a": "x"}
    assert ck._hash_json(value) == promotion._hash_json(value)
    assert ck._json(value) == promotion._json(value)


def test_k12_never_filled_plan_excluded_without_unknown() -> None:
    rows = _population_values(100, "0.2") + _fill_rows(_pid(999), [], broker_order_filled=False)
    population = ck.population_from_rows(rows)
    assert population.never_filled == (_pid(999),)
    assert len(population.rows) == 100
    assessment = ck.assess_kill2(population.rows)
    assert assessment.first_gap is None and assessment.current == ck.PASS


def test_k13_contradictory_evidence_is_unknown() -> None:
    exit_only = _fill_rows(_pid(1), [("EXIT_SUBMIT_MARKET_SELL", "10", "105", 5)])
    over_exit = _fill_rows(_pid(2), [("ENTRY", "5", "100", 0),
                                     ("EXIT_SUBMIT_MARKET_SELL", "10", "105", 5)])
    filled_order_no_fill = _fill_rows(_pid(3), [], broker_order_filled=True)
    for rows in (exit_only, over_exit, filled_order_no_fill):
        population = ck.population_from_rows(rows)
        assert not population.never_filled
        assert [(row.r, row.reasons) for row in population.rows] == [
            (None, (ck.KILL2_EVIDENCE_CONTRADICTORY,))]


def test_k14_missing_r_never_encoded_as_zero() -> None:
    missing = _rows([D("0.1"), None])
    zero = _rows([D("0.1"), D("0")])
    canonical = ck.canonical_evidence(missing)
    assert canonical["policy"] == "cp1-4-kill2-v1"
    assert canonical["rows"][1][2] == {"missing": ["PAPER_PERFORMANCE_NO_EXIT_FILLS"]}
    assert canonical["rows"][0][2] == "0.1"
    assert ck.evidence_hash(missing) != ck.evidence_hash(zero)


def test_k15_scorecard_kill2_kill3_use_the_kill2_population() -> None:
    population_rows = _population_values(150, "-0.2")
    population_rows[-2:] = []  # 149 plans ...
    population_rows += _fill_rows(_pid(700), [  # ... plus one whose replay would fail
        ("ENTRY", "10", "100", 0), ("EXIT_SUBMIT_MARKET_SELL", "10", "99", 5)],
        closed=T0 + timedelta(days=2))
    breach = {"triggering_trade_count": 100, "triggering_plan_id": _pid(99),
              "triggering_closed_at": T0, "detected_at": T0, "cumulative_r": D("-20"),
              "average_r": D("-0.2"), "evidence_hash": "e" * 64}

    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        if sql == ck.KILL2_POPULATION_SQL:
            return population_rows
        if sql == scorecard.KILL2_STORED_BREACH_SQL:
            return [breach]
        raise AssertionError(sql)

    summary = scorecard.kill2_trade_summary(run, T0 + timedelta(days=3))
    assert summary is not None and summary["closed"] == 150
    flags = scorecard.safety_flags(None, (), summary)
    assert flags.average_r_below_floor.triggered is True
    assert flags.average_r_below_floor.inputs["first_breach"]["recorded"] is True
    assert flags.no_edge_after_many_trades.triggered is True  # Kill 3 on the same 150
    assert flags.no_edge_after_many_trades.inputs["closed_trades"] == 150

    # The stored breach is shown after the latest average recovered above the floor.
    recovered = _population_values(130, "0.5")
    summary = scorecard.kill2_trade_summary(
        lambda sql, params: recovered if sql == ck.KILL2_POPULATION_SQL else [breach],
        T0 + timedelta(days=3),
    )
    assert summary is not None and D(summary["average_r"]) > D("-0.10")
    kill2 = scorecard.safety_flags(None, (), summary).average_r_below_floor
    assert kill2.triggered is True and kill2.inputs["closed_trades"] == 100
    line = scorecard._flag_line(kill2)
    assert "later trades do not erase it" in line

    # A gap at or above 100 makes both readings UNKNOWN, as in the governor.
    gapped = _population_values(160, "0.5", missing_at=3)
    summary = scorecard.kill2_trade_summary(
        lambda sql, params: gapped if sql == ck.KILL2_POPULATION_SQL else [],
        T0 + timedelta(days=3),
    )
    flags = scorecard.safety_flags(None, (), summary)
    assert flags.average_r_below_floor.status == "UNKNOWN"
    assert flags.no_edge_after_many_trades.status == "UNKNOWN"
    # An unreadable breach record is UNKNOWN, never "no breach".
    clean = _population_values(110, "0.5")

    def unreadable(sql: str, params: Any) -> list[dict[str, Any]]:
        if sql == ck.KILL2_POPULATION_SQL:
            return clean
        raise RuntimeError("relation missing")

    assert scorecard.safety_flags(
        None, (), scorecard.kill2_trade_summary(unreadable, T0 + timedelta(days=3)),
    ).average_r_below_floor.status == "UNKNOWN"


# --- the governor's kill and hard-freeze step (A4 table), with fakes ---------------


class _RecordingSession:
    def __init__(self) -> None:
        self.params: list[dict[str, Any]] = []

    def execute(self, statement: object, params: dict[str, Any] | None = None) -> Any:
        self.params.append(dict(params or {}))
        identifier = (params or {}).get("id")

        class _Result:
            def scalar_one_or_none(self) -> object:
                return identifier

        return _Result()


ACTIVE_ID = uuid.UUID(int=0x51)


def _active(action: str, codes: tuple[str, ...]) -> dict[str, Any]:
    return {"action": action, "reason_codes": list(codes), "version": "research-v",
            "parameter_hash": "p" * 64, "trial_hash": None, "strategy_version_id": uuid.UUID(V1),
            "prior_strategy_version_id": uuid.UUID(V2), "trial_id": None,
            "activation_event_id": ACTIVE_ID}


BREACH_ROW = {"id": str(uuid.UUID(int=0xB1)), "evidence_hash": "e" * 64,
              "triggering_trade_count": 103, "triggering_plan_id": _pid(102),
              "triggering_closed_at": T0, "triggering_strategy_version_id": V1,
              "cumulative_r": D("-10.4"), "average_r": D("-10.4") / 103, "detected_at": T0}


@pytest.fixture
def governor_fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"breach": None, "incident": None, "drawdown": D("0.01"),
                             "drawdown_calls": 0, "appended": [], "audits": [], "retired": [],
                             "breach3": None, "incident3": None, "prior_kill": None,
                             "original_kill": None}

    def record(session: object, *, active: object, now: datetime,
               population: object = None) -> ck.Kill2RecordResult:
        return ck.Kill2RecordResult(ck.assess_kill2(()), state["breach"], state["incident"], ())

    def record3(session: object, *, active: object, now: datetime,
                population: object = None) -> ck.KillRecordResult:
        return ck.KillRecordResult(ck.assess_kill3(()), state["breach3"], state["incident3"], ())

    def kill_activation(session: object, *, strategy_version_id: object = None) -> object:
        return state["prior_kill"] if strategy_version_id is None else state["original_kill"]

    def drawdown(session: object, *, since: object) -> Decimal | None:
        state["drawdown_calls"] += 1
        return state["drawdown"]

    def append(session: object, **values: Any) -> uuid.UUID:
        state["appended"].append(values)
        return uuid.uuid5(uuid.NAMESPACE_URL, values["identity_suffix"])

    monkeypatch.setattr(ck, "record_kill2", record)
    monkeypatch.setattr(ck, "record_kill3", record3)
    monkeypatch.setattr(ck, "load_kill2_population",
                        lambda run, *, as_of: ck.Kill2Population(()))
    monkeypatch.setattr(promotion, "_checkpoint_kill_activation", kill_activation)
    monkeypatch.setattr(ck, "outstanding_entries",
                        lambda run, *, strategy_version_id: {"count": 0, "by_class": {},
                                                              "entries": []})
    monkeypatch.setattr(promotion, "_account_drawdown", drawdown)
    monkeypatch.setattr(promotion, "_append_activation", append)
    monkeypatch.setattr(promotion, "_append_audit",
                        lambda session, **values: state["audits"].append(values))
    monkeypatch.setattr(promotion, "_retire_unsubmitted_plans",
                        lambda session, **values: state["retired"].append(values))
    return state


HARD = paper_autopilot.HARD_FREEZE_REASON
PAUSE = (promotion.RUNTIME_GUARD_TIMED_PAUSE, promotion.PAUSE_TRIGGER_REASON)


def test_case_d_no_breach_runs_the_old_cycle(governor_fakes: dict[str, Any]) -> None:
    result, incident = promotion._checkpoint_kill_cycle(
        object(), active=_active("EXPERIMENTAL", ()), now=T0)  # type: ignore[arg-type]
    assert result is None and not incident
    assert not governor_fakes["appended"] and governor_fakes["drawdown_calls"] == 0


def test_case_a_breach_appends_one_kill_row_without_pause_codes(
    governor_fakes: dict[str, Any],
) -> None:
    governor_fakes["breach"] = BREACH_ROW
    result, _ = promotion._checkpoint_kill_cycle(
        object(), active=_active("FROZEN", PAUSE), now=T0)  # type: ignore[arg-type]
    assert result is not None
    assert (result.status, result.action, result.reason_codes) == (
        "COMPLETE", "FROZEN", ck.KILL_CODES)
    [row] = governor_fakes["appended"]
    assert row["action"] == "FROZEN" and row["paper_authority"] is False
    assert row["reason_codes"] == ck.KILL_CODES  # never copies the pause codes
    assert row["identity_suffix"] == f"checkpoint-kill:{BREACH_ROW['id']}"
    [retired] = governor_fakes["retired"]
    assert retired["action"] == "PAPER_TRADE_PLAN_CANCELED_FOR_CHECKPOINT_KILL"
    [audit] = governor_fakes["audits"]
    assert audit["action"] == ck.KILL_RECORDED_AUDIT_ACTION
    data = audit["event_data"]
    assert data["breach_record_id"] == BREACH_ROW["id"]
    assert data["triggering_trade_count"] == 103
    assert data["active_activation_event_id"] == str(ACTIVE_ID)
    assert data["outstanding_entries_at_detection"]["count"] == 0


@pytest.mark.parametrize(("active", "drawdown"), [
    (_active("FROZEN", (HARD,)), D("0")),  # (i) hard freeze first: carried, not recomputed
    (_active("EXPERIMENTAL", ()), D("0.99")),  # (ii) simultaneous detection
])
def test_case_a_with_the_hard_freeze_carries_both_reasons(
    governor_fakes: dict[str, Any], active: dict[str, Any], drawdown: Decimal,
) -> None:
    governor_fakes["breach"] = BREACH_ROW
    governor_fakes["drawdown"] = drawdown
    result, _ = promotion._checkpoint_kill_cycle(object(), active=active, now=T0)  # type: ignore[arg-type]
    assert result is not None and result.reason_codes == (*ck.KILL_CODES, HARD)
    [row] = governor_fakes["appended"]
    assert row["reason_codes"] == (*ck.KILL_CODES, HARD)
    # 14.1 item 1: a hard freeze already on the latest row is not recomputed.
    assert governor_fakes["drawdown_calls"] == (0 if HARD in active["reason_codes"] else 1)


def test_case_b_hard_freeze_after_the_kill_appends_one_combined_row(
    governor_fakes: dict[str, Any],
) -> None:
    governor_fakes["breach"] = BREACH_ROW
    governor_fakes["drawdown"] = D("0.99")
    result, _ = promotion._checkpoint_kill_cycle(
        object(), active=_active("FROZEN", ck.KILL_CODES), now=T0)  # type: ignore[arg-type]
    assert result is not None and result.status == "COMPLETE"
    assert result.reason_codes == (*ck.KILL_CODES, HARD)
    [row] = governor_fakes["appended"]
    assert row["identity_suffix"] == f"checkpoint-kill-hard-freeze:{ACTIVE_ID}"
    assert row["reason_codes"] == (*ck.KILL_CODES, HARD)
    [audit] = governor_fakes["audits"]
    assert audit["action"] == ck.KILL_HARD_FREEZE_AUDIT_ACTION
    assert audit["event_data"]["breach_record_id"] == BREACH_ROW["id"]


@pytest.mark.parametrize(("codes", "expected", "drawdown_calls"), [
    (ck.KILL_CODES, (ck.CHAMPION_PAPER_IDLE_AFTER_KILL,), 1),
    ((*ck.KILL_CODES, HARD), (ck.CHAMPION_PAPER_IDLE_AFTER_KILL, HARD), 0),
])
def test_case_c_idle_after_the_kill(
    governor_fakes: dict[str, Any], codes: tuple[str, ...], expected: tuple[str, ...],
    drawdown_calls: int,
) -> None:
    governor_fakes["breach"] = BREACH_ROW
    result, _ = promotion._checkpoint_kill_cycle(
        object(), active=_active("FROZEN", codes), now=T0)  # type: ignore[arg-type]
    assert result is not None
    assert (result.status, result.reason_codes) == ("DEFERRED", expected)
    assert not governor_fakes["appended"] and not governor_fakes["audits"]
    # 14.1 item 1: with the hard freeze on the latest row its trigger is not recomputed.
    assert governor_fakes["drawdown_calls"] == drawdown_calls


def test_switch_is_keyed_on_the_new_york_date(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(promotion, "CHECKPOINT_KILL_EFFECTIVE_SESSION", date(2026, 12, 15))
    # 2026-12-15 03:00 UTC is still 2026-12-14 in New York.
    assert not promotion.checkpoint_kill_active(datetime(2026, 12, 15, 3, tzinfo=UTC))
    assert promotion.checkpoint_kill_active(datetime(2026, 12, 15, 15, tzinfo=UTC))
    with pytest.raises(ValueError):
        promotion.checkpoint_kill_active(datetime(2026, 12, 15))


def test_kill_rows_are_never_counted_as_trips() -> None:
    # The trip count matches only the pause and third-trip codes (k23 on Postgres).
    assert not set(ck.KILL_CODES) & {promotion.RUNTIME_GUARD_TIMED_PAUSE,
                                     promotion.RUNTIME_GUARD_THIRD_TRIP_FREEZE}


def test_incident_mail_and_kill_mail_wording() -> None:
    from swing_trading_assistant.notifier import (
        render_checkpoint_kill_incident_email,
        render_strategy_activation_email,
    )

    row = {"action": "FROZEN", "version": "research-v", "reason_codes": [*ck.KILL_CODES, HARD],
           "paper_authority": False, "occurred_at": T0,
           "checkpoint_kill_event": {
               "triggering_trade_count": 103, "cumulative_r": "-10.4",
               "average_r": "-0.1009708737864077669902912621",
               "outstanding_entries_at_detection": {"count": 2,
                                                    "by_class": {"SENT": 1, "WORKING": 1}}}}
    subject, body, priority = render_strategy_activation_email(row)
    assert priority == "P1" and "KILLED" in subject and "hard freeze" in subject
    assert "closed trade 103" in body and "-0.1010 R" in body
    assert "Paper stays idle until a separately registered and approved replacement" in body
    assert "Open positions keep their exits" in body
    assert "Outstanding entries at detection: 2 (SENT 1, WORKING 1)" in body
    assert "account hard freeze also applies" in body
    assert len(body.splitlines()) <= 8
    subject, body, priority = render_checkpoint_kill_incident_email(
        {"id": "i-1", "triggering_trade_count": 101, "detected_at": T0,
         "unknown_reasons": [{"position": 101, "plan_id": _pid(1),
                              "reasons": ["PAPER_PERFORMANCE_NO_EXIT_FILLS"]}]},
        deadline=T0 + timedelta(days=2),
    )
    assert priority == "P1" and "UNKNOWN" in subject
    assert "PAPER_PERFORMANCE_NO_EXIT_FILLS" in body
    assert (T0 + timedelta(days=2)).isoformat() in body


def test_combined_row_mail_takes_the_original_kill_figures() -> None:
    """W-47 section 16 (nonblocking, built with Part B): a combined kill + hard-freeze row's
    own audit carries no figures; they come from the original kill row's record."""
    from swing_trading_assistant.notifier import render_strategy_activation_email

    original = {"rule": ck.KILL_RULE_2, "triggering_trade_count": 103, "cumulative_r": "-10.4",
                "average_r": "-0.1009708737864077669902912621",
                "breach_records": [{"rule": ck.KILL_RULE_2, "triggering_trade_count": 103,
                                    "cumulative_r": "-10.4",
                                    "average_r": "-0.1009708737864077669902912621"}],
                "outstanding_entries_at_detection": {"count": 2,
                                                     "by_class": {"SENT": 1, "WORKING": 1}}}
    combined_audit = {"rule": ck.KILL_RULE_2, "kill_activation_event_id": "k-1",
                      "account_drawdown_hard_freeze": True}
    row = {"action": "FROZEN", "version": "research-v", "reason_codes": [*ck.KILL_CODES, HARD],
           "paper_authority": False, "occurred_at": T0,
           "checkpoint_kill_event": combined_audit,
           "original_checkpoint_kill_event": original}
    _subject, body, _priority = render_strategy_activation_email(row)
    assert "n/a" not in body
    assert "closed trade 103" in body and "-0.1010 R" in body
    assert "Outstanding entries at detection: 2 (SENT 1, WORKING 1)" in body
    # Without the original record (as before the fix), the figures read n/a.
    _subject, before, _priority = render_strategy_activation_email(
        {**row, "original_checkpoint_kill_event": None})
    assert "closed trade n/a" in before


def test_explain_reports_idle_after_kill() -> None:
    from swing_trading_assistant import explain

    facts = explain._freeze_facts(
        {"action": "FROZEN", "reason_codes": [*ck.KILL_CODES, HARD]}, now=T0)
    assert facts["idle_after_kill"] is True
    assert facts["frozen_note"] == explain.CHECKPOINT_KILL_NOTE
    assert facts["hard_freeze_note"] == explain.HARD_FREEZE_NOTE
    assert facts["governor_reason_while_frozen"] == ck.CHAMPION_PAPER_IDLE_AFTER_KILL
    assert not any(character.isdigit() for character in explain.CHECKPOINT_KILL_NOTE)
