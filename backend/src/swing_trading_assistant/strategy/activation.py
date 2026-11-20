"""Database-backed Paper strategy authority and deterministic activation boundary."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.strategy.champion_v1.identity import CODE_HASH, STRATEGY_ID
from swing_trading_assistant.strategy.champion_v1.models import (
    PARAMETER_SCHEMA_VERSION,
    TrendPullbackParameters,
)
from swing_trading_assistant.strategy.release import BASELINE_RELEASE, StrategyRelease


class PaperStrategyFrozen(RuntimeError):
    """Raised when the latest immutable authority event blocks Paper planning."""


class PaperStrategyAuthorityFrozen(PaperStrategyFrozen):
    """The latest activation is FROZEN or grants no Paper authority (a governor freeze).

    Only this case is a healthy idle planner; any other block still fails closed.
    """


class PostgresPaperStrategyAuthority:
    """Resolve exactly one active release from the append-only activation journal."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def active_release(self) -> StrategyRelease:
        with self._factory() as session:
            row = (
                session.execute(
                    text(
                        """
                        WITH latest AS (
                          SELECT *
                          FROM paper_strategy_activation_events
                          ORDER BY occurred_at DESC, id DESC
                          LIMIT 1
                        )
                        SELECT latest.action, latest.paper_authority,
                               latest.live_authority,
                               strategy.strategy_id, strategy.version,
                               strategy.parameter_hash, strategy.code_hash,
                               parameters.schema_version, parameters.family,
                               parameters.parameter_hash AS stored_parameter_hash,
                               parameters.parameters
                        FROM latest
                        JOIN strategy_versions strategy
                          ON strategy.id = latest.strategy_version_id
                        JOIN strategy_parameter_sets parameters
                          ON parameters.strategy_version_id = strategy.id
                        """
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return BASELINE_RELEASE
        return _release_from_authority_row(dict(row))


def _release_from_authority_row(row: dict[str, Any]) -> StrategyRelease:
    if row.get("action") == "FROZEN" or not row.get("paper_authority"):
        raise PaperStrategyAuthorityFrozen("Paper strategy authority is frozen.")
    if row.get("live_authority"):
        raise RuntimeError("Paper strategy authority unexpectedly grants Live authority.")
    if row.get("action") not in {"BASELINE", "PROMOTED", "EXPERIMENTAL", "ROLLED_BACK"}:
        raise RuntimeError("Paper strategy activation action is invalid.")
    if (
        row.get("strategy_id") != STRATEGY_ID
        or row.get("code_hash") != CODE_HASH
        or row.get("schema_version") != PARAMETER_SCHEMA_VERSION
        or row.get("family") != "trend_pullback_v1"
        or row.get("parameter_hash") != row.get("stored_parameter_hash")
    ):
        raise RuntimeError("Paper strategy authority identity is inconsistent.")
    values = row.get("parameters")
    if not isinstance(values, dict):
        raise RuntimeError("Paper strategy authority parameters are unavailable.")
    parameters = TrendPullbackParameters.from_mapping(values)
    from swing_trading_assistant.strategy.exit_policy import CHAMPION_ACTIVATABLE_EXIT_POLICIES

    # An executable policy is not automatically a Champion policy: v2 (W-04)
    # runs in Shadow programs only until N-03 terminal qualification exists.
    if parameters.exit_policy not in CHAMPION_ACTIVATABLE_EXIT_POLICIES:
        raise PaperStrategyFrozen("Active exit policy is research-only; planning is blocked.")
    return StrategyRelease(
        strategy_id=str(row["strategy_id"]),
        version=str(row["version"]),
        parameter_hash=str(row["parameter_hash"]),
        code_hash=str(row["code_hash"]),
        parameters=parameters,
    )
