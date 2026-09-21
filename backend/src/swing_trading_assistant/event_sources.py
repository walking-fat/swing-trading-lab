"""Bounded publication metadata collection; not a signal or article reader.

Official feed directories: https://www.federalreserve.gov/feeds/feeds.htm and
https://www.bls.gov/feed/. Missing coverage never means no market events.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

OFFICIAL_FEEDS = (
    ("FED", "MONETARY_POLICY", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
    ("BLS", "CPI", "https://www.bls.gov/feed/cpi.rss"),
    ("BLS", "EMPLOYMENT", "https://www.bls.gov/feed/empsit.rss"),
)
MAX_BODY_BYTES = 262144
MAX_SYMBOLS = 12
MAX_EVENTS = 12
COLLECTION_SECONDS = 20.0
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,14}\Z")


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    parser = _Text()
    parser.feed(value)
    return " ".join(" ".join(parser.parts).split())[:limit]


def _url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 33 for c in value):
        raise ValueError("INVALID_SOURCE_URL")
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or not host
        or "." not in host
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or host.endswith((".local", ".localhost", ".internal"))
    ):
        raise ValueError("INVALID_SOURCE_URL")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("INVALID_SOURCE_URL")
    return urlunsplit(("https", host, parsed.path or "/", parsed.query, ""))


def _date(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("INVALID_PUBLICATION_DATE")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        result = parsedate_to_datetime(value)
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("INVALID_PUBLICATION_DATE")
    return result.astimezone(UTC)


class EventSourceClient:
    def __init__(
        self,
        massive_api_key: str | None,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._key = massive_api_key
        self._transport = transport
        self._clock = clock

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Collection clock must be timezone-aware.")
        return now.astimezone(UTC)

    @staticmethod
    def _read(
        client: httpx.Client,
        url: str,
        *,
        deadline: float,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("COLLECTION_BUDGET_EXHAUSTED")
        with client.stream(
            "GET", url, params=params, headers=headers, timeout=min(2.0, remaining / 4)
        ) as response:
            response.raise_for_status()
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ValueError("UNSUPPORTED_CONTENT_ENCODING")
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=4096):
                if time.monotonic() > deadline:
                    raise ValueError("COLLECTION_BUDGET_EXHAUSTED")
                data.extend(chunk)
                if len(data) > MAX_BODY_BYTES:
                    raise ValueError("RESPONSE_TOO_LARGE")
            return bytes(data)

    def collect(
        self, *, symbols: tuple[str, ...], massive_disabled: bool = False
    ) -> dict[str, Any]:
        started = self._now()
        deadline = time.monotonic() + COLLECTION_SECONDS
        selected = tuple(dict.fromkeys(symbols))[:MAX_SYMBOLS]
        if any(not _SYMBOL.fullmatch(symbol) for symbol in selected):
            raise ValueError("Symbols must be normalized ticker identifiers.")
        events: list[dict[str, Any]] = []
        coverage: list[dict[str, Any]] = []
        requests = 0
        disabled = massive_disabled

        def record(provider: str, scope: str, status: str, reason: str, count: int) -> None:
            coverage.append(
                dict(
                    provider=provider,
                    scope=scope,
                    status=status,
                    reason=reason,
                    retrieved_at=self._now().isoformat(),
                    request_count=count,
                )
            )

        with httpx.Client(
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,
            headers={
                "Accept-Encoding": "identity",
                "User-Agent": "SwingTradingAssistant/1.0 publication-metadata",
            },
        ) as client:
            sources = [(*source, False) for source in OFFICIAL_FEEDS]
            sources.extend(
                ("MASSIVE", symbol, "https://api.massive.com/v2/reference/news", True)
                for symbol in selected
            )
            for provider, scope, url, news in sources:
                if news and (disabled or not self._key):
                    record(
                        provider,
                        scope,
                        "UNAUTHORIZED" if disabled else "UNAVAILABLE",
                        "DISABLED_AFTER_UNAUTHORIZED" if disabled else "CREDENTIALS_UNAVAILABLE",
                        0,
                    )
                    continue
                if time.monotonic() >= deadline:
                    record(provider, scope, "UNAVAILABLE", "COLLECTION_BUDGET_EXHAUSTED", 0)
                    continue
                requests += 1
                try:
                    data = self._read(
                        client,
                        url,
                        deadline=deadline,
                        params={
                            "ticker": scope,
                            "published_utc.gte": (started - timedelta(days=14)).isoformat(),
                            "sort": "published_utc",
                            "order": "desc",
                            "limit": "10",
                        }
                        if news
                        else None,
                        headers={"Authorization": f"Bearer {self._key}"} if news else None,
                    )
                    retrieved = self._now()
                    rows, partial = self._news(data) if news else self._rss(data)
                    accepted = 0
                    rejected = 0
                    stale = 0
                    for row in rows:
                        try:
                            published = _date(row.get("published_at"))
                            if published > retrieved:
                                rejected += 1
                                continue
                            if published < started - timedelta(days=14 if news else 45):
                                stale += 1
                                continue
                            tickers = row.get("symbols", [])
                            if news and (
                                not isinstance(tickers, list)
                                or len(tickers) > 100
                                or any(
                                    not isinstance(value, str) or not _SYMBOL.fullmatch(value)
                                    for value in tickers
                                )
                            ):
                                raise ValueError("INVALID_ARTICLE_TICKERS")
                            # Source identity follows the article, not today's watched subset.
                            related = sorted(set(tickers)) if news else []
                            if news and (scope not in related or not set(related) & set(selected)):
                                rejected += 1
                                continue
                            source_url = _url(row.get("source_url"))
                            if not news and urlsplit(source_url).hostname not in {
                                "www.federalreserve.gov" if provider == "FED" else "www.bls.gov",
                                "federalreserve.gov" if provider == "FED" else "bls.gov",
                            }:
                                raise ValueError("INVALID_SOURCE_URL")
                            title = _text(row.get("title"), 240)
                            if not title:
                                raise ValueError("TITLE_UNAVAILABLE")
                            event: dict[str, Any] = dict(
                                provider=provider,
                                source_url=source_url,
                                title=title,
                                summary=_text(row.get("summary"), 400),
                                published_at=published.isoformat(),
                                kind="REPORTED_NEWS" if news else "CONFIRMED_RELEASE",
                                symbols=related,
                            )
                            if not news:
                                event["category"] = scope
                            event["source_id"] = hashlib.sha256(
                                json.dumps(event, sort_keys=True, separators=(",", ":")).encode()
                            ).hexdigest()
                            event["first_observed_at"] = retrieved.isoformat()
                            event["retrieved_at"] = retrieved.isoformat()
                            events.append(event)
                            accepted += 1
                        except (ValueError, TypeError, OverflowError):
                            rejected += 1
                    if not accepted and stale and not rejected:
                        record(provider, scope, "STALE", "ONLY_STALE_PUBLICATIONS", 1)
                    elif partial or rejected:
                        record(provider, scope, "PARTIAL", "BOUNDED_OR_INVALID_ITEMS", 1)
                    elif not accepted:
                        record(provider, scope, "PARTIAL", "NO_RECENT_ITEMS_RETURNED", 1)
                    else:
                        record(provider, scope, "AVAILABLE", "PUBLICATIONS_RETRIEVED", 1)
                except httpx.HTTPStatusError as exc:
                    unauthorized = exc.response.status_code in (401, 403)
                    if news and unauthorized:
                        disabled = True
                    record(
                        provider,
                        scope,
                        "UNAUTHORIZED" if unauthorized else "UNAVAILABLE",
                        "HTTP_UNAUTHORIZED" if unauthorized else "HTTP_ERROR",
                        1,
                    )
                except (httpx.HTTPError, ValueError, TypeError, ET.ParseError, UnicodeError):
                    record(provider, scope, "UNAVAILABLE", "SOURCE_RESPONSE_UNAVAILABLE", 1)
        # One latest content version per URL in this snapshot; durable history belongs to the store.
        unique: dict[str, dict[str, Any]] = {}
        for event in sorted(events, key=lambda value: (value["published_at"], value["source_id"])):
            unique[event["source_url"]] = event
        ordered = sorted(unique.values(), key=lambda value: value["published_at"], reverse=True)
        retained: list[dict[str, Any]] = []
        retained_ids: set[str] = set()
        for provider, category, _ in OFFICIAL_FEEDS:
            latest = next(
                (
                    event
                    for event in ordered
                    if event["provider"] == provider and event.get("category") == category
                ),
                None,
            )
            if latest is not None:
                retained.append(latest)
                retained_ids.add(latest["source_id"])
        # Preserve category context first, then give each requested symbol one turn
        # before taking a second headline for any symbol. Multi-symbol stories count once.
        news_pools = {
            symbol: [
                event
                for event in ordered
                if event["kind"] == "REPORTED_NEWS" and symbol in event["symbols"]
            ]
            for symbol in selected
        }
        while len(retained) < MAX_EVENTS:
            before = len(retained)
            for symbol in selected:
                candidate = next(
                    (
                        event
                        for event in news_pools[symbol]
                        if event["source_id"] not in retained_ids
                    ),
                    None,
                )
                if candidate is not None:
                    retained.append(candidate)
                    retained_ids.add(candidate["source_id"])
                if len(retained) == MAX_EVENTS:
                    break
            if len(retained) == before:
                break
        if len(ordered) > len(retained) or len(tuple(dict.fromkeys(symbols))) > MAX_SYMBOLS:
            record("COLLECTOR", "SNAPSHOT", "PARTIAL", "OUTPUT_CAP_REACHED", 0)
        return dict(
            collected_at=self._now().isoformat(),
            events=retained,
            coverage=coverage,
            provider_requests=requests,
        )

    @staticmethod
    def _news(data: bytes) -> tuple[list[dict[str, Any]], bool]:
        value = json.loads(data)
        if not isinstance(value, dict) or not isinstance(value.get("results"), list):
            raise ValueError("INVALID_NEWS_RESPONSE")
        rows = []
        for row in value["results"][:10]:
            if not isinstance(row, dict):
                raise ValueError("INVALID_NEWS_ITEM")
            rows.append(
                dict(
                    title=row.get("title"),
                    summary=row.get("description"),
                    source_url=row.get("article_url"),
                    published_at=row.get("published_utc"),
                    symbols=row.get("tickers", []),
                )
            )
        return rows, bool(value.get("next_url")) or len(value["results"]) > 10

    @staticmethod
    def _rss(data: bytes) -> tuple[list[dict[str, Any]], bool]:
        content = data.decode("utf-8-sig")
        if "<!DOCTYPE" in content.upper() or "<!ENTITY" in content.upper():
            raise ValueError("XML_DECLARATIONS_FORBIDDEN")
        root = ET.fromstring(content)
        items = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1] in {"item", "entry"}]
        if root.tag.rsplit("}", 1)[-1] not in {"rss", "feed", "RDF"}:
            raise ValueError("INVALID_FEED")
        rows = []
        for item in items[:100]:
            fields = {node.tag.rsplit("}", 1)[-1]: node for node in item}

            def text(name: str, fields: dict[str, ET.Element] = fields) -> str:
                node = fields.get(name)
                return "" if node is None else "".join(node.itertext())

            link = fields.get("link")
            rows.append(
                dict(
                    title=text("title"),
                    summary=text("description") or text("summary"),
                    source_url=(link.get("href") if link is not None else None) or text("link"),
                    published_at=text("pubDate") or text("published") or text("updated"),
                )
            )
        return rows, len(items) > 100
