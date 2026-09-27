from __future__ import annotations

import json
import uuid
from unittest.mock import Mock

import httpx

from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS
from swing_trading_assistant.strategy.hypothesis import (
    HYPOTHESIS_FAMILY,
    HYPOTHESIS_PROMPT_VERSION,
    HypothesisError,
    HypothesisInput,
    OpenAIHypothesisClient,
)


def _source() -> HypothesisInput:
    return HypothesisInput(
        source_report_id=uuid.UUID("ee2f0633-d630-4e2d-b333-c5208b32b876"),
        source_report_hash="a" * 64,
        source_set_hash="b" * 64,
        base_strategy_id="champion_trend_pullback",
        base_strategy_version="1.1.0",
        base_parameter_hash="c" * 64,
        base_parameters=DEFAULT_PARAMETERS,
        evidence={"closed_paper_trades": 32, "sample_sufficient": True},
    )


def _proposal() -> dict[str, object]:
    parameters = DEFAULT_PARAMETERS.as_json_value()
    parameters["pullback_depth_max"] = "0.12"
    return {
        "schema_version": "1.0",
        "family": HYPOTHESIS_FAMILY,
        "base_strategy_id": "champion_trend_pullback",
        "base_strategy_version": "1.1.0",
        "base_parameter_hash": "c" * 64,
        "thesis": "A slightly wider pullback window may retain valid trends.",
        "evidence_references": ["rejection_summary.PULLBACK_DEPTH_OUT_OF_RANGE"],
        "changes": [
            {
                "field": "pullback_depth_max",
                "from_value": "0.10",
                "to_value": "0.12",
                "rationale": "Observed rejected candidates can be tested deterministically.",
            }
        ],
        "parameters": parameters,
        "expected_effect": "Increase evaluated setups without weakening portfolio limits.",
        "falsification_criteria": ["Walk-forward average R fails to improve."],
        "known_risks": ["Deeper pullbacks may represent broken trends."],
    }


def _client(proposal: dict[str, object], observed: dict[str, object]) -> OpenAIHypothesisClient:
    def handler(request: httpx.Request) -> httpx.Response:
        observed["payload"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "resp_hypothesis",
                "model": "gpt-5.6-sol",
                "status": "completed",
                "output_text": json.dumps(proposal),
                "usage": {"input_tokens": 500, "output_tokens": 200},
            },
        )

    return OpenAIHypothesisClient(
        "not-a-real-key",
        model="gpt-5.6-sol",
        reasoning_effort="medium",
        max_output_tokens=4_000,
        base_url="https://api.openai.com/v1",
        input_budget=Mock(require=Mock(return_value=500)),
        transport=httpx.MockTransport(handler),
    )


def test_openai_hypothesis_is_no_tool_bounded_and_identity_checked() -> None:
    observed: dict[str, object] = {}
    client = _client(_proposal(), observed)
    try:
        hypothesis = client.propose(_source())
    finally:
        client.close()

    payload = observed["payload"]
    assert isinstance(payload, dict)
    assert payload["tools"] == []
    assert payload["tool_choice"] == "none"
    assert payload["store"] is False
    assert payload["text"]["format"]["strict"] is True
    assert HYPOTHESIS_PROMPT_VERSION == "bounded-trend-pullback-hypothesis-v3"
    assert hypothesis.parameters.pullback_depth_max.as_tuple().exponent == -2
    assert hypothesis.changes[0].field == "pullback_depth_max"
    assert hypothesis.hypothesis_hash == hypothesis.hypothesis_hash


def test_hypothesis_rejects_identity_mismatch() -> None:
    proposal = _proposal()
    proposal["base_strategy_version"] = "untrusted"
    client = _client(proposal, {})
    try:
        try:
            client.propose(_source())
        except HypothesisError as error:
            assert "base identity" in str(error)
        else:
            raise AssertionError("A hypothesis cannot change its base identity")
    finally:
        client.close()


def test_hypothesis_rejects_undeclared_or_out_of_envelope_changes() -> None:
    for mutate in ("missing_change", "outside_envelope", "no_change"):
        proposal = _proposal()
        parameters = proposal["parameters"]
        assert isinstance(parameters, dict)
        if mutate == "missing_change":
            proposal["changes"] = []
        elif mutate == "outside_envelope":
            parameters["pullback_depth_max"] = "0.99"
        else:
            proposal["parameters"] = DEFAULT_PARAMETERS.as_json_value()
        client = _client(proposal, {})
        try:
            try:
                client.propose(_source())
            except HypothesisError:
                pass
            else:
                raise AssertionError("An unbounded or inconsistent hypothesis was accepted")
        finally:
            client.close()


def test_exit_policy_experiment_keeps_identical_entry_parameters():
    from swing_trading_assistant.strategy.hypothesis import validate_hypothesis

    proposal = _proposal()
    proposal["parameters"] = {**DEFAULT_PARAMETERS.as_json_value(),
                              "exit_policy": "conditional-hold-v1"}
    proposal["changes"] = [{"field": "exit_policy", "from_value": "fixed-10-v1",
                            "to_value": "conditional-hold-v1", "rationale": "Same entry replay"}]
    response = {"id": "exit-test", "model": "test", "usage": {
        "input_tokens": 10, "output_tokens": 10}}
    hypothesis = validate_hypothesis(proposal, source=_source(), response_body=response)
    assert hypothesis.parameters.changed_fields(DEFAULT_PARAMETERS) == ("exit_policy",)
    assert "exit_policy" not in DEFAULT_PARAMETERS.as_json_value()
    proposal["parameters"]["pullback_depth_max"] = "0.12"
    import pytest
    with pytest.raises(HypothesisError, match="identical entry"):
        validate_hypothesis(proposal, source=_source(), response_body=response)
