"""W-16: the advisor and weekly critique through LLMClient, plus canary isolation.

No network: the Anthropic SDK is a fake object and the repositories are fakes.
"""
from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import anthropic
import httpx2
import pytest
from test_advisor import NOW, _report_json, _settings, _source
from test_llm_anthropic import FakeMessages, FakeSDK, _message
from test_weekly_advisor import Budget, _critique, _weekly_source

from swing_trading_assistant.advisor import (
    CANARY_FAILED_ACTION,
    AdvisorError,
    AdvisorInput,
    AdvisorReport,
    CandidateNote,
    LLMAdvisorClient,
    _report_value,
    _weekly_fallback_report,
    run_advisor_canary,
    run_advisor_cycle,
)
from swing_trading_assistant.config import LLMRoute
from swing_trading_assistant.llm.anthropic_client import AnthropicClient
from swing_trading_assistant.llm.base import LLMError, LLMRequest, LLMResult
from swing_trading_assistant.llm.fallback import DeterministicFallback

ADVISOR = LLMRoute("anthropic", "claude-opus-5-5", "medium")
CRITIQUE = LLMRoute("anthropic", "claude-opus-5-5", "high")


def _anthropic_advisor(value: dict[str, Any] | None = None, *, result: Any = None,
                       budget: Any = None) -> tuple[LLMAdvisorClient, FakeMessages]:
    if result is None:
        text = json.dumps(value if value is not None else _report_json())
        result = _message(content=[anthropic_text(text)])
    messages = FakeMessages(result)
    client = AnthropicClient(sdk_client=FakeSDK(messages), input_budget=budget)
    return LLMAdvisorClient(advisor=client, advisor_route=ADVISOR, critique_route=CRITIQUE,
                            max_output_tokens=8000, key_suffix=":anthropic"), messages


def anthropic_text(text: str) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(type="text", text=text)


def test_anthropic_daily_report_is_validated_and_carries_provider_and_usage() -> None:
    advisor, messages = _anthropic_advisor()
    report = advisor.analyze(_source())
    assert report.provider == "anthropic" and report.model == "claude-opus-5-5"
    assert report.reasoning_effort == "medium"
    assert report.response_id == "msg_01"
    assert report.input_tokens == 3120 and report.output_tokens == 60
    assert report.llm_usage is not None
    assert report.llm_usage["cache_read_input_tokens"] == 3000
    assert report.llm_usage["path"] == "advisor"
    assert report.candidate_notes[0].symbol == "VGT"
    params = messages.calls[0]
    assert params["output_config"]["effort"] == "medium"
    assert params["max_tokens"] == 8000
    assert params["system"][0]["text"].startswith("You are the concise analysis component")
    assert json.loads(params["messages"][0]["content"])["paper_activity"]


def test_weekly_session_takes_the_critique_route_and_validates_the_critique() -> None:
    value = {**_report_json(), "weekly_critique": _critique()}
    budget = Budget()
    advisor, messages = _anthropic_advisor(value, budget=budget)
    messages.count = 9000
    report = advisor.analyze(_weekly_source())
    params = messages.calls[0]
    assert params["output_config"]["effort"] == "high"
    assert "weekly_critique" in params["output_config"]["format"]["schema"]["properties"]
    assert "Rejection reasons overlap" in params["system"][0]["text"]
    assert report.weekly_critique is not None and report.weekly_critique["verdict"] == "CHANGE"
    assert report.reasoning_effort == "high"
    assert budget.calls[0]["logical_key"].endswith(":anthropic")
    assert budget.calls[0]["limit"] == 10000


def test_invalid_critique_is_rejected_exactly_as_before() -> None:
    bad = {**_report_json(), "weekly_critique": {**_critique(), "verdict": "MAYBE"}}
    advisor, _ = _anthropic_advisor(bad, budget=Budget())
    with pytest.raises(ValueError, match="verdict"):
        advisor.analyze(_weekly_source())


def test_anthropic_cannot_widen_the_sample_gate() -> None:
    advisor, _ = _anthropic_advisor(_report_json(sufficient=True))
    with pytest.raises(AdvisorError, match="sample sufficiency"):
        advisor.analyze(_source(sufficient=False))


def test_refusal_and_truncation_fail_closed_with_existing_reason_codes() -> None:
    from types import SimpleNamespace

    refusal = _message(stop_reason="refusal", content=[],
                       stop_details=SimpleNamespace(category="cyber"))
    for result, reason in ((refusal, "ADVISOR_RESPONSE_REFUSED"),
                           (_message(stop_reason="max_tokens", content=[]),
                            "ADVISOR_RESPONSE_TOKEN_LIMIT")):
        advisor, _ = _anthropic_advisor(result=result)
        cycle = run_advisor_cycle(settings=_settings(), repository=_Repository(_source()),
                                  client=advisor, now=NOW)
        assert cycle.status == "FAILED_CLOSED"
        assert cycle.reason_codes == (reason,)


def test_transport_failure_without_usage_ledger_keeps_upstream_reason_codes() -> None:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    error = anthropic.InternalServerError(
        "overloaded", response=httpx2.Response(503, request=request), body=None)
    advisor, _ = _anthropic_advisor(result=error)
    cycle = run_advisor_cycle(settings=_settings(), repository=_Repository(_source()),
                              client=advisor, now=NOW)
    assert cycle.reason_codes == ("ADVISOR_UPSTREAM_HTTP_503",)
    advisor, _ = _anthropic_advisor(result=anthropic.APITimeoutError(request=request))
    cycle = run_advisor_cycle(settings=_settings(), repository=_Repository(_source()),
                              client=advisor, now=NOW)
    assert cycle.reason_codes == ("ADVISOR_UPSTREAM_TIMEOUT",)


class _ReasonClient:
    provider = "anthropic"

    def __init__(self, kind: str, reason: str) -> None:
        self.kind, self.reason = kind, reason

    def complete_json(self, request: LLMRequest, *, model: str, effort: str) -> LLMResult:
        raise LLMError("anthropic", self.kind, "x", True, reason_code=self.reason)

    def close(self) -> None:
        return None


@pytest.mark.parametrize(("kind", "reason", "requests"), [
    ("input_budget", "INPUT_BUDGET_EXCEEDED", 0),
    ("usage", "MODEL_DAILY_ATTEMPT_LIMIT", None),
    ("api_status", "MODEL_NETWORK_USAGE_UNKNOWN", None),
])
def test_accounting_failures_become_the_unchanged_deterministic_fallback(
        kind: str, reason: str, requests: int | None) -> None:
    advisor = LLMAdvisorClient(advisor=_ReasonClient(kind, reason), advisor_route=ADVISOR,
                               max_output_tokens=8000)
    report = advisor.analyze(_source())
    expected = _weekly_fallback_report(_source(), reason, generation_requests=requests)
    assert replace(report, llm_usage=None) == expected
    assert report.model == "deterministic-fallback" and report.provider == "deterministic"
    assert report.llm_usage == {"attempted_provider": "anthropic",
                                "attempted_model": "claude-opus-5-5",
                                "error_kind": kind, "reason_code": reason}


def test_deterministic_fallback_client_yields_the_fallback_report() -> None:
    advisor = LLMAdvisorClient(advisor=DeterministicFallback(), advisor_route=ADVISOR,
                               max_output_tokens=8000)
    report = advisor.analyze(_source())
    assert report.model == "deterministic-fallback"
    assert report.data_quality_observations == ("MODEL_CALLS_DISABLED",)


def test_stored_report_json_gains_provider_and_model() -> None:
    advisor, _ = _anthropic_advisor()
    report = advisor.analyze(_source())
    value = _report_value(report, notification_facts=None, strategy_trial_evidence=None)
    assert value["provider"] == "anthropic" and value["model"] == "claude-opus-5-5"
    assert value["reasoning_effort"] == "medium"
    assert "response_id" not in value and "input_tokens" not in value


# --- canary isolation -------------------------------------------------------------


def _report(model: str = "gpt-5.6-terra", provider: str = "openai") -> AdvisorReport:
    return AdvisorReport(
        schema_version="1.1", signal_session="2026-09-02", as_of="2026-09-03T20:00:00Z",
        executive_summary="Summary", paper_activity_summary="No fills",
        candidate_notes=(CandidateNote("VGT", "ACCEPTED", "Observed", ()),),
        strategy_observations=(), risk_observations=(), data_quality_observations=(),
        next_review_actions=(), sample_sufficient_for_strategy_change=False,
        strategy_change_rationale="Insufficient sample", response_id="resp", model=model,
        input_tokens=10, output_tokens=20, provider=provider, reasoning_effort="medium",
    )


class _Client:
    def __init__(self, report: AdvisorReport | None = None,
                 error: Exception | None = None) -> None:
        self.report, self.error = report, error
        self.sources: list[AdvisorInput] = []
        self.advisor_route = LLMRoute("anthropic", "claude-opus-5-5", "medium")

    def analyze(self, source: AdvisorInput) -> AdvisorReport:
        self.sources.append(source)
        if self.error is not None:
            raise self.error
        assert self.report is not None
        return self.report

    def close(self) -> None:
        return None


class _Repository:
    def __init__(self, source: AdvisorInput | None, created: bool = True,
                 canary_error: Exception | None = None) -> None:
        self.source, self.created, self.canary_error = source, created, canary_error
        self.persisted: list[dict[str, Any]] = []
        self.canaries: list[dict[str, Any]] = []
        self.failures: list[dict[str, Any]] = []

    def next_input(self, *, model: str, prompt_version: str) -> AdvisorInput | None:
        return self.source

    def persist(self, **kwargs: Any) -> bool:
        self.persisted.append(kwargs)
        return self.created

    def persist_canary(self, **kwargs: Any) -> bool:
        if self.canary_error is not None:
            raise self.canary_error
        self.canaries.append(kwargs)
        return True

    def record_canary_failure(self, **kwargs: Any) -> bool:
        if self.canary_error is not None:
            raise self.canary_error
        self.failures.append(kwargs)
        return True


def _cycle(repository: _Repository, canary: _Client | None) -> Any:
    return run_advisor_cycle(
        settings=_settings(), repository=repository, client=_Client(_report()), now=NOW,
        canary_client=canary, canary_repository=repository if canary else None,
    )


def test_canary_runs_on_the_same_facts_and_is_stored_apart() -> None:
    repository = _Repository(_source())
    canary = _Client(_report("claude-opus-5-5", "anthropic"))
    result = _cycle(repository, canary)
    assert result.status == "COMPLETE" and result.report_created
    assert result.canary_status == "CANARY_STORED"
    assert canary.sources == [repository.source]
    assert len(repository.persisted) == 1
    assert repository.persisted[0]["report"].model == "gpt-5.6-terra"
    assert repository.canaries[0]["report"].model == "claude-opus-5-5"


@pytest.mark.parametrize("error", [RuntimeError("boom"), AdvisorError("x refused the y"),
                                   LLMError("anthropic", "timeout", "t", True)])
def test_canary_exception_leaves_the_primary_result_intact(error: Exception) -> None:
    repository = _Repository(_source())
    baseline = _cycle(_Repository(_source()), None)
    result = _cycle(repository, _Client(error=error))
    assert replace(result, canary_status=None) == baseline
    assert result.status == "COMPLETE" and result.report_created
    assert result.canary_status is not None and result.canary_status.startswith(
        "CANARY_FAILED:")
    assert repository.failures[0]["provider"] == "anthropic"
    assert repository.failures[0]["reason"] == result.canary_status.split(":", 1)[1]


def test_canary_storage_failure_never_reaches_the_primary() -> None:
    repository = _Repository(_source(), canary_error=RuntimeError("db down"))
    ok = _cycle(repository, _Client(_report("claude-opus-5-5", "anthropic")))
    assert ok.status == "COMPLETE"
    assert ok.canary_status == "CANARY_FAILED:ADVISOR_CANARY_PERSIST_FAILED"
    failing = _cycle(_Repository(_source(), canary_error=RuntimeError("db down")),
                     _Client(error=RuntimeError("model down")))
    assert failing.status == "COMPLETE"
    assert failing.canary_status == "CANARY_FAILED:ADVISOR_CYCLE_FAILED"


def test_canary_skipped_when_the_primary_did_not_create_a_report() -> None:
    canary = _Client(_report("claude-opus-5-5", "anthropic"))
    idle = _cycle(_Repository(_source(), created=False), canary)
    assert idle.status == "IDLE" and idle.canary_status is None
    failed = run_advisor_cycle(
        settings=_settings(), repository=_Repository(_source()),
        client=_Client(error=RuntimeError("primary down")), now=NOW,
        canary_client=canary, canary_repository=_Repository(_source()),
    )
    assert failed.status == "FAILED_CLOSED" and failed.canary_status is None
    assert canary.sources == []


def test_run_advisor_canary_never_raises() -> None:
    status = run_advisor_canary(client=_Client(error=KeyError("x")),
                                repository=_Repository(None, canary_error=OSError("x")),
                                source=_source(), now=NOW)
    assert status == "CANARY_FAILED:ADVISOR_CYCLE_FAILED"
    assert CANARY_FAILED_ACTION == "ADVISOR_CANARY_FAILED"


def test_canary_keys_and_purpose_from_settings() -> None:
    from swing_trading_assistant.config import Settings

    settings = Settings.from_env({
        "ADVISOR_ANALYSIS_ENABLED": "true", "OPENAI_RESEARCH_ENABLED": "true",
        "OPENAI_API_KEY": "configured", "ANTHROPIC_API_KEY": "configured",
        "LLM_CANARY_PROVIDER": "anthropic",
    })
    sdk = FakeSDK(FakeMessages())
    canary = LLMAdvisorClient.from_settings(settings, canary=True, sdk_client=sdk,
                                            session_factory=object())  # type: ignore[arg-type]
    primary = LLMAdvisorClient.from_settings(settings, session_factory=object())  # type: ignore[arg-type]
    try:
        assert canary.advisor_route == LLMRoute("anthropic", "claude-opus-5-5", "medium", 32000)
        assert canary._critique_route == LLMRoute("anthropic", "claude-opus-5-5", "high", 20000)
        assert canary._purpose == "advisor-canary"
        assert canary._key_suffix == ":canary:anthropic"
        assert primary.advisor_route == LLMRoute("openai", "gpt-5.6-terra", "medium", 16000)
        assert primary._purpose == "advisor" and primary._key_suffix == ""
    finally:
        canary.close()
        primary.close()
    assert sdk.closed


class _LimitBudget:
    """Enforces the cap the way DurableInputBudget does, on a fixed count."""

    def __init__(self, tokens: int) -> None:
        self.tokens = tokens
        self.limits: list[int] = []

    def require(self, *, logical_key: str, payload: Any, limit: int, client: Any = None,
                counter: Any = None) -> int:
        from swing_trading_assistant.token_budget import InputBudgetError

        self.limits.append(limit)
        if self.tokens > limit:
            raise InputBudgetError("INPUT_BUDGET_EXCEEDED")
        return self.tokens


def test_facts_over_the_openai_cap_pass_on_the_anthropic_route() -> None:
    import httpx

    from swing_trading_assistant.advisor import OpenAIAdvisorClient
    from swing_trading_assistant.config import Settings

    source = _source()
    openai_budget = _LimitBudget(20_000)
    openai = OpenAIAdvisorClient(
        "unused", model="gpt-5.6-terra", reasoning_effort="medium", max_output_tokens=8000,
        base_url="https://api.openai.com/v1", input_budget=openai_budget,
        transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    try:
        blocked = openai.analyze(source)
    finally:
        openai.close()
    assert openai_budget.limits == [16000]
    assert blocked.model == "deterministic-fallback"
    assert blocked.data_quality_observations == ("INPUT_BUDGET_EXCEEDED",)

    route = Settings.from_env({"LLM_PROVIDER": "anthropic"}).llm_route("advisor")
    assert route is not None and route.max_input_tokens == 32000
    anthropic_budget = _LimitBudget(20_000)
    messages = FakeMessages(_message(content=[anthropic_text(json.dumps(_report_json()))]))
    advisor = LLMAdvisorClient(
        advisor=AnthropicClient(sdk_client=FakeSDK(messages), input_budget=anthropic_budget),
        advisor_route=route, max_output_tokens=8000, key_suffix=":anthropic")
    passed = advisor.analyze(source)
    assert anthropic_budget.limits == [32000]
    assert passed.provider == "anthropic" and passed.model == "claude-opus-5-5"
    assert passed.input_budget is not None
    assert passed.input_budget["counted_input_tokens"] == 20_000
    assert passed.input_budget["hard_limit"] == 32000


def test_fallback_report_records_the_route_cap() -> None:
    advisor = LLMAdvisorClient(advisor=_ReasonClient("input_budget", "INPUT_BUDGET_EXCEEDED"),
                               advisor_route=replace(ADVISOR, max_input_tokens=32000),
                               max_output_tokens=8000)
    report = advisor.analyze(_source())
    assert report.input_budget is not None and report.input_budget["hard_limit"] == 32000
