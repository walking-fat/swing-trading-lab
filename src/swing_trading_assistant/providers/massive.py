"""Read-only Massive REST adapter for adjusted daily aggregate bars."""

from __future__ import annotations

from datetime import date
from typing import Any

import httpx


class MassiveError(RuntimeError):
    pass


class MassiveClient:
    def __init__(self, api_key: str, base_url: str = "https://api.massive.com") -> None:
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(20.0, connect=5.0),
        )

    def close(self) -> None:
        self._client.close()

    def daily_bars(self, symbol: str, start: date, end: date) -> list[dict[str, Any]]:
        normalized = symbol.strip().upper()
        response = self._client.get(
            f"/v2/aggs/ticker/{normalized}/range/1/day/{start.isoformat()}/{end.isoformat()}",
            params={"adjusted": "true", "sort": "asc", "limit": 50000},
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("status") not in {"OK", "DELAYED"}:
            raise MassiveError(f"Unexpected Massive status: {payload.get('status')!r}")
        return list(payload.get("results", []))
