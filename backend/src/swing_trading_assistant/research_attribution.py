"""Bounded, read-only research facts; grants no promotion authority."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from swing_trading_assistant.paper_performance import (
    PaperPerformanceError,
    PaperPerformanceFill,
    calculate_closed_paper_trade,
)

PLAN_LIMIT = 30
EVIDENCE_LIMIT = 40
_EXIT_PURPOSES = {"ENSURE_PROTECTIVE_STOP", "EXIT_SUBMIT_MARKET_SELL", "EXIT_SUBMIT_STOP_SELL"}
_PLANS = """
SELECT p.id, i.symbol, s.signal_session, v.parameter_hash, v.code_hash,
       p.initial_stop, p.published_at
FROM trade_plans p JOIN signals s ON s.id=p.signal_id
JOIN instruments i ON i.id=s.instrument_id
JOIN strategy_versions v ON v.id=s.strategy_version_id
WHERE p.portfolio='CHAMPION_PAPER' AND v.strategy_id=:strategy_id
  AND v.version=:strategy_version AND p.published_at<=:as_of
  AND s.created_at<=:as_of
ORDER BY p.published_at DESC,p.id DESC LIMIT :plan_limit
"""
_FILLS = """
SELECT f.id, f.broker, f.quantity, f.price, f.executed_at, f.observed_at,
       f.content_hash, i.purpose
FROM paper_fill_observations f JOIN order_intents i ON i.id=f.order_intent_id
WHERE i.trade_plan_id=:plan_id AND f.executed_at<=:as_of
  AND f.observed_at<=:as_of AND i.created_at<=:as_of
ORDER BY f.executed_at,f.id LIMIT :evidence_limit
"""
_EVENTS = """
SELECT id,event_version,phase,occurred_at,exit_hash
FROM paper_exit_events WHERE trade_plan_id=:plan_id AND occurred_at<=:as_of
ORDER BY event_version DESC,id DESC LIMIT :evidence_limit
"""
_COMMANDS = """
SELECT c.id,c.kind,c.command_hash,c.created_at,c.exit_event_id
FROM paper_exit_commands c JOIN paper_exit_events e ON e.id=c.exit_event_id
WHERE c.trade_plan_id=:plan_id AND c.created_at<=:as_of AND e.occurred_at<=:as_of
ORDER BY c.created_at,c.id LIMIT :evidence_limit
"""


def collect_research_attribution(
    session: Session,
    *,
    as_of: datetime,
    strategy_id: str,
    strategy_version: str,
) -> dict[str, Any]:
    """Read exact-version immutable evidence. Caller owns the read transaction.

    Fill availability requires execution and observation <= as_of. Exit journals
    have no separate ingestion time, a declared PIT limitation. Mutable plan and
    intent states are deliberately not read. Use a consistent read snapshot.
    """
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    if not strategy_id or not strategy_version:
        raise ValueError("An exact strategy id and version are required")
    params = {
        "as_of": as_of.astimezone(UTC),
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "plan_limit": PLAN_LIMIT + 1,
    }
    plans = session.execute(text(_PLANS), params).mappings().all()
    trades = []
    for plan in plans[:PLAN_LIMIT]:
        scoped = {
            "plan_id": plan["id"],
            "as_of": params["as_of"],
            "evidence_limit": EVIDENCE_LIMIT + 1,
        }
        fills = session.execute(text(_FILLS), scoped).mappings().all()
        events = session.execute(text(_EVENTS), scoped).mappings().all()
        commands = session.execute(text(_COMMANDS), scoped).mappings().all()
        trades.append(
            _trade_facts(
                dict(plan),
                [dict(f) for f in fills],
                [dict(e) for e in events],
                [dict(c) for c in commands],
            )
        )
    complete = [t for t in trades if t["performance_status"] == "COMPLETE_GROSS_CLOSED"]
    gross = sum((Decimal(t["performance"]["gross_realized_pnl"]) for t in complete), Decimal("0"))
    return {
        "schema_version": "research-attribution-v1",
        "as_of": as_of.astimezone(UTC).isoformat(),
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "portfolio": "CHAMPION_PAPER",
        "scope": "LATEST_BOUNDED_EXACT_STRATEGY_PLANS",
        "plan_limit": PLAN_LIMIT,
        "per_plan_evidence_limit": EVIDENCE_LIMIT,
        "plans_truncated": len(plans) > PLAN_LIMIT,
        "trades": trades,
        "portfolio_attribution": {
            "scope": "COMPLETE_CLOSED_TRADES_IN_RETURNED_SAMPLE_ONLY",
            "complete_closed_trades": len(complete),
            "gross_realized_pnl": str(gross) if complete else None,
            "net_realized_pnl": None,
            "fees": None,
            "slippage": None,
            "unrealized_pnl": None,
            "equity": None,
            "portfolio_return": None,
        },
        "promotion_eligible": False,
        "promotion_reason": "DIAGNOSTIC_SAMPLE_IS_NOT_PROMOTION_EVIDENCE",
        "limitations": [
            "FEES_AND_SLIPPAGE_NOT_RECONCILED",
            "NO_POINT_IN_TIME_MARKS_OR_CASHFLOW_RECONCILIATION",
            "PARTIAL_EXITS_EXCLUDED_FROM_CLOSED_TRADE_TOTALS",
            "EXIT_JOURNAL_HAS_NO_SEPARATE_INGESTION_TIMESTAMP",
            "COMMAND_KIND_IS_INTENT_NOT_CONFIRMED_FILL_CAUSE",
            "BOUNDED_SAMPLE_NOT_LIFETIME_PERFORMANCE",
        ],
    }


def _trade_facts(
    plan: Mapping[str, Any],
    fills: list[Mapping[str, Any]],
    events: list[Mapping[str, Any]],
    commands: list[Mapping[str, Any]],
) -> dict[str, Any]:
    truncated = any(len(rows) > EVIDENCE_LIMIT for rows in (fills, events, commands))
    fills, events, commands = (list(rows[:EVIDENCE_LIMIT]) for rows in (fills, events, commands))
    codes: list[str] = []
    performance = None
    closed_times = [e["occurred_at"] for e in events if e["phase"] == "CLOSED"]
    if truncated:
        codes.append("EVIDENCE_TRUNCATED")
    if not closed_times:
        codes.append("NO_CLOSED_LIFECYCLE_AS_OF")
    if not fills:
        codes.append("NO_OBSERVED_FILLS_AS_OF")
    if any(f["broker"] != "ALPACA_PAPER" for f in fills):
        codes.append("UNSUPPORTED_BROKER")
    if any(f["purpose"] not in _EXIT_PURPOSES | {"ENTRY"} for f in fills):
        codes.append("UNSUPPORTED_FILL_PURPOSE")
    if len({str(f["id"]) for f in fills}) != len(fills):
        codes.append("DUPLICATE_FILL_EVIDENCE")
    if closed_times and any(f["executed_at"] > min(closed_times) for f in fills):
        codes.append("FILL_AFTER_CLOSED_LIFECYCLE")
    if not codes:
        try:

            def make_fill(f: Mapping[str, Any]) -> PaperPerformanceFill:
                return PaperPerformanceFill(
                    Decimal(f["quantity"]), Decimal(f["price"]), f["executed_at"]
                )

            result = calculate_closed_paper_trade(
                entry_fills=tuple(make_fill(f) for f in fills if f["purpose"] == "ENTRY"),
                exit_fills=tuple(make_fill(f) for f in fills if f["purpose"] in _EXIT_PURPOSES),
                initial_stop=Decimal(plan["initial_stop"]),
            )
            performance = {key: _json_value(value) for key, value in asdict(result).items()}
        except PaperPerformanceError as error:
            codes.append(error.code)
        except (ArithmeticError, TypeError, ValueError):
            codes.append("INVALID_PERFORMANCE_EVIDENCE")
    return {
        "trade_plan_id": str(plan["id"]),
        "symbol": plan["symbol"],
        "signal_session": _json_value(plan["signal_session"]),
        "published_at": _json_value(plan["published_at"]),
        "parameter_hash": plan["parameter_hash"],
        "code_hash": plan["code_hash"],
        "initial_stop": str(plan["initial_stop"]),
        "performance_status": "COMPLETE_GROSS_CLOSED" if performance else "INCOMPLETE",
        "reason_codes": sorted(set(codes)),
        "performance": performance,
        "evidence_truncated": truncated,
        "fills": [{key: _json_value(value) for key, value in f.items()} for f in fills],
        "exit_events": [{key: _json_value(value) for key, value in e.items()} for e in events],
        "exit_commands": [{key: _json_value(value) for key, value in c.items()} for c in commands],
        "confirmed_exit_reason": None,
        "exit_intent_kinds": sorted({str(c["kind"]) for c in commands}),
        "fees": None,
        "slippage": None,
        "net_realized_pnl": None,
        "unrealized_pnl": None,
    }


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)
