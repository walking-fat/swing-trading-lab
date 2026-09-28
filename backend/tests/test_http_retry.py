"""Bounded, jittered retry applies to read-only Alpaca GETs only."""

import httpx
import pytest

from swing_trading_assistant import http_retry
from swing_trading_assistant.brokers.alpaca import AlpacaPaperClient, AlpacaPaperError


def _responses(*items):
    calls = []
    queue = list(items)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return httpx.Response(item, json={"is_open": True, "timestamp": "2026-09-29T14:00:00Z"})

    return handler, calls


def _client(handler, *, submission: bool = False) -> AlpacaPaperClient:
    return AlpacaPaperClient(
        "key", "secret", order_submission_enabled=submission,
        transport=httpx.MockTransport(handler),
    )


def test_get_retries_transient_failures_then_succeeds() -> None:
    handler, calls = _responses(503, httpx.ConnectError("down"), 200)
    assert _client(handler).clock()["is_open"] is True
    assert calls == ["GET", "GET", "GET"]


def test_get_retry_is_bounded_to_two_retries() -> None:
    handler, calls = _responses(503, 503, 503, 200)
    with pytest.raises(AlpacaPaperError):
        _client(handler).clock()
    assert calls == ["GET", "GET", "GET"]


def test_auth_and_client_errors_are_never_retried() -> None:
    handler, calls = _responses(401, 200)
    with pytest.raises(AlpacaPaperError):
        _client(handler).clock()
    assert calls == ["GET"]


def test_retry_stops_when_the_read_budget_is_spent(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter((0.0, 7.9, 100.0))
    monkeypatch.setattr(http_retry, "_monotonic", lambda: next(ticks))
    handler, calls = _responses(503, 200)
    with pytest.raises(AlpacaPaperError):
        _client(handler).clock()
    assert calls == ["GET"]


def test_order_submission_and_cancel_are_never_retried() -> None:
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        return httpx.Response(503)

    client = _client(handler, submission=True)
    with pytest.raises(AlpacaPaperError):
        client.cancel_order("00000000-0000-4000-8000-000000000001")
    assert sent == ["DELETE"]
    assert http_retry.read_with_retry("POST", lambda: httpx.Response(503)).status_code == 503


def test_jitter_stays_within_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    for value in (0.0, 0.999):
        monkeypatch.setattr(http_retry, "_random", lambda value=value: value)
        assert 0.125 <= http_retry._delay(0) <= 0.375
        assert 0.25 <= http_retry._delay(1) <= 0.75
