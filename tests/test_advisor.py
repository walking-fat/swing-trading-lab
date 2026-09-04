from __future__ import annotations

import json
from datetime import UTC, date, datetime

import httpx

from swing_trading_assistant.advisor import (
    AdvisorError,
    AdvisorInput,
    AdvisorReport,
    CandidateNote,
    OpenAIAdvisorClient,
    run_advisor_cycle,
)
from swing_trading_assistant.config import Settings

NOW = datetime(2026, 9, 3, 21, 0, tzinfo=UTC)


def _facts(*, sufficient: bool = False) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "signal_session": "2026-09-02",
        "as_of": "2026-09-03T20:00:00Z",
        "detail_set_scope": {
            "candidate_evaluations": {
                "scope": "current_signal_session",
                "complete": True,
                "count": 2,
            },
            "published_plans": {
                "scope": "current_signal_session",
                "complete": True,
                "count": 1,
            },
        },
        "paper_activity": {
            "scope_definition": {
                "current_signal_session": "2026-09-02",
                "lifetime_snapshot_at": "2026-09-03T20:00:00Z",
            },
            "current_signal_session": {"evaluations": 2, "plans": 1},
            "lifetime_snapshot": {"evaluations": 14, "plans": 3},
            "sample_sufficient_for_strategy_change": sufficient,
        },
        "candidate_evaluations": [
            {"symbol": "VGT", "deterministic_status": "ACCEPTED"},
            {"symbol": "SPY", "deterministic_status": "REJECTED"},
        ],
        "rejected_candidates": [
            {
                "symbol": "SPY",
                "rejection_reasons": ["NO_SETUP"],
            }
        ],
        "rejection_summary": {"total": 1, "reason_counts": {"NO_SETUP": 1}},
    }


def _source(*, sufficient: bool = False) -> AdvisorInput:
    return AdvisorInput(
        signal_session=date(2026, 9, 2),
        as_of=datetime(2026, 9, 3, 20, 0, tzinfo=UTC),
        strategy_id="champion_trend_pullback",
        strategy_version="1.0.0",
        source_set_hash="a" * 64,
        facts=_facts(sufficient=sufficient),
    )


def _report_json(*, sufficient: bool = False) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "signal_session": "2026-09-02",
        "as_of": "2026-09-03T20:00:00Z",
        "executive_summary": "One deterministic setup was published.",
        "paper_activity_summary": "No Paper fill has occurred yet.",
        "candidate_notes": [
            {
                "symbol": "VGT",
                "deterministic_status": "ACCEPTED",
                "observation": "The rules accepted this setup.",
                "uncertainties": ["No fill evidence exists."],
            },
            {
                "symbol": "SPY",
                "deterministic_status": "REJECTED",
                "observation": "The deterministic rules rejected this setup.",
                "uncertainties": [],
            },
        ],
        "strategy_observations": ["One session cannot establish expectancy."],
        "risk_observations": ["No real-money execution is authorized."],
        "data_quality_observations": [],
        "next_review_actions": ["Accumulate closed Paper trades."],
        "sample_sufficient_for_strategy_change": sufficient,
        "strategy_change_rationale": "The deterministic sample gate is not met.",
    }


def _settings() -> Settings:
    return Settings.from_env(
        {
            "ADVISOR_ANALYSIS_ENABLED": "true",
            "OPENAI_RESEARCH_ENABLED": "true",
            "OPENAI_API_KEY": "configured",
        }
    )


def test_openai_advisor_uses_strict_no_tool_response_and_validates_identity() -> None:
    observed: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed["payload"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "resp_advisor",
                "model": "gpt-5.6-sol",
                "status": "completed",
                "output_text": json.dumps(_report_json()),
                "usage": {"input_tokens": 300, "output_tokens": 150},
            },
        )

    client = OpenAIAdvisorClient(
        "not-a-real-key",
        model="gpt-5.6-sol",
        reasoning_effort="medium",
        max_output_tokens=2000,
        base_url="https://api.openai.com/v1",
        transport=httpx.MockTransport(handler),
    )
    try:
        report = client.analyze(_source())
    finally:
        client.close()
    payload = observed["payload"]
    assert isinstance(payload, dict)
    assert payload["tools"] == []
    assert payload["tool_choice"] == "none"
    assert payload["store"] is False
    assert payload["text"]["format"]["strict"] is True
    instructions = payload["instructions"]
    assert "never compare a current_signal_session detail count" in instructions
    assert "lifetime_snapshot total" in instructions
    assert "published_plans as the complete plan list" in instructions
    assert report.response_id == "resp_advisor"
    assert report.sample_sufficient_for_strategy_change is False


def test_openai_advisor_cannot_widen_deterministic_sample_gate() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "resp_bad",
                "model": "gpt-5.6-sol",
                "status": "completed",
                "output_text": json.dumps(_report_json(sufficient=True)),
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    client = OpenAIAdvisorClient(
        "unused",
        model="gpt-5.6-sol",
        reasoning_effort="medium",
        max_output_tokens=2000,
        base_url="https://api.openai.com/v1",
        transport=httpx.MockTransport(handler),
    )
    try:
        try:
            client.analyze(_source(sufficient=False))
        except Exception as error:
            assert "sample sufficiency" in str(error)
        else:
            raise AssertionError("Advisor must not widen the deterministic sample gate")
    finally:
        client.close()


class _Repository:
    def __init__(self, source: AdvisorInput | None, created: bool = True) -> None:
        self.source = source
        self.created = created
        self.persisted = False

    def next_input(self, *, model: str, prompt_version: str) -> AdvisorInput | None:
        del model, prompt_version
        return self.source

    def persist(self, **_: object) -> bool:
        self.persisted = True
        return self.created


class _Client:
    def analyze(self, source: AdvisorInput) -> AdvisorReport:
        return AdvisorReport(
            schema_version="1.0",
            signal_session=source.signal_session.isoformat(),
            as_of="2026-09-03T20:00:00Z",
            executive_summary="Summary",
            paper_activity_summary="No fills",
            candidate_notes=(CandidateNote("VGT", "ACCEPTED", "Observed", ()),),
            strategy_observations=(),
            risk_observations=(),
            data_quality_observations=(),
            next_review_actions=(),
            sample_sufficient_for_strategy_change=False,
            strategy_change_rationale="Insufficient sample",
            response_id="resp",
            model="gpt-5.6-sol",
            input_tokens=10,
            output_tokens=20,
        )

    def close(self) -> None:
        return None


class _FailingClient:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def analyze(self, source: AdvisorInput) -> AdvisorReport:
        del source
        raise self.error

    def close(self) -> None:
        return None


def test_cycle_is_idempotent_and_sanitizes_failures() -> None:
    repository = _Repository(_source())
    complete = run_advisor_cycle(
        settings=_settings(), repository=repository, client=_Client(), now=NOW
    )
    assert complete.status == "COMPLETE"
    assert complete.report_created is True
    assert repository.persisted is True

    idle = run_advisor_cycle(
        settings=_settings(), repository=_Repository(None), client=_Client(), now=NOW
    )
    assert idle.status == "IDLE"
    assert idle.reason_codes == ("NO_UNANALYZED_SESSION",)

    token_limited = run_advisor_cycle(
        settings=_settings(),
        repository=_Repository(_source()),
        client=_FailingClient(
            AdvisorError("OpenAI advisor response exceeded its output-token limit.")
        ),
        now=NOW,
    )
    assert token_limited.status == "FAILED_CLOSED"
    assert token_limited.reason_codes == ("ADVISOR_RESPONSE_TOKEN_LIMIT",)

    unknown = run_advisor_cycle(
        settings=_settings(),
        repository=_Repository(_source()),
        client=_FailingClient(RuntimeError("sensitive internal detail")),
        now=NOW,
    )
    assert unknown.reason_codes == ("ADVISOR_CYCLE_FAILED",)
