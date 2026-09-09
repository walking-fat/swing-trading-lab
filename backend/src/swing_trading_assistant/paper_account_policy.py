"""Pure, fail-closed eligibility policy for Alpaca Paper account capacity."""

from __future__ import annotations

from decimal import Decimal

from swing_trading_assistant.brokers import AlpacaPaperAccount


def paper_account_policy_reason_codes(
    account: AlpacaPaperAccount | None,
    *,
    required_notional: Decimal | None = None,
) -> tuple[str, ...]:
    """Return every deterministic reason that an account cannot fund Paper risk."""
    if account is None:
        return ("ACCOUNT_MISSING",)

    reasons: list[str] = []
    if account.status != "ACTIVE":
        reasons.append("ACCOUNT_NOT_ACTIVE")
    if account.currency != "USD":
        reasons.append("ACCOUNT_CURRENCY_NOT_USD")
    if account.trading_blocked:
        reasons.append("ACCOUNT_TRADING_BLOCKED")
    if account.account_blocked:
        reasons.append("ACCOUNT_BLOCKED")
    if account.trade_suspended_by_user:
        reasons.append("ACCOUNT_TRADE_SUSPENDED_BY_USER")

    if not account.equity.is_finite():
        reasons.append("ACCOUNT_EQUITY_NOT_FINITE")
    elif account.equity <= 0:
        reasons.append("ACCOUNT_EQUITY_NOT_POSITIVE")

    cash_valid = account.cash.is_finite() and account.cash >= 0
    if not account.cash.is_finite():
        reasons.append("ACCOUNT_CASH_NOT_FINITE")
    elif account.cash < 0:
        reasons.append("ACCOUNT_CASH_NEGATIVE")

    buying_power_valid = (
        account.non_marginable_buying_power.is_finite()
        and account.non_marginable_buying_power >= 0
    )
    if not account.non_marginable_buying_power.is_finite():
        reasons.append("ACCOUNT_NON_MARGINABLE_BUYING_POWER_NOT_FINITE")
    elif account.non_marginable_buying_power < 0:
        reasons.append("ACCOUNT_NON_MARGINABLE_BUYING_POWER_NEGATIVE")

    if required_notional is None:
        return tuple(reasons)
    if not required_notional.is_finite():
        reasons.append("PLAN_NOTIONAL_NOT_FINITE")
        return tuple(reasons)
    if required_notional <= 0:
        reasons.append("PLAN_NOTIONAL_NOT_POSITIVE")
        return tuple(reasons)
    if cash_valid and account.cash < required_notional:
        reasons.append("INSUFFICIENT_CASH")
    if (
        buying_power_valid
        and account.non_marginable_buying_power < required_notional
    ):
        reasons.append("INSUFFICIENT_NON_MARGINABLE_BUYING_POWER")
    return tuple(reasons)
