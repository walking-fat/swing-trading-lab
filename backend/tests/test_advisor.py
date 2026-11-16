from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from swing_trading_assistant.advisor import (
    BOUNDARY_INSTRUCTIONS,
    PROMPT_VERSION,
    AdvisorError,
    AdvisorInput,
    AdvisorReport,
    CandidateNote,
    OpenAIAdvisorClient,
    _build_notification_facts,
    _build_owner_recommendation_artifact,
    _build_strategy_trial_evidence,
    _candidate_fact,
    _hash_json,
    _paper_performance_facts,
    _select_notable_candidates,
    _validated_owner_recommendations,
    _verified_release_symbols,
    run_advisor_cycle,
)
from swing_trading_assistant.config import Settings
from swing_trading_assistant.recommendations import canonical_positions_hash

NOW = datetime(2026, 9, 3, 21, 0, tzinfo=UTC)


def _empty_recommendation_snapshot() -> dict[str, object]:
    return {
        "schema_version": "owner-recommendations-v1",
        "generated_at": "2026-09-03T20:00:00Z",
        "valid_until": "2026-09-03T20:10:00Z",
        "checkpoint_id": str(uuid.UUID(int=1)),
        "checkpoint_observed_at": "2026-09-03T20:00:00Z",
        "checkpoint_actual_positions_hash": canonical_positions_hash({}),
        "evidence_status": "VERIFIED",
        "evidence_reasons": [],
        "open_paper_positions": 0,
        "nonterminal_current_session_plans": 0,
        "capacity_skipped_setups": 0,
        "ranking_rule": "SELL_THEN_BUY_THEN_HOLD_THEN_WATCH;STRATEGY_PRIORITY;SYMBOL",
        "real_account_execution": "MANUAL_ONLY",
        "real_account_sizing": "REFERENCE_ONLY",
        "items": [],
    }


def _facts(*, sufficient: bool = False) -> dict[str, object]:
    shadow_outcome_summary: dict[str, object] = {
        "scope": {
            "strategy_id": "champion_trend_pullback",
            "strategy_version": "1.0.0",
            "current_signal_session": "2026-09-02",
            "lifetime_snapshot": "CURRENT_STRATEGY_VERSION_LIFETIME",
        },
        "current_signal_session": [],
        "lifetime_snapshot": [
            {
                "horizon_sessions": 10,
                "status": "ACCEPTED",
                "observations": 3,
                "average_close_return": "0.01",
            }
        ],
    }
    shadow_outcome_summary["content_hash"] = _hash_json(shadow_outcome_summary)
    return {
        "schema_version": "1.0",
        "signal_session": "2026-09-02",
        "as_of": "2026-09-03T20:00:00Z",
        "detail_set_scope": {
            "candidate_population": {
                "scope": "current_signal_session",
                "complete": True,
                "count": 2,
            },
            "notable_candidate_evaluations": {
                "scope": "current_signal_session_selected_focus",
                "complete_for_selection_rule": True,
                "count": 2,
            },
            "published_plans": {
                "scope": "current_signal_session",
                "complete": True,
                "count": 1,
            },
        },
        "paper_activity": {
            "scope_definition": {
                "current_signal_session": "2026-09-02",
                "lifetime_snapshot_at": "2026-09-03T20:00:00Z",
            },
            "current_signal_session": {
                "evaluations": 2,
                "plans": 1,
                "entries": 0,
                "fills": 0,
                "closed_trades": 0,
            },
            "lifetime_snapshot": {"evaluations": 14, "plans": 3},
            "sample_sufficient_for_strategy_change": sufficient,
        },
        "candidate_population": {
            "complete_count": 2,
            "status_counts": {
                "ACCEPTED": 1,
                "QUARANTINED": 0,
                "REJECTED": 1,
            },
        },
        "notable_candidate_evaluations": [
            {"symbol": "VGT", "deterministic_status": "ACCEPTED"},
            {"symbol": "SPY", "deterministic_status": "REJECTED"},
        ],
        "rejection_summary": {"total": 1, "reason_counts": {"NO_SETUP": 1}},
        "paper_performance": {
            "complete_closed_trades": 2,
            "average_gross_return": "0.03",
        },
        "shadow_outcome_summary": shadow_outcome_summary,
        "owner_recommendation_artifact": _empty_recommendation_snapshot(),
        "open_internal_positions": [],
    }


def test_daily_advisor_requires_an_exact_complete_universe_release() -> None:
    release = {
        "target_size": 2,
        "core_count": 1,
        "dynamic_count": 1,
        "selection_snapshot": {
            "core_symbols": ["SPY"],
            "dynamic_members": [{"symbol": "TEST"}],
        },
        "paper_authority": True,
        "live_authority": False,
        "complete": True,
    }
    assert _verified_release_symbols(release) == ("SPY", "TEST")
    assert _verified_release_symbols({**release, "complete": False}) is None
    assert (
        _verified_release_symbols(
            {
                **release,
                "selection_snapshot": {
                    "core_symbols": ["SPY"],
                    "dynamic_members": [],
                },
            }
        )
        is None
    )


def _source(*, sufficient: bool = False) -> AdvisorInput:
    return AdvisorInput(
        signal_session=date(2026, 9, 2),
        as_of=datetime(2026, 9, 3, 20, 0, tzinfo=UTC),
        strategy_id="champion_trend_pullback",
        strategy_version="1.0.0",
        source_set_hash="a" * 64,
        facts=_facts(sufficient=sufficient),
    )


def test_notification_facts_are_bounded_deterministic_source_projection() -> None:
    value = _build_notification_facts(_source()).as_json_value()

    assert value == {
        "schema_version": "daily-notification-facts-v1",
        "signal_session": "2026-09-02",
        "strategy_id": "champion_trend_pullback",
        "strategy_version": "1.0.0",
        "evaluations": 2,
        "candidate_status_counts": {
            "ACCEPTED": 1,
            "CAPACITY_SKIPPED": 0,
            "QUARANTINED": 0,
            "REJECTED": 1,
        },
        "plans": 1,
        "entries": 0,
        "fills": 0,
        "closed_trades": 0,
        "open_paper_positions": 0,
        "sample_sufficient_for_strategy_change": False,
    }


def test_strategy_trial_evidence_is_bounded_champion_calibration_projection() -> None:
    value = _build_strategy_trial_evidence(_source())

    assert value["scope"] == "CURRENT_CHAMPION_PAPER_AND_ACCEPTED_SHADOW"
    assert value["strategy_id"] == "champion_trend_pullback"
    assert value["paper_complete_closed_trades"] == 2
    assert value["paper_average_gross_return"] == "0.03"
    assert value["shadow_horizon_sessions"] == 10
    assert value["shadow_accepted_observations"] == 3
    assert value["shadow_average_close_return"] == "0.01"
    assert len(str(value["evidence_hash"])) == 64
    assert "complete_trades" not in value


def test_strategy_trial_evidence_rejects_shadow_scope_from_an_old_strategy() -> None:
    source = _source()
    facts = dict(source.facts)
    shadow = dict(facts["shadow_outcome_summary"])  # type: ignore[arg-type]
    scope = dict(shadow["scope"])  # type: ignore[arg-type]
    scope["strategy_version"] = "0.9.0"
    shadow["scope"] = scope
    shadow_without_hash = {key: value for key, value in shadow.items() if key != "content_hash"}
    shadow["content_hash"] = _hash_json(shadow_without_hash)
    facts["shadow_outcome_summary"] = shadow
    stale = AdvisorInput(
        signal_session=source.signal_session,
        as_of=source.as_of,
        strategy_id=source.strategy_id,
        strategy_version=source.strategy_version,
        source_set_hash=source.source_set_hash,
        facts=facts,
    )

    with pytest.raises(AdvisorError, match="shadow calibration scope"):
        _build_strategy_trial_evidence(stale)


def test_strategy_trial_evidence_rejects_tampered_shadow_rows() -> None:
    source = _source()
    facts = dict(source.facts)
    shadow = dict(facts["shadow_outcome_summary"])  # type: ignore[arg-type]
    shadow["lifetime_snapshot"] = []
    facts["shadow_outcome_summary"] = shadow
    tampered = AdvisorInput(
        signal_session=source.signal_session,
        as_of=source.as_of,
        strategy_id=source.strategy_id,
        strategy_version=source.strategy_version,
        source_set_hash=source.source_set_hash,
        facts=facts,
    )

    with pytest.raises(AdvisorError, match="shadow calibration scope"):
        _build_strategy_trial_evidence(tampered)


def test_notification_facts_preserve_quarantined_evaluations() -> None:
    facts = _facts()
    activity = facts["paper_activity"]
    population = facts["candidate_population"]
    assert isinstance(activity, dict)
    assert isinstance(population, dict)
    current = activity["current_signal_session"]
    assert isinstance(current, dict)
    current["evaluations"] = 3
    population["complete_count"] = 3
    population["status_counts"] = {
        "ACCEPTED": 1,
        "QUARANTINED": 1,
        "REJECTED": 1,
    }
    source = AdvisorInput(
        signal_session=date(2026, 9, 2),
        as_of=datetime(2026, 9, 3, 20, 0, tzinfo=UTC),
        strategy_id="champion_trend_pullback",
        strategy_version="1.0.0",
        source_set_hash="a" * 64,
        facts=facts,
    )

    value = _build_notification_facts(source).as_json_value()

    assert value["evaluations"] == 3
    assert value["candidate_status_counts"] == {
        "ACCEPTED": 1,
        "CAPACITY_SKIPPED": 0,
        "QUARANTINED": 1,
        "REJECTED": 1,
    }


def test_notification_facts_reject_unknown_candidate_status() -> None:
    facts = _facts()
    population = facts["candidate_population"]
    assert isinstance(population, dict)
    status_counts = population["status_counts"]
    assert isinstance(status_counts, dict)
    status_counts["UNKNOWN_NEW_STATUS"] = 0
    source = AdvisorInput(
        signal_session=date(2026, 9, 2),
        as_of=datetime(2026, 9, 3, 20, 0, tzinfo=UTC),
        strategy_id="champion_trend_pullback",
        strategy_version="1.0.0",
        source_set_hash="a" * 64,
        facts=facts,
    )

    with pytest.raises(AdvisorError, match="status is unsupported"):
        _build_notification_facts(source)


def _report_json(*, sufficient: bool = False) -> dict[str, object]:
    return {
        "schema_version": "1.1",
        "signal_session": "2026-09-02",
        "as_of": "2026-09-03T20:00:00Z",
        "executive_summary": "One deterministic setup was published.",
        "paper_activity_summary": "No Paper fill has occurred yet.",
        "candidate_notes": [
            {
                "symbol": "VGT",
                "deterministic_status": "ACCEPTED",
                "observation": "The rules accepted this setup.",
                "uncertainties": ["No fill evidence exists."],
            },
            {
                "symbol": "SPY",
                "deterministic_status": "REJECTED",
                "observation": "The deterministic rules rejected this setup.",
                "uncertainties": [],
            },
        ],
        "strategy_observations": ["One session cannot establish expectancy."],
        "risk_observations": ["No real-money execution is authorized."],
        "data_quality_observations": [],
        "next_review_actions": ["Accumulate closed Paper trades."],
        "sample_sufficient_for_strategy_change": sufficient,
        "strategy_change_rationale": "The deterministic sample gate is not met.",
    }


def _settings() -> Settings:
    return Settings.from_env(
        {
            "ADVISOR_ANALYSIS_ENABLED": "true",
            "OPENAI_RESEARCH_ENABLED": "true",
            "OPENAI_API_KEY": "configured",
        }
    )


def test_openai_advisor_uses_strict_no_tool_response_and_validates_identity() -> None:
    observed: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed["payload"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "resp_advisor",
                "model": "gpt-5.6-sol",
                "status": "completed",
                "output_text": json.dumps(_report_json()),
                "usage": {"input_tokens": 300, "output_tokens": 150},
            },
        )

    client = OpenAIAdvisorClient(
        "not-a-real-key",
        model="gpt-5.6-sol",
        reasoning_effort="medium",
        max_output_tokens=2000,
        base_url="https://api.openai.com/v1",
        transport=httpx.MockTransport(handler),
    )
    try:
        report = client.analyze(_source())
    finally:
        client.close()
    payload = observed["payload"]
    assert isinstance(payload, dict)
    assert payload["tools"] == []
    assert payload["tool_choice"] == "none"
    assert payload["store"] is False
    assert payload["text"]["format"]["strict"] is True
    instructions = payload["instructions"]
    assert instructions == BOUNDARY_INSTRUCTIONS
    assert "never compare a current_signal_session detail count" in instructions
    assert "lifetime_snapshot total" in instructions
    assert "signal-origin cohort, NOT an execution-date or market-day" in instructions
    assert "Zero cohort fills does not mean no trades occurred today" in instructions
    assert "Do not infer\ndaily execution totals" in instructions
    assert "published_plans as the complete plan list" in instructions
    assert "paper_performance as deterministic arithmetic" in instructions
    assert "decision_diagnostics is the immutable feature snapshot" in instructions
    assert "email reader needs decisions and changes" in instructions
    assert "not an audit" in instructions
    assert "notable_candidate_evaluations" in instructions
    assert "Never say owner approval is required" in instructions
    assert "SIGNAL_STARVATION" in instructions
    assert "EARLY_DIAGNOSTIC_REPLAY" in instructions
    assert "non-promotable Challenger replay" in instructions
    assert "Execution starvation is NOT_ASSESSABLE" in instructions
    assert PROMPT_VERSION == "daily-paper-evidence-v15"
    assert "Capability is not proof" in instructions
    assert report.response_id == "resp_advisor"
    assert report.sample_sufficient_for_strategy_change is False


def test_ps_050_rejected_candidate_retains_deterministic_diagnostics() -> None:
    diagnostics = {
        "sma50": Decimal("101.25"),
        "sma200": Decimal("99.50"),
        "pullback_depth": Decimal("0.104"),
        "universe": {
            "bucket": "core_technology",
            "median_dollar_volume_20": Decimal("500000000"),
        },
    }
    fact = _candidate_fact(
        {
            "symbol": "EXAMPLE",
            "status": "REJECTED",
            "rejection_reasons": ["PULLBACK_DEPTH_OUT_OF_RANGE"],
            "decision_snapshot": {
                "effective_regime": "GREEN",
                "candidate": None,
                "features": diagnostics,
            },
        }
    )

    assert fact == {
        "symbol": "EXAMPLE",
        "deterministic_status": "REJECTED",
        "effective_regime": "GREEN",
        "candidate": None,
        "decision_diagnostics": {
            "pullback_depth": "0.104",
            "sma200": "99.50",
            "sma50": "101.25",
            "universe": {
                "bucket": "core_technology",
                "median_dollar_volume_20": "500000000",
            },
        },
        "rejection_reasons": ["PULLBACK_DEPTH_OUT_OF_RANGE"],
    }
    assert diagnostics["pullback_depth"] == Decimal("0.104")


def test_ps_050_candidate_fact_rejects_missing_or_malformed_diagnostics() -> None:
    for snapshot in ({"candidate": None}, {"candidate": None, "features": []}):
        try:
            _candidate_fact(
                {
                    "symbol": "EXAMPLE",
                    "status": "REJECTED",
                    "rejection_reasons": ["NO_SETUP"],
                    "decision_snapshot": snapshot,
                }
            )
        except AdvisorError as error:
            assert "decision diagnostics" in str(error)
        else:
            raise AssertionError("Advisor must fail closed without diagnostic evidence")


def test_daily_report_focus_keeps_actions_and_bounds_rejected_detail() -> None:
    candidates: list[dict[str, object]] = [
        {
            "symbol": "ACCEPTED",
            "deterministic_status": "ACCEPTED",
            "rejection_reasons": [],
        },
        *[
            {
                "symbol": f"CAP{index}",
                "deterministic_status": "CAPACITY_SKIPPED",
                "rejection_reasons": [],
            }
            for index in range(8)
        ],
        *[
            {
                "symbol": f"REJ{index:02d}",
                "deterministic_status": "REJECTED",
                "rejection_reasons": ["A"] * (1 + (index % 3)),
            }
            for index in range(12)
        ],
    ]

    selected = _select_notable_candidates(candidates)

    assert selected[0]["symbol"] == "ACCEPTED"
    assert sum(item["deterministic_status"] == "CAPACITY_SKIPPED" for item in selected) == 6
    rejected = [item for item in selected if item["deterministic_status"] == "REJECTED"]
    assert len(rejected) == 6
    assert all(len(item["rejection_reasons"]) <= 2 for item in rejected)


def test_owner_recommendations_are_complete_ranked_and_never_create_real_authority() -> None:
    as_of = datetime(2026, 9, 4, 20, tzinfo=UTC)
    checkpoint = {
        "checkpoint_id": uuid.UUID(int=10),
        "status": "CLEAR",
        "broker": "ALPACA_PAPER",
        "broker_observed_at": as_of,
        "recorded_at": as_of,
        "position_snapshot_id": uuid.UUID(int=11),
        "position_snapshot_complete": True,
        "position_snapshot_broker": "ALPACA_PAPER",
        "position_snapshot_observed_at": as_of,
        "actual_positions": {
            str(uuid.UUID(int=31)): "5",
            str(uuid.UUID(int=32)): "7",
        },
    }
    plan_ids = {
        symbol: uuid.uuid5(uuid.NAMESPACE_DNS, symbol)
        for symbol in ("BUY1", "SELL1", "STALE", "HOLD1")
    }
    exit_ids = {symbol: uuid.uuid5(uuid.NAMESPACE_URL, symbol) for symbol in ("SELL1", "HOLD1")}

    def candidate(symbol: str, status: str, excess_return: str) -> dict[str, object]:
        return {
            "symbol": symbol,
            "deterministic_status": status,
            "candidate": {
                "entry_trigger": "100.00",
                "maximum_entry": "102.00",
                "initial_stop": "95.00",
            },
            "decision_diagnostics": {
                "priority": {
                    "excess_return_vs_qqq_20": excess_return,
                    "confirmation_count": 2,
                    "stop_distance_fraction": "0.05",
                    "median_dollar_volume_20": "500000000",
                }
            },
        }

    plans = [
        {
            "plan_id": plan_ids["BUY1"],
            "symbol": "BUY1",
            "state": "PUBLISHED_NO_SUBMISSION",
            "quantity": 10,
            "entry_trigger": Decimal("100"),
            "maximum_entry": Decimal("102"),
            "initial_stop": Decimal("95"),
            "valid_from": as_of,
            "expires_at": datetime(2026, 9, 8, 20, tzinfo=UTC),
            "has_entry_intent": False,
        },
        {
            "plan_id": plan_ids["SELL1"],
            "symbol": "SELL1",
            "state": "ACTIVE",
            "quantity": 5,
            "entry_trigger": Decimal("50"),
            "maximum_entry": Decimal("51"),
            "initial_stop": Decimal("47"),
            "valid_from": as_of,
            "expires_at": datetime(2026, 9, 8, 20, tzinfo=UTC),
            "has_entry_intent": True,
        },
        {
            "plan_id": plan_ids["STALE"],
            "symbol": "STALE",
            "state": "PUBLISHED_NO_SUBMISSION",
            "quantity": 4,
            "entry_trigger": Decimal("80"),
            "maximum_entry": Decimal("81"),
            "initial_stop": Decimal("77"),
            "valid_from": datetime(2026, 9, 2, 20, tzinfo=UTC),
            "expires_at": datetime(2026, 9, 3, 20, tzinfo=UTC),
            "has_entry_intent": False,
        },
        {"symbol": "OLD", "state": "CANCELED"},
    ]
    positions = [
        {
            "plan_id": plan_ids["SELL1"],
            "symbol": "SELL1",
            "quantity": Decimal("5"),
            "average_entry": Decimal("50.25"),
            "initial_stop": Decimal("47"),
            "valid_from": as_of,
            "expires_at": datetime(2026, 9, 8, 20, tzinfo=UTC),
            "exit_phase": "FULL_EXIT_PENDING",
            "exit_event_id": exit_ids["SELL1"],
            "exit_discrepancy_codes": [],
        },
        {
            "plan_id": plan_ids["HOLD1"],
            "plan_state": "ACTIVE",
            "symbol": "HOLD1",
            "quantity": Decimal("7"),
            "average_entry": Decimal("75.50"),
            "initial_stop": Decimal("70"),
            "valid_from": as_of,
            "expires_at": datetime(2026, 9, 8, 20, tzinfo=UTC),
            "exit_phase": "RUNNER",
            "exit_event_id": exit_ids["HOLD1"],
            "exit_discrepancy_codes": [],
        },
    ]
    artifact = _build_owner_recommendation_artifact(
        candidates=[
            candidate("SELL1", "ACCEPTED", "0.01"),
            candidate("BUY1", "ACCEPTED", "0.03"),
            candidate("HOLD1", "ACCEPTED", "0.02"),
            candidate("STALE", "ACCEPTED", "0.05"),
            candidate("WATCH1", "CAPACITY_SKIPPED", "0.04"),
            candidate("NOPE", "REJECTED", "0.50"),
        ],
        plans=plans,
        positions=positions,
        checkpoint=checkpoint,
        as_of=as_of,
    )

    assert artifact.real_account_execution == "MANUAL_ONLY"
    assert artifact.real_account_sizing == "REFERENCE_ONLY"
    assert artifact.open_paper_positions == 2
    assert artifact.nonterminal_current_session_plans == 2
    assert artifact.capacity_skipped_setups == 1
    items = artifact.items
    assert [(item.rank, item.action, item.symbol) for item in items] == [
        (1, "SELL", "SELL1"),
        (2, "BUY", "BUY1"),
        (3, "HOLD", "HOLD1"),
        (4, "WATCH", "STALE"),
        (5, "WATCH", "WATCH1"),
    ]
    assert items[0].average_entry == "50.25"
    assert items[1].paper_quantity_reference == "10"
    assert items[3].rationale.startswith("Published Paper plan is past")
    assert items[3].evidence_status == "UNVERIFIED"
    assert items[4].paper_quantity_reference is None
    assert "no real order is sent" in items[1].rationale

    artifact_dict = artifact.as_json_value()
    validated = _validated_owner_recommendations({"owner_recommendation_artifact": artifact_dict})
    assert [(item.rank, item.action, item.symbol) for item in validated.items] == [
        (1, "SELL", "SELL1"),
        (2, "BUY", "BUY1"),
        (3, "HOLD", "HOLD1"),
        (4, "WATCH", "STALE"),
        (5, "WATCH", "WATCH1"),
    ]

    artifact_dict["items"][0]["rank"] = 2
    try:
        _validated_owner_recommendations({"owner_recommendation_artifact": artifact_dict})
    except AdvisorError as error:
        assert "artifact is invalid" in str(error)
    else:
        raise AssertionError("Recommendation rank corruption must fail closed")


def test_owner_recommendations_fail_closed_on_unverified_plan_evidence() -> None:
    as_of = datetime(2026, 9, 4, 20, tzinfo=UTC)
    good_checkpoint: dict[str, object] = {
        "checkpoint_id": uuid.UUID(int=20),
        "status": "CLEAR",
        "broker": "ALPACA_PAPER",
        "broker_observed_at": as_of,
        "recorded_at": as_of,
        "position_snapshot_id": uuid.UUID(int=21),
        "position_snapshot_complete": True,
        "position_snapshot_broker": "ALPACA_PAPER",
        "position_snapshot_observed_at": as_of,
        "actual_positions": {},
    }
    good_plan: dict[str, object] = {
        "plan_id": uuid.UUID(int=22),
        "symbol": "AAA",
        "state": "PUBLISHED_NO_SUBMISSION",
        "quantity": 10,
        "entry_trigger": Decimal("100"),
        "maximum_entry": Decimal("102"),
        "initial_stop": Decimal("95"),
        "valid_from": as_of,
        "expires_at": datetime(2026, 9, 8, 20, tzinfo=UTC),
        "has_entry_intent": False,
    }
    cases: list[tuple[dict[str, object] | None, dict[str, object], str]] = [
        (None, good_plan, "BROKER_CHECKPOINT_MISSING"),
        (
            {
                **good_checkpoint,
                "broker_observed_at": as_of.replace(hour=19),
                "position_snapshot_observed_at": as_of.replace(hour=19),
            },
            good_plan,
            "BROKER_CHECKPOINT_STALE",
        ),
        (
            {**good_checkpoint, "position_snapshot_complete": False},
            good_plan,
            "POSITION_SNAPSHOT_INCOMPLETE",
        ),
        (good_checkpoint, {**good_plan, "plan_id": None}, "PLAN_ID_MISSING"),
        (good_checkpoint, {**good_plan, "initial_stop": None}, "PLAN_STOP_MISSING"),
    ]

    for checkpoint, plan, expected_reason in cases:
        artifact = _build_owner_recommendation_artifact(
            candidates=[],
            plans=[plan],
            positions=[],
            checkpoint=checkpoint,
            as_of=as_of,
        )

        assert len(artifact.items) == 1
        assert artifact.items[0].action == "WATCH"
        assert artifact.items[0].evidence_status == "UNVERIFIED"
        assert expected_reason in artifact.items[0].evidence_reasons


def test_future_plan_is_watch_until_activation_window_is_freshly_observed() -> None:
    generated_at = datetime(2026, 9, 4, 20, tzinfo=UTC)
    valid_from = datetime(2026, 9, 8, 13, 30, tzinfo=UTC)
    plan = {
        "plan_id": uuid.UUID(int=42),
        "symbol": "AAA",
        "state": "PUBLISHED_NO_SUBMISSION",
        "quantity": 10,
        "entry_trigger": Decimal("100"),
        "maximum_entry": Decimal("102"),
        "initial_stop": Decimal("95"),
        "valid_from": valid_from,
        "expires_at": datetime(2026, 9, 8, 20, tzinfo=UTC),
        "has_entry_intent": False,
    }

    def checkpoint(observed_at: datetime) -> dict[str, object]:
        return {
            "checkpoint_id": uuid.uuid5(uuid.NAMESPACE_DNS, observed_at.isoformat()),
            "status": "CLEAR",
            "broker": "ALPACA_PAPER",
            "broker_observed_at": observed_at,
            "recorded_at": observed_at,
            "position_snapshot_id": uuid.uuid5(uuid.NAMESPACE_URL, observed_at.isoformat()),
            "position_snapshot_complete": True,
            "position_snapshot_broker": "ALPACA_PAPER",
            "position_snapshot_observed_at": observed_at,
            "actual_positions": {},
        }

    future = _build_owner_recommendation_artifact(
        candidates=[],
        plans=[plan],
        positions=[],
        checkpoint=checkpoint(generated_at),
        as_of=generated_at,
    )
    active = _build_owner_recommendation_artifact(
        candidates=[],
        plans=[plan],
        positions=[],
        checkpoint=checkpoint(valid_from),
        as_of=valid_from,
    )

    assert future.items[0].action == "WATCH"
    assert future.items[0].evidence_status == "VERIFIED"
    assert "not reached its entry window" in future.items[0].rationale
    assert active.items[0].action == "BUY"
    assert active.valid_until == valid_from + timedelta(minutes=10)


def test_openai_advisor_cannot_widen_deterministic_sample_gate() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "resp_bad",
                "model": "gpt-5.6-sol",
                "status": "completed",
                "output_text": json.dumps(_report_json(sufficient=True)),
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    client = OpenAIAdvisorClient(
        "unused",
        model="gpt-5.6-sol",
        reasoning_effort="medium",
        max_output_tokens=2000,
        base_url="https://api.openai.com/v1",
        transport=httpx.MockTransport(handler),
    )
    try:
        try:
            client.analyze(_source(sufficient=False))
        except Exception as error:
            assert "sample sufficiency" in str(error)
        else:
            raise AssertionError("Advisor must not widen the deterministic sample gate")
    finally:
        client.close()


class _Repository:
    def __init__(self, source: AdvisorInput | None, created: bool = True) -> None:
        self.source = source
        self.created = created
        self.persisted = False

    def next_input(self, *, model: str, prompt_version: str) -> AdvisorInput | None:
        del model, prompt_version
        return self.source

    def persist(self, **_: object) -> bool:
        self.persisted = True
        return self.created


class _Client:
    def analyze(self, source: AdvisorInput) -> AdvisorReport:
        return AdvisorReport(
            schema_version="1.1",
            signal_session=source.signal_session.isoformat(),
            as_of="2026-09-03T20:00:00Z",
            executive_summary="Summary",
            paper_activity_summary="No fills",
            candidate_notes=(CandidateNote("VGT", "ACCEPTED", "Observed", ()),),
            strategy_observations=(),
            risk_observations=(),
            data_quality_observations=(),
            next_review_actions=(),
            sample_sufficient_for_strategy_change=False,
            strategy_change_rationale="Insufficient sample",
            response_id="resp",
            model="gpt-5.6-sol",
            input_tokens=10,
            output_tokens=20,
        )

    def close(self) -> None:
        return None


class _FailingClient:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def analyze(self, source: AdvisorInput) -> AdvisorReport:
        del source
        raise self.error

    def close(self) -> None:
        return None


def test_cycle_is_idempotent_and_sanitizes_failures() -> None:
    repository = _Repository(_source())
    complete = run_advisor_cycle(
        settings=_settings(), repository=repository, client=_Client(), now=NOW
    )
    assert complete.status == "COMPLETE"
    assert complete.report_created is True
    assert repository.persisted is True

    idle = run_advisor_cycle(
        settings=_settings(), repository=_Repository(None), client=_Client(), now=NOW
    )
    assert idle.status == "IDLE"
    assert idle.reason_codes == ("NO_UNANALYZED_SESSION",)

    token_limited = run_advisor_cycle(
        settings=_settings(),
        repository=_Repository(_source()),
        client=_FailingClient(
            AdvisorError("OpenAI advisor response exceeded its output-token limit.")
        ),
        now=NOW,
    )
    assert token_limited.status == "FAILED_CLOSED"
    assert token_limited.reason_codes == ("ADVISOR_RESPONSE_TOKEN_LIMIT",)

    unknown = run_advisor_cycle(
        settings=_settings(),
        repository=_Repository(_source()),
        client=_FailingClient(RuntimeError("sensitive internal detail")),
        now=NOW,
    )
    assert unknown.reason_codes == ("ADVISOR_CYCLE_FAILED",)


def test_paper_performance_facts_deduplicate_lifecycle_and_fail_closed() -> None:
    complete_plan = uuid.uuid4()
    incomplete_plan = uuid.uuid4()
    nonexecuted_plan = uuid.uuid4()
    closed_at = datetime(2026, 9, 4, 20, tzinfo=UTC)

    def row(
        plan_id: uuid.UUID,
        *,
        fill_id: uuid.UUID | None,
        purpose: str | None,
        quantity: str | None,
        price: str | None,
        executed_at: datetime | None,
    ) -> dict[str, object]:
        return {
            "trade_plan_id": plan_id,
            "symbol": "VGT",
            "signal_session": date(2026, 9, 3),
            "initial_stop": Decimal("95"),
            "lifecycle_closed_at": closed_at,
            "fill_id": fill_id,
            "broker": "ALPACA_PAPER" if fill_id else None,
            "quantity": Decimal(quantity) if quantity else None,
            "price": Decimal(price) if price else None,
            "executed_at": executed_at,
            "purpose": purpose,
        }

    facts = _paper_performance_facts(
        [
            row(
                complete_plan,
                fill_id=uuid.uuid4(),
                purpose="ENTRY",
                quantity="2",
                price="100",
                executed_at=closed_at.replace(hour=14),
            ),
            row(
                complete_plan,
                fill_id=uuid.uuid4(),
                purpose="EXIT_SUBMIT_MARKET_SELL",
                quantity="2",
                price="106",
                executed_at=closed_at.replace(hour=19),
            ),
            row(
                incomplete_plan,
                fill_id=uuid.uuid4(),
                purpose="ENTRY",
                quantity="1",
                price="100",
                executed_at=closed_at.replace(hour=15),
            ),
            row(
                nonexecuted_plan,
                fill_id=None,
                purpose=None,
                quantity=None,
                price=None,
                executed_at=None,
            ),
        ]
    )

    assert facts["closed_plan_lifecycles"] == 3
    assert facts["complete_closed_trades"] == 1
    assert facts["incomplete_executed_trade_count"] == 1
    assert facts["non_executed_closed_plan_count"] == 1
    assert facts["gross_realized_pnl"] == "12.00000000"
    assert facts["average_realized_r_multiple"] == "1.200000000000"
    assert facts["incomplete_executed_trades"][0]["reason_codes"] == [
        "PAPER_PERFORMANCE_NO_EXIT_FILLS"
    ]
