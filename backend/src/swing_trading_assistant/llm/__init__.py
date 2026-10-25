"""Provider abstraction for the in-app LLM paths (W-16): advisor and weekly critique.

Import the concrete clients from their modules (``openai_client``,
``anthropic_client``) so the Anthropic SDK loads only where it is used.
"""

from swing_trading_assistant.llm.base import (
    LLMClient,
    LLMError,
    LLMRequest,
    LLMResult,
    Path,
    Provider,
)
from swing_trading_assistant.llm.fallback import DeterministicFallback

__all__ = [
    "DeterministicFallback",
    "LLMClient",
    "LLMError",
    "LLMRequest",
    "LLMResult",
    "Path",
    "Provider",
]
