from datetime import UTC, datetime, timedelta

import httpx
import pytest

from swing_trading_assistant.event_sources import MAX_BODY_BYTES, EventSourceClient

NOW = datetime(2026, 9, 21, 20, tzinfo=UTC)


def _feed(host: str = "www.bls.gov", *, published: str = "2026-09-15T12:30:00Z") -> str:
    return (
        f'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>CPI release</title>'
        f'<link href="https://{host}/release"/><published>{published}</published>'
        "<summary>Official &lt;b&gt;release&lt;/b&gt;.</summary></entry></feed>"
    )


def _news(**changes):
    item = dict(
        title="Company update",
        description="Reported company update",
        tickers=["XOM"],
        article_url="https://publisher.example/story",
        published_utc="2026-09-21T15:00:00Z",
        insights=[{"sentiment": "positive"}],
    )
    item.update(changes)
    return item


def _client(handler, key="secret"):
    return EventSourceClient(key, transport=httpx.MockTransport(handler), clock=lambda: NOW)


def test_official_atom_and_news_are_bounded_sourced_and_not_sentiment():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.host == "api.massive.com":
            assert request.headers["authorization"] == "Bearer secret"
            assert request.url.params["ticker"] == "XOM"
            assert request.url.params["limit"] == "10"
            return httpx.Response(200, json={"results": [_news()]})
        assert "authorization" not in request.headers
        return httpx.Response(200, text=_feed(request.url.host))

    result = _client(handler).collect(symbols=("XOM",))
    assert result["provider_requests"] == len(requests) == 4
    assert len(result["events"]) == 3  # BLS URL deduplicated across feeds.
    assert all(len(event["source_id"]) == 64 for event in result["events"])
    assert "sentiment" not in str(result)
    assert "secret" not in str(result)
    assert result["events"][-1]["kind"] == "REPORTED_NEWS"
    assert result["events"][0]["first_observed_at"] == NOW.isoformat()


def test_403_halts_remaining_tickers_and_sticky_disable_makes_no_news_calls():
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(403)

    result = _client(handler).collect(symbols=("XOM", "MSFT", "WFC"))
    assert calls.count("api.massive.com") == 1
    massive = [row for row in result["coverage"] if row["provider"] == "MASSIVE"]
    assert [row["request_count"] for row in massive] == [1, 0, 0]
    assert all(row["status"] == "UNAUTHORIZED" for row in massive)
    calls.clear()
    _client(handler).collect(symbols=("XOM",), massive_disabled=True)
    assert "api.massive.com" not in calls


@pytest.mark.parametrize(
    "body",
    [
        '<!DOCTYPE rss [<!ENTITY x "danger">]><rss><channel/></rss>',
        "<html>not a feed</html>",
        "broken xml",
        "x" * (MAX_BODY_BYTES + 1),
    ],
)
def test_invalid_or_unbounded_xml_is_unavailable(body):
    result = _client(lambda request: httpx.Response(200, text=body), key=None).collect(symbols=())
    assert not result["events"]
    assert all(row["status"] == "UNAVAILABLE" for row in result["coverage"])


def test_redirects_not_followed_and_transport_errors_have_fixed_reason():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.example/"})

    result = _client(handler).collect(symbols=())
    assert len(calls) == 3
    assert all(row["status"] == "UNAVAILABLE" for row in result["coverage"])

    def fail(request):
        raise httpx.ReadTimeout("sensitive response text")

    result = _client(fail).collect(symbols=())
    assert "sensitive" not in str(result)
    assert all(row["reason"] == "SOURCE_RESPONSE_UNAVAILABLE" for row in result["coverage"])


def test_news_filters_future_old_unrelated_unsafe_and_truncates_text():
    def handler(request):
        if request.url.host != "api.massive.com":
            return httpx.Response(200, text="<rss><channel/></rss>")
        return httpx.Response(
            200,
            json={
                "results": [
                    _news(published_utc=(NOW + timedelta(seconds=1)).isoformat()),
                    _news(published_utc=(NOW - timedelta(days=15)).isoformat()),
                    _news(tickers=["OTHER"]),
                    _news(article_url="http://unsafe.example/x"),
                    _news(article_url="https://127.0.0.1/x"),
                    _news(title="T" * 500, description="S" * 900),
                ],
                "next_url": "https://api.massive.com/never-fetch",
            },
        )

    result = _client(handler).collect(symbols=("XOM",))
    assert len(result["events"]) == 1
    assert len(result["events"][0]["title"]) == 240
    assert len(result["events"][0]["summary"]) == 400
    assert result["coverage"][-1]["status"] == "PARTIAL"
    assert result["provider_requests"] == 4


def test_official_monthly_release_45_day_window_and_stale_coverage():
    result = _client(
        lambda request: httpx.Response(
            200, text=_feed(request.url.host, published=(NOW - timedelta(days=40)).isoformat())
        )
    ).collect(symbols=())
    assert result["events"]
    result = _client(
        lambda request: httpx.Response(
            200, text=_feed(request.url.host, published=(NOW - timedelta(days=46)).isoformat())
        )
    ).collect(symbols=())
    assert not result["events"]
    assert all(row["status"] == "STALE" for row in result["coverage"])


def test_symbol_event_caps_and_deterministic_url_update_dedup():
    def handler(request):
        if request.url.host != "api.massive.com":
            return httpx.Response(200, text="<rss><channel/></rss>")
        symbol = request.url.params["ticker"]
        return httpx.Response(
            200,
            json={
                "results": [
                    _news(
                        tickers=[symbol],
                        article_url=f"https://publisher.example/{symbol}",
                        title="old",
                    ),
                    _news(
                        tickers=[symbol],
                        article_url=f"https://publisher.example/{symbol}",
                        title="new",
                        published_utc="2026-09-21T16:00:00Z",
                    ),
                ]
            },
        )

    symbols = tuple(f"S{index}" for index in range(15))
    result = _client(handler).collect(symbols=symbols)
    assert result["provider_requests"] == 15
    assert len(result["events"]) == 12
    assert all(event["title"] == "new" for event in result["events"])
    assert result["coverage"][-1]["reason"] == "OUTPUT_CAP_REACHED"
    again = _client(handler).collect(symbols=symbols)
    assert result == again


def test_total_collection_budget_prevents_later_requests(monkeypatch):
    current = [0.0]
    monkeypatch.setattr("swing_trading_assistant.event_sources.time.monotonic", lambda: current[0])

    def handler(request):
        current[0] = 21.0
        return httpx.Response(200, text="<rss><channel/></rss>")

    result = _client(handler).collect(symbols=("XOM",))
    assert result["provider_requests"] == 1
    assert all(row["reason"] == "COLLECTION_BUDGET_EXHAUSTED" for row in result["coverage"][1:])


def test_macro_categories_survive_busy_news_and_tickers_get_round_robin():
    def handler(request):
        if request.url.host != "api.massive.com":
            return httpx.Response(
                200, text=_feed(request.url.host).replace("/release", request.url.path + "/release")
            )
        symbol = request.url.params["ticker"]
        return httpx.Response(
            200,
            json={
                "results": [
                    _news(
                        tickers=[symbol],
                        title=f"{symbol} {index}",
                        article_url=f"https://publisher.example/{symbol}/{index}",
                        published_utc=f"2026-09-21T{19 - index:02}:00:00Z",
                    )
                    for index in range(10)
                ]
            },
        )

    result = _client(handler).collect(symbols=("XOM", "MSFT", "WFC"))
    assert len(result["events"]) == 12
    assert {event.get("category") for event in result["events"][:3]} == {
        "MONETARY_POLICY",
        "CPI",
        "EMPLOYMENT",
    }
    assert [event["symbols"] for event in result["events"][3:6]] == [["XOM"], ["MSFT"], ["WFC"]]
    assert all(
        sum(event["symbols"] == [symbol] for event in result["events"]) == 3
        for symbol in ("XOM", "MSFT", "WFC")
    )
    assert result["coverage"][-1]["status"] == "PARTIAL"
    assert result["coverage"][-1]["reason"] == "OUTPUT_CAP_REACHED"


def test_article_identity_is_stable_when_watched_subset_changes():
    def handler(request):
        if request.url.host != "api.massive.com":
            return httpx.Response(200, text="<rss><channel/></rss>")
        return httpx.Response(200, json={"results": [_news(tickers=["XOM", "MSFT", "XOM"])]})

    first = _client(handler).collect(symbols=("XOM",))["events"][0]
    second = _client(handler).collect(symbols=("MSFT",))["events"][0]
    assert first["symbols"] == second["symbols"] == ["MSFT", "XOM"]
    assert first["source_id"] == second["source_id"]


@pytest.mark.parametrize("tickers", [["XOM"] * 101, ["XOM", None], "XOM", ["XOM", "bad?"]])
def test_invalid_or_oversized_article_tickers_rejected_without_truncated_identity(tickers):
    def handler(request):
        if request.url.host != "api.massive.com":
            return httpx.Response(200, text="<rss><channel/></rss>")
        return httpx.Response(200, json={"results": [_news(tickers=tickers)]})

    result = _client(handler).collect(symbols=("XOM",))
    assert result["events"] == []
    assert result["coverage"][-1]["status"] == "PARTIAL"
