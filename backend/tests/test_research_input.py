"""Prompt compaction preserves deterministic safety and all required identities."""

import copy
import json

import pytest

from swing_trading_assistant.research_input import (
    DAILY_BYTE_TARGET,
    WEEKLY_BYTE_TARGET,
    compact_advisor_input,
)


def _large_facts():
    history = [
        {
            "session": f"2026-08-{day:02}",
            "score": 3,
            "raw_regime": "GREEN",
            "predicates": [True, True, True],
        }
        for day in range(1, 22)
    ]
    candidate = {
        "entry_trigger": "100.01",
        "maximum_entry": "100.99",
        "initial_stop": "90.99",
        "confirmation_count": 3,
    }
    positions = [
        {
            "symbol": "HELD",
            "quantity": "10",
            "available_quantity": "0",
            "exit_phase": "QUARANTINED",
            "exit_discrepancy_codes": ["UNKNOWN_PROTECTION"],
        }
    ]
    holding = {
        "held_quantity": "10",
        "available_quantity": "0",
        "broker_unavailable_quantity": "10",
        "protection_status": "UNKNOWN",
        "reservation_reason": "UNKNOWN",
        "quantity_evidence_status": "VERIFIED",
        "exit_phase": "QUARANTINED",
        "observed_at": "2026-09-25T20:00:00Z",
    }
    return {
        "as_of": "2026-09-25T20:00:00Z",
        "strategy": {"version": "v3"},
        "paper_activity": {"sample_sufficient_for_strategy_change": False},
        "analysis_limits": {
            "llm_can_submit_orders": False,
            "real_account_execution": "MANUAL_ONLY",
        },
        "candidate_population": {"discovery_coverage": {"nomination_coverage_complete": False}},
        "notable_candidate_evaluations": [
            {
                "symbol": f"TEST{i}",
                "deterministic_status": "CAPACITY_SKIPPED",
                "effective_regime": "GREEN",
                "candidate": copy.deepcopy(candidate),
                "rejection_reasons": ["PORTFOLIO_CAPACITY"],
                "decision_diagnostics": {
                    **candidate,
                    "sma50": "95.50",
                    "sma200": "85.00",
                    "sma50_t_minus_10": "92.30",
                    "regime_history": history,
                    "content_hash": "a" * 64,
                    "metadata": {"duplicate_snapshot": history},
                    "priority": {"excess_return_vs_qqq_20": "0.02", "confirmation_count": 3},
                    "universe": {
                        "latest_close": "98.00",
                        "median_dollar_volume_20": "123456789",
                        "version": "irrelevant-repeated-hash" * 15,
                    },
                },
            }
            for i in range(12)
        ],
        "owner_recommendation_artifact": {
            "real_account_positions_verified": False,
            "real_account_execution": "MANUAL_ONLY",
            "evidence_status": "UNVERIFIED",
            "valid_until": "2026-09-25T20:00:00Z",
            "items": [
                {
                    "rank": i + 1,
                    "symbol": f"TEST{i}",
                    "action": "WATCH",
                    "action_scope": "PAPER_REFERENCE",
                    "real_account_action": "NOT_ASSESSED",
                    "evidence_status": "UNVERIFIED",
                    "evidence_reasons": ["STALE_CHECKPOINT"],
                    "plan_id": f"plan-{i}",
                    "initial_stop": "90.99",
                    "maximum_entry": "100.99",
                    "holding_context": holding,
                    "holding_snapshot": positions[0],
                    "rationale": "No real-account action; unknown stale evidence. " * 10,
                }
                for i in range(15)
            ],
        },
        "open_internal_positions": positions,
        "weekly_review": {
            "cadence": {"status": "ELIGIBLE"},
            "performance": {"net_realized_pnl": None},
            "prior_reports": [
                {
                    "id": f"report-{i}",
                    "as_of": "2026-09-24",
                    "executive_summary": "Previous narrative. " * 35,
                    "strategy_observations": ["Unknown. " * 50] * 4,
                    "weekly_critique": "Prior critique. " * 45,
                }
                for i in range(3)
            ],
        },
        "research_attribution": {
            "promotion_eligible": False,
            "portfolio_attribution": {"gross_realized_pnl": "10.00", "scope": "SAMPLE_ONLY"},
            "trades": [
                {
                    "trade_plan_id": f"p{i}",
                    "performance_status": "INCOMPLETE",
                    "reason_codes": ["NO_CLOSED_LIFECYCLE_AS_OF"],
                    "fills": [
                        {"id": f"fill-{n}", "content_hash": "a" * 64, "price": "100"}
                        for n in range(20)
                    ],
                    "exit_events": [{"id": "event", "phase": "RUNNER"}],
                    "exit_commands": [],
                }
                for i in range(30)
            ],
        },
        "event_context": {
            "events": [{"source_id": "source", "symbols": ["TEST1"]}],
            "compaction": {"packet_byte_limit": 3000},
        },
    }


@pytest.mark.parametrize("weekly,target", [(True, WEEKLY_BYTE_TARGET), (False, DAILY_BYTE_TARGET)])
def test_large_packets_fit_without_dropping_focus_or_safety(weekly, target):
    facts = _large_facts()
    before = copy.deepcopy(facts)
    compact = compact_advisor_input(facts, weekly=weekly)
    assert facts == before
    assert compact == compact_advisor_input(facts, weekly=weekly)
    size = len(json.dumps(compact, sort_keys=True, separators=(",", ":")).encode())
    assert size <= target
    assert compact["prompt_compaction"]["byte_target_exceeded"] is False
    original = facts["notable_candidate_evaluations"]
    candidates = compact["notable_candidate_evaluations"]
    assert [c["symbol"] for c in candidates] == [c["symbol"] for c in original]
    for old, new in zip(original, candidates, strict=True):
        for key in ("candidate", "rejection_reasons", "deterministic_status", "effective_regime"):
            assert new[key] == old[key]
        assert new["decision_diagnostics"]["sma50"] == "95.50"
        assert "regime_history" not in new["decision_diagnostics"]
    for key in (
        "paper_activity",
        "analysis_limits",
        "candidate_population",
        "open_internal_positions",
        "event_context",
    ):
        assert compact[key] == facts[key]
    old_items = facts["owner_recommendation_artifact"]["items"]
    new_items = compact["owner_recommendation_artifact"]["items"]
    assert len(old_items) == len(new_items)
    for old, new in zip(old_items, new_items, strict=True):
        for key in (
            "rank",
            "symbol",
            "action",
            "action_scope",
            "real_account_action",
            "plan_id",
            "evidence_status",
            "evidence_reasons",
            "holding_context",
            "initial_stop",
        ):
            assert new[key] == old[key]
    attribution = compact["research_attribution"]
    assert (
        attribution["portfolio_attribution"]
        == facts["research_attribution"]["portfolio_attribution"]
    )
    assert attribution["promotion_eligible"] is False
    assert attribution["trades"][0]["evidence_references"]["fills"]["ids"] == [
        "fill-0",
        "fill-1",
        "fill-2",
    ]
    assert "fills" not in attribution["trades"][0]
    assert attribution["trade_detail_compaction"]["omitted_trade_count"] > 0
    assert "UNKNOWN" in compact["prompt_compaction"]["omitted_information"]


def test_irreducible_required_identity_data_is_not_cut_to_fake_budget_fit():
    facts = {
        "notable_candidate_evaluations": [
            {
                "symbol": f"S{i}",
                "deterministic_status": "QUARANTINED",
                "rejection_reasons": ["UNKNOWN"],
            }
            for i in range(1000)
        ],
        "analysis_limits": {"llm_can_submit_orders": False},
    }
    result = compact_advisor_input(facts, weekly=True)
    assert result["notable_candidate_evaluations"] == facts["notable_candidate_evaluations"]
    assert result["prompt_compaction"]["byte_target_exceeded"] is True
    assert result["prompt_compaction"]["token_count_gate_required"] is True


def test_missing_and_non_dict_optional_packets_remain_unknown():
    facts = {
        "notable_candidate_evaluations": [
            {"symbol": "TEST", "candidate": None, "decision_diagnostics": None}
        ],
        "owner_recommendation_artifact": None,
        "research_attribution": None,
    }
    compact = compact_advisor_input(facts, weekly=False)
    for key in facts:
        assert compact[key] == facts[key]
