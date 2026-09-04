from __future__ import annotations

import uuid
from datetime import UTC, datetime

from swing_trading_assistant.config import Settings
from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS
from swing_trading_assistant.strategy.governance import (
    BOOTSTRAP_MINIMUM_EVALUATED_SYMBOLS,
    BOOTSTRAP_MINIMUM_HISTORY_SYMBOLS,
    run_hypothesis_cycle,
)
from swing_trading_assistant.strategy.hypothesis import (
    HypothesisInput,
    ParameterChange,
    StrategyHypothesis,
)

NOW = datetime(2026, 9, 4, 7, 0, tzinfo=UTC)


def _settings(*, enabled: bool = True) -> Settings:
    return Settings.from_env(
        {
            "OPENAI_API_KEY": "configured",
            "OPENAI_RESEARCH_ENABLED": "true",
            "ADVISOR_ANALYSIS_ENABLED": "true",
            "STRATEGY_HYPOTHESIS_ENABLED": "true" if enabled else "false",
        }
    )


def _source() -> HypothesisInput:
    return HypothesisInput(
        source_report_id=uuid.uuid4(),
        source_report_hash="a" * 64,
        source_set_hash="b" * 64,
        base_strategy_id="champion_trend_pullback",
        base_strategy_version="1.1.0",
        base_parameter_hash="c" * 64,
        base_parameters=DEFAULT_PARAMETERS,
        evidence={"sample_sufficient": True},
    )


def _hypothesis() -> StrategyHypothesis:
    parameters = DEFAULT_PARAMETERS.from_mapping(
        {**DEFAULT_PARAMETERS.as_json_value(), "pullback_depth_max": "0.12"}
    )
    return StrategyHypothesis(
        schema_version="1.0",
        family="trend_pullback_v1",
        base_strategy_id="champion_trend_pullback",
        base_strategy_version="1.1.0",
        base_parameter_hash="c" * 64,
        thesis="Test a bounded wider pullback.",
        evidence_references=("rejection summary",),
        changes=(
            ParameterChange(
                "pullback_depth_max",
                "0.10",
                "0.12",
                "Test deterministic rejected evidence.",
            ),
        ),
        parameters=parameters,
        expected_effect="More eligible setups.",
        falsification_criteria=("No walk-forward improvement.",),
        known_risks=("Deeper pullbacks may fail.",),
        response_id="resp_governance",
        model="gpt-5.6-sol",
        input_tokens=10,
        output_tokens=20,
    )


class _Repository:
    def __init__(self, source: HypothesisInput | None, *, created: bool = True) -> None:
        self.source = source
        self.created = created
        self.persisted = False

    def next_input(self, *, prompt_version: str) -> HypothesisInput | None:
        assert prompt_version
        return self.source

    def persist(self, **_: object) -> bool:
        self.persisted = True
        return self.created


class _Client:
    def __init__(self, *, failure: Exception | None = None) -> None:
        self.failure = failure

    def propose(self, source: HypothesisInput) -> StrategyHypothesis:
        assert source.base_strategy_version == "1.1.0"
        if self.failure is not None:
            raise self.failure
        return _hypothesis()


def test_hypothesis_cycle_waits_for_deterministic_sample_gate() -> None:
    repository = _Repository(None)
    result = run_hypothesis_cycle(
        settings=_settings(), repository=repository, client=_Client(), now=NOW
    )

    assert result.status == "IDLE"
    assert result.reason_codes == ("NO_QUALIFIED_HYPOTHESIS_INPUT",)
    assert not repository.persisted


def test_bootstrap_gate_requires_broad_history_and_evaluation_coverage() -> None:
    assert BOOTSTRAP_MINIMUM_HISTORY_SYMBOLS == 50
    assert BOOTSTRAP_MINIMUM_EVALUATED_SYMBOLS == 50


def test_hypothesis_cycle_persists_non_executable_proposal() -> None:
    repository = _Repository(_source())
    result = run_hypothesis_cycle(
        settings=_settings(), repository=repository, client=_Client(), now=NOW
    )

    assert result.status == "COMPLETE"
    assert result.hypothesis_created
    assert result.input_tokens == 10
    assert repository.persisted


def test_hypothesis_cycle_fails_closed_without_leaking_error_text() -> None:
    result = run_hypothesis_cycle(
        settings=_settings(),
        repository=_Repository(_source()),
        client=_Client(failure=RuntimeError("secret-value")),
        now=NOW,
    )

    assert result.status == "FAILED_CLOSED"
    assert result.reason_codes == ("STRATEGY_HYPOTHESIS_RUNTIMEERROR",)


def test_hypothesis_cycle_can_be_disabled_independently() -> None:
    repository = _Repository(_source())
    result = run_hypothesis_cycle(
        settings=_settings(enabled=False),
        repository=repository,
        client=_Client(),
        now=NOW,
    )

    assert result.status == "IDLE"
    assert result.reason_codes == ("STRATEGY_HYPOTHESIS_DISABLED",)
    assert not repository.persisted
