"""Bounded Paper holdings correlated to one checkpoint; no broker calls or writes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, Field, SerializerFunctionWrapHandler, model_serializer
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.persistence.paper_execution import (
    PersistenceConflict,
    _checkpoint_open_order_semantics,
)
from swing_trading_assistant.persistence.paper_exit import _hydrate_exit, _hydrate_verified_plan
from swing_trading_assistant.strategy.exit_policy import (
    CONDITIONAL_EXIT_POLICY,
    FIXED_EXIT_POLICY,
    max_holding_sessions,
)
from swing_trading_assistant.ui_api.contracts import UiContract

FRESH_FOR = timedelta(seconds=120)


class PositionCondition(UiContract):
    kind: Literal["INITIAL_STOP", "PARTIAL_TAKE_PROFIT", "TRAILING_STOP", "TIME_EXIT", "EVENT_EXIT"]
    price: str | None = None
    quantity: str | None = None
    holding_day: int | None = None
    filled_quantity: str | None = None
    trigger_time_et: Literal["15:45"] | None = None
    state: Literal["REFERENCE", "COMPLETED"] = "REFERENCE"
    exit_policy: Literal["fixed-10-v1", "conditional-hold-v1"] | None = None
    maximum_holding_day: int | None = Field(default=None, ge=10, le=15)
    cutoff_rule: Literal["EARLIER_OF_15_45_ET_OR_SESSION_CLOSE_MINUS_15_MINUTES"] | None = None
    description: str | None = Field(default=None, max_length=900)

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        result: dict[str, Any] = handler(self)
        # Existing API responses keep their exact legacy keys and null semantics.
        for key in ("exit_policy", "maximum_holding_day", "cutoff_rule", "description"):
            if result.get(key) is None:
                result.pop(key, None)
        return result


class ProtectiveOrder(UiContract):
    quantity: str
    stop_price: str
    status: str = Field(max_length=40)


class PositionView(UiContract):
    position_id: UUID
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.-]{0,14}$")
    quantity: str
    average_entry: str
    current_price: str | None = None
    market_value: str | None = None
    unrealized_pnl: str | None = None
    price_status: Literal["NOT_RECORDED", "BROKER_MARK"] = "NOT_RECORDED"
    # Broker position responses do not supply an underlying quote timestamp.
    price_as_of: None = None
    observed_at: AwareDatetime
    plan_id: UUID | None = None
    strategy_id: str | None = None
    strategy_version: str | None = None
    strategy_phase: str | None = None
    strategy_observed_at: AwareDatetime | None = None
    conditions: tuple[PositionCondition, ...] = Field(default=(), max_length=5)
    protection: Literal["COVERED", "PARTIAL", "NONE", "UNKNOWN", "CONFLICT"] = "UNKNOWN"
    protected_quantity: str | None = None
    protective_orders: tuple[ProtectiveOrder, ...] = Field(default=(), max_length=100)
    attention: bool = True
    reason_codes: tuple[str, ...] = Field(default=(), max_length=8)
    execution_authority: Literal[False] = False


class AccountView(UiContract):
    equity: str
    cash: str
    buying_power: str
    currency: Literal["USD"] = "USD"
    observed_at: AwareDatetime


class PositionsView(UiContract):
    schema_version: Literal["ui-positions-v1"] = "ui-positions-v1"
    generated_at: AwareDatetime
    availability: Literal["AVAILABLE", "EMPTY", "UNAVAILABLE"]
    freshness: Literal["FRESH", "STALE", "UNKNOWN"] = "UNKNOWN"
    observed_at: AwareDatetime | None = None
    fresh_until: AwareDatetime | None = None
    reconciliation: Literal["CLEAR", "MISMATCH", "UNKNOWN"] = "UNKNOWN"
    account: AccountView | None = None
    total: int | None = Field(default=None, ge=0, le=100)
    attention_total: int | None = Field(default=None, ge=0, le=100)
    items: tuple[PositionView, ...] = Field(default=(), max_length=100)
    reason_codes: tuple[str, ...] = Field(default=(), max_length=8)
    execution_authority: Literal[False] = False


class PositionDetailView(UiContract):
    generated_at: AwareDatetime
    freshness: Literal["FRESH", "STALE", "UNKNOWN"]
    fresh_until: AwareDatetime | None
    reconciliation: Literal["CLEAR", "MISMATCH", "UNKNOWN"]
    position: PositionView


def unavailable_positions(now: datetime, reason: str) -> PositionsView:
    return PositionsView(generated_at=now, availability="UNAVAILABLE", reason_codes=(reason,))


def amount(value: object) -> str:
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("Invalid nonnegative account amount")
    return format(number, "f")


CHECKPOINT_SQL = """
SELECT c.*, c.broker AS checkpoint_broker,
       a.cash, a.equity, a.non_marginable_buying_power,
       a.is_complete AS account_complete, a.broker AS account_broker,
       a.broker_observed_at AS account_at,
       s.is_complete AS positions_complete, s.broker AS position_broker,
       s.broker_observed_at AS position_at
FROM portfolios p
JOIN LATERAL (
  SELECT * FROM paper_broker_checkpoints c WHERE c.portfolio_id = p.id
  ORDER BY c.broker_observed_at DESC, c.recorded_at DESC, c.id DESC LIMIT 1
) c ON true
JOIN paper_account_observations a
  ON a.id = c.account_observation_id AND a.portfolio_id = p.id
JOIN paper_position_snapshots s
  ON s.id = c.position_snapshot_id AND s.portfolio_id = p.id
WHERE p.portfolio_key = 'CHAMPION_PAPER' AND p.environment = 'PAPER'
  AND p.broker = 'ALPACA_PAPER' LIMIT 2
"""

ITEMS_SQL = """
SELECT i.instrument_id, symbol.symbol, i.quantity, i.average_entry,
       to_jsonb(i)->>'current_price' AS current_price,
       to_jsonb(i)->>'market_value' AS market_value
FROM paper_position_snapshot_items i
JOIN instruments symbol ON symbol.id = i.instrument_id
WHERE i.snapshot_id = :snapshot_id
ORDER BY symbol.symbol LIMIT 101
"""

PLANS_SQL = """
SELECT p.id, p.decision_hash, p.quantity, p.entry_trigger, p.maximum_entry,
       p.initial_stop, p.valid_from, p.expires_at, p.decision_snapshot,
       s.instrument_id, symbol.symbol, e.exit_hash, e.exit_snapshot
FROM trade_plans p
JOIN signals s ON s.id = p.signal_id
JOIN instruments symbol ON symbol.id = s.instrument_id
JOIN LATERAL (
  SELECT e.exit_hash, e.exit_snapshot, e.phase FROM paper_exit_events e
  WHERE e.trade_plan_id = p.id ORDER BY e.event_version DESC LIMIT 1
) e ON true
WHERE p.portfolio = 'CHAMPION_PAPER' AND e.phase <> 'CLOSED'
ORDER BY p.id LIMIT 101
"""


def _strategy(
    item: Mapping[str, Any],
    plans: Sequence[Mapping[str, Any]],
    checkpoint: Mapping[str, Any],
    now: datetime,
) -> dict[str, Any]:
    matches = [p for p in plans if p["instrument_id"] == item["instrument_id"]]
    if checkpoint["status"] != "CLEAR" or len(matches) != 1:
        return {"reason_codes": ("POSITION_PLAN_UNVERIFIED",)}
    row = matches[0]
    try:
        plan = _hydrate_verified_plan(row)  # type: ignore[arg-type]
        state = _hydrate_exit(row["exit_snapshot"], row["exit_hash"], plan)
        if (
            plan.symbol != item["symbol"]
            or state.last_broker_position_quantity is None
            or Decimal(state.last_broker_position_quantity) != Decimal(item["quantity"])
            or state.discrepancy_codes
            or state.last_observed_at is None
            or not checkpoint["broker_observed_at"] - FRESH_FOR
            <= state.last_observed_at
            <= min(now, checkpoint["broker_observed_at"])
        ):
            raise ValueError("Exit evidence does not match the observed position")
        conditions = [PositionCondition(kind="INITIAL_STOP", price=amount(plan.initial_stop))]
        if state.first_target is not None:
            conditions.append(
                PositionCondition(
                    kind="PARTIAL_TAKE_PROFIT",
                    price=amount(state.first_target),
                    quantity=amount(state.first_reduction_quantity)
                    if state.first_reduction_quantity is not None
                    else None,
                    filled_quantity=amount(state.first_reduction_filled_quantity),
                    state="COMPLETED"
                    if state.first_reduction_quantity is not None
                    and state.first_reduction_filled_quantity >= state.first_reduction_quantity
                    else "REFERENCE",
                )
            )
        if state.previous_confirmed_stop is not None and state.phase.value in {
            "RUNNER",
            "RUNNER_STOP_PENDING",
            "FULL_EXIT_PENDING",
            "PROTECTIVE_EXIT_PENDING",
        }:
            conditions.append(
                PositionCondition(
                    kind="TRAILING_STOP",
                    price=amount(state.previous_confirmed_stop),
                )
            )
        conditions.append(PositionCondition(kind="EVENT_EXIT"))
        policy = plan.exit_lifecycle.exit_policy
        if policy == CONDITIONAL_EXIT_POLICY:
            conditions.append(PositionCondition(
                kind="TIME_EXIT",
                holding_day=plan.exit_lifecycle.time_exit_holding_day,
                exit_policy="conditional-hold-v1",
                maximum_holding_day=max_holding_sessions(policy),
                cutoff_rule="EARLIER_OF_15_45_ET_OR_SESSION_CLOSE_MINUS_15_MINUTES",
                description=(
                    "第10交易日于15:45 ET或收盘前15分钟（取较早者）评估延期；"
                    "其后每日重评，条件失效或证据缺失时在下一次合格观察退出；"
                    "最长第15交易日同一截止时点退出。延期须有截至前一完整交易日的"
                    "连续6日收盘价：最新收盘价高于当期5日均线，当期5日均线高于前期，"
                    "且最新收盘价至少达到实际入场价加0.5倍初始每股风险。"
                    "未知、过期或不完整数据不允许延期；止损、事件及紧急退出优先，"
                    "不得因亏损放宽止损。本说明是计划合同，不代表当前已满足延期条件。"
                ),
            ))
        elif policy == FIXED_EXIT_POLICY:
            conditions.append(PositionCondition(
                kind="TIME_EXIT",
                holding_day=plan.exit_lifecycle.time_exit_holding_day,
                trigger_time_et="15:45",
            ))
        else:
            raise ValueError("Unsupported exit policy")
        return dict(
            plan_id=row["id"],
            strategy_id=plan.strategy_id,
            strategy_version=plan.strategy_version,
            strategy_phase=state.phase.value,
            strategy_observed_at=state.last_observed_at,
            conditions=tuple(conditions),
        )
    except (KeyError, ValueError, TypeError, ArithmeticError, PersistenceConflict):
        return {"reason_codes": ("POSITION_PLAN_UNVERIFIED",)}


def _protection(
    item: Mapping[str, Any],
    checkpoint: Mapping[str, Any],
    plan_id: UUID | None,
    owners: Mapping[str, UUID],
) -> dict[str, Any]:
    if (
        checkpoint["status"] != "CLEAR"
        or plan_id is None
        or not checkpoint["open_orders_complete"]
        or not checkpoint["known_open_orders_complete"]
    ):
        return {}
    orders = _checkpoint_open_order_semantics(checkpoint)
    if orders is None or len(orders) > 100:
        return {}
    protective: list[ProtectiveOrder] = []
    for order in orders:
        if order.symbol != item["symbol"] or order.side.value != "sell":
            continue
        if owners.get(order.client_order_id) != plan_id:
            return {}
        if order.order_type != "stop":
            continue
        if order.status not in {"new", "accepted", "partially_filled"}:
            return {}
        remaining = order.quantity - order.filled_quantity
        if (
            not remaining.is_finite()
            or remaining <= 0
            or order.stop_price is None
            or not order.stop_price.is_finite()
            or order.stop_price <= 0
        ):
            return {}
        protective.append(
            ProtectiveOrder(
                quantity=amount(remaining), stop_price=amount(order.stop_price), status=order.status
            )
        )
    covered = sum((Decimal(o.quantity) for o in protective), Decimal(0))
    qty = Decimal(item["quantity"])
    status = (
        "CONFLICT"
        if covered > qty
        else "COVERED"
        if covered == qty
        else ("PARTIAL" if covered else "NONE")
    )
    return dict(
        protection=status, protected_quantity=amount(covered), protective_orders=tuple(protective)
    )


def project_positions(
    checkpoint: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    plans: Sequence[Mapping[str, Any]],
    owners: Mapping[str, UUID],
    *,
    now: datetime,
) -> PositionsView:
    at = checkpoint["broker_observed_at"]
    if (
        at > now
        or checkpoint["recorded_at"] > now
        or checkpoint["checkpoint_broker"] != "ALPACA_PAPER"
        or checkpoint["currency"] != "USD"
        or not checkpoint["account_complete"]
        or not checkpoint["positions_complete"]
        or checkpoint["account_broker"] != "ALPACA_PAPER"
        or checkpoint["position_broker"] != "ALPACA_PAPER"
        or checkpoint["account_at"] != at
        or checkpoint["position_at"] != at
        or len(items) > 100
        or len(plans) > 100
    ):
        return unavailable_positions(now, "CHECKPOINT_INCOMPLETE_OR_INVALID")
    actual = {str(i["instrument_id"]): Decimal(i["quantity"]) for i in items}
    stored = {k: Decimal(str(v)) for k, v in checkpoint["actual_positions"].items()}
    if actual != stored or len(actual) != len(items):
        return unavailable_positions(now, "POSITION_SNAPSHOT_INCONSISTENT")
    fresh = now < at + FRESH_FOR
    rows = []
    for item in items:
        if Decimal(item["quantity"]) == 0:
            continue
        strategy = _strategy(item, plans, checkpoint, now)
        protection = _protection(item, checkpoint, strategy.get("plan_id"), owners)
        marks: dict[str, Any] = {}
        if item.get("current_price") is not None and item.get("market_value") is not None:
            try:
                price, value = amount(item["current_price"]), amount(item["market_value"])
                if Decimal(price) > 0:
                    marks = dict(
                        current_price=price,
                        market_value=value,
                        price_status="BROKER_MARK",
                        unrealized_pnl=format(
                            Decimal(value)
                            - Decimal(item["quantity"]) * Decimal(item["average_entry"]),
                            "f",
                        ),
                    )
            except (ValueError, ArithmeticError):
                pass  # A malformed optional mark does not erase holdings or protection facts.
        attention = (
            not fresh
            or protection.get("protection") != "COVERED"
            or strategy.get("strategy_phase") not in {"INITIAL_PROTECTION", "RUNNER"}
        )
        rows.append(
            PositionView(
                position_id=uuid5(checkpoint["portfolio_id"], str(item["instrument_id"])),
                symbol=item["symbol"],
                quantity=amount(item["quantity"]),
                average_entry=amount(item["average_entry"]),
                observed_at=at,
                attention=attention,
                **strategy,
                **protection,
                **marks,
            )
        )
    rows.sort(key=lambda i: (not i.attention, i.symbol))
    return PositionsView(
        generated_at=now,
        availability="AVAILABLE" if rows else "EMPTY",
        freshness="FRESH" if fresh else "STALE",
        observed_at=at,
        fresh_until=at + FRESH_FOR,
        reconciliation=checkpoint["status"],
        account=AccountView(
            equity=amount(checkpoint["equity"]),
            cash=amount(checkpoint["cash"]),
            buying_power=amount(checkpoint["non_marginable_buying_power"]),
            observed_at=at,
        ),
        total=len(rows),
        attention_total=sum(i.attention for i in rows),
        items=tuple(rows),
        reason_codes=tuple(
            code
            for code, applies in (
                ("CHECKPOINT_STALE", not fresh),
                ("RECONCILIATION_MISMATCH", checkpoint["status"] != "CLEAR"),
                ("POSITION_PRICES_NOT_RECORDED", any(r.current_price is None for r in rows)),
            )
            if applies
        ),
    )


class PostgresPositionsRepository:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def latest(self, *, now: datetime) -> PositionsView:
        with self._factory() as session, session.begin():
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            session.execute(text("SET LOCAL statement_timeout = '5s'"))
            checkpoints = session.execute(text(CHECKPOINT_SQL)).mappings().all()
            if len(checkpoints) != 1:
                return unavailable_positions(now, "CHECKPOINT_NOT_AVAILABLE")
            checkpoint = checkpoints[0]
            items = (
                session.execute(
                    text(ITEMS_SQL),
                    {
                        "snapshot_id": checkpoint["position_snapshot_id"],
                    },
                )
                .mappings()
                .all()
            )
            plans = session.execute(text(PLANS_SQL)).mappings().all()
            orders = checkpoint["known_open_order_semantic_snapshot"]
            if not isinstance(orders, list) or len(orders) > 100:
                return unavailable_positions(now, "ORDER_SNAPSHOT_UNVERIFIED")
            ids = [o.get("client_order_id") for o in orders if isinstance(o, dict)]
            owners = {
                row[0]: row[1]
                for row in session.execute(
                    text(
                        "SELECT client_order_id, trade_plan_id FROM order_intents "
                        "WHERE client_order_id = ANY(CAST(:ids AS text[])) "
                        "UNION SELECT attempt.client_order_id, intent.trade_plan_id "
                        "FROM paper_order_attempts attempt "
                        "JOIN order_intents intent ON intent.id = attempt.order_intent_id "
                        "WHERE attempt.client_order_id = ANY(CAST(:ids AS text[]))"
                    ),
                    {"ids": ids},
                ).all()
            }
            try:
                return project_positions(
                    dict(checkpoint),
                    [dict(i) for i in items],
                    [dict(p) for p in plans],
                    owners,
                    now=now,
                )
            except (KeyError, ValueError, TypeError, ArithmeticError):
                return unavailable_positions(now, "POSITION_EVIDENCE_INVALID")
