from __future__ import annotations

import uuid

import pytest

from swing_trading_assistant.strategy.champion_v1 import DEFAULT_PARAMETERS
from swing_trading_assistant.strategy.hypothesis import (
    HypothesisError,
    HypothesisInput,
    tried_parameter_hashes,
)


def _source(evidence: dict[str, object]) -> HypothesisInput:
    return HypothesisInput(
        source_report_id=uuid.uuid4(),
        source_report_hash="a" * 64,
        source_set_hash="b" * 64,
        base_strategy_id="champion_trend_pullback",
        base_strategy_version="1.1.0",
        base_parameter_hash="c" * 64,
        base_parameters=DEFAULT_PARAMETERS,
        evidence=evidence,
    )


def test_tried_parameter_hashes_are_deduplicated() -> None:
    digest = "d" * 64
    source = _source(
        {"deterministic_sample_gate": {"tried_parameter_hashes": [digest, digest]}}
    )

    assert tried_parameter_hashes(source) == frozenset({digest})


def test_malformed_tried_parameter_evidence_fails_closed() -> None:
    for value in ("not-a-list", ["short"], [None]):
        source = _source(
            {"deterministic_sample_gate": {"tried_parameter_hashes": value}}
        )
        with pytest.raises(HypothesisError, match="identities"):
            tried_parameter_hashes(source)
