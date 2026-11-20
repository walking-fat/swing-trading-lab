import pytest

from swing_trading_assistant.strategy.activation import (
    PaperStrategyAuthorityFrozen,
    PaperStrategyFrozen,
    _release_from_authority_row,
)
from swing_trading_assistant.strategy.champion_v1 import (
    DEFAULT_PARAMETERS,
    PARAMETER_SCHEMA_VERSION,
)
from swing_trading_assistant.strategy.champion_v1.identity import (
    CODE_HASH,
    PARAMETER_HASH,
    STRATEGY_ID,
    STRATEGY_VERSION,
)


def _row() -> dict[str, object]:
    return {
        "action": "BASELINE",
        "paper_authority": True,
        "live_authority": False,
        "strategy_id": STRATEGY_ID,
        "version": STRATEGY_VERSION,
        "parameter_hash": PARAMETER_HASH,
        "stored_parameter_hash": PARAMETER_HASH,
        "code_hash": CODE_HASH,
        "schema_version": PARAMETER_SCHEMA_VERSION,
        "family": "trend_pullback_v1",
        "parameters": DEFAULT_PARAMETERS.as_json_value(),
    }


def test_paper_authority_hydrates_exact_release_without_live_authority() -> None:
    release = _release_from_authority_row(_row())

    assert release.version == STRATEGY_VERSION
    assert release.parameters == DEFAULT_PARAMETERS


def test_frozen_paper_authority_fails_closed() -> None:
    row = _row()
    row["action"] = "FROZEN"
    row["paper_authority"] = False

    with pytest.raises(PaperStrategyAuthorityFrozen):
        _release_from_authority_row(row)


def test_research_only_exit_policy_is_not_a_governor_freeze() -> None:
    from dataclasses import replace

    from swing_trading_assistant.strategy.exit_policy import TRAILING_V2_POLICY

    parameters = replace(DEFAULT_PARAMETERS, exit_policy=TRAILING_V2_POLICY)
    row = _row()
    row.update(action="PROMOTED", parameters=parameters.as_json_value(), version="v",
               parameter_hash=parameters.parameter_hash,
               stored_parameter_hash=parameters.parameter_hash)

    with pytest.raises(PaperStrategyFrozen, match="research-only") as raised:
        _release_from_authority_row(row)
    assert not isinstance(raised.value, PaperStrategyAuthorityFrozen)


@pytest.mark.parametrize("field,value", (("live_authority", True), ("code_hash", "0" * 64)))
def test_paper_authority_rejects_live_or_mismatched_identity(
    field: str, value: object
) -> None:
    row = _row()
    row[field] = value

    with pytest.raises(RuntimeError):
        _release_from_authority_row(row)
