from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from swing_trading_assistant.brokers import AlpacaPaperClient, client_order_id_for
from swing_trading_assistant.execution import PaperExecution, new_paper_execution
from swing_trading_assistant.planning import ExitLifecycle, PaperTradePlan
from swing_trading_assistant.strategy.champion_v1 import Regime
from swing_trading_assistant.workflows.paper_reconciliation import (
    PaperReconciliationReport,
    PaperReconciliationStatus,
    PaperReconciliationWorkflow,
)

NOW = datetime(2026, 9, 2, 17, 5, tzinfo=UTC)
ENTRY_ID = "11111111-1111-4111-8111-111111111111"
STOP_ID = "22222222-2222-4222-8222-222222222222"
UNKNOWN_ID = "33333333-3333-4333-8333-333333333333"


def plan() -> PaperTradePlan:
    return PaperTradePlan(
        strategy_id="champion_trend_pullback",
        strategy_version="1.0.0",
        portfolio="CHAMPION_PAPER",
        symbol="AAPL",
        side="BUY_LONG",
        effective_regime=Regime.GREEN,
        portfolio_equity=Decimal("10000"),
        settled_unreserved_cash=Decimal("1000"),
        risk_budget=Decimal("25"),
        notional_cap=Decimal("1000"),
        sizing_risk_per_share=Decimal("10"),
        quantity=4,
        entry_order_type="BOUNDED_MARKETABLE_LIMIT",
        entry_trigger=Decimal("99"),
        maximum_entry=Decimal("100"),
        initial_stop=Decimal("90"),
        pullback_low=Decimal("91"),
        planned_risk=Decimal("40"),
        maximum_notional=Decimal("400"),
        valid_from=datetime(2026, 9, 2, 14, 0, tzinfo=UTC),
        expires_at=datetime(2026, 9, 3, 20, 0, tzinfo=UTC),
        exit_lifecycle=ExitLifecycle(
            initial_protection="GTC_STOP_MARKET_AFTER_EACH_CONFIRMED_FILL",
            initial_stop="90",
            pullback_low="91",
            first_target_r_multiple="1.50",
            first_reduction_fraction="0.50_FLOOR",
            runner_floor="ACTUAL_ENTRY",
            runner_trailing_atr_multiple="2.00",
            fixed_atr14="5",
            time_exit_holding_day=10,
            after_hours_disabled=True,
        ),
        setup_key="champion:one",
        decision_hash="a" * 64,
    )


def execution(*, filled: int) -> PaperExecution:
    initial = new_paper_execution(plan())
    return replace(
        initial,
        submission_requested=True,
        broker_order_id=ENTRY_ID,
        filled_quantity=filled,
    )


def account_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "private-account-id",
        "account_number": "private-account-number",
        "status": "ACTIVE",
        "currency": "USD",
        "trading_blocked": False,
        "account_blocked": False,
        "trade_suspended_by_user": False,
        "cash": "1000.00",
        "equity": "10000.00",
        "non_marginable_buying_power": "1000.00",
    }
    payload.update(overrides)
    return payload


def entry_order_payload(*, filled: int, status: str | None = None) -> dict[str, object]:
    chosen_status = status or ("filled" if filled == 4 else "partially_filled")
    return {
        "id": ENTRY_ID,
        "client_order_id": execution(filled=filled).client_order_id,
        "symbol": "AAPL",
        "qty": "4",
        "filled_qty": str(filled),
        "side": "buy",
        "type": "limit",
        "time_in_force": "day",
        "status": chosen_status,
        "limit_price": "100",
        "stop_price": None,
        "submitted_at": "2026-09-02T16:59:00Z",
        "filled_at": "2026-09-02T17:00:00Z" if filled == 4 else None,
        "canceled_at": None,
    }


def entry_fill_payload(*, quantity: int, cumulative: int) -> dict[str, object]:
    return {
        "id": f"entry-fill-{cumulative}",
        "activity_type": "FILL",
        "transaction_time": f"2026-09-02T17:00:0{cumulative}Z",
        "type": "fill",
        "price": "99.50",
        "qty": str(quantity),
        "side": "buy",
        "symbol": "AAPL",
        "leaves_qty": str(4 - cumulative),
        "order_id": ENTRY_ID,
        "cum_qty": str(cumulative),
        "order_status": "filled" if cumulative == 4 else "partially_filled",
    }


def stop_client_id(*, entry_filled: int) -> str:
    return client_order_id_for(
        f"protect:{execution(filled=entry_filled).client_order_id}:{entry_filled}"
    )


def stop_order_payload(
    *,
    quantity: int,
    filled: int,
    status: str,
) -> dict[str, object]:
    return {
        "id": STOP_ID,
        "client_order_id": stop_client_id(entry_filled=quantity),
        "symbol": "AAPL",
        "qty": str(quantity),
        "filled_qty": str(filled),
        "side": "sell",
        "type": "stop",
        "time_in_force": "gtc",
        "status": status,
        "limit_price": None,
        "stop_price": "90",
        "submitted_at": "2026-09-02T17:00:05Z",
        "filled_at": "2026-09-02T17:01:00Z" if filled == quantity else None,
        "canceled_at": None,
    }


def stop_fill_payload(*, quantity: int, total: int) -> dict[str, object]:
    return {
        "id": f"stop-fill-{total}",
        "activity_type": "FILL",
        "transaction_time": "2026-09-02T17:01:00Z",
        "type": "fill",
        "price": "89.90",
        "qty": str(total),
        "side": "sell",
        "symbol": "AAPL",
        "leaves_qty": str(quantity - total),
        "order_id": STOP_ID,
        "cum_qty": str(total),
        "order_status": "filled" if total == quantity else "partially_filled",
    }


def position_payload(quantity: int, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "asset_id": "44444444-4444-4444-8444-444444444444",
        "symbol": "AAPL",
        "qty": str(quantity),
        "qty_available": str(quantity),
        "side": "long",
        "avg_entry_price": "99.50",
        "current_price": "100",
        "market_value": str(quantity * 100),
    }
    payload.update(overrides)
    return payload


def reconcile_with_transport(
    *,
    filled: int,
    entry_fills: list[dict[str, object]],
    stop_order: dict[str, object],
    stop_fills: list[dict[str, object]],
    positions: list[dict[str, object]],
    extra_orders: list[dict[str, object]] | None = None,
    account: dict[str, object] | None = None,
    entry_order_overrides: dict[str, object] | None = None,
) -> tuple[PaperReconciliationReport, list[httpx.Request]]:
    entry_order = entry_order_payload(filled=filled)
    entry_order.update(entry_order_overrides or {})
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v2/account":
            return httpx.Response(200, json=account or account_payload())
        if request.url.path == f"/v2/orders/{ENTRY_ID}":
            return httpx.Response(200, json=entry_order)
        if request.url.path == "/v2/account/activities/FILL":
            if request.url.params["order_id"] == ENTRY_ID:
                return httpx.Response(200, json=entry_fills)
            return httpx.Response(200, json=stop_fills)
        if request.url.path == "/v2/positions":
            return httpx.Response(200, json=positions)
        if request.url.path == "/v2/orders":
            return httpx.Response(
                200,
                json=[entry_order, stop_order, *(extra_orders or [])],
            )
        raise AssertionError(f"unexpected read path {request.url.path}")

    client = AlpacaPaperClient("unused", "unused", transport=httpx.MockTransport(handler))
    try:
        report = PaperReconciliationWorkflow(client).reconcile(
            plan=plan(),
            execution=execution(filled=filled),
            observed_at=NOW,
        )
    finally:
        client.close()
    return report, requests


class PaperReconciliationWorkflowTest(unittest.TestCase):
    def test_broker_authoritative_snapshot_uses_only_reads_and_is_clear(self) -> None:
        report, requests = reconcile_with_transport(
            filled=2,
            entry_fills=[entry_fill_payload(quantity=2, cumulative=2)],
            stop_order=stop_order_payload(quantity=2, filled=0, status="accepted"),
            stop_fills=[],
            positions=[position_payload(2)],
        )

        self.assertIs(report.status, PaperReconciliationStatus.CLEAR)
        self.assertTrue(report.clean)
        self.assertTrue(report.complete)
        self.assertEqual(report.discrepancy_codes, ())
        snapshot = report.snapshot
        self.assertEqual(snapshot.entry_filled_quantity, 2)
        self.assertEqual(snapshot.protective_filled_quantity, 0)
        self.assertEqual(snapshot.expected_position_quantity, 2)
        self.assertEqual(snapshot.broker_position_quantity, 2)
        self.assertEqual(snapshot.open_protective_quantity, 2)
        self.assertTrue(snapshot.broker_policy_eligible)
        self.assertTrue(snapshot.cash_eligible)
        self.assertEqual({request.method for request in requests}, {"GET"})
        fill_requests = [request for request in requests if "FILL" in request.url.path]
        self.assertEqual(
            [request.url.params.get("order_id") for request in fill_requests],
            [ENTRY_ID, STOP_ID],
        )
        order_list = next(request for request in requests if request.url.path == "/v2/orders")
        self.assertEqual(order_list.url.params["status"], "all")
        self.assertEqual(order_list.url.params["limit"], "500")

    def test_partial_protective_fill_reduces_position_and_remaining_coverage(self) -> None:
        report, _ = reconcile_with_transport(
            filled=4,
            entry_fills=[entry_fill_payload(quantity=4, cumulative=4)],
            stop_order=stop_order_payload(quantity=4, filled=1, status="partially_filled"),
            stop_fills=[stop_fill_payload(quantity=4, total=1)],
            positions=[position_payload(3)],
        )
        self.assertTrue(report.clean)
        snapshot = report.snapshot
        self.assertEqual(snapshot.protective_filled_quantity, 1)
        self.assertEqual(snapshot.expected_position_quantity, 3)
        self.assertEqual(snapshot.broker_position_quantity, 3)
        self.assertEqual(snapshot.open_protective_quantity, 3)

    def test_full_protective_fill_allows_zero_position_and_closed_plan(self) -> None:
        report, _ = reconcile_with_transport(
            filled=4,
            entry_fills=[entry_fill_payload(quantity=4, cumulative=4)],
            stop_order=stop_order_payload(quantity=4, filled=4, status="filled"),
            stop_fills=[stop_fill_payload(quantity=4, total=4)],
            positions=[],
        )
        self.assertTrue(report.clean)
        snapshot = report.snapshot
        self.assertEqual(snapshot.protective_filled_quantity, 4)
        self.assertEqual(snapshot.expected_position_quantity, 0)
        self.assertEqual(snapshot.broker_position_quantity, 0)
        self.assertEqual(snapshot.open_protective_quantity, 0)

    def test_unknown_recent_order_and_position_fail_closed(self) -> None:
        unknown_order = dict(stop_order_payload(quantity=2, filled=0, status="accepted"))
        unknown_order.update(id=UNKNOWN_ID, client_order_id="unknown-order", symbol="MSFT")
        report, _ = reconcile_with_transport(
            filled=2,
            entry_fills=[entry_fill_payload(quantity=2, cumulative=2)],
            stop_order=stop_order_payload(quantity=2, filled=0, status="accepted"),
            stop_fills=[],
            positions=[position_payload(2), position_payload(1, symbol="MSFT")],
            extra_orders=[unknown_order],
        )
        self.assertIs(report.status, PaperReconciliationStatus.DISCREPANCY)
        self.assertIn("UNKNOWN_RECENT_ORDER", report.discrepancy_codes)
        self.assertIn("UNKNOWN_POSITION", report.discrepancy_codes)

    def test_entry_identity_fill_order_and_whole_long_position_are_strict(self) -> None:
        report, _ = reconcile_with_transport(
            filled=4,
            entry_fills=[
                entry_fill_payload(quantity=2, cumulative=4),
                entry_fill_payload(quantity=2, cumulative=2),
            ],
            stop_order=stop_order_payload(quantity=4, filled=0, status="accepted"),
            stop_fills=[],
            positions=[position_payload(2, qty="2.5", side="short")],
            entry_order_overrides={"client_order_id": "wrong-client-order-id"},
        )
        self.assertFalse(report.clean)
        self.assertIn("ENTRY_CLIENT_ORDER_ID_MISMATCH", report.discrepancy_codes)
        self.assertIn(
            "ENTRY_FILL_CUMULATIVE_SEQUENCE_MISMATCH", report.discrepancy_codes
        )
        self.assertIn("ENTRY_FILL_ACTIVITY_OUT_OF_ORDER", report.discrepancy_codes)
        self.assertIn("POSITION_NOT_WHOLE_LONG", report.discrepancy_codes)

    def test_saturated_fill_page_is_incomplete(self) -> None:
        repeated_fills = [entry_fill_payload(quantity=2, cumulative=2)] * 100
        report, _ = reconcile_with_transport(
            filled=2,
            entry_fills=repeated_fills,
            stop_order=stop_order_payload(quantity=2, filled=0, status="accepted"),
            stop_fills=[],
            positions=[position_payload(2)],
        )
        self.assertIs(report.status, PaperReconciliationStatus.INCOMPLETE)
        self.assertFalse(report.complete)
        self.assertIn("ENTRY_FILL_PAGE_INCOMPLETE", report.discrepancy_codes)

    def test_special_entry_status_fails_closed(self) -> None:
        entry_order = entry_order_payload(filled=0, status="pending_replace")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v2/account":
                return httpx.Response(200, json=account_payload())
            if request.url.path == f"/v2/orders/{ENTRY_ID}":
                return httpx.Response(200, json=entry_order)
            if request.url.path == "/v2/account/activities/FILL":
                return httpx.Response(200, json=[])
            if request.url.path == "/v2/positions":
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[entry_order])

        client = AlpacaPaperClient("unused", "unused", transport=httpx.MockTransport(handler))
        try:
            report = PaperReconciliationWorkflow(client).reconcile(
                plan=plan(), execution=execution(filled=0), observed_at=NOW
            )
        finally:
            client.close()
        self.assertFalse(report.clean)
        self.assertIn("ENTRY_STATUS_REQUIRES_REVIEW", report.discrepancy_codes)

    def test_saturated_recent_order_page_is_incomplete(self) -> None:
        entry_order = entry_order_payload(filled=0, status="accepted")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v2/account":
                return httpx.Response(200, json=account_payload())
            if request.url.path == f"/v2/orders/{ENTRY_ID}":
                return httpx.Response(200, json=entry_order)
            if request.url.path == "/v2/account/activities/FILL":
                return httpx.Response(200, json=[])
            if request.url.path == "/v2/positions":
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[entry_order] * 500)

        client = AlpacaPaperClient("unused", "unused", transport=httpx.MockTransport(handler))
        try:
            report = PaperReconciliationWorkflow(client).reconcile(
                plan=plan(), execution=execution(filled=0), observed_at=NOW
            )
        finally:
            client.close()
        self.assertIs(report.status, PaperReconciliationStatus.INCOMPLETE)
        self.assertFalse(report.complete)
        self.assertIn("RECENT_ORDER_PAGE_INCOMPLETE", report.discrepancy_codes)

    def test_account_policy_gate_is_typed_and_identifiers_are_not_retained(self) -> None:
        report, _ = reconcile_with_transport(
            filled=2,
            entry_fills=[entry_fill_payload(quantity=2, cumulative=2)],
            stop_order=stop_order_payload(quantity=2, filled=0, status="accepted"),
            stop_fills=[],
            positions=[position_payload(2)],
            account=account_payload(trading_blocked=True),
        )
        self.assertFalse(report.clean)
        snapshot = report.snapshot
        self.assertFalse(snapshot.broker_policy_eligible)
        self.assertIn("BROKER_ACCOUNT_POLICY_INELIGIBLE", report.discrepancy_codes)
        self.assertNotIn("private-account", repr(snapshot.account))


if __name__ == "__main__":
    unittest.main()
