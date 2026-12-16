"""Kill 3 unit tests: the evaluator, the scorecard flag and the governor cases with fakes.

docs/reviews/2026-12-15-kill3-procedure.md (K3-1 to K3-10, owner line of 2026-12-15):
fixtures mirroring k01-k15 of the W-47 design note A7 where they apply to Kill 3, the
equality fixture, GPT's example (Kill 3 breaches, Kill 2 never does, the average
recovers) and the K3-8 cases (one kill activation per version, both rules in one
assessment, a later breach of the other rule linked). PostgreSQL fixtures are in
test_kill3_postgres.py. Synthetic data only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from swing_trading_assistant import scorecard
from swing_trading_assistant.strategy import checkpoint_kill as ck
from swing_trading_assistant.strategy import paper_autopilot, promotion

D = Decimal
T0 = datetime(2055, 3, 1, 15, tzinfo=UTC)
V1 = "00000000-0000-0000-0000-0000000000a1"
V2 = "00000000-0000-0000-0000-0000000000a2"
HARD = paper_autopilot.HARD_FREEZE_REASON
K2, K3 = ck.CHECKPOINT_KILL_2_REASON, ck.CHECKPOINT_KILL_3_REASON
IDLE = ck.CHAMPION_PAPER_IDLE_AFTER_KILL


def _pid(number: int) -> str:
    return str(uuid.UUID(int=number + 1000))


def _rows(values: list[Decimal | None], *, start: int = 0, version: str = V1,
          reasons: tuple[str, ...] = ("PAPER_PERFORMANCE_NO_EXIT_FILLS",)) -> list[ck.Kill2Row]:
    return [
        ck.Kill2Row(_pid(start + index), T0 + timedelta(minutes=start + index), version, value,
                    () if value is not None else reasons)
        for index, value in enumerate(values)
    ]


# --- the rule ----------------------------------------------------------------------


def test_k3_rule_is_registered_with_its_own_identity() -> None:
    assert ck.KILL3.rule == ck.KILL_RULE_3 == "DOCS19_KILL_3"
    assert ck.KILL3.policy_version == ck.KILL3_POLICY_VERSION == "k3-kill3-v1"
    assert ck.KILL3.reason_code == K3 == "CHECKPOINT_KILL_3_AVERAGE_R_NOT_POSITIVE"
    assert (ck.KILL3.reading_kind, ck.KILL3.reading_unknown_kind) == (
        "READING_150", "READING_150_UNKNOWN")
    assert ck.KILL3_CODES == (K3, IDLE)
    assert ck.CHECKPOINT_KILL_REASONS == (K2, K3)
    # Kill 2 is unchanged.
    assert ck.KILL_CODES == (K2, IDLE)
    assert (ck.KILL2.rule, ck.KILL2.policy_version, ck.KILL2.reading_kind) == (
        "DOCS19_KILL_2", "cp1-4-kill2-v1", "READING_100")


def test_k3_authority_helpers_treat_either_code_as_killed() -> None:
    for codes in ((K2, IDLE), (K3, IDLE), (K2, K3, IDLE), (K3, IDLE, HARD)):
        assert ck.is_kill_row("FROZEN", codes)
    assert not ck.is_kill_row("EXPERIMENTAL", (K3,))
    assert not ck.is_kill_row("FROZEN", (HARD,))
    assert ck.killed_rules((HARD, K3, K2)) == (ck.KILL2, ck.KILL3)
    assert ck.kill_codes((ck.KILL3, ck.KILL2)) == (K2, K3, IDLE)
    assert ck.kill_codes((ck.KILL3,)) == ck.KILL3_CODES


# --- the evaluator (k01-k06 mirrored) ------------------------------------------------


def test_k3_01_just_above_zero_at_150_does_not_trigger() -> None:
    values = [D("0")] * 149 + [D("0.000000000001")]
    assessment = ck.assess_kill3(_rows(values))
    assert assessment.reading is not None and assessment.reading.n == 150
    assert assessment.reading.status == ck.PASS
    assert assessment.first_breach is None and assessment.current == ck.PASS


def test_k3_breach_at_exactly_zero_triggers() -> None:
    # K3-3: equality triggers (the registered sign is <=); Kill 2 is unaffected.
    values = [D("0.1"), D("-0.1")] * 75
    assessment = ck.assess_kill3(_rows(values))
    breach = assessment.first_breach
    assert breach is not None and breach.n == 150
    assert breach.cumulative_r == D("0") and breach.average_r == D("0")
    assert assessment.reading is not None and assessment.reading.status == ck.BREACH
    assert assessment.current == ck.BREACH
    kill2 = ck.assess_kill2(_rows(values))
    assert kill2.first_breach is None and kill2.current == ck.PASS


def test_k3_02_strictly_below_at_150_triggers_in_full_precision() -> None:
    values = [D("0")] * 149 + [D("-0.000000000001")]
    assessment = ck.assess_kill3(_rows(values))
    assert assessment.first_breach is not None and assessment.first_breach.n == 150
    assert assessment.first_breach.cumulative_r == D("-0.000000000001")


def test_k3_03_one_hundred_forty_nine_closes_never_assessed() -> None:
    assessment = ck.assess_kill3(_rows([D("-1")] * 149))
    assert assessment.current == ck.BELOW_THRESHOLD
    assert assessment.reading is None and assessment.reading_unknown is None
    assert assessment.first_breach is None
    # Kill 2 reads the same 149 closes and breaches; Kill 3 does not infer from it.
    assert ck.assess_kill2(_rows([D("-1")] * 149)).first_breach is not None


def test_k3_04_first_breach_kept_inside_a_batch_and_read_after_every_later_close() -> None:
    # K3-2: read at 150 and after every later close; K3-4: the first breach is kept.
    values = [D("0.01")] * 150 + [D("-0.5"), D("-0.5"), D("-1"), D("5"), D("5"), D("5")]
    rows = _rows(values[:150]) + _rows(values[150:], start=150, version=V2)
    assessment = ck.assess_kill3(rows)
    assert assessment.reading is not None and assessment.reading.status == ck.PASS
    breach = assessment.first_breach
    # 1.5 - 0.5 - 0.5 = 0.5 > 0 at 152; 0.5 - 1 = -0.5 at 153.
    assert breach is not None and breach.n == 153
    assert breach.plan_id == _pid(152) and breach.strategy_version_id == V2
    assert breach.closed_at == T0 + timedelta(minutes=152)
    assert assessment.latest is not None and assessment.latest.n == 156
    assert assessment.latest.status == ck.PASS and assessment.current == ck.BREACH


def test_k3_05_tie_on_closed_at_breaks_by_plan_id() -> None:
    rows = _rows([D("0")] * 148)
    tied = [ck.Kill2Row(_pid(500), T0 + timedelta(days=1), V1, D("-0.6")),
            ck.Kill2Row(_pid(400), T0 + timedelta(days=1), V1, D("0.3"))]
    one = ck.assess_kill3(rows + tied)
    other = ck.assess_kill3(rows + tied[::-1])
    assert one == other
    assert one.rows[148].plan_id == _pid(400)
    assert one.first_breach is not None and one.first_breach.plan_id == _pid(500)
    assert one.prefix_hash(150) == other.prefix_hash(150)


def test_k3_06_later_profits_do_not_erase() -> None:
    values = [D("-0.05")] * 150
    breached = ck.assess_kill3(_rows(values))
    later = ck.assess_kill3(_rows(values + [D("5")] * 10))
    assert breached.first_breach == later.first_breach
    assert later.current == ck.BREACH and later.latest is not None
    assert later.latest.status == ck.PASS


# --- population, gaps and evidence (k07-k14 where they apply) -------------------------


def test_k3_07_to_k13_kill3_reads_the_kill2_population_unchanged() -> None:
    # K3-1: the loader, its classification (partial fills, never-filled, contradictory
    # evidence, failed replays) and its order are Kill 2's, shared; the per-plan cases
    # are pinned by k07, k10, k12 and k13 in test_w47_kill2.py.
    rows = _rows([D("0.1")] * 160 + [None] + [D("0.1")] * 5, version=V2)
    rows[3] = ck.Kill2Row(rows[3].plan_id, rows[3].closed_at, V1, rows[3].r)
    kill2, kill3 = ck.assess_kill2(rows), ck.assess_kill3(rows)
    assert kill2.rows == kill3.rows and kill2.closed_count == kill3.closed_count == 166
    assert kill2.first_gap == kill3.first_gap
    assert kill3.rows[3].strategy_version_id == V1  # pooled across versions (k08)


def test_k3_09_missing_r_is_unknown_not_skipped() -> None:
    assessment = ck.assess_kill3(_rows([D("0.2")] * 49 + [None] + [D("0.2")] * 120))
    assert assessment.first_gap is not None and assessment.first_gap.position == 50
    assert assessment.current == ck.UNKNOWN and assessment.reading is None
    unknown = assessment.reading_unknown
    assert unknown is not None and unknown.n == 150 and unknown.status == ck.UNKNOWN
    assert unknown.average_r is None and unknown.cumulative_r is None


def test_k3_14_own_evidence_identity_and_missing_r_never_zero() -> None:
    missing = _rows([D("0.1"), None])
    zero = _rows([D("0.1"), D("0")])
    canonical = ck.canonical_evidence(missing, policy=ck.KILL3_POLICY_VERSION)
    assert canonical["policy"] == "k3-kill3-v1"
    assert canonical["rows"][1][2] == {"missing": ["PAPER_PERFORMANCE_NO_EXIT_FILLS"]}
    assert ck.evidence_hash(missing, policy=ck.KILL3_POLICY_VERSION) != ck.evidence_hash(
        zero, policy=ck.KILL3_POLICY_VERSION)
    rows = _rows([D("-0.05")] * 150)
    kill2, kill3 = ck.assess_kill2(rows), ck.assess_kill3(rows)
    # The same prefix has a different identity under each rule's policy.
    assert kill3.prefix_hash(100) != kill2.prefix_hash(100)
    assert kill3.reading is not None
    assert kill3.reading.evidence_hash == ck.evidence_hash(rows, policy="k3-kill3-v1")


def test_k3_11_constants_shared_with_scorecard() -> None:
    assert ck.KILL3.threshold is scorecard.NO_EDGE_TRADES == 150
    assert ck.KILL3.floor == D("0") and ck.KILL3.inclusive
    for value in (D("-0.000000000001"), D("0"), D("0.000000000001")):
        cumulative = value * 150
        assert ck.breaches_kill3(cumulative, 150) is (value <= 0)
    assert not ck.breaches_kill3(D("-100"), 149)
    # Kill 2's arithmetic is unchanged.
    assert ck.KILL2.breaches(D("-10"), 100) is ck.breaches(D("-10"), 100) is False
    assert ck.KILL2.breaches(D("-10.000000000001"), 100) is True


# --- the scorecard (k15 mirrored, GPT's example) -------------------------------------


def _fill_rows(plan: str, value: str, closed: datetime) -> list[dict[str, Any]]:
    head = {"plan_id": plan, "initial_stop": "95", "strategy_version_id": V1,
            "lifecycle_closed_at": closed, "broker_order_filled": True}
    exit_price = str(D("100") + D("5") * D(value))
    return [
        {**head, "fill_id": str(uuid.uuid4()), "broker": "ALPACA_PAPER", "quantity": "10",
         "price": "100", "executed_at": closed - timedelta(days=1), "purpose": "ENTRY"},
        {**head, "fill_id": str(uuid.uuid4()), "broker": "ALPACA_PAPER", "quantity": "10",
         "price": exit_price, "executed_at": closed, "purpose": "EXIT_SUBMIT_MARKET_SELL"},
    ]


def _population(values: list[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for index, value in enumerate(values):
        rows += _fill_rows(_pid(index), value, T0 + timedelta(minutes=index))
    return rows


def _summary(population: list[dict[str, Any]], *, kill2: list[dict[str, Any]] | None = None,
             kill3: list[dict[str, Any]] | Exception | None = None) -> dict[str, Any]:
    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        if sql == ck.KILL2_POPULATION_SQL:
            return population
        if sql == scorecard.KILL2_STORED_BREACH_SQL:
            return kill2 or []
        if sql == scorecard.KILL3_STORED_BREACH_SQL:
            if isinstance(kill3, Exception):
                raise kill3
            return kill3 or []
        raise AssertionError(sql)

    summary = scorecard.kill2_trade_summary(run, T0 + timedelta(days=3))
    assert summary is not None
    return summary


STORED_KILL3 = {"triggering_trade_count": 150, "triggering_plan_id": _pid(149),
                "triggering_closed_at": T0, "detected_at": T0, "cumulative_r": D("-7.5"),
                "average_r": D("-0.05"), "evidence_hash": "f" * 64}


def test_k3_15_gpts_example_kill3_stays_true_after_recovery_and_kill2_stays_false() -> None:
    # Kill 3 breaches at 150 with average -0.05, Kill 2 never does, later closes lift
    # the average above zero: the permanent flags are Kill 2 FALSE and Kill 3 TRUE.
    values = ["-0.05"] * 150 + ["1"] * 20
    fresh = _summary(_population(values))
    assert D(fresh["average_r"]) > 0
    flags = scorecard.safety_flags(None, (), fresh)
    assert flags.average_r_below_floor.triggered is False
    kill3 = flags.no_edge_after_many_trades
    assert kill3.triggered is True and kill3.inputs["closed_trades"] == 150
    assert kill3.inputs["first_breach"]["recorded"] is False  # this walk's first breach
    assert kill3.inputs["closed_trades_now"] == 170
    # With the stored record, the stored first breach is shown.
    stored = _summary(_population(values), kill3=[STORED_KILL3])
    flags = scorecard.safety_flags(None, (), stored)
    assert flags.average_r_below_floor.triggered is False
    assert flags.no_edge_after_many_trades.triggered is True
    assert flags.no_edge_after_many_trades.inputs["first_breach"]["recorded"] is True
    line = scorecard._flag_line(flags.no_edge_after_many_trades)
    assert "at closed trade 150" in line and "later trades do not erase it" in line
    # Even when the journal has been rebuilt so that this walk shows no breach, the
    # stored record keeps Kill 3 TRUE; Kill 3 is never inferred from Kill 2's record.
    recovered = _summary(_population(["1"] * 160), kill3=[STORED_KILL3])
    assert scorecard.safety_flags(None, (), recovered).no_edge_after_many_trades.triggered
    kill2_only = _summary(_population(["1"] * 160), kill2=[{
        **STORED_KILL3, "triggering_trade_count": 100, "average_r": D("-0.2")}])
    flags = scorecard.safety_flags(None, (), kill2_only)
    assert flags.average_r_below_floor.triggered is True
    assert flags.no_edge_after_many_trades.triggered is False


def test_k3_15_unreadable_kill3_record_is_unknown_never_pass() -> None:
    summary = _summary(_population(["0.5"] * 160), kill3=RuntimeError("relation missing"))
    flags = scorecard.safety_flags(None, (), summary)
    assert flags.no_edge_after_many_trades.status == "UNKNOWN"
    assert flags.average_r_below_floor.triggered is False  # Kill 2's record was readable
    # Below 150 an unreadable record does not matter: no reading is due.
    below = _summary(_population(["0.5"] * 120), kill3=RuntimeError("relation missing"))
    assert scorecard.safety_flags(None, (), below).no_edge_after_many_trades.triggered is False


def test_k3_15_gap_at_or_above_150_is_unknown() -> None:
    values = ["0.5"] * 3 + ["MISSING"] + ["0.5"] * 156
    rows: list[dict[str, Any]] = []
    for index, value in enumerate(values):
        fills = _fill_rows(_pid(index), "0" if value == "MISSING" else value,
                           T0 + timedelta(minutes=index))
        rows += fills[:1] if value == "MISSING" else fills
    flags = scorecard.safety_flags(None, (), _summary(rows))
    assert flags.no_edge_after_many_trades.status == "UNKNOWN"


# --- the governor (K3-5, K3-8), with fakes --------------------------------------------


class _Fakes:
    def __init__(self) -> None:
        self.breach2: dict[str, Any] | None = None
        self.breach3: dict[str, Any] | None = None
        self.incident2: dict[str, Any] | None = None
        self.incident3: dict[str, Any] | None = None
        self.prior_kill: dict[str, Any] | None = None
        self.original_kill: dict[str, Any] | None = None
        self.drawdown = D("0.01")
        self.appended: list[dict[str, Any]] = []
        self.audits: list[dict[str, Any]] = []
        self.retired: list[dict[str, Any]] = []
        self.loads = 0


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> _Fakes:
    state = _Fakes()

    def population(run: object, *, as_of: datetime) -> ck.Kill2Population:
        state.loads += 1
        return ck.Kill2Population(())

    def record2(session: object, *, active: object, now: datetime,
                population: object = None) -> ck.KillRecordResult:
        assert population is not None  # loaded once per cycle, shared (K3-1)
        return ck.KillRecordResult(ck.assess_kill2(()), state.breach2, state.incident2, ())

    def record3(session: object, *, active: object, now: datetime,
                population: object = None) -> ck.KillRecordResult:
        assert population is not None
        return ck.KillRecordResult(ck.assess_kill3(()), state.breach3, state.incident3, ())

    def kill_activation(session: object, *, strategy_version_id: object = None) -> object:
        return state.prior_kill if strategy_version_id is None else state.original_kill

    def append(session: object, **values: Any) -> uuid.UUID:
        state.appended.append(values)
        return uuid.uuid5(uuid.NAMESPACE_URL, values["identity_suffix"])

    monkeypatch.setattr(ck, "load_kill2_population", population)
    monkeypatch.setattr(ck, "record_kill2", record2)
    monkeypatch.setattr(ck, "record_kill3", record3)
    monkeypatch.setattr(ck, "outstanding_entries",
                        lambda run, *, strategy_version_id: {"count": 0, "by_class": {},
                                                              "entries": []})
    monkeypatch.setattr(promotion, "_checkpoint_kill_activation", kill_activation)
    monkeypatch.setattr(promotion, "_account_drawdown",
                        lambda session, *, since: state.drawdown)
    monkeypatch.setattr(promotion, "_append_activation", append)
    monkeypatch.setattr(promotion, "_append_audit",
                        lambda session, **values: state.audits.append(values))
    monkeypatch.setattr(promotion, "_retire_unsubmitted_plans",
                        lambda session, **values: state.retired.append(values))
    return state


ACTIVE_ID = uuid.UUID(int=0x51)
KILL_ROW_ID = uuid.UUID(int=0x52)


def _active(action: str, codes: tuple[str, ...], *, row_id: uuid.UUID = ACTIVE_ID,
            ) -> dict[str, Any]:
    return {"action": action, "reason_codes": list(codes), "version": "research-v",
            "parameter_hash": "p" * 64, "trial_hash": None, "strategy_version_id": uuid.UUID(V1),
            "prior_strategy_version_id": uuid.UUID(V2), "trial_id": None,
            "activation_event_id": row_id}


def _breach(rule: ck.KillRule, number: int, n: int, average: str) -> dict[str, Any]:
    return {"id": str(uuid.UUID(int=number)), "rule": rule.rule, "evidence_hash": "e" * 64,
            "triggering_trade_count": n, "triggering_plan_id": _pid(n - 1),
            "triggering_closed_at": T0, "triggering_strategy_version_id": V1,
            "cumulative_r": D(average) * n, "average_r": D(average), "detected_at": T0,
            "activation_event_id": str(ACTIVE_ID)}


B2 = _breach(ck.KILL2, 0xB2, 100, "-0.2")
B3 = _breach(ck.KILL3, 0xB3, 150, "-0.05")


def _cycle(active: dict[str, Any]) -> tuple[Any, tuple[str, ...]]:
    return promotion._checkpoint_kill_cycle(object(), active=active, now=T0)  # type: ignore[arg-type]


def test_k3_20_breach_while_active_appends_one_kill3_row(fakes: _Fakes) -> None:
    fakes.breach3 = B3
    result, _ = _cycle(_active("FROZEN", (promotion.RUNTIME_GUARD_TIMED_PAUSE,
                                          promotion.PAUSE_TRIGGER_REASON)))
    assert (result.status, result.action, result.reason_codes) == (
        "COMPLETE", "FROZEN", ck.KILL3_CODES)
    [row] = fakes.appended
    assert row["reason_codes"] == ck.KILL3_CODES  # never copies the pause codes
    assert row["paper_authority"] is False
    assert row["identity_suffix"] == f"checkpoint-kill:{B3['id']}"
    [audit] = fakes.audits
    assert audit["action"] == ck.KILL_RECORDED_AUDIT_ACTION
    data = audit["event_data"]
    assert (data["rule"], data["policy_version"]) == ("DOCS19_KILL_3", "k3-kill3-v1")
    assert data["breach_record_id"] == B3["id"] and data["rules"] == ["DOCS19_KILL_3"]
    assert [item["breach_record_id"] for item in data["breach_records"]] == [B3["id"]]
    assert data["active_activation_event_id"] == str(ACTIVE_ID)
    assert fakes.loads == 1


def test_k3_both_rules_in_one_assessment_give_one_activation_with_both_codes(
    fakes: _Fakes,
) -> None:
    fakes.breach2, fakes.breach3 = B2, B3
    result, _ = _cycle(_active("EXPERIMENTAL", ()))
    assert result.reason_codes == (K2, K3, IDLE)
    [row] = fakes.appended
    assert row["reason_codes"] == (K2, K3, IDLE)
    assert row["identity_suffix"] == f"checkpoint-kill:{B2['id']}:{B3['id']}"
    [audit] = fakes.audits
    data = audit["event_data"]
    assert data["rules"] == ["DOCS19_KILL_2", "DOCS19_KILL_3"]
    assert [item["breach_record_id"] for item in data["breach_records"]] == [B2["id"], B3["id"]]
    assert [item["triggering_trade_count"] for item in data["breach_records"]] == [100, 150]
    assert audit["idempotency_key"] == f"paper-checkpoint-kill:{B2['id']}:{B3['id']}"
    # The Kill 2 fields stay where every Kill 2 reader finds them.
    assert data["breach_record_id"] == B2["id"] and data["triggering_trade_count"] == 100


@pytest.mark.parametrize("drawdown", [D("0.99")])
def test_k3_both_rules_with_a_simultaneous_hard_freeze(fakes: _Fakes, drawdown: Decimal) -> None:
    fakes.breach2, fakes.breach3, fakes.drawdown = B2, B3, drawdown
    result, _ = _cycle(_active("EXPERIMENTAL", ()))
    assert result.reason_codes == (K2, K3, IDLE, HARD)
    assert len(fakes.appended) == 1


@pytest.mark.parametrize(("kill_codes", "later", "rule"), [
    (ck.KILL_CODES, "breach3", ck.KILL3),  # Kill 2 first, then Kill 3
    (ck.KILL3_CODES, "breach2", ck.KILL2),  # Kill 3 first, then Kill 2
])
def test_k3_later_breach_of_the_other_rule_is_linked_without_a_second_activation(
    fakes: _Fakes, kill_codes: tuple[str, ...], later: str, rule: ck.KillRule,
) -> None:
    fakes.breach2, fakes.breach3 = B2, B3
    fakes.original_kill = {"id": KILL_ROW_ID, "reason_codes": list(kill_codes)}
    active = _active("FROZEN", kill_codes, row_id=KILL_ROW_ID)
    result, _ = _cycle(active)
    assert (result.status, result.reason_codes) == ("DEFERRED", (IDLE,))
    assert not fakes.appended and not fakes.retired  # no second state change
    [link] = fakes.audits
    assert link["action"] == ck.KILL_BREACH_LINKED_AUDIT_ACTION
    assert link["entity_id"] == str(KILL_ROW_ID)
    assert link["idempotency_key"] == (
        f"paper-checkpoint-kill-breach-link:{getattr(fakes, later)['id']}")
    data = link["event_data"]
    assert data["rule"] == rule.rule and data["kill_activation_event_id"] == str(KILL_ROW_ID)
    assert data["kill_reason_codes"] == list(kill_codes)
    assert data["activation_appended"] is False
    # The active identity stored on the breach row at detection is carried, not replaced.
    assert data["breach_activation_event_id"] == str(ACTIVE_ID)


def test_k3_link_targets_the_original_kill_row_under_a_combined_row(fakes: _Fakes) -> None:
    fakes.breach2, fakes.breach3 = B2, B3
    fakes.original_kill = {"id": KILL_ROW_ID, "reason_codes": list(ck.KILL_CODES)}
    combined = _active("FROZEN", (*ck.KILL_CODES, HARD), row_id=uuid.UUID(int=0x53))
    result, _ = _cycle(combined)
    assert result.reason_codes == (IDLE, HARD)
    [link] = fakes.audits
    assert link["event_data"]["kill_activation_event_id"] == str(KILL_ROW_ID)
    assert link["event_data"]["latest_activation_event_id"] == str(uuid.UUID(int=0x53))


def test_k3_both_rules_on_the_kill_row_link_nothing(fakes: _Fakes) -> None:
    fakes.breach2, fakes.breach3 = B2, B3
    codes = (K2, K3, IDLE)
    fakes.original_kill = {"id": KILL_ROW_ID, "reason_codes": list(codes)}
    result, _ = _cycle(_active("FROZEN", codes, row_id=KILL_ROW_ID))
    assert result.status == "DEFERRED" and not fakes.audits and not fakes.appended


def test_k3_one_kill_activation_per_version_is_enforced_explicitly(fakes: _Fakes) -> None:
    # A kill activation already in the journal and a latest row that is not a kill
    # row: a breach (whatever its id) never writes a second kill activation.
    fakes.breach3 = B3
    fakes.prior_kill = {"id": KILL_ROW_ID, "reason_codes": list(ck.KILL_CODES)}
    with pytest.raises(RuntimeError, match="one kill per version"):
        _cycle(_active("EXPERIMENTAL", ()))
    assert not fakes.appended and not fakes.audits and not fakes.retired


def test_k3_26iii_hard_freeze_after_a_kill3_kill_keeps_the_kill3_identity(
    fakes: _Fakes,
) -> None:
    fakes.breach3, fakes.drawdown = B3, D("0.99")
    fakes.original_kill = {"id": KILL_ROW_ID, "reason_codes": list(ck.KILL3_CODES)}
    result, _ = _cycle(_active("FROZEN", ck.KILL3_CODES, row_id=KILL_ROW_ID))
    assert (result.status, result.reason_codes) == ("COMPLETE", (K3, IDLE, HARD))
    [row] = fakes.appended
    assert row["identity_suffix"] == f"checkpoint-kill-hard-freeze:{KILL_ROW_ID}"
    [audit] = fakes.audits
    assert audit["action"] == ck.KILL_HARD_FREEZE_AUDIT_ACTION
    data = audit["event_data"]
    assert (data["rule"], data["breach_record_id"]) == ("DOCS19_KILL_3", B3["id"])
    assert data["breach_record_ids"] == {"DOCS19_KILL_3": B3["id"]}


def test_k3_26iii_hard_freeze_after_kill2_and_a_linked_kill3_keeps_the_kill_identity(
    fakes: _Fakes,
) -> None:
    # Kill 2 killed, Kill 3 linked later; then the hard freeze: the combined row
    # carries the kill row's own codes (no second state change from the link).
    fakes.breach2, fakes.breach3, fakes.drawdown = B2, B3, D("0.99")
    fakes.original_kill = {"id": KILL_ROW_ID, "reason_codes": list(ck.KILL_CODES)}
    result, _ = _cycle(_active("FROZEN", ck.KILL_CODES, row_id=KILL_ROW_ID))
    assert result.reason_codes == (*ck.KILL_CODES, HARD)
    [row] = fakes.appended
    assert row["reason_codes"] == (*ck.KILL_CODES, HARD)
    actions = [audit["action"] for audit in fakes.audits]
    assert actions == [ck.KILL_BREACH_LINKED_AUDIT_ACTION, ck.KILL_HARD_FREEZE_AUDIT_ACTION]


def test_k3_open_incidents_are_reported_per_rule(fakes: _Fakes) -> None:
    fakes.incident3 = {"id": "i3"}
    result, incidents = _cycle(_active("EXPERIMENTAL", ()))
    assert result is None and incidents == (ck.KILL3_UNKNOWN_INCIDENT_OPEN,)
    fakes.incident2 = {"id": "i2"}
    _, incidents = _cycle(_active("EXPERIMENTAL", ()))
    assert incidents == (ck.KILL2_UNKNOWN_INCIDENT_OPEN, ck.KILL3_UNKNOWN_INCIDENT_OPEN)


def test_k3_23_kill3_codes_are_never_trips() -> None:
    assert not set(ck.KILL3_CODES) & {promotion.RUNTIME_GUARD_TIMED_PAUSE,
                                      promotion.RUNTIME_GUARD_THIRD_TRIP_FREEZE}


# --- reporting: mail and explain stay rule-specific ----------------------------------


def test_k3_28_kill3_mail_wording_and_both_rules_wording() -> None:
    from swing_trading_assistant.notifier import render_strategy_activation_email

    facts3 = {"rule": "DOCS19_KILL_3", "triggering_trade_count": 150,
              "cumulative_r": "-7.5", "average_r": "-0.05"}
    row = {"action": "FROZEN", "version": "research-v", "reason_codes": list(ck.KILL3_CODES),
           "paper_authority": False, "occurred_at": T0,
           "checkpoint_kill_event": {**facts3, "breach_records": [facts3],
                                     "outstanding_entries_at_detection": {"count": 0,
                                                                          "by_class": {}}}}
    subject, body, priority = render_strategy_activation_email(row)
    assert priority == "P1" and "KILLED (Kill 3)" in subject
    assert "the Kill 3 rule" in body and "at or below 0 R at closed trade 150" in body
    assert "Kill 2" not in body
    assert "-0.0500 R" in body
    assert "Paper stays idle until a separately registered and approved replacement" in body
    assert len(body.splitlines()) <= 8
    facts2 = {"rule": "DOCS19_KILL_2", "triggering_trade_count": 100,
              "cumulative_r": "-20", "average_r": "-0.2"}
    both = {**row, "reason_codes": [K2, K3, IDLE, HARD], "checkpoint_kill_event": {
        **facts2, "breach_records": [facts2, facts3],
        "outstanding_entries_at_detection": {"count": 0, "by_class": {}}}}
    subject, body, _ = render_strategy_activation_email(both)
    assert "KILLED (Kill 2 + Kill 3 + account hard freeze)" in subject
    assert "Kill 2 at closed trade 100; Kill 3 at closed trade 150" in body
    assert "-0.2000 R" in body and "-0.0500 R" in body
    assert len(body.splitlines()) <= 8


def test_k3_explain_notes_are_rule_specific() -> None:
    from swing_trading_assistant import explain

    kill3 = explain._freeze_facts({"action": "FROZEN", "reason_codes": list(ck.KILL3_CODES)},
                                  now=T0)
    assert kill3["idle_after_kill"] is True
    assert kill3["frozen_note"] == explain.CHECKPOINT_KILL_3_NOTE
    both = explain._freeze_facts({"action": "FROZEN", "reason_codes": [K2, K3, IDLE, HARD]},
                                 now=T0)
    assert both["frozen_note"] == explain.CHECKPOINT_KILL_BOTH_NOTE
    assert both["hard_freeze_note"] == explain.HARD_FREEZE_NOTE
    kill2 = explain._freeze_facts({"action": "FROZEN", "reason_codes": list(ck.KILL_CODES)},
                                  now=T0)
    assert kill2["frozen_note"] == explain.CHECKPOINT_KILL_NOTE
    for note in (explain.CHECKPOINT_KILL_3_NOTE, explain.CHECKPOINT_KILL_BOTH_NOTE):
        assert not any(character.isdigit() for character in note)
