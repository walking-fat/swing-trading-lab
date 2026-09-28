"""Fault injection: operational diagnostics never grant or change authority."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from functools import partial

import httpx
import pytest
from test_paper_exit_observation import NOW, Broker, Events, Market, _plan, _source

from swing_trading_assistant import execution_diagnostics as d
from swing_trading_assistant.brokers import AlpacaPaperClient, AlpacaPaperError
from swing_trading_assistant.execution import new_paper_exit
from swing_trading_assistant.providers.alpaca_market_data import (
    AlpacaMarketDataClient,
    AlpacaMarketDataError,
)


def diagnostics(lines: list[str]) -> list[dict]:
    return [
        v for line in lines if (v := json.loads(line)).get("event_type") == "execution_diagnostic"
    ]


@pytest.mark.parametrize(
    "error,reason",
    [
        (httpx.ConnectTimeout, "CONNECT_TIMEOUT"),
        (httpx.ReadTimeout, "READ_TIMEOUT"),
        (httpx.WriteTimeout, "WRITE_TIMEOUT"),
        (httpx.PoolTimeout, "POOL_TIMEOUT"),
        (httpx.ConnectError, "TRANSPORT_ERROR"),
    ],
)
def test_broker_transport_failure_is_classified_per_bounded_read_attempt(error, reason) -> None:
    """Read-only GETs get two bounded retries (T2 decision D); each attempt is classified."""
    calls = []

    def fail(request):
        calls.append(request.method)
        raise error("secret=https://provider?apikey=hidden")

    client = AlpacaPaperClient("private-key", "private-secret", transport=httpx.MockTransport(fail))
    lines: list[str] = []
    with d.cycle(lines.append), d.collection("WFC"):
        d.stage("positions")
        with pytest.raises(AlpacaPaperError):
            client.list_positions()
        assert len(lines) == 1  # start only; diagnostics buffered until decisions finish
    assert calls == ["GET", "GET", "GET"]
    assert sum(e["reason"] == reason for e in diagnostics(lines)) == 3
    event = next(e for e in diagnostics(lines) if e["reason"] == reason)
    assert event["symbol"] == "WFC" and event["stage"] == "positions"
    assert event["provider"] == "alpaca_paper"
    assert not any(secret in "".join(lines) for secret in ("apikey", "hidden", "private", "https:"))
    client.close()


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_http_failure_has_status_without_body_or_headers(status) -> None:
    client = AlpacaPaperClient(
        "key",
        "secret",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                status, text="private-account-body", headers={"X-secret": "credential"}
            )
        ),
    )
    lines: list[str] = []
    with d.cycle(lines.append), d.collection("XOM"):
        d.stage("clock")
        with pytest.raises(AlpacaPaperError):
            client.clock()
    events = diagnostics(lines)
    assert any(e["reason"] == "HTTP_ERROR" and e["http_status"] == status for e in events)
    assert "private-account-body" not in "".join(lines) and "credential" not in "".join(lines)
    client.close()


def test_success_http_with_invalid_fill_is_parser_failure() -> None:
    client = AlpacaPaperClient(
        "key",
        "secret",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=[{"type": "secret-malformed-fill"}])
        ),
    )
    lines: list[str] = []
    with d.cycle(lines.append), d.collection("WFC"):
        d.stage("fills")
        with pytest.raises(AlpacaPaperError):
            client.list_fill_activities()
    assert any(
        e["reason"] == "INVALID_RESPONSE" and e["stage"] == "fills" for e in diagnostics(lines)
    )
    assert "secret-malformed-fill" not in "".join(lines)
    client.close()


def test_market_http_timeout_and_invalid_snapshot_are_separate() -> None:
    def timeout(_):
        raise httpx.ReadTimeout("secret")

    for transport, expected, error in [
        (httpx.MockTransport(timeout), "READ_TIMEOUT", AlpacaMarketDataError),
        (
            httpx.MockTransport(lambda _: httpx.Response(200, json={})),
            "INVALID_RESPONSE",
            ValueError,
        ),
    ]:
        client = AlpacaMarketDataClient("key", "secret", transport=transport)
        lines: list[str] = []
        with d.cycle(lines.append), d.collection("MSFT"):
            d.stage("market_snapshot")
            with pytest.raises(error):
                client.activation_snapshot("MSFT")
        assert any(e["reason"] == expected for e in diagnostics(lines))
        client.close()


def test_collector_stale_quote_still_returns_none_and_records_age() -> None:
    plan = _plan()
    market = Market()
    market.snapshot = replace(market.snapshot, quote_at=NOW - timedelta(seconds=8))
    lines: list[str] = []
    with d.cycle(lines.append):
        result = _source(Broker(plan), market, Events()).facts_for_exit(
            plan=plan, exit=new_paper_exit(plan), now=NOW
        )
    assert result is None
    event = next(e for e in diagnostics(lines) if e["reason"] == "QUOTE_STALE")
    assert event["quote_age_ms"] == 8000 and event["limit_ms"] == 5000
    assert any(e["reason"] == "MARKET_INVALID" for e in diagnostics(lines))


def test_logging_failure_cannot_change_collector_result_or_provider_calls() -> None:
    def broken_sink(_):
        raise OSError("disk/pipe failure")

    plan = _plan()
    baseline_broker, observed_broker = Broker(plan), Broker(plan)
    baseline = _source(baseline_broker, Market(), Events()).facts_for_exit(
        plan=plan, exit=new_paper_exit(plan), now=NOW
    )
    with d.cycle(broken_sink):
        observed = _source(observed_broker, Market(), Events()).facts_for_exit(
            plan=plan, exit=new_paper_exit(plan), now=NOW
        )
    assert baseline == observed
    assert baseline_broker.fill_calls == observed_broker.fill_calls
    assert baseline_broker.position_calls == observed_broker.position_calls


def test_cap_preserves_terminal_duration_and_reports_dropped_records() -> None:
    lines: list[str] = []
    with d.cycle(lines.append), d.collection("XOM"):
        for _ in range(300):
            d.event("HTTP_ERROR", http_status=500)
    events = diagnostics(lines)
    assert len(events) == 257
    assert events[-1]["reason"] == "CYCLE_COMPLETE"
    assert events[-1]["dropped_records"] == 44
    assert events[-1]["elapsed_ms"] >= 0
    assert len({event["cycle_id"] for event in events}) == 1


def test_context_isolation_and_field_allowlist(monkeypatch) -> None:
    monkeypatch.setenv("EXECUTION_DIAGNOSTICS_REVISION", "secret-deployment-value")
    lines: list[str] = []
    with d.cycle(lines.append), d.collection("https://secret"):
        d.stage("secret-stage")
        d.event(
            "HTTP_ERROR",
            http_status=500,
            secret="not-permitted",
            trade_age_ms=float("nan"),
            quote_age_ms=float("inf"),
        )
    d.event("HTTP_ERROR", http_status=401)  # no active cycle, no output
    event = diagnostics(lines)[0]
    assert event["revision"] == "unknown" and event["symbol"] == "UNKNOWN"
    assert "secret" not in "".join(lines)
    assert "trade_age_ms" not in event and "quote_age_ms" not in event
    assert len(diagnostics(lines)) == 2


@pytest.mark.parametrize("payload", ["not-json", "[]"])
@pytest.mark.parametrize("provider", ["market", "history"])
def test_malformed_http200_provider_body_has_parser_diagnostic(payload, provider) -> None:
    from swing_trading_assistant.providers.massive import MassiveClient, MassiveError

    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=payload))
    lines: list[str] = []
    if provider == "market":
        client = AlpacaMarketDataClient("key", "secret", transport=transport)
        call = partial(client.activation_snapshot, "MSFT")
        error = AlpacaMarketDataError
    else:
        client = MassiveClient("secret", transport=transport)
        call = partial(client.daily_bars_response, "MSFT", NOW.date(), NOW.date())
        error = MassiveError
    with d.cycle(lines.append), d.collection("MSFT"):
        d.stage("market_snapshot" if provider == "market" else "history")
        with pytest.raises(error):
            call()
    assert any(e["reason"] == "INVALID_RESPONSE" for e in diagnostics(lines))
    client.close()


def test_slow_request_records_elapsed_and_cycle_duration(monkeypatch) -> None:
    tick = [10.0]
    monkeypatch.setattr(d.time, "monotonic", lambda: tick[0])
    lines: list[str] = []
    with d.cycle(lines.append), d.collection("WFC"):
        d.stage("positions")
        with d.request("alpaca_paper"):
            tick[0] += 2.5
    events = diagnostics(lines)
    slow = next(e for e in events if e["reason"] == "SLOW_OPERATION")
    assert slow["elapsed_ms"] == 2500
    assert events[-1]["reason"] == "CYCLE_COMPLETE"
    assert events[-1]["elapsed_ms"] == 2500
