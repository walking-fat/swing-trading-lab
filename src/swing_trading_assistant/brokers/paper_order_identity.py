"""Sanitized immutable identity for correlating Alpaca Paper order facts."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from swing_trading_assistant.brokers.alpaca import AlpacaPaperOrder, PaperOrderSide


@dataclass(frozen=True, slots=True)
class PaperOrderSemanticIdentity:
    broker_order_id: str
    client_order_id: str
    symbol: str
    quantity: Decimal
    filled_quantity: Decimal
    side: PaperOrderSide
    order_type: str
    time_in_force: str
    status: str
    limit_price: Decimal | None
    stop_price: Decimal | None

    @classmethod
    def from_order(cls, order: AlpacaPaperOrder) -> PaperOrderSemanticIdentity:
        return cls(
            broker_order_id=order.broker_order_id,
            client_order_id=order.client_order_id,
            symbol=order.symbol,
            quantity=order.quantity,
            filled_quantity=order.filled_quantity,
            side=order.side,
            order_type=order.order_type,
            time_in_force=order.time_in_force,
            status=order.status,
            limit_price=order.limit_price,
            stop_price=order.stop_price,
        )

    def as_snapshot(self) -> dict[str, object]:
        return {
            "broker_order_id": self.broker_order_id,
            "client_order_id": self.client_order_id,
            "symbol": self.symbol,
            "quantity": self.quantity,
            "filled_quantity": self.filled_quantity,
            "side": self.side.value,
            "order_type": self.order_type,
            "time_in_force": self.time_in_force,
            "status": self.status,
            "limit_price": self.limit_price,
            "stop_price": self.stop_price,
        }
