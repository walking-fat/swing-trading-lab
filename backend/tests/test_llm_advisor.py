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
    assert params["system"].startswith("You are the concise analysis component")
    assert json.loads(params["messages"][0]["content"])["paper_activity"]


FABLE = LLMRoute("anthropic", "claude-fable-5-2", "medium", 64000)


def _text_message(value: dict[str, Any], *, model: str = "claude-fable-5-2",
                  stop_reason: str = "end_turn", usage: Any = None) -> Any:
    return _message(content=[anthropic_text(json.dumps(value))], model=model,
                    stop_reason=stop_reason, usage=usage)


class _Ledger:
    """DurableModelUsage.spent stand-in: what the usage ledger holds per key."""

    def __init__(self, spent: dict[tuple[str, str], dict[str, Any]] | None = None) -> None:
        self.spent_by_key = spent or {}
        self.reads: list[tuple[str, str]] = []

    def spent(self, *, logical_key: str, purpose: str) -> dict[str, Any]:
        self.reads.append((purpose, logical_key))
        return self.spent_by_key.get((purpose, logical_key), {
            "generation_requests": 0, "status": "NOT_SENT",
            "input_tokens": 0, "output_tokens": 0})


def _friday(results: list[Any], *, budget: Any = None, ledger: Any = None,
            critique_route: LLMRoute = FABLE) -> tuple[LLMAdvisorClient, FakeMessages]:
    messages = FakeMessages(results)
    client = AnthropicClient(sdk_client=FakeSDK(messages), input_budget=budget or Budget())
    advisor = LLMAdvisorClient(
        advisor=client, advisor_route=replace(ADVISOR, max_input_tokens=32000),
        critique_route=critique_route, max_output_tokens=8000,
        critique_max_output_tokens=16000, key_suffix=":anthropic",
        usage_ledger=ledger)
    return advisor, messages


def test_friday_daily_runs_on_the_critique_model_then_a_separate_critique() -> None:
    budget = Budget()
    advisor, messages = _friday([_text_message(_report_json()), _text_message(_critique())],
                                budget=budget)
    report = advisor.analyze(_weekly_source())
    daily, critique = messages.calls
    # Friday daily: Mon-Thu prompt and schema on claude-fable-5-2, 16k output,
    # the advisor's input cap and its own keys.
    assert daily["model"] == "claude-fable-5-2" and daily["max_tokens"] == 16000
    assert daily["thinking"] == {"type": "adaptive"} and daily["timeout"] == 600.0
    assert "weekly_critique" not in daily["output_config"]["format"]["schema"]["properties"]
    assert "weekly_review" not in json.loads(daily["messages"][0]["content"])
    assert "Rejection reasons overlap" not in daily["system"]
    assert budget.calls[0]["logical_key"].startswith("weekly-daily:")
    assert budget.calls[0]["limit"] == 32000
    # Critique: its own call, only the critique schema, 64k in / 16k out.
    assert critique["model"] == "claude-fable-5-2" and critique["max_tokens"] == 16000
    assert critique["timeout"] == 600.0
    assert set(critique["output_config"]["format"]["schema"]["required"]) == set(_critique())
    assert "weekly_review" in json.loads(critique["messages"][0]["content"])
    assert "Rejection reasons overlap" in critique["system"]
    assert budget.calls[1]["logical_key"].startswith("weekly-critique:")
    assert budget.calls[1]["logical_key"].endswith(":anthropic")
    assert budget.calls[1]["limit"] == 64000
    assert report.model == "claude-fable-5-2" and report.reasoning_effort == "medium"
    assert report.llm_usage is not None and report.llm_usage["path"] == "friday-daily"
    assert "friday_model_attempt" not in report.llm_usage
    assert report.weekly_critique is not None and report.weekly_critique["verdict"] == "CHANGE"
    usage = report.llm_usage["weekly_critique"]
    assert usage["status"] == "VALID" and usage["generation_requests"] == 1
    assert usage["served_model"] == "claude-fable-5-2" and usage["hard_limit"] == 64000


def test_mon_thu_daily_stays_on_the_advisor_model() -> None:
    advisor, messages = _friday([_text_message(_report_json(), model="claude-opus-5-5")])
    report = advisor.analyze(_source())
    (call,) = messages.calls
    assert call["model"] == "claude-opus-5-5" and call["max_tokens"] == 8000
    assert call["timeout"] == 180.0
    assert report.weekly_critique is None and report.llm_usage["path"] == "advisor"


@pytest.mark.parametrize(("fable_daily", "reason"), [
    (_message(stop_reason="refusal", content=[]), "ADVISOR_RESPONSE_REFUSED"),
    (_message(stop_reason="max_tokens", content=[]), "ADVISOR_RESPONSE_TOKEN_LIMIT"),
    (_text_message({**_report_json(), "schema_version": "9"}), "ADVISOR_RESPONSE_SCHEMA_INVALID"),
])
def test_failed_friday_model_daily_falls_back_to_the_advisor_model(
        fable_daily: Any, reason: str) -> None:
    advisor, messages = _friday([
        fable_daily, _text_message(_report_json(), model="claude-opus-5-5"),
        _text_message(_critique())])
    report = advisor.analyze(_weekly_source())
    fable, opus, critique = messages.calls
    assert fable["model"] == "claude-fable-5-2" and opus["model"] == "claude-opus-5-5"
    assert opus["max_tokens"] == 8000 and opus["timeout"] == 180.0
    assert critique["model"] == "claude-fable-5-2"
    assert report.model == "claude-opus-5-5" and report.llm_usage is not None
    assert report.llm_usage["path"] == "advisor"
    attempt = report.llm_usage["friday_model_attempt"]
    assert attempt["request_model"] == "claude-fable-5-2"
    assert attempt["reason_code"] == reason and attempt["generation_requests"] == 1
    assert report.weekly_critique is not None and report.weekly_critique["verdict"] == "CHANGE"


def test_friday_fallback_uses_distinct_keys_and_ledger_purposes() -> None:
    budget = Budget()
    ledger = _Ledger()
    advisor, _ = _friday([anthropic.APITimeoutError(request=httpx2.Request(
        "POST", "https://api.anthropic.com/v1/messages")),
        _text_message(_report_json(), model="claude-opus-5-5"), _text_message(_critique())],
        budget=budget, ledger=ledger)
    report = advisor.analyze(_weekly_source())
    keys = [call["logical_key"].split(":", 1)[0] for call in budget.calls]
    assert keys == ["weekly-daily", "daily-advisor", "weekly-critique"]
    assert ("weekly-daily", f"weekly-daily:{_weekly_source().signal_session}:"
            f"{_weekly_source().strategy_id}:{_weekly_source().strategy_version}:anthropic"
            ) in ledger.reads
    assert report.model == "claude-opus-5-5"
    assert report.llm_usage["friday_model_attempt"]["reason_code"] == "ADVISOR_UPSTREAM_TIMEOUT"


def test_both_friday_daily_models_refused_leaves_the_deterministic_fallback() -> None:
    from swing_trading_assistant.token_budget import InputBudgetError

    class _DailyRefused(Budget):
        def require(self, **kwargs: Any) -> int:
            self.calls.append(kwargs)
            if not kwargs["logical_key"].startswith("weekly-critique:"):
                raise InputBudgetError("INPUT_BUDGET_EXCEEDED")
            return 30000

    advisor, messages = _friday([_text_message(_critique())], budget=_DailyRefused())
    report = advisor.analyze(_weekly_source())
    assert [call["model"] for call in messages.calls] == ["claude-fable-5-2"]
    assert report.model == "deterministic-fallback"
    assert report.data_quality_observations == ("INPUT_BUDGET_EXCEEDED",)
    assert report.llm_usage["friday_model_attempt"]["generation_requests"] == 0
    assert report.weekly_critique is not None and report.weekly_critique["verdict"] == "CHANGE"


def test_same_critique_and_advisor_model_skips_the_friday_model_attempt() -> None:
    advisor, messages = _friday(
        [_text_message(_report_json(), model="claude-opus-5-5"),
         _text_message(_critique(), model="claude-opus-5-5")],
        critique_route=CRITIQUE)
    report = advisor.analyze(_weekly_source())
    assert [call["model"] for call in messages.calls] == ["claude-opus-5-5"] * 2
    assert messages.calls[0]["max_tokens"] == 8000
    assert report.llm_usage["path"] == "advisor"
    assert report.weekly_critique is not None and report.weekly_critique["verdict"] == "CHANGE"


@pytest.mark.parametrize(("critique_result", "reason", "spent"), [
    (_message(stop_reason="max_tokens", content=[]), "CRITIQUE_RESPONSE_TOKEN_LIMIT", 1),
    (_message(stop_reason="refusal", content=[]), "CRITIQUE_RESPONSE_REFUSED", 1),
    (_text_message({**_critique(), "verdict": "MAYBE"}), "CRITIQUE_RESPONSE_SCHEMA_INVALID", 1),
    (anthropic.InternalServerError(
        "overloaded", response=httpx2.Response(503, request=httpx2.Request(
            "POST", "https://api.anthropic.com/v1/messages")), body=None),
     "CRITIQUE_UPSTREAM_HTTP_503", None),
])
def test_critique_failure_marks_only_the_critique_unavailable(
        critique_result: Any, reason: str, spent: int | None) -> None:
    advisor, _ = _friday([_text_message(_report_json()), critique_result])
    repository = _Repository(_weekly_source())
    cycle = run_advisor_cycle(settings=_settings(), repository=repository, client=advisor,
                              now=NOW)
    assert cycle.status == "COMPLETE" and cycle.report_created
    report = repository.persisted[0]["report"]
    assert report.model == "claude-fable-5-2"  # the daily report is kept
    assert report.executive_summary == _report_json()["executive_summary"]
    critique = report.weekly_critique
    assert critique["verdict"] == "INCONCLUSIVE" and reason in critique["assessment"]
    assert critique["next_experiment"] is None
    usage = report.llm_usage["weekly_critique"]
    assert usage["status"] == "UNAVAILABLE" and usage["reason_code"] == reason
    assert usage["generation_requests"] == spent
    if spent == 1:
        assert "1 paid generation(s) were spent" in critique["assessment"]


def test_unavailable_critique_reports_ledger_spend_not_not_sent() -> None:
    source = _weekly_source()
    identity = f"{source.signal_session}:{source.strategy_id}:{source.strategy_version}"
    ledger = _Ledger({("weekly-critique", f"weekly-critique:{identity}:anthropic"): {
        "generation_requests": 1, "status": "INCOMPLETE",
        "input_tokens": 31581, "output_tokens": 16000}})
    advisor = LLMAdvisorClient(
        advisor=_ReasonClient("usage", "MODEL_ATTEMPT_ALREADY_RESERVED"),
        advisor_route=ADVISOR, critique_route=FABLE, max_output_tokens=8000,
        key_suffix=":anthropic", usage_ledger=ledger)  # type: ignore[arg-type]
    report = advisor.analyze(source)
    usage = report.llm_usage["weekly_critique"]
    assert usage["reason_code"] == "MODEL_ATTEMPT_ALREADY_RESERVED"
    assert usage["generation_requests"] == 1
    assert usage["generation_usage_status"] == "INCOMPLETE"
    assert usage["ledger_output_tokens"] == 16000
    assert "1 paid generation(s) were spent" in report.weekly_critique["assessment"]
    # The deterministic daily fallback reads the same ledger for its own key.
    assert report.input_budget["generation_requests"] == 0
    assert report.input_budget["generation_usage_status"] == "NOT_SENT"
    ledger.spent_by_key[("advisor", f"advisor:{identity}:anthropic")] = {
        "generation_requests": 1, "status": "INCOMPLETE",
        "input_tokens": 20000, "output_tokens": 8000}
    report = advisor.analyze(source)
    assert report.input_budget["generation_requests"] == 1
    assert report.input_budget["generation_usage_status"] == "INCOMPLETE"


def test_unavailable_cadence_still_writes_the_llm_daily_report() -> None:
    source = _weekly_source()
    source = replace(source, facts={**source.facts, "weekly_review": {
        "cadence": {"status": "UNAVAILABLE", "reason": "SIGNAL_SESSION_CLOSE_UNVERIFIED"}}})
    advisor, messages = _friday([_text_message(_report_json())])
    report = advisor.analyze(source)
    assert len(messages.calls) == 1 and report.model == "claude-fable-5-2"
    assert report.weekly_critique["verdict"] == "INCONCLUSIVE"
    assert "SIGNAL_SESSION_CLOSE_UNVERIFIED" in report.weekly_critique["assessment"]
    assert report.llm_usage["weekly_critique"]["generation_requests"] == 0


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
        assert canary.advisor_route == LLMRoute("anthropic", "claude-opus-5-5", "medium", 80000)
        assert canary._critique_route == LLMRoute("anthropic", "claude-fable-5-2", "high", 64000)
        assert canary._purpose == "advisor-canary"
        assert canary._critique_purpose == "weekly-critique-canary"
        assert canary._critique_max_output_tokens == 16000
        assert canary._max_output_tokens == 8000
        assert primary._critique_max_output_tokens == 8000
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
    assert route is not None and route.max_input_tokens == 80000
    anthropic_budget = _LimitBudget(20_000)
    messages = FakeMessages(_message(content=[anthropic_text(json.dumps(_report_json()))]))
    advisor = LLMAdvisorClient(
        advisor=AnthropicClient(sdk_client=FakeSDK(messages), input_budget=anthropic_budget),
        advisor_route=route, max_output_tokens=8000, key_suffix=":anthropic")
    passed = advisor.analyze(source)
    assert anthropic_budget.limits == [80000]
    assert passed.provider == "anthropic" and passed.model == "claude-opus-5-5"
    assert passed.input_budget is not None
    assert passed.input_budget["counted_input_tokens"] == 20_000
    assert passed.input_budget["hard_limit"] == 80000


def test_fallback_report_records_the_route_cap() -> None:
    advisor = LLMAdvisorClient(advisor=_ReasonClient("input_budget", "INPUT_BUDGET_EXCEEDED"),
                               advisor_route=replace(ADVISOR, max_input_tokens=32000),
                               max_output_tokens=8000)
    report = advisor.analyze(_source())
    assert report.input_budget is not None and report.input_budget["hard_limit"] == 32000
