"""W-16 provider-neutral LLM config, OPENAI_* aliases, validation and the factory."""
from __future__ import annotations

import json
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


def _triple(route: LLMRoute | None) -> tuple[str, str, str] | None:
    return None if route is None else (route.provider, route.model, route.effort)


def test_defaults_are_todays_openai_advisor() -> None:
    settings = _settings()
    assert settings.llm_provider == "openai" and settings.llm_canary_provider is None
    assert _triple(settings.llm_route("advisor")) == ("openai", "gpt-5.6-terra", "medium")
    assert _triple(settings.llm_route("critique")) == ("openai", "gpt-5.6-terra", "medium")
    assert settings.llm_route("advisor", canary=True) is None
    assert settings.advisor_max_output_tokens == 8000


def test_openai_names_remain_aliases_for_the_openai_provider() -> None:
    settings = _settings(OPENAI_ADVISOR_MODEL="gpt-legacy", OPENAI_REASONING_EFFORT="high",
                         OPENAI_ADVISOR_MAX_OUTPUT_TOKENS="9000")
    assert _triple(settings.llm_route("advisor")) == ("openai", "gpt-legacy", "high")
    assert _triple(settings.llm_route("critique")) == ("openai", "gpt-legacy", "high")
    assert settings.advisor_max_output_tokens == 9000
    advisor_effort = _settings(OPENAI_REASONING_EFFORT="high",
                               OPENAI_ADVISOR_REASONING_EFFORT="low")
    assert _triple(advisor_effort.llm_route("advisor")) == ("openai", "gpt-5.6-terra", "low")


def test_neutral_names_win_over_aliases() -> None:
    settings = _settings(OPENAI_ADVISOR_MODEL="gpt-legacy", ADVISOR_MODEL="gpt-new",
                         OPENAI_ADVISOR_REASONING_EFFORT="low", ADVISOR_EFFORT="medium",
                         CRITIQUE_MODEL="gpt-critic", CRITIQUE_EFFORT="high",
                         OPENAI_ADVISOR_MAX_OUTPUT_TOKENS="9000",
                         ADVISOR_MAX_OUTPUT_TOKENS="12000")
    assert _triple(settings.llm_route("advisor")) == ("openai", "gpt-new", "medium")
    assert _triple(settings.llm_route("critique")) == ("openai", "gpt-critic", "high")
    assert settings.advisor_max_output_tokens == 12000
    with pytest.raises(ConfigurationError, match="ADVISOR_MAX_OUTPUT_TOKENS"):
        _settings(ADVISOR_MAX_OUTPUT_TOKENS="0")


def test_anthropic_provider_defaults_ignore_openai_aliases() -> None:
    settings = _settings(LLM_PROVIDER="Anthropic", OPENAI_ADVISOR_MODEL="gpt-5.6-terra",
                         OPENAI_ADVISOR_REASONING_EFFORT="low")
    assert _triple(settings.llm_route("advisor")) == ("anthropic", "claude-opus-5-5", "medium")
    # The Anthropic critique model defaults to claude-fable-5-2 (owner, 2026-11-16).
    assert _triple(settings.llm_route("critique")) == ("anthropic", "claude-fable-5-2", "high")
    explicit = _settings(LLM_PROVIDER="anthropic", ADVISOR_MODEL="claude-sonnet-5-5",
                         ADVISOR_EFFORT="low", CRITIQUE_EFFORT="xhigh")
    assert _triple(explicit.llm_route("advisor")) == ("anthropic", "claude-sonnet-5-5", "low")
    assert _triple(explicit.llm_route("critique")) == ("anthropic", "claude-fable-5-2", "xhigh")
    named = _settings(LLM_PROVIDER="anthropic", CRITIQUE_MODEL="claude-fable-5-1")
    assert _triple(named.llm_route("critique")) == ("anthropic", "claude-fable-5-1", "high")


def test_canary_routes_default_to_the_canary_provider_and_can_be_overridden() -> None:
    settings = _settings(LLM_CANARY_PROVIDER="anthropic")
    assert _triple(settings.llm_route("advisor")) == ("openai", "gpt-5.6-terra", "medium")
    assert _triple(settings.llm_route("advisor", canary=True)) == (
        "anthropic", "claude-opus-5-5", "medium")
    assert _triple(settings.llm_route("critique", canary=True)) == (
        "anthropic", "claude-fable-5-2", "high")
    tuned = _settings(LLM_CANARY_PROVIDER="anthropic",
                      LLM_CANARY_ADVISOR_MODEL="claude-sonnet-5-5",
                      LLM_CANARY_ADVISOR_EFFORT="low", LLM_CANARY_CRITIQUE_EFFORT="max")
    assert _triple(tuned.llm_route("critique", canary=True)) == (
        "anthropic", "claude-fable-5-2", "max")


def test_owner_target_canary_fable_critique_is_valid(
        caplog: pytest.LogCaptureFixture) -> None:
    """Owner decision (AI models): Opus 5.5 advisor, Fable 5.1 critique, both medium."""
    with caplog.at_level("WARNING", logger="swing_trading_assistant.config"):
        settings = _settings(LLM_CANARY_PROVIDER="anthropic",
                             LLM_CANARY_ADVISOR_MODEL="claude-opus-5-5",
                             LLM_CANARY_ADVISOR_EFFORT="medium",
                             LLM_CANARY_CRITIQUE_MODEL="claude-fable-5-1",
                             LLM_CANARY_CRITIQUE_EFFORT="medium")
    assert settings.llm_canary_disabled_reason is None and caplog.records == []
    assert _triple(settings.llm_route("advisor", canary=True)) == (
        "anthropic", "claude-opus-5-5", "medium")
    assert _triple(settings.llm_route("critique", canary=True)) == (
        "anthropic", "claude-fable-5-1", "medium")
    assert _triple(settings.llm_route("critique")) == ("openai", "gpt-5.6-terra", "medium")


@pytest.mark.parametrize(("env", "message"), [
    ({"LLM_PROVIDER": "gemini"}, "LLM_PROVIDER must be one of"),
    ({"ADVISOR_MODEL": "claude-opus-5-5"}, "does not belong to provider openai"),
    ({"LLM_PROVIDER": "anthropic", "ADVISOR_MODEL": "gpt-5.6-terra"},
     "does not belong to provider anthropic"),
    ({"ADVISOR_EFFORT": "xhigh"}, "ADVISOR_EFFORT must be one of: high, low, medium"),
    ({"LLM_PROVIDER": "anthropic", "CRITIQUE_EFFORT": "extreme"}, "CRITIQUE_EFFORT"),
])
def test_invalid_llm_config_fails_at_startup(env: dict[str, str], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        Settings.from_env(env)


def test_keys_required_only_for_the_providers_in_use() -> None:
    with pytest.raises(ConfigurationError, match="OPENAI_API_KEY is missing"):
        Settings.from_env(GATE)
    # A canary without its key is disabled, never fatal (see the canary tests).
    no_key = Settings.from_env({**GATE, "OPENAI_API_KEY": "k",
                                "LLM_CANARY_PROVIDER": "anthropic"})
    assert no_key.llm_route("advisor", canary=True) is None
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


def _cap(settings: Settings, path: str, *, canary: bool = False) -> int | None:
    route = settings.llm_route(path, canary=canary)  # type: ignore[arg-type]
    assert route is not None
    return route.max_input_tokens


def test_input_caps_are_provider_aware() -> None:
    openai = _settings()
    assert (_cap(openai, "advisor"), _cap(openai, "critique")) == (16000, 10000)
    anthropic = _settings(LLM_PROVIDER="anthropic")
    assert (_cap(anthropic, "advisor"), _cap(anthropic, "critique")) == (80000, 64000)
    canary = _settings(LLM_CANARY_PROVIDER="anthropic", ADVISOR_MAX_INPUT_TOKENS="12000")
    assert _cap(canary, "advisor") == 12000
    # The canary always uses its provider's defaults.
    assert _cap(canary, "advisor", canary=True) == 80000
    assert _cap(canary, "critique", canary=True) == 64000


def test_input_cap_names_and_openai_alias() -> None:
    alias = _settings(OPENAI_STRATEGY_MAX_INPUT_TOKENS="12000")
    assert (_cap(alias, "advisor"), _cap(alias, "critique")) == (12000, 10000)
    ignored = _settings(LLM_PROVIDER="anthropic", OPENAI_STRATEGY_MAX_INPUT_TOKENS="12000")
    assert _cap(ignored, "advisor") == 80000
    neutral = _settings(LLM_PROVIDER="anthropic", ADVISOR_MAX_INPUT_TOKENS="24000",
                        CRITIQUE_MAX_INPUT_TOKENS="15000")
    assert (_cap(neutral, "advisor"), _cap(neutral, "critique")) == (24000, 15000)
    # Per-route hard ceilings: critique 64k (owner, 2026-11-16), advisor 80k (W-44).
    owner = _settings(LLM_PROVIDER="anthropic", CRITIQUE_MAX_INPUT_TOKENS="64000")
    assert _cap(owner, "critique") == 64000
    with pytest.raises(ConfigurationError,
                       match="CRITIQUE_MAX_INPUT_TOKENS must be 1 through 64000"):
        _settings(CRITIQUE_MAX_INPUT_TOKENS="64001")
    assert _cap(_settings(LLM_PROVIDER="anthropic", ADVISOR_MAX_INPUT_TOKENS="80000"),
                "advisor") == 80000
    with pytest.raises(ConfigurationError,
                       match="ADVISOR_MAX_INPUT_TOKENS must be 1 through 80000"):
        _settings(LLM_PROVIDER="anthropic", ADVISOR_MAX_INPUT_TOKENS="80001")
    with pytest.raises(ConfigurationError, match="ADVISOR_MAX_INPUT_TOKENS must be positive"):
        _settings(ADVISOR_MAX_INPUT_TOKENS="0")


def test_request_timeout_setting() -> None:
    assert _settings().llm_request_timeout_seconds == 180
    assert _settings(LLM_REQUEST_TIMEOUT_SECONDS="").llm_request_timeout_seconds == 180
    assert _settings(LLM_REQUEST_TIMEOUT_SECONDS="240").llm_request_timeout_seconds == 240
    with pytest.raises(ConfigurationError, match="LLM_REQUEST_TIMEOUT_SECONDS must be 1 through"):
        _settings(LLM_REQUEST_TIMEOUT_SECONDS="601")
    factory: Any = object()
    client = build_client(Settings.from_env({**GATE, "LLM_PROVIDER": "anthropic",
                                             "ANTHROPIC_API_KEY": "sk-ant-test",
                                             "LLM_REQUEST_TIMEOUT_SECONDS": "240"}),
                          "advisor", session_factory=factory)
    assert isinstance(client, AnthropicClient)
    assert client._sdk.timeout == 240.0 and client._sdk.max_retries == 0
    client.close()


def test_openai_output_ceiling_alias_is_openai_only() -> None:
    openai = _settings(OPENAI_ADVISOR_MAX_OUTPUT_TOKENS="9000")
    assert openai.advisor_max_output_tokens == 9000
    anthropic = _settings(LLM_PROVIDER="anthropic", OPENAI_ADVISOR_MAX_OUTPUT_TOKENS="9000")
    assert anthropic.advisor_max_output_tokens == 8000
    neutral = _settings(LLM_PROVIDER="anthropic", OPENAI_ADVISOR_MAX_OUTPUT_TOKENS="9000",
                        ADVISOR_MAX_OUTPUT_TOKENS="12000")
    assert neutral.advisor_max_output_tokens == 12000
    # The canary follows its own provider's rule.
    canary = _settings(LLM_CANARY_PROVIDER="anthropic", OPENAI_ADVISOR_MAX_OUTPUT_TOKENS="9000")
    assert canary.advisor_max_output_tokens == 9000
    assert canary.advisor_max_output_tokens_for("anthropic") == 8000


def test_critique_output_cap_is_its_own_setting() -> None:
    anthropic = _settings(LLM_PROVIDER="anthropic")
    assert anthropic.critique_max_output_tokens_for("anthropic") == 16000
    assert anthropic.advisor_max_output_tokens == 8000  # the daily cap is unchanged
    # OpenAI keeps the advisor output cap the critique always shared.
    assert _settings().critique_max_output_tokens_for("openai") == 8000
    tuned = _settings(LLM_PROVIDER="anthropic", CRITIQUE_MAX_OUTPUT_TOKENS="12000")
    assert tuned.critique_max_output_tokens_for("anthropic") == 12000
    assert tuned.advisor_max_output_tokens == 8000
    with pytest.raises(ConfigurationError, match="CRITIQUE_MAX_OUTPUT_TOKENS must be 1 through"):
        _settings(CRITIQUE_MAX_OUTPUT_TOKENS="16001")
    with pytest.raises(ConfigurationError, match="CRITIQUE_MAX_OUTPUT_TOKENS must be positive"):
        _settings(CRITIQUE_MAX_OUTPUT_TOKENS="0")


CANARY_CASES = [
    ({"LLM_CANARY_PROVIDER": "gemini"}, "LLM_CANARY_PROVIDER must be empty or one of"),
    ({"LLM_CANARY_PROVIDER": "openai"}, "must differ"),
    ({"LLM_CANARY_PROVIDER": "anthropic", "LLM_CANARY_ADVISOR_MODEL": "gpt-x"},
     "LLM_CANARY_ADVISOR_MODEL 'gpt-x' does not belong to provider anthropic"),
    ({"LLM_CANARY_PROVIDER": "anthropic", "LLM_CANARY_CRITIQUE_MODEL": "gpt-x"},
     "LLM_CANARY_CRITIQUE_MODEL"),
    ({"LLM_CANARY_PROVIDER": "anthropic", "LLM_CANARY_CRITIQUE_EFFORT": "extreme"},
     "LLM_CANARY_CRITIQUE_EFFORT must be one of"),
    ({"LLM_CANARY_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": ""},
     "ANTHROPIC_API_KEY is missing for the canary"),
]


@pytest.mark.parametrize(("canary_env", "reason"), CANARY_CASES)
def test_invalid_canary_is_disabled_with_a_warning_and_the_primary_loads(
        canary_env: dict[str, str], reason: str, caplog: pytest.LogCaptureFixture) -> None:
    base = {**GATE, "OPENAI_API_KEY": "sk-openai-secret"}
    primary = Settings.from_env(base)
    with caplog.at_level("WARNING", logger="swing_trading_assistant.config"):
        settings = Settings.from_env({**base, **canary_env})
    assert settings.llm_route("advisor") == primary.llm_route("advisor")
    assert settings.llm_route("critique") == primary.llm_route("critique")
    assert settings.llm_route("advisor", canary=True) is None
    assert settings.llm_route("critique", canary=True) is None
    assert settings.llm_canary_disabled_reason is not None
    assert reason in settings.llm_canary_disabled_reason
    warnings = [record.getMessage() for record in caplog.records]
    assert any(m.startswith("CANARY_DISABLED: ") and reason in m for m in warnings)
    assert not any("secret" in m for m in warnings)
    from swing_trading_assistant.readiness import provider_configuration

    assert provider_configuration(settings)["llm_canary_provider"] == "disabled"


def test_valid_canary_logs_nothing_and_primary_stays_strict(
        caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger="swing_trading_assistant.config"):
        settings = Settings.from_env({"LLM_CANARY_PROVIDER": "anthropic"})
    assert settings.llm_canary_disabled_reason is None
    assert settings.llm_route("advisor", canary=True) is not None
    assert caplog.records == []
    with pytest.raises(ConfigurationError, match="ADVISOR_MODEL"):
        Settings.from_env({"LLM_CANARY_PROVIDER": "anthropic",
                           "ADVISOR_MODEL": "claude-opus-5-5"})


def test_advisor_reports_a_disabled_canary_and_runs_without_it(
        capsys: pytest.CaptureFixture[str]) -> None:
    from swing_trading_assistant.advisor import _build_canary_client

    settings = Settings.from_env({**GATE, "OPENAI_API_KEY": "sk-openai-secret",
                                  "LLM_CANARY_PROVIDER": "anthropic",
                                  "ANTHROPIC_API_KEY": "sk-ant-secret",
                                  "LLM_CANARY_ADVISOR_EFFORT": "extreme"})
    assert _build_canary_client(settings) is None
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line["status"] == "CANARY_DISABLED"
    assert line["reason_codes"] == ["CANARY_CONFIG_INVALID"]
    assert "LLM_CANARY_ADVISOR_EFFORT" in line["reason"] and "secret" not in line["reason"]
