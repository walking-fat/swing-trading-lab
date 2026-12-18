"""Database-backed Paper strategy authority and deterministic activation boundary."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class EvaluationOnlyRelease:
    """W-47 Part B (B-1): the FROZEN identity, read for nonexecuting evaluation only.

    A reading, not authority: nothing that publishes, claims or promotes accepts it (the
    publication, claim and promotion signatures take ``StrategyRelease``), and the
    evaluation-only persistence branch checks the identity again under the activation
    lock. ``entry_authority`` is always False.
    """

    release: StrategyRelease
    activation_event_id: uuid.UUID
    reason_codes: tuple[str, ...]
    entry_authority: bool = False

    def __post_init__(self) -> None:
        if self.entry_authority is not False:
            raise ValueError("An evaluation-only release never carries entry authority.")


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

    def evaluation_release(self) -> EvaluationOnlyRelease | None:
        """The latest row's identity when it is FROZEN, else None (B-1).

        The same version, parameter hash and code hash validation as an active release
        (``_release_from_authority_row`` lines below), applied to the FROZEN row; an
        inconsistent identity raises, so nothing is evaluated under it.
        """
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
                        SELECT latest.id AS activation_event_id, latest.action,
                               latest.paper_authority, latest.live_authority,
                               latest.reason_codes,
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
        if row is None or row["action"] != "FROZEN":
            return None
        if row["paper_authority"] is not False:
            raise RuntimeError("A FROZEN activation row unexpectedly grants Paper authority.")
        values = dict(row)
        release = _release_from_authority_row(
            {**values, "action": "PROMOTED", "paper_authority": True}
        )
        codes = row["reason_codes"]
        return EvaluationOnlyRelease(
            release=release,
            activation_event_id=uuid.UUID(str(row["activation_event_id"])),
            reason_codes=tuple(str(code) for code in codes) if isinstance(codes, list) else (),
        )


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
