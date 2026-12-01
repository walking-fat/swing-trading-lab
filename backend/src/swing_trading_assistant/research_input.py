"""Prompt-only packing; saved facts and deterministic validators remain untouched.

Byte targets are packaging limits, not token estimates. Required focus identities,
recommendations, safety and execution facts are never removed to meet a target;
the existing provider token-count gate still decides whether a paid call fits.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import Any, cast

DAILY_BYTE_TARGET = 36_000
WEEKLY_BYTE_TARGET = 23_000
# W-35: above this many open Paper positions, only positions needing attention keep
# full detail (at most this many); every other position becomes one compact line.
POSITION_FULL_DETAIL_LIMIT = 12
_ROUTINE_EXIT_PHASES = frozenset({"INITIAL_PROTECTION", "RUNNER"})
_POSITION_IDENTITY_FIELDS = ("plan_id", "initial_stop", "exit_event_id", "quantity")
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
    # Many open positions: routine ones become one line each, stated in the notes.
    _compact_positions(packet, notes)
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


def _compact_positions(packet: dict[str, Any], notes: dict[str, Any]) -> None:
    """Prompt-only: full detail for positions needing attention, one line for the rest.

    Applies only above POSITION_FULL_DETAIL_LIMIT open positions. Positions kept in
    full are copied unchanged. Every compacted position keeps its symbol, quantity,
    available quantity, stop, average entry, exit phase and recommendation in its
    line, and its recommendation item keeps rank, symbol, action and evidence
    status. The count of compacted positions is stated in the notes. Saved facts,
    validation and the deterministic owner report are unchanged.
    """
    positions = packet.get("open_internal_positions")
    if not isinstance(positions, list) or len(positions) <= POSITION_FULL_DETAIL_LIMIT:
        return
    artifact = packet.get("owner_recommendation_artifact")
    raw_items = artifact.get("items") if isinstance(artifact, dict) else None
    items: list[Any] = raw_items if isinstance(raw_items, list) else []
    held: dict[str, list[int]] = {}
    for index, item in enumerate(items):
        if isinstance(item, dict) and item.get("holding_context") is not None:
            held.setdefault(str(item.get("symbol")), []).append(index)
    symbol_rows: dict[str, int] = {}
    for row in positions:
        if isinstance(row, dict):
            symbol = str(row.get("symbol"))
            symbol_rows[symbol] = symbol_rows.get(symbol, 0) + 1

    def matched_item(row: dict[str, Any]) -> dict[str, Any] | None:
        symbol = str(row.get("symbol"))
        indexes = held.get(symbol, [])
        if symbol_rows.get(symbol) != 1 or len(indexes) != 1:
            return None
        return cast(dict[str, Any], items[indexes[0]])

    def needs_attention(row: object) -> bool:
        if not isinstance(row, dict):
            return True
        item = matched_item(row)
        return (
            row.get("exit_phase") not in _ROUTINE_EXIT_PHASES
            or bool(row.get("exit_discrepancy_codes"))
            or any(row.get(key) is None for key in _POSITION_IDENTITY_FIELDS)
            or item is None
            or item.get("action") != "HOLD"
            or item.get("evidence_status") != "VERIFIED"
        )

    attention = [needs_attention(row) for row in positions]
    full = {index for index, flag in enumerate(attention) if flag}
    full = set(sorted(full)[:POSITION_FULL_DETAIL_LIMIT])
    compact_rows = [
        (row, attention[index]) for index, row in enumerate(positions) if index not in full
    ]
    lines: list[str] = []
    for row, _ in compact_rows:
        item = matched_item(row) if isinstance(row, dict) else None
        lines.append(_position_line(row, item))
        if item is not None:
            items[held[str(row.get("symbol"))][0]] = {
                "rank": item.get("rank"),
                "symbol": item.get("symbol"),
                "action": item.get("action"),
                "evidence_status": item.get("evidence_status"),
                "detail": "COMPACTED; see open_internal_positions_compact",
            }
    total = len(positions)
    packet["open_internal_positions"] = [positions[index] for index in sorted(full)]
    packet["open_internal_positions_compact"] = lines
    compacted_attention = sum(1 for _, flag in compact_rows if flag)
    notes["position_compaction"] = {
        "summary": (
            f"{total} open Paper positions: {len(full)} in full detail in "
            f"open_internal_positions, {len(lines)} compacted to one line each in "
            f"open_internal_positions_compact ({compacted_attention} of them need attention)."
        ),
        "positions_total": total,
        "positions_full_detail": len(full),
        "positions_compacted": len(lines),
        "compacted_positions_needing_attention": compacted_attention,
        "full_detail_limit": POSITION_FULL_DETAIL_LIMIT,
        "rule": (
            "Above the limit, positions needing attention (exit phase other than "
            "INITIAL_PROTECTION/RUNNER, a discrepancy, missing plan/stop/exit/quantity "
            "evidence, or a recommendation other than VERIFIED HOLD) keep full detail, "
            "first ones first, up to the limit; every other position is one line."
        ),
        "line_fields": "symbol qty avail stop entry phase rec(action/evidence) rank",
        "omitted_for_compacted": (
            "plan_id, exit_event_id, plan_state, valid_from, expires_at, holding_context "
            "and recommendation constants; UNKNOWN here, saved facts and the owner "
            "report are unchanged"
        ),
    }


def _position_line(row: object, item: dict[str, Any] | None) -> str:
    if not isinstance(row, dict):
        return "UNKNOWN position row"
    action = f"{item.get('action')}/{item.get('evidence_status')}" if item else "UNKNOWN"
    rank = item.get("rank") if item else "UNKNOWN"
    return (
        f"{row.get('symbol')} qty={row.get('quantity')} avail={row.get('available_quantity')} "
        f"stop={row.get('initial_stop')} entry={row.get('average_entry')} "
        f"phase={row.get('exit_phase')} rec={action} rank={rank}"
    )
