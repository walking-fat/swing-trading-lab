"""Compare primary and canary advisor reports per session (W-16). Read-only.

Usage (from backend/):

    python -m scripts.compare_llm_reports --since 2026-10-20 --database-url "$DATABASE_URL"
    python -m scripts.compare_llm_reports --since 2026-10-20 \
        --psql-command "ssh ... psql -qAt ..." --price-table-json "$MODEL_PRICE_TABLE_JSON"

For every session with a canary record (ADVISOR_CANARY_REPORT or
ADVISOR_CANARY_FAILED in audit_events) it prints schema validity, field-level
agreement with the primary report in advisor_reports (owner recommendation set,
candidate ordering, numeric fields, weekly verdict), token usage, cost and
latency per provider. A short table first, then the JSON. Every query runs
read-only; nothing is written or mailed. Without a price table (flag or
MODEL_PRICE_TABLE_JSON) cost is whatever the report recorded, usually UNKNOWN.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from swing_trading_assistant.llm.pricing import priced_usage
from swing_trading_assistant.model_usage import ModelPrice, parse_model_price_table

QueryRunner = Callable[[str, Mapping[str, Any]], list[dict[str, Any]]]

PAIRS_SQL = """
    SELECT c.action AS canary_action, c.event_data AS canary, c.occurred_at AS canary_at,
           r.model AS primary_model, r.reasoning_effort AS primary_effort,
           r.response_id AS primary_response_id, r.input_tokens AS primary_input_tokens,
           r.output_tokens AS primary_output_tokens, r.report AS primary_report,
           r.created_at AS primary_created_at
    FROM audit_events c
    LEFT JOIN advisor_reports r
      ON r.signal_session = CAST(c.event_data->>'signal_session' AS date)
     AND r.strategy_id = c.event_data->>'strategy_id'
     AND r.strategy_version = c.event_data->>'strategy_version'
    WHERE c.action IN ('ADVISOR_CANARY_REPORT', 'ADVISOR_CANARY_FAILED')
      AND CAST(c.event_data->>'signal_session' AS date) >= CAST(:since AS date)
    ORDER BY c.event_data->>'signal_session', c.event_data->>'strategy_id',
             c.event_data->>'strategy_version', c.action, c.occurred_at
"""

_LISTS = ("candidate_notes", "strategy_observations", "risk_observations",
          "data_quality_observations", "next_review_actions")
_USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
                 "cache_creation_input_tokens")


def _json(value: Any) -> Any:
    """psql returns jsonb as parsed JSON already; SQLAlchemy may return text."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _side(report: Mapping[str, Any] | None, *, model: str | None, provider: str | None,
          input_tokens: Any, output_tokens: Any,
          price_table: Mapping[str, ModelPrice] | None) -> dict[str, Any]:
    report = report or {}
    usage_value = report.get("llm_usage")
    usage = usage_value if isinstance(usage_value, Mapping) else {}
    tokens = {name: usage.get(name) for name in _USAGE_FIELDS}
    if tokens["input_tokens"] is None and input_tokens is not None:
        tokens["input_tokens"] = int(input_tokens)
    if tokens["output_tokens"] is None and output_tokens is not None:
        tokens["output_tokens"] = int(output_tokens)
    served = str(usage.get("served_model") or model or "")
    cost_usd, cost_status = usage.get("cost_usd"), str(usage.get("cost_status") or "UNKNOWN")
    if price_table is not None:
        repriced, status = priced_usage(served, tokens, price_table)
        if repriced is not None:
            cost_usd, cost_status = repriced, status
    deterministic = model == "deterministic-fallback"
    return {
        "provider": "deterministic" if deterministic else (
            provider or report.get("provider") or "unknown"),
        "model": model,
        "status": "FALLBACK" if deterministic else "VALID",
        **tokens,
        "cost_usd": cost_usd,
        "cost_status": cost_status,
        "latency_ms": usage.get("latency_ms"),
    }


def _recommendation_set(report: Mapping[str, Any]) -> list[list[str]]:
    snapshot = report.get("owner_recommendations")
    items = snapshot.get("items") if isinstance(snapshot, Mapping) else None
    if not isinstance(items, list):
        return []
    return sorted([str(item.get("action")), str(item.get("symbol"))]
                  for item in items if isinstance(item, Mapping))


def _candidate_order(report: Mapping[str, Any]) -> list[list[str]]:
    notes = report.get("candidate_notes")
    if not isinstance(notes, list):
        return []
    return [[str(note.get("symbol")), str(note.get("deterministic_status"))]
            for note in notes if isinstance(note, Mapping)]


def _numeric_fields(report: Mapping[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "sample_sufficient_for_strategy_change":
            report.get("sample_sufficient_for_strategy_change"),
        "schema_version": report.get("schema_version"),
    }
    for name in _LISTS:
        value = report.get(name)
        fields[f"{name}_count"] = len(value) if isinstance(value, list) else None
    events = report.get("event_analysis")
    assessments = events.get("assessments") if isinstance(events, Mapping) else None
    fields["event_assessments_count"] = (
        len(assessments) if isinstance(assessments, list) else None)
    return fields


def _verdict(report: Mapping[str, Any]) -> str | None:
    critique = report.get("weekly_critique")
    return str(critique.get("verdict")) if isinstance(critique, Mapping) else None


def compare_pair(row: Mapping[str, Any],
                 price_table: Mapping[str, ModelPrice] | None = None) -> dict[str, Any]:
    canary = _json(row.get("canary")) or {}
    primary_report = _json(row.get("primary_report"))
    primary_report = primary_report if isinstance(primary_report, Mapping) else None
    result: dict[str, Any] = {
        "signal_session": canary.get("signal_session"),
        "strategy_id": canary.get("strategy_id"),
        "strategy_version": canary.get("strategy_version"),
    }
    if primary_report is None:
        primary = {"status": "MISSING"}
    else:
        primary = _side(primary_report, model=row.get("primary_model"), provider=None,
                        input_tokens=row.get("primary_input_tokens"),
                        output_tokens=row.get("primary_output_tokens"),
                        price_table=price_table)
    canary_report: Mapping[str, Any] | None = None
    if row.get("canary_action") == "ADVISOR_CANARY_FAILED":
        canary_side: dict[str, Any] = {
            "provider": canary.get("provider"), "model": canary.get("model"),
            "status": "FAILED", "reason": canary.get("reason"),
        }
    else:
        value = canary.get("report")
        canary_report = value if isinstance(value, Mapping) else {}
        canary_side = _side(canary_report, model=canary.get("model"),
                            provider=canary.get("provider"),
                            input_tokens=canary.get("input_tokens"),
                            output_tokens=canary.get("output_tokens"),
                            price_table=price_table)
    result["primary"] = primary
    result["canary"] = canary_side
    comparable = (primary.get("status") == "VALID" and canary_side.get("status") == "VALID"
                  and primary_report is not None and canary_report is not None)
    if not comparable:
        result["agreement"] = None
        return result
    assert primary_report is not None and canary_report is not None
    primary_numeric = _numeric_fields(primary_report)
    canary_numeric = _numeric_fields(canary_report)
    numeric = {name: {"primary": primary_numeric[name], "canary": canary_numeric[name],
                      "equal": primary_numeric[name] == canary_numeric[name]}
               for name in primary_numeric}
    result["agreement"] = {
        "recommendation_set_equal":
            _recommendation_set(primary_report) == _recommendation_set(canary_report),
        "candidate_ordering_equal":
            _candidate_order(primary_report) == _candidate_order(canary_report),
        "numeric_fields_equal": all(field["equal"] for field in numeric.values()),
        "numeric_fields": numeric,
        "weekly_verdict": {"primary": _verdict(primary_report),
                           "canary": _verdict(canary_report),
                           "equal": _verdict(primary_report) == _verdict(canary_report)},
    }
    return result


def collect(run: QueryRunner, *, since: str,
            price_table: Mapping[str, ModelPrice] | None = None) -> dict[str, Any]:
    rows = run(PAIRS_SQL, {"since": since})
    pairs = [compare_pair(row, price_table) for row in rows]
    totals: dict[str, dict[str, Any]] = {}
    for pair in pairs:
        for role in ("primary", "canary"):
            side = pair[role]
            provider = str(side.get("provider") or side.get("status"))
            bucket = totals.setdefault(f"{role}:{provider}", {
                "reports": 0, "valid": 0, "failed": 0, "fallback": 0,
                "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0, "cost_usd": "0", "cost_status": "KNOWN",
            })
            bucket["reports"] += 1
            status = side.get("status")
            bucket["valid"] += status == "VALID"
            bucket["failed"] += status in {"FAILED", "MISSING"}
            bucket["fallback"] += status == "FALLBACK"
            for name in _USAGE_FIELDS:
                if isinstance(side.get(name), int):
                    bucket[name] += side[name]
            if status == "VALID":
                if side.get("cost_usd") is None:
                    bucket["cost_status"] = "PARTIAL"
                else:
                    bucket["cost_usd"] = str(Decimal(bucket["cost_usd"])
                                             + Decimal(str(side["cost_usd"])))
    comparable = [pair for pair in pairs if pair["agreement"] is not None]
    return {
        "since": since,
        "sessions": len(pairs),
        "comparable_sessions": len(comparable),
        "agreement_counts": {
            name: sum(1 for pair in comparable if pair["agreement"][name])
            for name in ("recommendation_set_equal", "candidate_ordering_equal",
                         "numeric_fields_equal")
        },
        "totals": totals,
        "pairs": pairs,
        "scope": "read_only_comparison; canary reports are never mailed or used downstream",
    }


def render_table(summary: Mapping[str, Any]) -> str:
    header = ("session", "primary", "canary", "recs", "order", "numeric", "verdict",
              "tok in p/c", "tok out p/c", "cost p/c", "ms p/c")
    lines = [" | ".join(header)]

    def cell(side: Mapping[str, Any], name: str) -> str:
        value = side.get(name)
        return "-" if value is None else str(value)

    for pair in summary["pairs"]:
        primary, canary, agreement = pair["primary"], pair["canary"], pair["agreement"]

        def flag(name: str, agreement: Any = agreement) -> str:
            return "-" if agreement is None else ("=" if agreement[name] else "DIFF")

        verdict = "-"
        if agreement is not None:
            weekly = agreement["weekly_verdict"]
            verdict = ("-" if weekly["primary"] is None and weekly["canary"] is None
                       else ("=" if weekly["equal"] else "DIFF"))
        lines.append(" | ".join((
            str(pair["signal_session"]),
            f"{primary.get('provider', '-')}:{primary.get('status')}",
            f"{canary.get('provider', '-')}:{canary.get('status')}"
            + (f"({canary['reason']})" if canary.get("reason") else ""),
            flag("recommendation_set_equal"), flag("candidate_ordering_equal"),
            flag("numeric_fields_equal"), verdict,
            f"{cell(primary, 'input_tokens')}/{cell(canary, 'input_tokens')}",
            f"{cell(primary, 'output_tokens')}/{cell(canary, 'output_tokens')}",
            f"{cell(primary, 'cost_usd')}/{cell(canary, 'cost_usd')}",
            f"{cell(primary, 'latency_ms')}/{cell(canary, 'latency_ms')}",
        )))
    counts = summary["agreement_counts"]
    lines.append(
        f"sessions {summary['sessions']}, comparable {summary['comparable_sessions']}, "
        f"recs equal {counts['recommendation_set_equal']}, "
        f"ordering equal {counts['candidate_ordering_equal']}, "
        f"numeric equal {counts['numeric_fields_equal']}"
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    from scripts.render_weekly_digest import psql_runner, sqlalchemy_runner

    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--since", required=True, help="first signal session, YYYY-MM-DD")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--database-url")
    source.add_argument("--psql-command")
    parser.add_argument("--price-table-json",
                        default=os.environ.get("MODEL_PRICE_TABLE_JSON") or None,
                        help="MODEL_PRICE_TABLE_JSON value used to price both sides")
    parser.add_argument("--format", choices=("both", "table", "json"), default="both")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.since):
        parser.error("--since must look like 2026-10-20")
    price_table = parse_model_price_table(args.price_table_json)
    cleanup: Any = None
    if args.database_url:
        run, cleanup = sqlalchemy_runner(args.database_url)
    else:
        run = psql_runner(args.psql_command)
    try:
        summary = collect(run, since=args.since, price_table=price_table)
    finally:
        if cleanup is not None:
            connection, engine = cleanup
            connection.rollback()
            connection.close()
            engine.dispose()
    if args.format in {"both", "table"}:
        print(render_table(summary))
    if args.format in {"both", "json"}:
        print(json.dumps(summary, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
