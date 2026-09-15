"""Market-data provider adapters."""

from swing_trading_assistant.providers.alpaca_market_data import (
    AlpacaActivationSnapshot,
    AlpacaIntervalQuote,
    AlpacaIntervalQuotes,
    AlpacaIntervalTrade,
    AlpacaIntervalTrades,
    AlpacaMarketDataClient,
    AlpacaMarketDataError,
)
from swing_trading_assistant.providers.alpha_vantage import (
    AlphaVantageEarningsCalendarCache,
    AlphaVantageEarningsClient,
    AlphaVantageEarningsEvent,
    AlphaVantageError,
)
from swing_trading_assistant.providers.massive import (
    MassiveClient,
    MassiveDailyBarsResponse,
    MassiveError,
    MassiveFullMarketSnapshotResponse,
    MassiveMinuteBar,
    MassiveMinuteBarsResponse,
    MassiveTickerProfile,
    MassiveTickerProfileUnavailable,
    MassiveTickerProfileUnavailableEvidence,
    MassiveTickerReferenceResponse,
    MassiveTickerType,
)

__all__ = [
    "AlpacaActivationSnapshot",
    "AlpacaIntervalQuote",
    "AlpacaIntervalQuotes",
    "AlpacaIntervalTrade",
    "AlpacaIntervalTrades",
    "AlpacaMarketDataClient",
    "AlpacaMarketDataError",
    "AlphaVantageEarningsClient",
    "AlphaVantageEarningsCalendarCache",
    "AlphaVantageEarningsEvent",
    "AlphaVantageError",
    "MassiveClient",
    "MassiveDailyBarsResponse",
    "MassiveError",
    "MassiveFullMarketSnapshotResponse",
    "MassiveMinuteBar",
    "MassiveMinuteBarsResponse",
    "MassiveTickerProfile",
    "MassiveTickerProfileUnavailable",
    "MassiveTickerProfileUnavailableEvidence",
    "MassiveTickerReferenceResponse",
    "MassiveTickerType",
]
