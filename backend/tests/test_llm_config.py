"""W-16 provider-neutral LLM config, OPENAI_* aliases, validation and the factory."""
from __future__ import annotations

from typing import Any

import pytest

from swing_trading_assistant.config import ConfigurationError, LLMRoute, Settings
from swing_trading_assistant.llm.anthropic_client import AnthropicClient
from swing_trading_assistant.llm.factory import build_client
from swing_trading_assistant.llm.fallback import DeterministicFallback
from swing_trading_assistant.llm.openai_client import OpenAIClient

GATE = {"ADVISOR_ANALYSIS_ENABLED": "true", "OPENAI_RESEARCH_ENABLED": "true"}


def _settings(**env: str) -> Settings:
    return Settings.from_env(env)


def test_defaults_are_todays_openai_advisor() -> None:
    settings = _settings()
    assert settings.llm_provider == "openai" and settings.llm_canary_provider is None
    assert settings.llm_route("advisor") == LLMRoute("openai", "gpt-5.6-terra", "medium")
    assert settings.llm_route("critique") == LLMRoute("openai", "gpt-5.6-terra", "medium")
    assert settings.llm_route("advisor", canary=True) is None
    assert settings.advisor_max_output_tokens == 8000


def test_openai_names_remain_aliases_for_the_openai_provider() -> None:
    settings = _settings(OPENAI_ADVISOR_MODEL="gpt-legacy", OPENAI_REASONING_EFFORT="high",
                         OPENAI_ADVISOR_MAX_OUTPUT_TOKENS="9000")
    assert settings.llm_route("advisor") == LLMRoute("openai", "gpt-legacy", "high")
    assert settings.llm_route("critique") == LLMRoute("openai", "gpt-legacy", "high")
    assert settings.advisor_max_output_tokens == 9000
    advisor_effort = _settings(OPENAI_REASONING_EFFORT="high",
                               OPENAI_ADVISOR_REASONING_EFFORT="low")
    assert advisor_effort.llm_route("advisor") == LLMRoute("openai", "gpt-5.6-terra", "low")


def test_neutral_names_win_over_aliases() -> None:
    settings = _settings(OPENAI_ADVISOR_MODEL="gpt-legacy", ADVISOR_MODEL="gpt-new",
                         OPENAI_ADVISOR_REASONING_EFFORT="low", ADVISOR_EFFORT="medium",
                         CRITIQUE_MODEL="gpt-critic", CRITIQUE_EFFORT="high",
                         OPENAI_ADVISOR_MAX_OUTPUT_TOKENS="9000",
                         ADVISOR_MAX_OUTPUT_TOKENS="12000")
    assert settings.llm_route("advisor") == LLMRoute("openai", "gpt-new", "medium")
    assert settings.llm_route("critique") == LLMRoute("openai", "gpt-critic", "high")
    assert settings.advisor_max_output_tokens == 12000
    with pytest.raises(ConfigurationError, match="ADVISOR_MAX_OUTPUT_TOKENS"):
        _settings(ADVISOR_MAX_OUTPUT_TOKENS="0")


def test_anthropic_provider_defaults_ignore_openai_aliases() -> None:
    settings = _settings(LLM_PROVIDER="Anthropic", OPENAI_ADVISOR_MODEL="gpt-5.6-terra",
                         OPENAI_ADVISOR_REASONING_EFFORT="low")
    assert settings.llm_route("advisor") == LLMRoute("anthropic", "claude-opus-5-5", "medium")
    assert settings.llm_route("critique") == LLMRoute("anthropic", "claude-opus-5-5", "high")
    explicit = _settings(LLM_PROVIDER="anthropic", ADVISOR_MODEL="claude-sonnet-5-5",
                         ADVISOR_EFFORT="low", CRITIQUE_EFFORT="xhigh")
    assert explicit.llm_route("advisor") == LLMRoute("anthropic", "claude-sonnet-5-5", "low")
    assert explicit.llm_route("critique") == LLMRoute("anthropic", "claude-sonnet-5-5", "xhigh")


def test_canary_routes_default_to_the_canary_provider_and_can_be_overridden() -> None:
    settings = _settings(LLM_CANARY_PROVIDER="anthropic")
    assert settings.llm_route("advisor") == LLMRoute("openai", "gpt-5.6-terra", "medium")
    assert settings.llm_route("advisor", canary=True) == LLMRoute(
        "anthropic", "claude-opus-5-5", "medium")
    assert settings.llm_route("critique", canary=True) == LLMRoute(
        "anthropic", "claude-opus-5-5", "high")
    tuned = _settings(LLM_CANARY_PROVIDER="anthropic",
                      LLM_CANARY_ADVISOR_MODEL="claude-sonnet-5-5",
                      LLM_CANARY_ADVISOR_EFFORT="low", LLM_CANARY_CRITIQUE_EFFORT="max")
    assert tuned.llm_route("critique", canary=True) == LLMRoute(
        "anthropic", "claude-sonnet-5-5", "max")


@pytest.mark.parametrize(("env", "message"), [
    ({"LLM_PROVIDER": "gemini"}, "LLM_PROVIDER must be one of"),
    ({"LLM_CANARY_PROVIDER": "gemini"}, "LLM_CANARY_PROVIDER must be empty or one of"),
    ({"LLM_CANARY_PROVIDER": "openai"}, "must differ"),
    ({"ADVISOR_MODEL": "claude-opus-5-5"}, "does not belong to provider openai"),
    ({"LLM_PROVIDER": "anthropic", "ADVISOR_MODEL": "gpt-5.6-terra"},
     "does not belong to provider anthropic"),
    ({"LLM_CANARY_PROVIDER": "anthropic", "LLM_CANARY_CRITIQUE_MODEL": "gpt-x"},
     "LLM_CANARY_CRITIQUE_MODEL"),
    ({"ADVISOR_EFFORT": "xhigh"}, "ADVISOR_EFFORT must be one of: high, low, medium"),
    ({"LLM_PROVIDER": "anthropic", "CRITIQUE_EFFORT": "extreme"}, "CRITIQUE_EFFORT"),
])
def test_invalid_llm_config_fails_at_startup(env: dict[str, str], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        Settings.from_env(env)


def test_keys_required_only_for_the_providers_in_use() -> None:
    with pytest.raises(ConfigurationError, match="OPENAI_API_KEY is missing"):
        Settings.from_env(GATE)
    with pytest.raises(ConfigurationError, match="ANTHROPIC_API_KEY is missing"):
        Settings.from_env({**GATE, "OPENAI_API_KEY": "k", "LLM_CANARY_PROVIDER": "anthropic"})
    with pytest.raises(ConfigurationError, match="ANTHROPIC_API_KEY is missing"):
        Settings.from_env({**GATE, "LLM_PROVIDER": "anthropic"})
    switched = Settings.from_env({**GATE, "LLM_PROVIDER": "anthropic",
                                  "ANTHROPIC_API_KEY": "k"})
    assert switched.openai_api_key is None
    with pytest.raises(ConfigurationError, match="OPENAI_API_KEY is missing"):
        Settings.from_env({**GATE, "LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "k",
                           "STRATEGY_HYPOTHESIS_ENABLED": "true"})
    # With the model-call gate off no key is needed (worker, planner, governor).
    assert Settings.from_env({"LLM_PROVIDER": "anthropic"}).anthropic_api_key is None


def test_anthropic_key_is_redacted() -> None:
    summary = Settings.from_env({"ANTHROPIC_API_KEY": "sk-ant-secret"}).safe_summary()
    assert summary["anthropic_api_key"] == "configured"
    assert "sk-ant-secret" not in str(summary)


def test_build_client_selects_the_provider() -> None:
    off = build_client(_settings(), "advisor")
    assert isinstance(off, DeterministicFallback)
    factory: Any = object()  # never used at construction
    openai = build_client(Settings.from_env({**GATE, "OPENAI_API_KEY": "k"}), "advisor",
                          session_factory=factory)
    assert isinstance(openai, OpenAIClient) and openai.provider == "openai"
    openai.close()
    canary_settings = Settings.from_env({**GATE, "OPENAI_API_KEY": "k",
                                         "ANTHROPIC_API_KEY": "sk-ant-test",
                                         "LLM_CANARY_PROVIDER": "anthropic"})
    canary = build_client(canary_settings, "critique", canary=True, session_factory=factory)
    assert isinstance(canary, AnthropicClient) and canary.provider == "anthropic"
    canary.close()
    switched = build_client(Settings.from_env({**GATE, "LLM_PROVIDER": "anthropic",
                                               "ANTHROPIC_API_KEY": "sk-ant-test"}),
                            "advisor", session_factory=factory)
    assert isinstance(switched, AnthropicClient)
    switched.close()
    with pytest.raises(ConfigurationError, match="LLM_CANARY_PROVIDER is not set"):
        build_client(_settings(), "advisor", canary=True)
