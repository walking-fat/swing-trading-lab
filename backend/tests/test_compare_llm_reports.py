"""W-16 comparison script on fixture rows (no database, no network)."""
from __future__ import annotations

import json
from copy import deepcopy
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from scripts import compare_llm_reports as script
from swing_trading_assistant.model_usage import ModelPrice


def _report(provider: str, *, verdict: str | None = None, extra_note: bool = False,
            usage: dict[str, Any] | None = None) -> dict[str, Any]:
    notes = [{"symbol": "VGT", "deterministic_status": "ACCEPTED", "observation": "o",
              "uncertainties": []}]
    if extra_note:
        notes.append({"symbol": "XLK", "deterministic_status": "REJECTED", "observation": "o",
                      "uncertainties": []})
    report: dict[str, Any] = {
        "schema_version": "1.1", "provider": provider,
        "candidate_notes": notes, "strategy_observations": ["s"], "risk_observations": [],
        "data_quality_observations": [], "next_review_actions": ["a"],
        "sample_sufficient_for_strategy_change": False,
        "owner_recommendations": {"items": [{"action": "BUY", "symbol": "VGT"},
                                            {"action": "WATCH", "symbol": "XLK"}]},
        "llm_usage": usage or {},
    }
    if verdict is not None:
        report["weekly_critique"] = {"verdict": verdict}
    return report


PRIMARY_USAGE = {"served_model": "gpt-5.6-terra", "input_tokens": 9000, "output_tokens": 900,
                 "cache_read_input_tokens": None, "cache_creation_input_tokens": None,
                 "cost_usd": None, "cost_status": "UNKNOWN", "latency_ms": 41000}
CANARY_USAGE = {"served_model": "claude-opus-5-5", "input_tokens": 10000,
                "output_tokens": 1000, "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 3000, "cost_usd": None,
                "cost_status": "UNKNOWN", "latency_ms": 52000}


def _row(*, canary_report: dict[str, Any] | None = None, failed: bool = False,
         primary_model: str = "gpt-5.6-terra", session: str = "2026-10-20",
         primary_report: dict[str, Any] | None = None, as_text: bool = False) -> dict[str, Any]:
    canary: dict[str, Any] = {"canary": True, "provider": "anthropic",
                              "model": "claude-opus-5-5", "signal_session": session,
                              "strategy_id": "champion_trend_pullback",
                              "strategy_version": "1.0.0"}
    if failed:
        canary["reason"] = "ADVISOR_RESPONSE_REFUSED"
    else:
        canary.update(input_tokens=10000, output_tokens=1000,
                      report=canary_report or _report("anthropic", usage=CANARY_USAGE))
    primary = primary_report or _report("openai", usage=PRIMARY_USAGE)
    return {
        "canary_action": "ADVISOR_CANARY_FAILED" if failed else "ADVISOR_CANARY_REPORT",
        "canary": json.dumps(canary) if as_text else canary,
        "primary_model": primary_model, "primary_input_tokens": 9000,
        "primary_output_tokens": 900,
        "primary_report": json.dumps(primary) if as_text else primary,
    }


def test_agreeing_pair_and_cost_from_price_table() -> None:
    table = {"claude-opus-5-5": ModelPrice(Decimal("4"), Decimal("20"), date(2026, 10, 19),
                                           Decimal("0.20"), Decimal("5.00"))}
    pair = script.compare_pair(_row(), table)
    agreement = pair["agreement"]
    assert agreement["recommendation_set_equal"] is True
    assert agreement["candidate_ordering_equal"] is True
    assert agreement["numeric_fields_equal"] is True
    assert pair["primary"]["provider"] == "openai" and pair["primary"]["status"] == "VALID"
    assert pair["primary"]["cost_status"] == "UNKNOWN"  # gpt row not in the table
    canary = pair["canary"]
    assert canary["provider"] == "anthropic" and canary["latency_ms"] == 52000
    # 7000 uncached x 4 + 3000 cache writes x 5 + 1000 out x 20 per million
    assert Decimal(canary["cost_usd"]) == Decimal("0.063")
    assert canary["cost_status"] == "KNOWN"


def test_disagreements_are_reported_field_by_field() -> None:
    weekly = _row(canary_report=_report("anthropic", verdict="CHANGE", extra_note=True,
                                        usage=CANARY_USAGE),
                  primary_report=_report("openai", verdict="KEEP", usage=PRIMARY_USAGE))
    changed = deepcopy(weekly)
    changed["canary"]["report"]["owner_recommendations"]["items"].pop()
    pair = script.compare_pair(changed)
    agreement = pair["agreement"]
    assert agreement["recommendation_set_equal"] is False
    assert agreement["candidate_ordering_equal"] is False
    assert agreement["numeric_fields_equal"] is False
    assert agreement["numeric_fields"]["candidate_notes_count"] == {
        "primary": 1, "canary": 2, "equal": False}
    assert agreement["weekly_verdict"] == {"primary": "KEEP", "canary": "CHANGE",
                                           "equal": False}


def test_failed_canary_and_fallback_primary_are_not_compared() -> None:
    failed = script.compare_pair(_row(failed=True))
    assert failed["canary"] == {"provider": "anthropic", "model": "claude-opus-5-5",
                                "status": "FAILED", "reason": "ADVISOR_RESPONSE_REFUSED"}
    assert failed["agreement"] is None
    fallback = script.compare_pair(_row(primary_model="deterministic-fallback"))
    assert fallback["primary"]["status"] == "FALLBACK"
    assert fallback["primary"]["provider"] == "deterministic"
    assert fallback["agreement"] is None
    missing = script.compare_pair({**_row(), "primary_report": None})
    assert missing["primary"] == {"status": "MISSING"} and missing["agreement"] is None


def test_collect_runs_one_read_only_query_and_renders_table_and_json() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    rows = [_row(as_text=True), _row(failed=True, session="2026-10-21")]

    def run(sql: str, params: Any) -> list[dict[str, Any]]:
        calls.append((sql, dict(params)))
        return rows

    summary = script.collect(run, since="2026-10-20")
    assert calls == [(script.PAIRS_SQL, {"since": "2026-10-20"})]
    assert "INSERT" not in script.PAIRS_SQL.upper() and "UPDATE" not in script.PAIRS_SQL.upper()
    assert summary["sessions"] == 2 and summary["comparable_sessions"] == 1
    assert summary["agreement_counts"]["candidate_ordering_equal"] == 1
    totals = summary["totals"]
    assert totals["canary:anthropic"]["reports"] == 2
    assert totals["canary:anthropic"]["valid"] == 1 and totals["canary:anthropic"]["failed"] == 1
    assert totals["canary:anthropic"]["cache_creation_input_tokens"] == 3000
    table = script.render_table(summary)
    assert "2026-10-20 | openai:VALID | anthropic:VALID | = | = | = | -" in table
    assert "anthropic:FAILED(ADVISOR_RESPONSE_REFUSED)" in table
    json.dumps(summary, default=str)


def test_main_rejects_a_bad_date() -> None:
    with pytest.raises(SystemExit):
        script.main(["--since", "20 Oct", "--database-url", "postgresql://unused"])
