"""Alpaca Paper read-only capability adapter.

Order submission is intentionally absent until the execution lifecycle and
idempotency tests are complete.
"""

from __future__ import annotations

from typing import Any

import httpx


class AlpacaPaperClient:
    PAPER_BASE_URL = "https://paper-api.alpaca.markets"

    def __init__(self, key_id: str, secret: str, base_url: str = PAPER_BASE_URL) -> None:
        if base_url.rstrip("/") != self.PAPER_BASE_URL:
            raise ValueError("AlpacaPaperClient only permits the official Paper endpoint.")
        self._client = httpx.Client(
            base_url=self.PAPER_BASE_URL,
            headers={
                "APCA-API-KEY-ID": key_id,
                "APCA-API-SECRET-KEY": secret,
            },
            timeout=httpx.Timeout(20.0, connect=5.0),
        )

    def close(self) -> None:
        self._client.close()

    def account(self) -> dict[str, Any]:
        response = self._client.get("/v2/account")
        response.raise_for_status()
        return dict(response.json())

    def clock(self) -> dict[str, Any]:
        response = self._client.get("/v2/clock")
        response.raise_for_status()
        return dict(response.json())
