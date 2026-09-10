"""Paper plan records linked to research by signal identity, not ticker alone."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.persistence.paper_execution import PersistenceConflict, canonical_hash
from swing_trading_assistant.persistence.paper_exit import _hydrate_verified_plan
from swing_trading_assistant.ui_api.contracts import (
    UiOpportunitiesView,
    UiOpportunityView,
    UiPaperPlanView,
)

PLAN_CONTEXT_SQL = """
SELECT p.id, p.decision_hash, p.quantity, p.entry_trigger, p.maximum_entry,
       p.initial_stop, p.valid_from, p.expires_at, p.decision_snapshot, p.state,
       s.decision_hash AS signal_hash, s.signal_session, symbol.symbol,
       COALESCE(e.state, i.state) AS entry_state,
       COALESCE(e.occurred_at, i.updated_at) AS entry_updated_at,
       i.client_order_id, i.request_snapshot, i.request_hash
FROM signals s
JOIN instruments symbol ON symbol.id = s.instrument_id
JOIN trade_plans p ON p.signal_id = s.id AND p.portfolio = 'CHAMPION_PAPER'
LEFT JOIN order_intents i ON i.trade_plan_id = p.id AND i.purpose = 'ENTRY'
LEFT JOIN LATERAL (
  SELECT state, occurred_at FROM order_intent_events
  WHERE order_intent_id = i.id ORDER BY event_version DESC LIMIT 1
) e ON true
WHERE s.decision_hash = ANY(CAST(:hashes AS text[])) AND p.published_at <= :now
ORDER BY p.id LIMIT 101
"""


def plan_context(
    item: UiOpportunityView, rows: Sequence[RowMapping], *, now: datetime
) -> UiPaperPlanView | None:
    matches = [row for row in rows if row["signal_hash"] == item.source_decision_hash]
    if len(matches) != 1:
        return None
    row = matches[0]
    try:
        plan = _hydrate_verified_plan(row)
        if (
            plan.strategy_id != item.strategy_id
            or plan.strategy_version != item.strategy_version
            or plan.symbol != item.symbol
            or row["signal_session"] != item.signal_session
        ):
            return None
        status = {"PUBLISHED_NO_SUBMISSION": "PLAN_PENDING", "CANCELED": "PLAN_CANCELED",
                  "EXPIRED": "PLAN_EXPIRED"}.get(row["state"], "UNKNOWN")
        if row["entry_state"] is not None:
            expected_hash = canonical_hash({
                "trade_plan_id": row["id"], "purpose": "ENTRY",
                "client_order_id": row["client_order_id"],
                "request_snapshot": row["request_snapshot"],
            })
            request = row["request_snapshot"]
            if (
                not isinstance(request, dict)
                or row["request_hash"] != expected_hash or row["entry_updated_at"] > now
                or str(request.get("trade_plan_id")) != str(row["id"])
                or request.get("plan_decision_hash") != plan.decision_hash
                or request.get("client_order_id") != row["client_order_id"]
            ):
                return None
            if row["state"] not in {"CANCELED", "EXPIRED"}:
                status = {
                    "PROPOSED": "ENTRY_PENDING", "OUTBOXED": "ENTRY_PENDING",
                    "SUBMITTING": "ENTRY_PENDING", "ACKNOWLEDGED": "ENTRY_SUBMITTED",
                    "PARTIALLY_FILLED": "FILL_RECORDED", "FILLED": "FILL_RECORDED",
                    "PROTECTED": "FILL_RECORDED", "CANCELED": "ENTRY_CANCELED",
                    "EXPIRED": "ENTRY_EXPIRED", "REJECTED": "ENTRY_REJECTED",
                }.get(row["entry_state"], "UNKNOWN")
        return UiPaperPlanView.model_validate({
            "plan_id": row["id"], "status": status, "checked_at": now,
        })
    except (PersistenceConflict, KeyError, TypeError, ValueError):
        return None


def with_paper_plans(
    factory: sessionmaker[Session], view: UiOpportunitiesView, *, now: datetime
) -> UiOpportunitiesView:
    if not view.items:
        return view
    try:
        with factory() as session, session.begin():
            session.execute(text("SET TRANSACTION READ ONLY"))
            session.execute(text("SET LOCAL statement_timeout = '5s'"))
            rows = session.execute(text(PLAN_CONTEXT_SQL), {
                "hashes": [item.source_decision_hash for item in view.items], "now": now,
            }).mappings().all()
            if len(rows) > 100:
                return view
            items = tuple(item.model_copy(update={
                "paper_plan": plan_context(item, rows, now=now),
            }) for item in view.items)
            return view.model_copy(update={"items": items})
    except SQLAlchemyError:
        # A missing plan projection must not remove independently verified research.
        return view
