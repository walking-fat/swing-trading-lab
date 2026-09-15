from __future__ import annotations

import json
import uuid
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from swing_trading_assistant.config import Settings
from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS
from swing_trading_assistant.strategy.governance import (
    BOOTSTRAP_MINIMUM_HISTORY_SYMBOLS,
    PostgresHypothesisRepository,
    _prior_parameter_trial_evidence,
    run_hypothesis_cycle,
)
from swing_trading_assistant.strategy.hypothesis import (
    HypothesisInput,
    ParameterChange,
    StrategyHypothesis,
)
from swing_trading_assistant.strategy.signal_starvation import (
    EARLY_DIAGNOSTIC_SIGNAL_STARVATION_SESSIONS,
    MINIMUM_SIGNAL_STARVATION_SESSIONS,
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
        evidence={
            "deterministic_sample_gate": {
                "mode": "ELAPSED_EVIDENCE",
                "elapsed_sample_sufficient": True,
            }
        },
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
        self.duplicate_attempt_recorded = False

    def next_input(self, *, prompt_version: str) -> HypothesisInput | None:
        assert prompt_version
        return self.source

    def persist(self, **values: object) -> bool:
        self.persisted = True
        self.persisted_values = values
        return self.created

    def record_duplicate_parameter_attempt(self, **_: object) -> None:
        self.duplicate_attempt_recorded = True


class _Client:
    def __init__(self, *, failure: Exception | None = None) -> None:
        self.failure = failure

    def propose(self, source: HypothesisInput) -> StrategyHypothesis:
        assert source.base_strategy_version == "1.1.0"
        if self.failure is not None:
            raise self.failure
        return _hypothesis()


class _ScalarResult:
    def __init__(self, value: bool) -> None:
        self.value = value

    def scalar_one(self) -> bool:
        return self.value


class _DuplicatePersistSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def execute(self, statement: object, parameters: object = None) -> _ScalarResult:
        self.calls.append((str(statement), parameters))
        return _ScalarResult(len(self.calls) == 2)


class _DuplicatePersistFactory:
    def __init__(self, session: _DuplicatePersistSession) -> None:
        self.session = session

    def begin(self) -> nullcontext[_DuplicatePersistSession]:
        return nullcontext(self.session)


def test_hypothesis_cycle_waits_for_deterministic_sample_gate() -> None:
    repository = _Repository(None)
    result = run_hypothesis_cycle(
        settings=_settings(), repository=repository, client=_Client(), now=NOW
    )

    assert result.status == "IDLE"
    assert result.reason_codes == ("NO_QUALIFIED_HYPOTHESIS_INPUT",)
    assert not repository.persisted


def test_completed_source_guard_survives_prompt_or_model_migration() -> None:
    session = Mock()
    session.execute.return_value.mappings.return_value.one_or_none.return_value = None
    repository = PostgresHypothesisRepository(Mock(return_value=nullcontext(session)))
    assert repository.next_input(prompt_version="new-prompt") is None
    statement = str(session.execute.call_args.args[0])
    completed_guard = statement.split("WHERE NOT EXISTS (", 1)[1].split(
        "AND NOT EXISTS (", 1,
    )[0]
    assert "hypothesis.source_report_id = report.id" in completed_guard
    assert "hypothesis.prompt_version" not in completed_guard
    assert "hypothesis.model" not in completed_guard


@pytest.mark.parametrize("reason", ["COUNT_UNAVAILABLE", "INPUT_BUDGET_EXCEEDED"])
def test_hypothesis_cycle_preserves_budget_failure_reason(reason: str) -> None:
    from swing_trading_assistant.token_budget import InputBudgetError

    repository = _Repository(_source())
    result = run_hypothesis_cycle(
        settings=_settings(), repository=repository,
        client=_Client(failure=InputBudgetError(reason)), now=NOW,
    )
    assert result.status == "FAILED_CLOSED"
    assert result.reason_codes == (reason,)
    assert not repository.persisted


def test_bootstrap_gate_requires_broad_history_and_ten_complete_sessions() -> None:
    assert BOOTSTRAP_MINIMUM_HISTORY_SYMBOLS == 50
    assert EARLY_DIAGNOSTIC_SIGNAL_STARVATION_SESSIONS == 5
    assert MINIMUM_SIGNAL_STARVATION_SESSIONS == 10


def test_same_generation_openai_evidence_hides_holdout_results() -> None:
    evidence = _prior_parameter_trial_evidence(
        [
            {
                "parameters": DEFAULT_PARAMETERS.as_json_value(),
                "trial_attempted": True,
                "trial_status": "QUALIFIED",
                "trial_reason_codes": ["HOLDOUT_SECRET_RESULT"],
                "data_cutoff": "2026-09-04",
            }
        ],
        current_generation_cutoff="2026-09-04",
    )

    assert evidence == [
        {
            "parameter_hash": DEFAULT_PARAMETERS.parameter_hash,
            "parameters": DEFAULT_PARAMETERS.as_json_value(),
            "trial_attempted": True,
            "same_generation": True,
        }
    ]


def test_prior_generation_verdict_can_inform_next_generation() -> None:
    evidence = _prior_parameter_trial_evidence(
        [
            {
                "parameters": DEFAULT_PARAMETERS.as_json_value(),
                "trial_attempted": True,
                "trial_status": "INCOMPLETE",
                "trial_reason_codes": ["INSUFFICIENT_HOLDOUT_TRADES"],
                "data_cutoff": "2026-09-03",
            }
        ],
        current_generation_cutoff="2026-09-04",
    )

    assert evidence[0]["same_generation"] is False
    assert evidence[0]["prior_generation_status"] == "INCOMPLETE"
    assert evidence[0]["prior_generation_reason_codes"] == ["INSUFFICIENT_HOLDOUT_TRADES"]


def test_hypothesis_cycle_persists_non_executable_proposal() -> None:
    repository = _Repository(_source())
    result = run_hypothesis_cycle(
        settings=_settings(), repository=repository, client=_Client(), now=NOW
    )

    assert result.status == "COMPLETE"
    assert result.hypothesis_created
    assert result.input_tokens == 10
    assert repository.persisted


def test_hypothesis_persistence_uses_effective_strategy_effort() -> None:
    repository = _Repository(_source())
    settings = replace(
        _settings(),
        openai_reasoning_effort="high",
        openai_advisor_reasoning_effort="medium",
        openai_strategy_reasoning_effort="low",
    )
    result = run_hypothesis_cycle(
        settings=settings, repository=repository, client=_Client(), now=NOW
    )
    assert result.status == "COMPLETE"
    assert repository.persisted_values["reasoning_effort"] == "low"
    assert settings.effective_advisor_reasoning_effort == "medium"


def test_hypothesis_runtime_passes_isolated_model_effort_and_output_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from swing_trading_assistant.strategy import governance

    observed: dict[str, object] = {}

    def client(api_key: str, **kwargs: object) -> object:
        assert api_key == "configured"
        observed.update(kwargs)
        return object()

    monkeypatch.setattr(governance, "OpenAIHypothesisClient", client)
    governance.build_hypothesis_runtime(replace(
        _settings(),
        openai_strategy_model="gpt-6-astra",
        openai_advisor_model="gpt-5.6-terra",
        openai_reasoning_effort="high",
        openai_strategy_reasoning_effort="low",
        openai_advisor_reasoning_effort="medium",
    ))
    assert observed["model"] == "gpt-6-astra"
    assert observed["reasoning_effort"] == "low"
    assert observed["max_output_tokens"] == 24000


def test_hypothesis_cycle_suppresses_an_already_tried_parameter_set() -> None:
    source = _source()
    hypothesis = _hypothesis()
    source = HypothesisInput(
        source_report_id=source.source_report_id,
        source_report_hash=source.source_report_hash,
        source_set_hash=source.source_set_hash,
        base_strategy_id=source.base_strategy_id,
        base_strategy_version=source.base_strategy_version,
        base_parameter_hash=source.base_parameter_hash,
        base_parameters=source.base_parameters,
        evidence={
            "deterministic_sample_gate": {
                "tried_parameter_hashes": [hypothesis.parameters.parameter_hash]
            }
        },
    )
    repository = _Repository(source)

    result = run_hypothesis_cycle(
        settings=_settings(), repository=repository, client=_Client(), now=NOW
    )

    assert result.status == "IDLE"
    assert result.reason_codes == ("HYPOTHESIS_PARAMETERS_ALREADY_TRIED",)
    assert not repository.persisted
    assert repository.duplicate_attempt_recorded


def test_concurrent_parameter_duplicate_is_consumed_by_append_only_audit() -> None:
    session = _DuplicatePersistSession()
    repository = PostgresHypothesisRepository(  # type: ignore[arg-type]
        _DuplicatePersistFactory(session)
    )

    created = repository.persist(
        source=_source(),
        hypothesis=_hypothesis(),
        reasoning_effort="medium",
        prompt_version="trend-pullback-hypothesis-v1",
        created_at=NOW,
    )

    assert not created
    assert len(session.calls) == 3
    assert "STRATEGY_HYPOTHESIS_DUPLICATE_SUPPRESSED" in session.calls[-1][0]
    parameters = session.calls[-1][1]
    assert isinstance(parameters, dict)
    event_data = json.loads(parameters["event_data"])
    assert event_data["evidence_mode"] == "ELAPSED_EVIDENCE"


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
