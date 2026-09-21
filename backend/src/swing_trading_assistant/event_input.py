"""Deterministic optional-context packing before the single paid input count.

The full saved evidence is unchanged. Core execution/performance facts are never
removed here. Byte sizes are packaging bounds, not model-token estimates.
"""
import json
from collections.abc import Mapping
from typing import Any


def _size(value: object) -> int:
    return len(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def compact_event_input(
    facts: Mapping[str, Any], *, weekly: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    original = facts.get("event_context")
    if not isinstance(original, Mapping):
        return dict(facts), dict(facts)
    budget = 3000 if weekly else 5000
    events = original.get("events", [])
    events = [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []
    prior = original.get("prior_assessments", [])
    prior = [p for p in prior if isinstance(p, dict)] if isinstance(prior, list) else []
    packet: dict[str, Any] = {key: original.get(key) for key in (
        "schema_version", "signal_asof", "context_asof", "status", "covered_symbols",
        "provider_requests", "provider_request_count_basis", "provider_cost",
    )}
    packet.update(events=[], prior_assessments=[], coverage=[], limitations=[
        "Optional packet is selected/compacted; omitted information is UNKNOWN, not no risk.",
        "Scheduled macro calendar not covered; geopolitical coverage not comprehensive.",
    ], compaction={"source_events": len(events), "source_prior_reports": len(prior),
                   "omitted_events": len(events), "omitted_prior_reports": len(prior),
                   "packet_byte_limit": budget})
    groups: dict[tuple[str, str], list[str]] = {}
    coverage = original.get("coverage", [])
    for row in coverage if isinstance(coverage, list) else []:
        if isinstance(row, dict):
            group_key = (str(row.get("provider", "UNKNOWN"))[:30],
                         str(row.get("status", "UNKNOWN"))[:20])
            groups.setdefault(group_key, []).append(str(row.get("scope", "UNKNOWN"))[:30])
    packet["coverage"] = [{"provider": key[0], "status": key[1],
                           "scopes": scopes, "scope_count": len(scopes)}
                          for key, scopes in sorted(groups.items())]
    packet["compaction"]["coverage_reasons_omitted"] = True
    # Mature reports were selected by the repository first. Reserve their space
    # before current news; never replace them with only the latest pending notes.
    for saved in prior[:1]:
        assessments = saved.get("assessments")
        if not isinstance(assessments, list) or not assessments:
            continue
        first = assessments[0]
        if not isinstance(first, dict):
            continue
        assessment: dict[str, Any] = {key: first.get(key) for key in (
            "source_ids", "symbol", "horizon_sessions", "interpretation",
            "uncertainty", "what_to_watch",
        )}
        for key in ("interpretation", "uncertainty", "what_to_watch"):
            if isinstance(assessment[key], str):
                assessment[key] = assessment[key][:100]
        path = first.get("subsequent_price_path")
        if isinstance(path, dict):
            assessment["subsequent_price_path"] = {key: path[key] for key in (
                "status", "horizon_sessions", "expected_sessions", "observed_sessions",
                "checkpoint_at", "adjustment_basis", "raw_price_change_fraction", "reason",
            ) if key in path}
        item: dict[str, Any] = {key: saved.get(key) for key in (
            "report_id", "forecast_anchor", "outcome_status", "reason",
        )}
        item["assessments"] = [assessment]
        trial = {**packet, "prior_assessments": [*packet["prior_assessments"], item]}
        if _size(trial) <= budget:
            packet = trial
    selected: list[dict[str, Any]] = []
    official = [e for e in events if not e.get("symbols")]
    company = [e for e in events if e.get("symbols")]
    for event in [*official[:1], *company[:1], *official[1:3], *company[1:]]:
        if len(selected) >= 6:
            break
        item = {key: event.get(key) for key in (
            "source_id", "provider", "kind", "category", "title", "summary",
            "published_at", "first_observed_at", "retrieved_at", "known_at_signal",
        )}
        item["title"] = str(item.get("title") or "")[:120]
        item["summary"] = str(item.get("summary") or "")[:100]
        covered = original.get("covered_symbols", [])
        item["symbols"] = [s for s in event.get("symbols", []) if s in (covered or [])]
        trial = {**packet, "events": [*packet["events"], item]}
        if _size(trial) <= budget - 50:
            packet = trial
            selected.append(event)
    packet["compaction"]["omitted_events"] = len(events) - len(selected)
    packet["compaction"]["omitted_prior_reports"] = len(prior) - len(packet["prior_assessments"])
    # Unusually long malformed metadata must not silently bypass the byte cap.
    if _size(packet) > budget:
        packet["coverage"] = [{"status": "UNKNOWN", "reason": "COVERAGE_PACKET_LIMIT"}]
    validation_context = {**original, "events": selected}
    return ({**facts, "event_context": packet}, {**facts, "event_context": validation_context})
