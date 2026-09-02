"""Structured research interfaces that cannot create or execute trades."""

from swing_trading_assistant.research.openai import (
    OpenAIResearchClient,
    ResearchPacket,
    ResearchSource,
)

__all__ = ["OpenAIResearchClient", "ResearchPacket", "ResearchSource"]
