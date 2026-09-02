from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from scripts import provider_smoke
from swing_trading_assistant.brokers import AlpacaPaperAccount


class _Closable:
    def close(self) -> None:
        pass


class _Massive(_Closable):
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def daily_bars(self, _symbol: str, _start: date, _end: date) -> list[object]:
        return [object()]


class _Alpaca(_Closable):
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def account(self) -> AlpacaPaperAccount:
        return AlpacaPaperAccount(
            status="ACTIVE",
            currency="USD",
            trading_blocked=False,
            account_blocked=False,
            trade_suspended_by_user=False,
            cash=Decimal("100000"),
            equity=Decimal("100000"),
            non_marginable_buying_power=Decimal("100000"),
        )

    def clock(self) -> dict[str, Any]:
        return {"is_open": False}

    def calendar(self, _start: date, _end: date) -> list[dict[str, Any]]:
        return [{"date": "2026-09-02"}]


class _MarketData(_Closable):
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def activation_snapshot(self, symbol: str) -> SimpleNamespace:
        return SimpleNamespace(feed="iex", symbol=symbol)


class _MarketDataWithNonActionableQuote(_MarketData):
    def activation_snapshot(self, symbol: str) -> SimpleNamespace:
        raise ValueError(f"{symbol} has no positive ask")


def test_ps_035_provider_smoke_accepts_typed_sanitized_account(
    monkeypatch: Any,
    capsys: Any,
) -> None:
    settings = SimpleNamespace(
        provider_connectivity_enabled=True,
        massive_api_key="configured-not-reported",
        massive_base_url="https://example.invalid",
        alpaca_paper_api_key="configured-not-reported",
        alpaca_paper_api_secret="configured-not-reported",
        alpaca_trading_base_url="https://paper-api.alpaca.markets",
        alpaca_market_data_base_url="https://example.invalid",
        alpaca_market_data_feed="iex",
        openai_research_enabled=False,
    )
    monkeypatch.setattr(provider_smoke.Settings, "from_env", lambda: settings)
    monkeypatch.setattr(provider_smoke, "MassiveClient", _Massive)
    monkeypatch.setattr(provider_smoke, "AlpacaPaperClient", _Alpaca)
    monkeypatch.setattr(provider_smoke, "AlpacaMarketDataClient", _MarketData)

    provider_smoke.main()

    report = json.loads(capsys.readouterr().out)
    assert report["alpaca"]["account_status"] == "ACTIVE"
    assert report["alpaca"]["trading_blocked"] is False
    assert report["order_submission_attempted"] is False
    assert "configured-not-reported" not in json.dumps(report)


def test_ps_036_provider_smoke_reports_non_actionable_quote_without_weakening_gate(
    monkeypatch: Any,
    capsys: Any,
) -> None:
    settings = SimpleNamespace(
        provider_connectivity_enabled=True,
        massive_api_key="configured-not-reported",
        massive_base_url="https://example.invalid",
        alpaca_paper_api_key="configured-not-reported",
        alpaca_paper_api_secret="configured-not-reported",
        alpaca_trading_base_url="https://paper-api.alpaca.markets",
        alpaca_market_data_base_url="https://example.invalid",
        alpaca_market_data_feed="iex",
        openai_research_enabled=False,
    )
    monkeypatch.setattr(provider_smoke.Settings, "from_env", lambda: settings)
    monkeypatch.setattr(provider_smoke, "MassiveClient", _Massive)
    monkeypatch.setattr(provider_smoke, "AlpacaPaperClient", _Alpaca)
    monkeypatch.setattr(
        provider_smoke,
        "AlpacaMarketDataClient",
        _MarketDataWithNonActionableQuote,
    )

    provider_smoke.main()

    report = json.loads(capsys.readouterr().out)
    assert report["alpaca_market_data"] == {
        "activation_ready": False,
        "feed": "iex",
        "status": "reachable_not_activation_ready",
        "symbol": "SPY",
    }
    assert report["order_submission_attempted"] is False
    assert "positive ask" not in json.dumps(report)
