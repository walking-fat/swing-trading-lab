"""Read-only connectivity test. This script never submits an order."""

from __future__ import annotations

import json
from datetime import date, timedelta

from swing_trading_assistant.brokers.alpaca import AlpacaPaperClient
from swing_trading_assistant.config import Settings
from swing_trading_assistant.providers.massive import MassiveClient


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
    try:
        bars = massive.daily_bars("SPY", start, end)
        account = alpaca.account()
        clock = alpaca.clock()
    finally:
        massive.close()
        alpaca.close()

    print(
        json.dumps(
            {
                "massive": {"status": "ok", "spy_bar_count": len(bars)},
                "alpaca": {
                    "status": "ok",
                    "account_status": account.get("status"),
                    "trading_blocked": account.get("trading_blocked"),
                    "market_is_open": clock.get("is_open"),
                },
            },
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
