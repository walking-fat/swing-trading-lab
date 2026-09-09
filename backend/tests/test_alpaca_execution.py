import json
import unittest
from decimal import Decimal

import httpx

from swing_trading_assistant.brokers import (
    AlpacaPaperAmbiguousSubmission,
    AlpacaPaperClient,
    AlpacaPaperError,
    AlpacaPaperOrderNotFound,
    PaperOrderRequest,
    PaperOrderSide,
    PaperOrderType,
    PaperTimeInForce,
    client_order_id_for,
)

ORDER_ID = "11111111-1111-4111-8111-111111111111"


def order_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": ORDER_ID,
        "client_order_id": client_order_id_for("intent:stable:1"),
        "symbol": "AAPL",
        "qty": "4",
        "filled_qty": "0",
        "side": "buy",
        "type": "limit",
        "time_in_force": "day",
        "status": "accepted",
        "limit_price": "201.25",
        "stop_price": None,
        "submitted_at": "2026-09-01T17:00:00Z",
        "filled_at": None,
        "canceled_at": None,
    }
    payload.update(overrides)
    return payload


def limit_order(**overrides: object) -> PaperOrderRequest:
    values: dict[str, object] = {
        "symbol": "aapl",
        "quantity": 4,
        "side": PaperOrderSide.BUY,
        "order_type": PaperOrderType.LIMIT,
        "time_in_force": PaperTimeInForce.DAY,
        "idempotency_key": "intent:stable:1",
        "limit_price": Decimal("201.25"),
    }
    values.update(overrides)
    return PaperOrderRequest(**values)  # type: ignore[arg-type]


class AlpacaPaperExecutionTest(unittest.TestCase):
    def test_client_order_id_is_stable_bounded_and_non_reversible(self) -> None:
        key = "strategy:secret-internal-identity"
        first = client_order_id_for(key)
        self.assertEqual(first, client_order_id_for(key))
        self.assertLessEqual(len(first), 48)
        self.assertTrue(first.startswith("sta-v1-"))
        self.assertNotIn(key, first)
        self.assertNotEqual(first, client_order_id_for(key + ":other"))

    def test_live_and_non_official_hosts_are_rejected_before_transport(self) -> None:
        for endpoint in (
            "https://api.alpaca.markets",
            "http://paper-api.alpaca.markets",
            "https://paper-api.alpaca.markets.example.com",
        ):
            with (
                self.subTest(endpoint=endpoint),
                self.assertRaisesRegex(ValueError, "Paper endpoint"),
            ):
                AlpacaPaperClient("unused", "unused", endpoint)

    def test_submission_is_disabled_by_default_and_gate_must_be_boolean(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(500)

        client = AlpacaPaperClient("unused", "unused", transport=httpx.MockTransport(handler))
        try:
            with self.assertRaisesRegex(AlpacaPaperError, "submission is disabled"):
                client.submit_order(limit_order())
        finally:
            client.close()
        self.assertEqual(calls, 0)
        with self.assertRaisesRegex(ValueError, "must be boolean"):
            AlpacaPaperClient(
                "unused",
                "unused",
                order_submission_enabled="false",  # type: ignore[arg-type]
            )

    def test_ps_021_every_broker_mutation_is_disabled_by_default(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(500)

        client = AlpacaPaperClient("unused", "unused", transport=httpx.MockTransport(handler))
        try:
            with self.assertRaisesRegex(AlpacaPaperError, "mutation is disabled"):
                client.cancel_order(ORDER_ID)
        finally:
            client.close()
        self.assertEqual(calls, 0)

    def test_submit_uses_one_paper_post_and_validates_identity(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            self.assertEqual(request.url.host, "paper-api.alpaca.markets")
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/v2/orders")
            body = json.loads(request.content)
            self.assertEqual(
                body,
                {
                    "symbol": "AAPL",
                    "qty": "4",
                    "side": "buy",
                    "type": "limit",
                    "time_in_force": "day",
                    "client_order_id": client_order_id_for("intent:stable:1"),
                    "extended_hours": False,
                    "limit_price": "201.25",
                },
            )
            return httpx.Response(200, json=order_payload())

        client = AlpacaPaperClient(
            "fake-key",
            "fake-secret",
            order_submission_enabled=True,
            transport=httpx.MockTransport(handler),
        )
        try:
            result = client.submit_order(limit_order())
        finally:
            client.close()

        self.assertEqual(len(requests), 1)
        self.assertEqual(result.broker_order_id, ORDER_ID)
        self.assertEqual(result.quantity, Decimal("4"))
        self.assertEqual(result.limit_price, Decimal("201.25"))

    def test_transport_failure_is_ambiguous_and_never_retried(self) -> None:
        attempts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            raise httpx.ReadTimeout("sensitive transport detail", request=request)

        client = AlpacaPaperClient(
            "fake-key",
            "fake-secret",
            order_submission_enabled=True,
            transport=httpx.MockTransport(handler),
        )
        try:
            with self.assertRaises(AlpacaPaperAmbiguousSubmission) as raised:
                client.submit_order(limit_order(idempotency_key="do-not-leak-this-key"))
        finally:
            client.close()

        self.assertEqual(attempts, 1)
        error = str(raised.exception)
        self.assertIn("reconcile by client order ID", error)
        self.assertNotIn("sensitive", error)
        self.assertNotIn("do-not-leak", error)

    def test_retryable_http_failure_is_ambiguous_and_never_retried(self) -> None:
        attempts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(503, text="provider-secret-body")

        client = AlpacaPaperClient(
            "fake-key",
            "fake-secret",
            order_submission_enabled=True,
            transport=httpx.MockTransport(handler),
        )
        try:
            with self.assertRaises(AlpacaPaperAmbiguousSubmission) as raised:
                client.submit_order(limit_order(idempotency_key="do-not-leak-this-key"))
        finally:
            client.close()

        self.assertEqual(attempts, 1)
        self.assertIn("reconcile by client order ID", str(raised.exception))
        self.assertNotIn("provider-secret-body", str(raised.exception))

    def test_http_error_does_not_expose_response_or_credentials(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                422,
                json={"message": "fake-secret server-secret do-not-leak-this-key"},
            )

        client = AlpacaPaperClient(
            "fake-key",
            "fake-secret",
            order_submission_enabled=True,
            transport=httpx.MockTransport(handler),
        )
        try:
            with self.assertRaises(AlpacaPaperError) as raised:
                client.submit_order(limit_order(idempotency_key="do-not-leak-this-key"))
        finally:
            client.close()

        error = str(raised.exception)
        self.assertEqual(error, "Alpaca Paper submit order failed with HTTP 422.")
        self.assertNotIn("secret", error)
        self.assertNotIn("do-not-leak", error)

    def test_submit_rejects_mismatched_or_malformed_response(self) -> None:
        responses = (
            order_payload(client_order_id="different-client-id"),
            order_payload(filled_qty="5"),
            order_payload(status="unknown"),
            order_payload(type="market"),
            order_payload(limit_price="201.26"),
        )
        for payload in responses:
            with self.subTest(payload=payload):
                client = AlpacaPaperClient(
                    "unused",
                    "unused",
                    order_submission_enabled=True,
                    transport=httpx.MockTransport(
                        lambda request, payload=payload: httpx.Response(200, json=payload)
                    ),
                )
                try:
                    with self.assertRaisesRegex(
                        AlpacaPaperAmbiguousSubmission, "reconcile by client order ID"
                    ):
                        client.submit_order(limit_order())
                finally:
                    client.close()

    def test_get_by_broker_and_client_id_cancel_and_list(self) -> None:
        expected_client_id = client_order_id_for("intent:stable:1")
        seen: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, request.url.path))
            if request.method == "DELETE":
                return httpx.Response(204)
            if request.url.path == "/v2/orders:by_client_order_id":
                self.assertEqual(request.url.params["client_order_id"], expected_client_id)
                return httpx.Response(200, json=order_payload())
            if request.url.path == "/v2/orders":
                self.assertEqual(request.url.params["status"], "all")
                self.assertEqual(request.url.params["limit"], "25")
                self.assertEqual(request.url.params["direction"], "asc")
                self.assertEqual(request.url.params["nested"], "false")
                return httpx.Response(200, json=[order_payload()])
            return httpx.Response(200, json=order_payload())

        client = AlpacaPaperClient(
            "unused",
            "unused",
            order_submission_enabled=True,
            transport=httpx.MockTransport(handler),
        )
        try:
            by_broker = client.get_order(ORDER_ID)
            by_client = client.get_order_by_client_order_id(expected_client_id)
            listed = client.list_orders(status="all", limit=25, direction="asc")
            client.cancel_order(ORDER_ID)
        finally:
            client.close()

        self.assertEqual(by_broker.broker_order_id, ORDER_ID)
        self.assertEqual(by_client.client_order_id, expected_client_id)
        self.assertEqual(len(listed), 1)
        self.assertEqual(
            seen,
            [
                ("GET", f"/v2/orders/{ORDER_ID}"),
                ("GET", "/v2/orders:by_client_order_id"),
                ("GET", "/v2/orders"),
                ("DELETE", f"/v2/orders/{ORDER_ID}"),
            ],
        )

    def test_order_lookup_404_is_typed_but_other_404s_remain_generic(self) -> None:
        expected_client_id = client_order_id_for("intent:stable:1")
        client = AlpacaPaperClient(
            "unused",
            "unused",
            order_submission_enabled=True,
            transport=httpx.MockTransport(lambda request: httpx.Response(404)),
        )
        try:
            with self.assertRaises(AlpacaPaperOrderNotFound):
                client.get_order(ORDER_ID)
            with self.assertRaises(AlpacaPaperOrderNotFound):
                client.get_order_by_client_order_id(expected_client_id)
            with self.assertRaises(AlpacaPaperError) as error:
                client.list_orders()
            self.assertNotIsInstance(error.exception, AlpacaPaperOrderNotFound)
        finally:
            client.close()

    def test_invalid_requests_fail_before_any_network_call(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(500)

        invalid_orders = (
            limit_order(symbol="../../account"),
            limit_order(quantity=0),
            limit_order(quantity=True),
            limit_order(limit_price=None),
            limit_order(limit_price=Decimal("NaN")),
            limit_order(stop_price=Decimal("190")),
        )
        client = AlpacaPaperClient(
            "unused",
            "unused",
            order_submission_enabled=True,
            transport=httpx.MockTransport(handler),
        )
        try:
            for order in invalid_orders:
                with self.subTest(order=order), self.assertRaises(ValueError):
                    client.submit_order(order)
            for invalid_id in ("", "not-a-uuid", "../../orders"):
                with self.subTest(invalid_id=invalid_id), self.assertRaises(ValueError):
                    client.get_order(invalid_id)
            with self.assertRaises(ValueError):
                client.list_orders(limit=0)
        finally:
            client.close()
        self.assertEqual(calls, 0)

    def test_stop_order_supports_gtc_protection_without_market_entry(self) -> None:
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return httpx.Response(
                200,
                json=order_payload(
                    client_order_id=client_order_id_for("protective:1"),
                    side="sell",
                    type="stop",
                    time_in_force="gtc",
                    limit_price=None,
                    stop_price="188.50",
                ),
            )

        order = PaperOrderRequest(
            symbol="AAPL",
            quantity=4,
            side=PaperOrderSide.SELL,
            order_type=PaperOrderType.STOP,
            time_in_force=PaperTimeInForce.GTC,
            idempotency_key="protective:1",
            stop_price=Decimal("188.50"),
        )
        client = AlpacaPaperClient(
            "unused",
            "unused",
            order_submission_enabled=True,
            transport=httpx.MockTransport(handler),
        )
        try:
            result = client.submit_order(order)
        finally:
            client.close()
        self.assertEqual(captured["type"], "stop")
        self.assertEqual(captured["extended_hours"], False)
        self.assertEqual(result.stop_price, Decimal("188.50"))

    def test_market_sell_is_whole_share_day_only_and_disables_extended_hours(self) -> None:
        seen_body: dict[str, object] = {}
        key = "paper-exit:stable-market-sell"

        def handler(request: httpx.Request) -> httpx.Response:
            seen_body.update(json.loads(request.content))
            return httpx.Response(
                200,
                json=order_payload(
                    client_order_id=client_order_id_for(key),
                    side="sell",
                    type="market",
                    time_in_force="day",
                    limit_price=None,
                ),
            )

        client = AlpacaPaperClient(
            "unused",
            "unused",
            order_submission_enabled=True,
            transport=httpx.MockTransport(handler),
        )
        try:
            result = client.submit_order(
                PaperOrderRequest(
                    symbol="AAPL",
                    quantity=4,
                    side=PaperOrderSide.SELL,
                    order_type=PaperOrderType.MARKET,
                    time_in_force=PaperTimeInForce.DAY,
                    idempotency_key=key,
                )
            )
        finally:
            client.close()

        self.assertEqual(result.side, PaperOrderSide.SELL)
        self.assertEqual(seen_body["type"], "market")
        self.assertEqual(seen_body["qty"], "4")
        self.assertEqual(seen_body["extended_hours"], False)
        self.assertNotIn("limit_price", seen_body)
        self.assertNotIn("stop_price", seen_body)


if __name__ == "__main__":
    unittest.main()
