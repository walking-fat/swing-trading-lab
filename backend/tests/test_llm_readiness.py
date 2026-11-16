"""W-16 readiness reports the active LLM provider, routes and canary; never secrets."""
from __future__ import annotations

import json

from swing_trading_assistant.config import Settings
from swing_trading_assistant.readiness import provider_configuration


def test_default_reports_openai_routes_and_no_canary() -> None:
    providers = provider_configuration(Settings.from_env({}))
    assert providers["openai"] == "disabled" and providers["anthropic"] == "disabled"
    assert providers["llm_provider"] == "openai"
    assert providers["llm_advisor"] == "openai:gpt-5.6-terra:medium"
    assert providers["llm_critique"] == "openai:gpt-5.6-terra:medium"
    assert providers["llm_canary_provider"] == "disabled"
    assert providers["llm_canary_advisor"] == "disabled"
    assert providers["massive"] == "disabled"


def test_canary_and_switch_are_visible_without_secrets() -> None:
    gate = {"ADVISOR_ANALYSIS_ENABLED": "true", "OPENAI_RESEARCH_ENABLED": "true"}
    canary = provider_configuration(Settings.from_env({
        **gate, "OPENAI_API_KEY": "sk-openai-secret", "ANTHROPIC_API_KEY": "sk-ant-secret",
        "LLM_CANARY_PROVIDER": "anthropic",
    }))
    assert canary["openai"] == "configured" and canary["anthropic"] == "configured"
    assert canary["llm_advisor"] == "openai:gpt-5.6-terra:medium"
    assert canary["llm_canary_provider"] == "anthropic"
    assert canary["llm_canary_advisor"] == "anthropic:claude-opus-5-5:medium"
    assert canary["llm_canary_critique"] == "anthropic:claude-fable-5-2:high"
    assert "secret" not in json.dumps(canary)
    switched = provider_configuration(Settings.from_env({
        **gate, "LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk-ant-secret",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
    }))
    assert switched["llm_provider"] == "anthropic"
    assert switched["llm_advisor"] == "anthropic:claude-opus-5-5:medium"
    assert switched["llm_critique"] == "anthropic:claude-fable-5-2:high"
    assert switched["openai"] == "disabled"
    assert "secret" not in json.dumps(switched)
