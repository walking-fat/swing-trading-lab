"""Market-data provider adapters."""

from swing_trading_assistant.providers.alpaca_market_data import (
    AlpacaActivationSnapshot,
    AlpacaMarketDataClient,
    AlpacaMarketDataError,
)
from swing_trading_assistant.providers.massive import (
    MassiveClient,
    MassiveCorporateEvent,
    MassiveCorporateEventStatus,
    MassiveDailyBarsResponse,
    MassiveError,
    MassiveFullMarketSnapshotResponse,
    MassiveTickerProfile,
    MassiveTickerReferenceResponse,
    MassiveTickerType,
)

__all__ = [
    "AlpacaActivationSnapshot",
    "AlpacaMarketDataClient",
    "AlpacaMarketDataError",
    "MassiveClient",
    "MassiveCorporateEvent",
    "MassiveCorporateEventStatus",
    "MassiveDailyBarsResponse",
    "MassiveError",
    "MassiveFullMarketSnapshotResponse",
    "MassiveTickerProfile",
    "MassiveTickerReferenceResponse",
    "MassiveTickerType",
]
