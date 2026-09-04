from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from swing_trading_assistant.brokers import AlpacaPaperAccount
from swing_trading_assistant.paper_account_policy import (
    paper_account_policy_reason_codes,
)


def _account(**changes: object) -> AlpacaPaperAccount:
    account = AlpacaPaperAccount(
        status="ACTIVE",
        currency="USD",
        trading_blocked=False,
        account_blocked=False,
        trade_suspended_by_user=False,
        cash=Decimal("20000"),
        equity=Decimal("20000"),
        non_marginable_buying_power=Decimal("20000"),
    )
    return replace(account, **changes)


def test_complete_account_with_sufficient_capacity_is_eligible() -> None:
    assert paper_account_policy_reason_codes(_account()) == ()
    assert paper_account_policy_reason_codes(
        _account(), required_notional=Decimal("1000")
    ) == ()


@pytest.mark.parametrize(
    ("changes", "expected"),
    (
        ({"status": "ACCOUNT_UPDATED"}, "ACCOUNT_NOT_ACTIVE"),
        ({"currency": "CAD"}, "ACCOUNT_CURRENCY_NOT_USD"),
        ({"trading_blocked": True}, "ACCOUNT_TRADING_BLOCKED"),
        ({"account_blocked": True}, "ACCOUNT_BLOCKED"),
        (
            {"trade_suspended_by_user": True},
            "ACCOUNT_TRADE_SUSPENDED_BY_USER",
        ),
        ({"equity": Decimal("NaN")}, "ACCOUNT_EQUITY_NOT_FINITE"),
        ({"equity": Decimal("Infinity")}, "ACCOUNT_EQUITY_NOT_FINITE"),
        ({"equity": Decimal("0")}, "ACCOUNT_EQUITY_NOT_POSITIVE"),
        ({"equity": Decimal("-1")}, "ACCOUNT_EQUITY_NOT_POSITIVE"),
        ({"cash": Decimal("NaN")}, "ACCOUNT_CASH_NOT_FINITE"),
        ({"cash": Decimal("Infinity")}, "ACCOUNT_CASH_NOT_FINITE"),
        ({"cash": Decimal("-1")}, "ACCOUNT_CASH_NEGATIVE"),
        (
            {"non_marginable_buying_power": Decimal("NaN")},
            "ACCOUNT_NON_MARGINABLE_BUYING_POWER_NOT_FINITE",
        ),
        (
            {"non_marginable_buying_power": Decimal("Infinity")},
            "ACCOUNT_NON_MARGINABLE_BUYING_POWER_NOT_FINITE",
        ),
        (
            {"non_marginable_buying_power": Decimal("-1")},
            "ACCOUNT_NON_MARGINABLE_BUYING_POWER_NEGATIVE",
        ),
    ),
)
def test_account_policy_fails_closed_with_specific_reason(
    changes: dict[str, object], expected: str
) -> None:
    assert paper_account_policy_reason_codes(_account(**changes)) == (expected,)


def test_missing_account_fails_closed() -> None:
    assert paper_account_policy_reason_codes(None) == ("ACCOUNT_MISSING",)


@pytest.mark.parametrize(
    ("required_notional", "expected"),
    (
        (Decimal("NaN"), "PLAN_NOTIONAL_NOT_FINITE"),
        (Decimal("Infinity"), "PLAN_NOTIONAL_NOT_FINITE"),
        (Decimal("0"), "PLAN_NOTIONAL_NOT_POSITIVE"),
        (Decimal("-1"), "PLAN_NOTIONAL_NOT_POSITIVE"),
    ),
)
def test_plan_notional_must_be_finite_and_positive(
    required_notional: Decimal, expected: str
) -> None:
    assert paper_account_policy_reason_codes(
        _account(), required_notional=required_notional
    ) == (expected,)


@pytest.mark.parametrize(
    ("changes", "expected"),
    (
        ({"cash": Decimal("99")}, "INSUFFICIENT_CASH"),
        (
            {"non_marginable_buying_power": Decimal("99")},
            "INSUFFICIENT_NON_MARGINABLE_BUYING_POWER",
        ),
    ),
)
def test_plan_capacity_checks_cash_and_non_marginable_buying_power(
    changes: dict[str, object], expected: str
) -> None:
    assert paper_account_policy_reason_codes(
        _account(**changes), required_notional=Decimal("100")
    ) == (expected,)


def test_capacity_equal_to_required_notional_is_sufficient() -> None:
    assert paper_account_policy_reason_codes(
        _account(
            cash=Decimal("100"),
            non_marginable_buying_power=Decimal("100"),
        ),
        required_notional=Decimal("100"),
    ) == ()


def test_reason_codes_are_complete_and_deterministically_ordered() -> None:
    assert paper_account_policy_reason_codes(
        _account(
            status="ACCOUNT_UPDATED",
            trading_blocked=True,
            cash=Decimal("50"),
            non_marginable_buying_power=Decimal("25"),
        ),
        required_notional=Decimal("100"),
    ) == (
        "ACCOUNT_NOT_ACTIVE",
        "ACCOUNT_TRADING_BLOCKED",
        "INSUFFICIENT_CASH",
        "INSUFFICIENT_NON_MARGINABLE_BUYING_POWER",
    )
