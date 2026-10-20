"""Build the configured ``LLMClient`` for an in-app LLM path (W-16)."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import ConfigurationError, LLMRoute, Settings
from swing_trading_assistant.llm.base import LLMClient, Path
from swing_trading_assistant.llm.fallback import DeterministicFallback


def build_client(
    settings: Settings,
    path: Path,
    *,
    canary: bool = False,
    session_factory: sessionmaker[Session] | None = None,
    transport: Any = None,
    sdk_client: Any = None,
) -> LLMClient:
    """The client for ``path`` from ``LLM_PROVIDER`` (or ``LLM_CANARY_PROVIDER``).

    Both paths share the provider; they differ in model and effort, which the
    caller reads from ``settings.llm_route(path)`` and passes per call. With the
    model-call gate (``OPENAI_RESEARCH_ENABLED``) off, the client is the
    deterministic fallback and makes no I/O.
    """
    route: LLMRoute | None = settings.llm_route(path, canary=canary)
    if route is None:
        raise ConfigurationError("LLM_CANARY_PROVIDER is not set.")
    if not settings.openai_research_enabled:
        return DeterministicFallback("MODEL_CALLS_DISABLED")
    from swing_trading_assistant.database import build_session_factory
    from swing_trading_assistant.model_usage import DurableModelUsage
    from swing_trading_assistant.token_budget import DurableInputBudget

    factory = session_factory or build_session_factory(settings)
    budget = DurableInputBudget(factory)
    usage = DurableModelUsage(factory)
    prices = settings.model_price_table
    if route.provider == "openai":
        from swing_trading_assistant.llm.openai_client import OpenAIClient

        if not settings.openai_api_key:
            raise ConfigurationError("OPENAI_API_KEY is required for the OpenAI provider.")
        return OpenAIClient(settings.openai_api_key, base_url=settings.openai_base_url,
                            transport=transport, input_budget=budget, model_usage=usage,
                            price_table=prices)
    from swing_trading_assistant.llm.anthropic_client import AnthropicClient

    if not settings.anthropic_api_key and sdk_client is None:
        raise ConfigurationError("ANTHROPIC_API_KEY is required for the Anthropic provider.")
    return AnthropicClient(settings.anthropic_api_key, sdk_client=sdk_client,
                           input_budget=budget, model_usage=usage, price_table=prices,
                           timeout_seconds=settings.llm_request_timeout_seconds)
