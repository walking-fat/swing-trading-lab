"""Deterministic, non-executable broad-market discovery screening."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

from swing_trading_assistant.providers import MassiveFullMarketSnapshotResponse

DISCOVERY_VERSION = "massive-full-market-liquidity-v1"
MIN_DISCOVERY_PRICE = Decimal("10")
MIN_DISCOVERY_DOLLAR_VOLUME = Decimal("50000000")
# Legacy nomination cap and the default. A W-34 wide session passes its
# policy's larger limit (paper_universe.WIDE_DISCOVERY_NOMINATIONS); the old
# policy's nomination list is unchanged. Ranks are assigned in one deterministic
# order, so a longer list's first 100 nominations are exactly the legacy list.
MAX_DISCOVERY_NOMINATIONS = 100
# Upper bound of any policy's nomination limit (database CHECK, migration 0050).
DISCOVERY_NOMINATION_BOUND = 500
MAX_FULL_MARKET_RECORDS = 20000
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,14}\Z")
_NEW_YORK = ZoneInfo("America/New_York")


class UniverseDiscoveryError(ValueError):
    """Raised when a complete, attributable discovery scan cannot be proven."""


@dataclass(frozen=True, slots=True)
class UniverseNomination:
    symbol: str
    signal_session: date
    close: Decimal
    volume: Decimal
    dollar_volume: Decimal
    liquidity_rank: int
    status: str = "NOMINATED_PROFILE_AND_HISTORY_PENDING"


@dataclass(frozen=True, slots=True)
class UniverseDiscoverySummary:
    discovery_version: str
    signal_session: date
    source_status: str
    source_count: int
    eligible_before_limit: int
    nominations: tuple[UniverseNomination, ...]
    exclusion_counts: MappingProxyType[str, int]
    source_content_hash: str
    executable: bool = False


def nominate_from_full_market_snapshot(
    response: MassiveFullMarketSnapshotResponse,
    *,
    signal_session: date,
    core_symbols: tuple[str, ...],
    minimum_source_count: int = 1000,
    maximum_nominations: int = MAX_DISCOVERY_NOMINATIONS,
) -> UniverseDiscoverySummary:
    """Create a bounded liquidity shortlist that has no trading authority."""
    if response.status not in {"OK", "DELAYED"}:
        raise UniverseDiscoveryError("Full-market snapshot status is not usable.")
    if not 1 <= minimum_source_count <= MAX_FULL_MARKET_RECORDS:
        raise ValueError("minimum_source_count is outside the supported bound.")
    if not 1 <= maximum_nominations <= DISCOVERY_NOMINATION_BOUND:
        raise ValueError("maximum_nominations is outside the supported bound.")
    if not minimum_source_count <= len(response.results) <= MAX_FULL_MARKET_RECORDS:
        raise UniverseDiscoveryError("Full-market snapshot record count is incomplete.")

    normalized_core = tuple(symbol.strip().upper() for symbol in core_symbols)
    if (
        len(normalized_core) != len(set(normalized_core))
        or any(_SYMBOL.fullmatch(symbol) is None for symbol in normalized_core)
    ):
        raise ValueError("Core symbols must be unique normalized equity symbols.")
    core = frozenset(normalized_core)
    raw_symbols = [
        value
        for item in response.results
        if isinstance((value := item.get("ticker")), str)
    ]
    raw_counts = Counter(raw_symbols)
    if any(count > 1 for count in raw_counts.values()):
        raise UniverseDiscoveryError("Full-market snapshot contains duplicate symbols.")
    normalized_counts = Counter(value.strip().upper() for value in raw_symbols)
    exclusions: Counter[str] = Counter()
    eligible: list[tuple[Decimal, str, Decimal, Decimal]] = []
    session_attested = 0

    for item in response.results:
        symbol_value = item.get("ticker")
        if not isinstance(symbol_value, str):
            exclusions["INVALID_SYMBOL"] += 1
            continue
        symbol = symbol_value.strip().upper()
        if _SYMBOL.fullmatch(symbol) is None:
            exclusions["INVALID_SYMBOL"] += 1
            continue
        if normalized_counts[symbol] > 1:
            exclusions["AMBIGUOUS_NORMALIZED_SYMBOL"] += 1
            continue
        if symbol in core:
            exclusions["ALREADY_CORE"] += 1
            continue
        day = item.get("day")
        if not isinstance(day, dict):
            exclusions["COMPLETE_DAY_MISSING"] += 1
            continue
        try:
            close = _positive_decimal(day.get("c"))
            volume = _nonnegative_decimal(day.get("v"))
            # The full-market endpoint exposes a top-level nanosecond update
            # time; unlike aggregate-bar responses, its `day` object does not
            # include `t` on the current Stocks Starter schema.
            timestamp = item.get("updated")
            if isinstance(timestamp, bool) or not isinstance(timestamp, int):
                raise ValueError
            observed_session = datetime.fromtimestamp(timestamp / 1_000_000_000, UTC).astimezone(
                _NEW_YORK
            ).date()
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            exclusions["COMPLETE_DAY_INVALID"] += 1
            continue
        if observed_session != signal_session:
            exclusions["SESSION_MISMATCH"] += 1
            continue
        session_attested += 1
        if close < MIN_DISCOVERY_PRICE:
            exclusions["PRICE_BELOW_MINIMUM"] += 1
            continue
        dollar_volume = close * volume
        if dollar_volume < MIN_DISCOVERY_DOLLAR_VOLUME:
            exclusions["DAILY_DOLLAR_VOLUME_BELOW_PREFILTER"] += 1
            continue
        eligible.append((dollar_volume, symbol, close, volume))

    # A live snapshot only describes the latest session. When it cannot attest
    # the requested signal session (a catch-up cut after a holiday or the
    # provider's daily reset, or a stale/zeroed snapshot), the screen would
    # silently find nothing. The same full-market bound that proves the source
    # is a complete scan must also hold for rows that describe the session;
    # otherwise no complete discovery run may be recorded.
    if session_attested < minimum_source_count:
        raise UniverseDiscoveryError(
            "Full-market snapshot does not describe the signal session."
        )
    if not eligible:
        raise UniverseDiscoveryError("Full-market snapshot has no eligible discovery rows.")
    eligible.sort(key=lambda row: (-row[0], row[1]))
    nominations = tuple(
        UniverseNomination(
            symbol=symbol,
            signal_session=signal_session,
            close=close,
            volume=volume,
            dollar_volume=dollar_volume,
            liquidity_rank=rank,
        )
        for rank, (dollar_volume, symbol, close, volume) in enumerate(
            eligible[:maximum_nominations], start=1
        )
    )
    return UniverseDiscoverySummary(
        discovery_version=DISCOVERY_VERSION,
        signal_session=signal_session,
        source_status=response.status,
        source_count=len(response.results),
        eligible_before_limit=len(eligible),
        nominations=nominations,
        exclusion_counts=MappingProxyType(dict(sorted(exclusions.items()))),
        source_content_hash=_semantic_content_hash(response.results),
    )


def _positive_decimal(value: object) -> Decimal:
    parsed = _decimal(value)
    if parsed <= 0:
        raise ValueError
    return parsed


def _nonnegative_decimal(value: object) -> Decimal:
    parsed = _decimal(value)
    if parsed < 0:
        raise ValueError
    return parsed


def _decimal(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError
    parsed = Decimal(str(value))
    if not parsed.is_finite():
        raise ValueError
    return parsed


def _semantic_content_hash(results: tuple[dict[str, Any], ...]) -> str:
    canonical = json.dumps(results, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
