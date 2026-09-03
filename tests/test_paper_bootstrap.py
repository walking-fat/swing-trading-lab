from __future__ import annotations

import unittest
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from swing_trading_assistant.brokers import (
    AlpacaPaperClient,
    PaperOrderSemanticIdentity,
    PaperOrderSide,
)
from swing_trading_assistant.workflows import (
    PaperBootstrapReport,
    PaperBootstrapStatus,
    PaperBootstrapWorkflow,
)

NOW = datetime(2026, 9, 2, 17, 0, tzinfo=UTC)


def account_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "must-not-be-retained",
        "account_number": "must-not-be-retained",
        "status": "ACTIVE",
        "currency": "USD",
        "trading_blocked": False,
        "account_blocked": False,
        "trade_suspended_by_user": False,
        "cash": "20000",
        "equity": "20000",
        "non_marginable_buying_power": "20000",
    }
    payload.update(overrides)
    return payload


class PaperBootstrapWorkflowTest(unittest.TestCase):
    def _run(
        self,
        responses: dict[str, tuple[int, object]],
        *,
        expected_positions: dict[str, Decimal] | None = None,
        known_open_orders: tuple[PaperOrderSemanticIdentity, ...] = (),
        known_terminal_recent_orders: tuple[PaperOrderSemanticIdentity, ...] = (),
    ) -> tuple[PaperBootstrapReport, list[httpx.Request]]:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            status_key = request.url.params.get("status")
            keyed_path = (
                f"{request.url.path}?status={status_key}"
                if status_key is not None
                else request.url.path
            )
            response = (
                responses[keyed_path]
                if keyed_path in responses
                else responses[request.url.path]
            )
            status, payload = response
            return httpx.Response(status, json=payload)

        client = AlpacaPaperClient("unused", "unused", transport=httpx.MockTransport(handler))
        try:
            report = PaperBootstrapWorkflow(client).inspect(
                observed_at=NOW,
                expected_positions=expected_positions,
                known_open_orders=known_open_orders,
                known_terminal_recent_orders=known_terminal_recent_orders,
            )
        finally:
            client.close()
        return report, seen

    def test_empty_active_paper_account_is_clear(self) -> None:
        report, seen = self._run(
            {
                "/v2/account": (200, account_payload()),
                "/v2/positions": (200, []),
                "/v2/orders": (200, []),
            }
        )
        self.assertIs(report.status, PaperBootstrapStatus.CLEAR)
        self.assertTrue(report.clean)
        self.assertTrue(report.complete)
        self.assertTrue(report.account_policy_eligible)
        self.assertEqual(
            [(request.method, request.url.path) for request in seen],
            [
                ("GET", "/v2/account"),
                ("GET", "/v2/positions"),
                ("GET", "/v2/orders"),
                ("GET", "/v2/orders"),
            ],
        )
        self.assertEqual(seen[-2].url.params["status"], "open")
        self.assertEqual(seen[-1].url.params["status"], "all")
        self.assertEqual(seen[-1].url.params["limit"], "500")
        self.assertEqual(seen[-1].url.params["direction"], "asc")
        self.assertEqual(seen[-1].url.params["after"], "2026-08-26T17:00:00+00:00")
        self.assertEqual(report.snapshot.recent_orders, ())
        self.assertTrue(report.snapshot.recent_orders_read_complete)
        self.assertTrue(report.snapshot.recent_orders_page_complete)
        self.assertNotIn("must-not-be-retained", repr(report))

    def test_ps_007_existing_position_or_order_blocks_new_risk(self) -> None:
        position = {
            "asset_id": "22222222-2222-4222-8222-222222222222",
            "symbol": "AAPL",
            "qty": "1",
            "qty_available": "1",
            "side": "long",
            "avg_entry_price": "100",
            "current_price": "101",
            "market_value": "101",
        }
        order = {
            "id": "11111111-1111-4111-8111-111111111111",
            "client_order_id": "sta-v1-existing",
            "symbol": "AAPL",
            "qty": "1",
            "filled_qty": "0",
            "side": "buy",
            "type": "limit",
            "time_in_force": "day",
            "status": "new",
            "limit_price": "100",
            "stop_price": None,
            "submitted_at": "2026-09-02T16:00:00Z",
            "filled_at": None,
            "canceled_at": None,
        }
        report, _ = self._run(
            {
                "/v2/account": (200, account_payload()),
                "/v2/positions": (200, [position]),
                "/v2/orders": (200, [order]),
            }
        )
        self.assertIs(report.status, PaperBootstrapStatus.MISMATCH)
        self.assertFalse(report.clean)
        self.assertEqual(
            report.discrepancy_codes,
            (
                "PRE_ENTRY_POSITION_PRESENT",
                "PRE_ENTRY_OPEN_ORDER_PRESENT",
                "PRE_ENTRY_RECENT_ORDER_PRESENT",
            ),
        )

    def test_verified_position_and_protective_order_allow_another_candidate(self) -> None:
        position = {
            "asset_id": "22222222-2222-4222-8222-222222222222",
            "symbol": "AAPL",
            "qty": "2",
            "qty_available": "2",
            "side": "long",
            "avg_entry_price": "100",
            "current_price": "101",
            "market_value": "202",
        }
        protective_order = {
            "id": "11111111-1111-4111-8111-111111111111",
            "client_order_id": "sta-v1-known-stop",
            "symbol": "AAPL",
            "qty": "2",
            "filled_qty": "0",
            "side": "sell",
            "type": "stop",
            "time_in_force": "gtc",
            "status": "new",
            "limit_price": None,
            "stop_price": "94.50",
            "submitted_at": "2026-09-02T16:00:00Z",
            "filled_at": None,
            "canceled_at": None,
        }
        known = PaperOrderSemanticIdentity(
            broker_order_id="11111111-1111-4111-8111-111111111111",
            client_order_id="sta-v1-known-stop",
            symbol="AAPL",
            quantity=Decimal("2"),
            filled_quantity=Decimal("0"),
            side=PaperOrderSide.SELL,
            order_type="stop",
            time_in_force="gtc",
            status="new",
            limit_price=None,
            stop_price=Decimal("94.50"),
        )

        report, _ = self._run(
            {
                "/v2/account": (200, account_payload()),
                "/v2/positions": (200, [position]),
                "/v2/orders": (200, [protective_order]),
            },
            expected_positions={"AAPL": Decimal("2")},
            known_open_orders=(known,),
        )

        self.assertIs(report.status, PaperBootstrapStatus.CLEAR)
        self.assertTrue(report.clean)

    def test_changed_protective_order_semantics_fail_closed(self) -> None:
        protective_order = {
            "id": "11111111-1111-4111-8111-111111111111",
            "client_order_id": "sta-v1-known-stop",
            "symbol": "AAPL",
            "qty": "2",
            "filled_qty": "0",
            "side": "sell",
            "type": "stop",
            "time_in_force": "gtc",
            "status": "new",
            "limit_price": None,
            "stop_price": "90.00",
            "submitted_at": "2026-09-02T16:00:00Z",
            "filled_at": None,
            "canceled_at": None,
        }
        known = PaperOrderSemanticIdentity(
            broker_order_id="11111111-1111-4111-8111-111111111111",
            client_order_id="sta-v1-known-stop",
            symbol="AAPL",
            quantity=Decimal("2"),
            filled_quantity=Decimal("0"),
            side=PaperOrderSide.SELL,
            order_type="stop",
            time_in_force="gtc",
            status="new",
            limit_price=None,
            stop_price=Decimal("94.50"),
        )

        report, _ = self._run(
            {
                "/v2/account": (200, account_payload()),
                "/v2/positions": (200, []),
                "/v2/orders": (200, [protective_order]),
            },
            known_open_orders=(known,),
        )

        self.assertIs(report.status, PaperBootstrapStatus.MISMATCH)
        self.assertIn(
            "PRE_ENTRY_OPEN_ORDER_IDENTITY_MISMATCH", report.discrepancy_codes
        )

    def test_ps_008_account_read_failure_or_saturated_order_page_is_incomplete(self) -> None:
        order = {
            "id": "11111111-1111-4111-8111-111111111111",
            "client_order_id": "sta-v1-existing",
            "symbol": "AAPL",
            "qty": "1",
            "filled_qty": "0",
            "side": "buy",
            "type": "limit",
            "time_in_force": "day",
            "status": "new",
            "limit_price": "100",
            "stop_price": None,
            "submitted_at": "2026-09-02T16:00:00Z",
            "filled_at": None,
            "canceled_at": None,
        }
        report, _ = self._run(
            {
                "/v2/account": (503, {"message": "secret-body"}),
                "/v2/positions": (200, []),
                "/v2/orders": (200, [order] * 500),
            }
        )
        self.assertIs(report.status, PaperBootstrapStatus.INCOMPLETE)
        self.assertFalse(report.complete)
        self.assertIn("ACCOUNT_READ_FAILED", report.discrepancy_codes)
        self.assertIn("OPEN_ORDER_PAGE_INCOMPLETE", report.discrepancy_codes)
        self.assertIn("RECENT_ORDER_PAGE_INCOMPLETE", report.discrepancy_codes)
        self.assertNotIn("secret-body", repr(report))

    def test_ps_007_recent_closed_order_blocks_initial_canary(self) -> None:
        closed_order = {
            "id": "11111111-1111-4111-8111-111111111111",
            "client_order_id": "sta-v1-recent-closed",
            "symbol": "AAPL",
            "qty": "1",
            "filled_qty": "0",
            "side": "buy",
            "type": "limit",
            "time_in_force": "day",
            "status": "canceled",
            "limit_price": "100",
            "stop_price": None,
            "submitted_at": "2026-09-01T16:00:00Z",
            "filled_at": None,
            "canceled_at": "2026-09-01T16:01:00Z",
        }
        report, _ = self._run(
            {
                "/v2/account": (200, account_payload()),
                "/v2/positions": (200, []),
                "/v2/orders": (200, []),
                "/v2/orders?status=open": (200, []),
                "/v2/orders?status=all": (200, [closed_order]),
            }
        )

        self.assertIs(report.status, PaperBootstrapStatus.MISMATCH)
        self.assertFalse(report.clean)
        self.assertEqual(
            report.discrepancy_codes,
            ("PRE_ENTRY_RECENT_ORDER_PRESENT",),
        )
        self.assertEqual(
            tuple(order.client_order_id for order in report.snapshot.recent_orders),
            ("sta-v1-recent-closed",),
        )

    def test_ps_008_recent_order_failure_or_saturation_is_incomplete(self) -> None:
        order = {
            "id": "11111111-1111-4111-8111-111111111111",
            "client_order_id": "sta-v1-recent",
            "symbol": "AAPL",
            "qty": "1",
            "filled_qty": "0",
            "side": "buy",
            "type": "limit",
            "time_in_force": "day",
            "status": "canceled",
            "limit_price": "100",
            "stop_price": None,
            "submitted_at": "2026-09-01T16:00:00Z",
            "filled_at": None,
            "canceled_at": "2026-09-01T16:01:00Z",
        }
        for recent_response, reason in (
            ((503, {"message": "secret-body"}), "RECENT_ORDER_READ_FAILED"),
            ((200, [order] * 500), "RECENT_ORDER_PAGE_INCOMPLETE"),
        ):
            with self.subTest(reason=reason):
                report, _ = self._run(
                    {
                        "/v2/account": (200, account_payload()),
                        "/v2/positions": (200, []),
                        "/v2/orders": (200, []),
                        "/v2/orders?status=open": (200, []),
                        "/v2/orders?status=all": recent_response,
                    }
                )
                self.assertIs(report.status, PaperBootstrapStatus.INCOMPLETE)
                self.assertFalse(report.complete)
                self.assertIn(reason, report.discrepancy_codes)
                self.assertNotIn("secret-body", repr(report))

    def test_ps_020_verified_terminal_system_order_is_allowed(self) -> None:
        closed_order = {
            "id": "11111111-1111-4111-8111-111111111111",
            "client_order_id": "sta-v1-known-terminal",
            "symbol": "AAPL",
            "qty": "1",
            "filled_qty": "0",
            "side": "buy",
            "type": "limit",
            "time_in_force": "day",
            "status": "canceled",
            "limit_price": "100",
            "stop_price": None,
            "submitted_at": "2026-09-01T16:00:00Z",
            "filled_at": None,
            "canceled_at": "2026-09-01T16:01:00Z",
        }

        report, _ = self._run(
            {
                "/v2/account": (200, account_payload()),
                "/v2/positions": (200, []),
                "/v2/orders": (200, []),
                "/v2/orders?status=open": (200, []),
                "/v2/orders?status=all": (200, [closed_order]),
            },
            known_terminal_recent_orders=(
                PaperOrderSemanticIdentity(
                    broker_order_id="11111111-1111-4111-8111-111111111111",
                    client_order_id="sta-v1-known-terminal",
                    symbol="AAPL",
                    quantity=Decimal("1"),
                    filled_quantity=Decimal("0"),
                    side=PaperOrderSide.BUY,
                    order_type="limit",
                    time_in_force="day",
                    status="canceled",
                    limit_price=Decimal("100"),
                    stop_price=None,
                ),
            ),
        )

        self.assertIs(report.status, PaperBootstrapStatus.CLEAR)
        self.assertTrue(report.clean)

    def test_ps_026_same_ids_with_changed_semantics_are_blocked(self) -> None:
        adversarial_order = {
            "id": "11111111-1111-4111-8111-111111111111",
            "client_order_id": "sta-v1-known-terminal",
            "symbol": "EVIL",
            "qty": "999",
            "filled_qty": "999",
            "side": "sell",
            "type": "market",
            "time_in_force": "day",
            "status": "filled",
            "limit_price": None,
            "stop_price": None,
            "submitted_at": "2026-09-01T16:00:00Z",
            "filled_at": "2026-09-01T16:01:00Z",
            "canceled_at": None,
        }
        known = PaperOrderSemanticIdentity(
            broker_order_id="11111111-1111-4111-8111-111111111111",
            client_order_id="sta-v1-known-terminal",
            symbol="AAPL",
            quantity=Decimal("1"),
            filled_quantity=Decimal("0"),
            side=PaperOrderSide.BUY,
            order_type="limit",
            time_in_force="day",
            status="canceled",
            limit_price=Decimal("100"),
            stop_price=None,
        )

        report, _ = self._run(
            {
                "/v2/account": (200, account_payload()),
                "/v2/positions": (200, []),
                "/v2/orders": (200, []),
                "/v2/orders?status=open": (200, []),
                "/v2/orders?status=all": (200, [adversarial_order]),
            },
            known_terminal_recent_orders=(known,),
        )

        self.assertIs(report.status, PaperBootstrapStatus.MISMATCH)
        self.assertFalse(report.clean)
        self.assertEqual(
            report.discrepancy_codes,
            ("PRE_ENTRY_RECENT_ORDER_IDENTITY_MISMATCH",),
        )

    def test_ps_020_unknown_or_nonterminal_recent_order_still_blocks(self) -> None:
        working_order = {
            "id": "11111111-1111-4111-8111-111111111111",
            "client_order_id": "sta-v1-known-but-working",
            "symbol": "AAPL",
            "qty": "1",
            "filled_qty": "0",
            "side": "buy",
            "type": "limit",
            "time_in_force": "day",
            "status": "new",
            "limit_price": "100",
            "stop_price": None,
            "submitted_at": "2026-09-01T16:00:00Z",
            "filled_at": None,
            "canceled_at": None,
        }
        report, _ = self._run(
            {
                "/v2/account": (200, account_payload()),
                "/v2/positions": (200, []),
                "/v2/orders": (200, []),
                "/v2/orders?status=open": (200, []),
                "/v2/orders?status=all": (200, [working_order]),
            }
        )

        self.assertIs(report.status, PaperBootstrapStatus.MISMATCH)
        self.assertIn("PRE_ENTRY_RECENT_ORDER_PRESENT", report.discrepancy_codes)

    def test_inactive_or_non_usd_account_is_mismatch(self) -> None:
        for override in ({"status": "ACCOUNT_UPDATED"}, {"currency": "CAD"}):
            with self.subTest(override=override):
                report, _ = self._run(
                    {
                        "/v2/account": (200, account_payload(**override)),
                        "/v2/positions": (200, []),
                        "/v2/orders": (200, []),
                    }
                )
                self.assertIs(report.status, PaperBootstrapStatus.MISMATCH)
                self.assertEqual(
                    report.discrepancy_codes,
                    ("BROKER_ACCOUNT_POLICY_INELIGIBLE",),
                )

    def test_naive_timestamp_is_rejected_before_reads(self) -> None:
        client = AlpacaPaperClient(
            "unused",
            "unused",
            transport=httpx.MockTransport(
                lambda request: (_ for _ in ()).throw(AssertionError("unexpected read"))
            ),
        )
        try:
            with self.assertRaisesRegex(ValueError, "timezone-aware"):
                PaperBootstrapWorkflow(client).inspect(
                    observed_at=datetime(2026, 9, 2, 17, 0)
                )
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
