"""Prompt-only packing; saved facts and deterministic validators remain untouched.

Byte targets are packaging limits, not token estimates. Required focus identities,
recommendations, safety and execution facts are never removed to meet a target;
the existing provider token-count gate still decides whether a paid call fits.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import Any

DAILY_BYTE_TARGET = 36_000
WEEKLY_BYTE_TARGET = 23_000
_FEATURES = frozenset(
    {
        "history_count",
        "canonical_history_count",
        "sma50",
        "sma200",
        "sma50_t_minus_10",
        "pivot_session",
        "pivot_high",
        "pullback_low",
        "pullback_depth",
        "confirmation_predicates",
        "confirmation_count",
        "atr14",
        "entry_trigger",
        "maximum_entry",
        "initial_stop",
        "universe",
        "priority",
    }
)
_UNIVERSE = frozenset(
    {
        "bucket",
        "listing_sessions",
        "minimum_listing_sessions",
        "latest_close",
        "minimum_price",
        "median_dollar_volume_20",
        "minimum_median_dollar_volume_20",
    }
)
_PRIORITY = frozenset(
    {
        "excess_return_vs_qqq_20",
        "confirmation_count",
        "stop_distance_fraction",
        "median_dollar_volume_20",
    }
)
_PROSE = frozenset(
    {
        "executive_summary",
        "strategy_observations",
        "next_review_actions",
        "weekly_critique",
        "rationale",
        "thesis",
        "interpretation",
    }
)


def _size(value: object) -> int:
    return len(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def compact_advisor_input(facts: Mapping[str, Any], *, weekly: bool) -> dict[str, Any]:
    """Call after compact_event_input, and use this result only for the prompt.

    Focus and recommendation lists keep every item in original order. Omitted
    details are UNKNOWN, never no-risk evidence. Arbitrarily large required facts
    may exceed the target: they are preserved and explicitly marked for the
    unchanged authoritative input-token guard to reject.
    """
    packet = copy.deepcopy(dict(facts))
    target = WEEKLY_BYTE_TARGET if weekly else DAILY_BYTE_TARGET
    notes: dict[str, Any] = {
        "schema_version": "advisor-prompt-packing-v1",
        "byte_target": target,
        "source_bytes": _size(facts),
        "focus_items_omitted": 0,
        "recommendation_items_omitted": 0,
        "omitted_information": "UNKNOWN; omission is not evidence of absence or safety",
        "validation": "FULL_SAVED_FACTS_UNCHANGED; projection is not a validation artifact",
        "limits": {
            "historical_prose_characters": 120 if weekly else 180,
            "attribution_trade_details": 3 if weekly else 5,
            "attribution_evidence_ids_per_kind": 3,
        },
        "omitted_diagnostic_fields": 0,
    }
    packet["prompt_compaction"] = notes
    candidates = packet.get("notable_candidate_evaluations")
    if isinstance(candidates, list):
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            diagnostics = candidate.get("decision_diagnostics")
            if not isinstance(diagnostics, dict):
                continue
            setup = candidate.get("candidate")
            setup = setup if isinstance(setup, dict) else {}
            selected = {}
            for key, value in diagnostics.items():
                if key not in _FEATURES or (key in setup and setup[key] == value):
                    notes["omitted_diagnostic_fields"] += 1
                    continue
                if key == "universe" and isinstance(value, dict):
                    value = {k: v for k, v in value.items() if k in _UNIVERSE}
                elif key == "priority" and isinstance(value, dict):
                    value = {k: v for k, v in value.items() if k in _PRIORITY}
                selected[key] = value
            candidate["decision_diagnostics"] = selected
        notes["diagnostic_projection"] = (
            "Essential numeric features only; identical setup features remain in candidate. "
            "Regime history, hashes and metadata omitted. Deterministic status is authoritative."
        )
    recommendations = packet.get("owner_recommendation_artifact")
    if isinstance(recommendations, dict):
        recommendations.pop("checkpoint_actual_positions_hash", None)
        for item in recommendations.get("items", []):
            if isinstance(item, dict):
                # Preserve all price/quantity/expiry, evidence and holding safety
                # fields. Repeated explanatory prose is not action authority.
                item.pop("rationale", None)
        notes["owner_rationale_omitted"] = True
    attribution = packet.get("research_attribution")
    if isinstance(attribution, dict):
        packet["research_attribution"] = _attribution(attribution, 3 if weekly else 5)
    review = packet.get("weekly_review")
    if isinstance(review, dict):
        _compact_history(review, 120 if weekly else 180)
        if review.get("learning_activity") == packet.get("learning_activity"):
            review["learning_activity"] = {"same_as": "learning_activity"}
    # Duplicate holding position snapshots are preserved only as a reference when
    # their complete values actually match; no inference from matching symbols.
    _remove_exact_duplicate_positions(packet)
    # Under pressure omit only historical narrative; current identities,
    # recommendations, essential numeric diagnostics and safety fields survive.
    if _size(packet) > target and isinstance(review, dict):
        _compact_history(review, 0)
        notes["limits"]["historical_prose_characters"] = 0
    notes["byte_target_exceeded"] = False
    notes["token_count_gate_required"] = True
    notes["byte_target_exceeded"] = _size(packet) > target
    return packet


def _compact_history(review: dict[str, Any], characters: int) -> None:
    prior = review.get("prior_reports")
    if not isinstance(prior, list):
        return
    for report in prior:
        if not isinstance(report, dict):
            continue
        for key in _PROSE:
            if key not in report:
                continue
            value = report[key]
            if characters == 0:
                report[key] = "UNKNOWN (historical prose omitted for input budget)"
            elif isinstance(value, str):
                report[key] = value[:characters]
            elif isinstance(value, list):
                # These fields are historical prose, never focus identity lists.
                report[key] = [str(item)[:characters] for item in value[:2]]
        report["prose_excerpt_limit_characters"] = characters


def _attribution(source: dict[str, Any], limit: int) -> dict[str, Any]:
    value = {key: item for key, item in source.items() if key != "trades"}
    trades = source.get("trades")
    if not isinstance(trades, list):
        value["trades"] = trades
        return value
    compact = []
    for trade in trades[:limit]:
        if not isinstance(trade, dict):
            continue
        item = {
            key: item
            for key, item in trade.items()
            if key not in {"fills", "exit_events", "exit_commands"}
        }
        evidence = {}
        for kind in ("fills", "exit_events", "exit_commands"):
            rows = trade.get(kind)
            rows = rows if isinstance(rows, list) else []
            evidence[kind] = {
                "count": len(rows),
                "ids": [row.get("id") for row in rows[:3] if isinstance(row, dict)],
                "ids_omitted": max(0, len(rows) - 3),
            }
        item["evidence_references"] = evidence
        compact.append(item)
    value["trades"] = compact
    value["trade_detail_compaction"] = {
        "source_trade_count": len(trades),
        "included_trade_count": len(compact),
        "omitted_trade_count": len(trades) - len(compact),
        "raw_fill_and_lifecycle_rows": "OMITTED; saved source retains full bounded evidence",
        "portfolio_summary_scope": "UNCHANGED; do not recompute from selected trade details",
    }
    return value


def _remove_exact_duplicate_positions(packet: dict[str, Any]) -> None:
    # Only remove literal redundant copies, not similarly named but semantically
    # distinct broker snapshots. Normal current position facts are left intact.
    artifact = packet.get("owner_recommendation_artifact")
    positions = packet.get("open_internal_positions")
    if not isinstance(artifact, dict) or not isinstance(positions, list):
        return
    for item in artifact.get("items", []):
        if not isinstance(item, dict):
            continue
        for key in ("position_snapshot", "holding_snapshot"):
            snapshot = item.get(key)
            if isinstance(snapshot, dict) and snapshot in positions:
                item[key] = {
                    "same_as": "open_internal_positions",
                    "index": positions.index(snapshot),
                }
