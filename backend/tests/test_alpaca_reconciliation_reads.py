import unittest
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from swing_trading_assistant.brokers import (
    AlpacaOrderStatusClass,
    AlpacaPaperClient,
    AlpacaPaperError,
    AlpacaPositionSide,
    PaperOrderSide,
    classify_order_status,
)

ORDER_ID = "11111111-1111-4111-8111-111111111111"
ASSET_ID = "22222222-2222-4222-8222-222222222222"


def position_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "asset_id": ASSET_ID,
        "symbol": "AAPL",
        "qty": "4",
        "qty_available": "3",
        "side": "long",
        "avg_entry_price": "198.50",
        "current_price": "201.25",
        "market_value": "805.00",
    }
    payload.update(overrides)
    return payload


def fill_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "20260902170000001::fill-1",
        "activity_type": "FILL",
        "transaction_time": "2026-09-02T17:00:00.123Z",
        "type": "fill",
        "price": "201.25",
        "qty": "2",
        "side": "buy",
        "symbol": "AAPL",
        "leaves_qty": "2",
        "order_id": ORDER_ID,
        "cum_qty": "2",
        "order_status": "partially_filled",
    }
    payload.update(overrides)
    return payload


class AlpacaReconciliationReadsTest(unittest.TestCase):
    def test_account_snapshot_is_typed_and_drops_identifiers(self) -> None:
        client = AlpacaPaperClient(
            "unused",
            "unused",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    json={
                        "id": "private-account-id",
                        "account_number": "private-account-number",
                        "status": "ACTIVE",
                        "currency": "USD",
                        "trading_blocked": False,
                        "account_blocked": False,
                        "trade_suspended_by_user": False,
                        "cash": "1000.00",
                        "equity": "1250.00",
                        "non_marginable_buying_power": "900.00",
                    },
                )
            ),
        )
        try:
            account = client.account()
        finally:
            client.close()
        self.assertEqual(account.status, "ACTIVE")
        self.assertEqual(account.currency, "USD")
        self.assertEqual(account.cash, Decimal("1000.00"))
        self.assertNotIn("private-account", repr(account))

    def test_account_snapshot_rejects_untyped_or_nonfinite_money_without_echo(self) -> None:
        base: dict[str, object] = {
            "status": "ACTIVE",
            "currency": "USD",
            "trading_blocked": False,
            "account_blocked": False,
            "trade_suspended_by_user": False,
            "cash": "1000.00",
            "equity": "1250.00",
            "non_marginable_buying_power": "900.00",
        }
        overrides = (
            {"trading_blocked": "false"},
            {"cash": "-1"},
            {"equity": "NaN"},
            {"non_marginable_buying_power": "provider-secret-value"},
        )
        for override in overrides:
            with self.subTest(override=override):
                payload = {**base, **override}
                client = AlpacaPaperClient(
                    "unused",
                    "unused",
                    transport=httpx.MockTransport(
                        lambda request, payload=payload: httpx.Response(200, json=payload)
                    ),
                )
                try:
                    with self.assertRaises(AlpacaPaperError) as raised:
                        client.account()
                finally:
                    client.close()
                self.assertEqual(
                    str(raised.exception),
                    "Alpaca Paper account response is invalid.",
                )
                self.assertNotIn("provider-secret-value", str(raised.exception))

    def test_list_positions_is_strictly_read_only_and_validated(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=[position_payload()])

        client = AlpacaPaperClient("unused", "unused", transport=httpx.MockTransport(handler))
        try:
            positions = client.list_positions()
        finally:
            client.close()

        self.assertEqual(
            [(request.method, request.url.path) for request in seen],
            [("GET", "/v2/positions")],
        )
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0].asset_id, ASSET_ID)
        self.assertEqual(positions[0].symbol, "AAPL")
        self.assertEqual(positions[0].quantity, Decimal("4"))
        self.assertEqual(positions[0].available_quantity, Decimal("3"))
        self.assertIs(positions[0].side, AlpacaPositionSide.LONG)

    def test_fill_activity_query_filters_and_parses_broker_truth(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=[fill_payload()])

        client = AlpacaPaperClient("unused", "unused", transport=httpx.MockTransport(handler))
        try:
            fills = client.list_fill_activities(
                broker_order_id=ORDER_ID,
                page_size=25,
                direction="asc",
                page_token="next-page-token",
            )
        finally:
            client.close()

        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.path, "/v2/account/activities/FILL")
        self.assertEqual(request.url.params["order_id"], ORDER_ID)
        self.assertEqual(request.url.params["page_size"], "25")
        self.assertEqual(request.url.params["direction"], "asc")
        self.assertEqual(request.url.params["page_token"], "next-page-token")
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].broker_order_id, ORDER_ID)
        self.assertEqual(fills[0].quantity, Decimal("2"))
        self.assertEqual(fills[0].cumulative_quantity, Decimal("2"))
        self.assertIs(fills[0].side, PaperOrderSide.BUY)
        self.assertEqual(fills[0].transaction_at.isoformat(), "2026-09-02T17:00:00.123000+00:00")

    def test_order_history_can_be_scoped_to_plan_window_and_symbol(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=[])

        client = AlpacaPaperClient("unused", "unused", transport=httpx.MockTransport(handler))
        try:
            orders = client.list_orders(
                status="all",
                limit=500,
                direction="asc",
                after=datetime(2026, 9, 2, 13, 59, tzinfo=UTC),
                symbols=("aapl", "AAPL"),
            )
        finally:
            client.close()

        self.assertEqual(orders, ())
        self.assertEqual(seen[0].url.params["after"], "2026-09-02T13:59:00+00:00")
        self.assertEqual(seen[0].url.params["symbols"], "AAPL")

    def test_partial_fill_history_preserves_each_execution_without_double_counting(self) -> None:
        # WFC's observed 58-share fill arrived as three partials and one final fill.
        payload = [
            fill_payload(
                id=f"20260911174154000::fill-{index}",
                symbol="WFC",
                type=kind,
                qty=quantity,
                cum_qty=cumulative,
                leaves_qty=leaves,
                price="90.54",
                order_status=status,
                transaction_time=f"2026-09-11T17:41:{54 + index:02d}Z",
            )
            for index, (kind, quantity, cumulative, leaves, status) in enumerate((
                ("partial_fill", "52", "52", "6", "partially_filled"),
                ("partial_fill", "3", "55", "3", "partially_filled"),
                ("partial_fill", "2", "57", "1", "partially_filled"),
                ("fill", "1", "58", "0", "filled"),
            ))
        ]
        client = AlpacaPaperClient(
            "unused", "unused",
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
        )
        try:
            fills = client.list_fill_activities(broker_order_id=ORDER_ID, direction="asc")
        finally:
            client.close()
        self.assertEqual(
            [fill.quantity for fill in fills], list(map(Decimal, ("52", "3", "2", "1")))
        )
        self.assertEqual(sum(fill.quantity for fill in fills), Decimal("58"))
        self.assertEqual(fills[-1].cumulative_quantity, Decimal("58"))
        self.assertEqual(fills[-1].leaves_quantity, Decimal("0"))
        self.assertEqual(len({fill.activity_id for fill in fills}), 4)
        self.assertTrue(all(fill.broker_order_id == ORDER_ID for fill in fills))

    def test_partial_fill_support_still_rejects_invalid_activity_fields(self) -> None:
        for override in (
            {"type": "unexpected"},
            {"activity_type": "DIV"},
            {"qty": "0"},
            {"qty": "3", "cum_qty": "2"},
            {"leaves_qty": "-1"},
            {"order_status": "unexpected"},
        ):
            with self.subTest(override=override):
                payload = fill_payload(type="partial_fill") | override
                client = AlpacaPaperClient(
                    "unused", "unused",
                    transport=httpx.MockTransport(
                        lambda request, payload=payload: httpx.Response(200, json=[payload])
                    ),
                )
                try:
                    with self.assertRaises(AlpacaPaperError):
                        client.list_fill_activities()
                finally:
                    client.close()

    def test_invalid_filters_fail_before_transport(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(500)

        client = AlpacaPaperClient("unused", "unused", transport=httpx.MockTransport(handler))
        try:
            for page_size in (0, 101, True):
                with self.subTest(page_size=page_size), self.assertRaises(ValueError):
                    client.list_fill_activities(page_size=page_size)
            with self.assertRaises(ValueError):
                client.list_fill_activities(direction="sideways")
            with self.assertRaises(ValueError):
                client.list_fill_activities(broker_order_id="../../positions")
            with self.assertRaises(ValueError):
                client.list_fill_activities(page_token="")
            with self.assertRaises(ValueError):
                client.list_orders(after=datetime(2026, 9, 2, 13, 59))
            with self.assertRaises(ValueError):
                client.list_orders(symbols=())
        finally:
            client.close()
        self.assertEqual(calls, 0)

    def test_malformed_provider_payloads_fail_closed_without_echoing_values(self) -> None:
        payloads = (
            [position_payload(qty="provider-secret-value")],
            [position_payload(qty_available="99")],
            {"not": "an array"},
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                client = AlpacaPaperClient(
                    "unused",
                    "unused",
                    transport=httpx.MockTransport(
                        lambda request, payload=payload: httpx.Response(200, json=payload)
                    ),
                )
                try:
                    with self.assertRaises(AlpacaPaperError) as raised:
                        client.list_positions()
                finally:
                    client.close()
                self.assertNotIn("provider-secret-value", str(raised.exception))

        bad_fill = [fill_payload(transaction_time="provider-secret-time")]
        client = AlpacaPaperClient(
            "unused",
            "unused",
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=bad_fill)),
        )
        try:
            with self.assertRaises(AlpacaPaperError) as raised:
                client.list_fill_activities()
        finally:
            client.close()
        self.assertNotIn("provider-secret-time", str(raised.exception))

    def test_read_http_error_does_not_echo_body_or_credentials(self) -> None:
        client = AlpacaPaperClient(
            "fake-key",
            "fake-secret",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    500,
                    json={"message": "fake-secret provider-secret-body"},
                )
            ),
        )
        try:
            with self.assertRaises(AlpacaPaperError) as raised:
                client.list_fill_activities()
        finally:
            client.close()
        error = str(raised.exception)
        self.assertEqual(
            error,
            "Alpaca Paper list fill activities failed with HTTP 500.",
        )
        self.assertNotIn("secret", error)

    def test_status_classifier_preserves_pending_terminal_and_review_semantics(self) -> None:
        expected = {
            "accepted": AlpacaOrderStatusClass.WORKING,
            "accepted_for_bidding": AlpacaOrderStatusClass.WORKING,
            "pending_new": AlpacaOrderStatusClass.WORKING,
            "new": AlpacaOrderStatusClass.WORKING,
            "partially_filled": AlpacaOrderStatusClass.PARTIALLY_FILLED,
            "filled": AlpacaOrderStatusClass.FILLED,
            "pending_cancel": AlpacaOrderStatusClass.CANCEL_PENDING,
            "pending_replace": AlpacaOrderStatusClass.REPLACE_PENDING,
            "canceled": AlpacaOrderStatusClass.TERMINAL_UNFILLED,
            "expired": AlpacaOrderStatusClass.TERMINAL_UNFILLED,
            "rejected": AlpacaOrderStatusClass.TERMINAL_UNFILLED,
            "replaced": AlpacaOrderStatusClass.REPLACED,
            "calculated": AlpacaOrderStatusClass.SPECIAL_REVIEW,
            "done_for_day": AlpacaOrderStatusClass.SPECIAL_REVIEW,
            "stopped": AlpacaOrderStatusClass.SPECIAL_REVIEW,
            "suspended": AlpacaOrderStatusClass.SPECIAL_REVIEW,
        }
        for status, status_class in expected.items():
            with self.subTest(status=status):
                self.assertIs(classify_order_status(status), status_class)
        with self.assertRaises(ValueError):
            classify_order_status("future_unknown_status")


if __name__ == "__main__":
    unittest.main()
