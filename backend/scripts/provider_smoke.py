"""Read-only connectivity test. This script never submits an order."""

from __future__ import annotations

import json
from contextlib import suppress
from datetime import date, timedelta

from swing_trading_assistant.brokers.alpaca import AlpacaPaperClient
from swing_trading_assistant.config import Settings
from swing_trading_assistant.providers import AlpacaMarketDataClient, MassiveClient


def main() -> None:
    settings = Settings.from_env()
    if not settings.provider_connectivity_enabled:
        raise SystemExit("Set PROVIDER_CONNECTIVITY_ENABLED=true after credentials are configured.")

    assert settings.massive_api_key
    assert settings.alpaca_paper_api_key
    assert settings.alpaca_paper_api_secret

    end = date.today()
    start = end - timedelta(days=10)
    massive = MassiveClient(settings.massive_api_key, settings.massive_base_url)
    alpaca = AlpacaPaperClient(
        settings.alpaca_paper_api_key,
        settings.alpaca_paper_api_secret,
        settings.alpaca_trading_base_url,
    )
    market_data = AlpacaMarketDataClient(
        settings.alpaca_paper_api_key,
        settings.alpaca_paper_api_secret,
        settings.alpaca_market_data_base_url,
        feed=settings.alpaca_market_data_feed,
    )
    activation_snapshot = None
    try:
        bars = massive.daily_bars("SPY", start, end)
        account = alpaca.account()
        clock = alpaca.clock()
        calendar = alpaca.calendar(start, end)
        with suppress(ValueError):
            activation_snapshot = market_data.activation_snapshot("SPY")
    finally:
        massive.close()
        alpaca.close()
        market_data.close()

    if not bars:
        raise SystemExit("Massive returned no SPY bars for the smoke window.")
    if not calendar:
        raise SystemExit("Alpaca returned no market-calendar sessions for the smoke window.")
    if not account.status:
        raise SystemExit("Alpaca account status was missing or invalid.")
    if not isinstance(clock.get("is_open"), bool):
        raise SystemExit("Alpaca market clock was missing or invalid.")

    print(
        json.dumps(
            {
                "massive": {
                    "status": "ok",
                    "spy_bar_count": len(bars),
                },
                "alpaca": {
                    "status": "ok",
                    "account_status": account.status,
                    "trading_blocked": account.trading_blocked,
                    "market_is_open": clock.get("is_open"),
                    "calendar_session_count": len(calendar),
                },
                "alpaca_market_data": {
                    "status": (
                        "ok"
                        if activation_snapshot is not None
                        else "reachable_not_activation_ready"
                    ),
                    "activation_ready": activation_snapshot is not None,
                    "feed": (
                        activation_snapshot.feed
                        if activation_snapshot is not None
                        else settings.alpaca_market_data_feed
                    ),
                    "symbol": (
                        activation_snapshot.symbol
                        if activation_snapshot is not None
                        else "SPY"
                    ),
                },
                "openai": {
                    "status": (
                        "configured_not_called"
                        if settings.openai_research_enabled
                        else "disabled"
                    )
                },
                "order_submission_attempted": False,
            },
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
