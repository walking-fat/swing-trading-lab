"""Explicit research requests with durable waiting; never automatically activate."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.strategy import promotion
from swing_trading_assistant.strategy.champion_v1.identity import STRATEGY_ID

VERSION = "research-conditional-hold-v1"
APPROVAL_PREFIX = "owner-conditional-hold-v1:"


def activate_conditional_hold_research(
    factory: sessionmaker[Session],
    *,
    now: datetime,
    approval_reference: str,
    expected_base_version: str,
    expected_base_parameter_hash: str,
    execute: bool = False,
    preserve_existing_contracts: bool = False,
) -> promotion.StrategyActivationCycleResult:
    """Preflight is read-only; execution records waiting or safely activates.

    Waiting requests never liquidate or resume automatically. Explicit repeat is
    required; both locks and fresh portfolio safety are checked on every repeat.
    """
    promotion._require_aware(now)
    if (
        not approval_reference.startswith(APPROVAL_PREFIX)
        or len(approval_reference) <= len(APPROVAL_PREFIX)
        or len(approval_reference) > 128
        or any(not (c.isascii() and (c.isalnum() or c in "-_.:")) for c in approval_reference)
    ):
        raise ValueError("A distinct bounded conditional-hold owner approval is required.")
    if (
        expected_base_version != promotion.RESEARCH_VERSION
        or expected_base_parameter_hash != promotion.RESEARCH_PARAMETERS.parameter_hash
    ):
        raise ValueError("Conditional hold requires the exact shallow research base identity.")
    parameters = replace(promotion.RESEARCH_PARAMETERS, exit_policy="conditional-hold-v1")
    occurred_at = now.astimezone(UTC)
    provenance = {
        "approval_reference": approval_reference,
        "base_strategy_version": expected_base_version,
        "base_parameter_hash": expected_base_parameter_hash,
        "target_strategy_version": VERSION,
        "target_parameter_hash": parameters.parameter_hash,
        "parameters": parameters.as_json_value(),
        "qualification": "UNPROVEN_OWNER_AUTHORIZED_RESEARCH",
        "paper_authority": False,
        "live_authority": False,
    }
    if preserve_existing_contracts:
        # Provenance marker only (request-hash compatible with the 2026-09-28
        # activation); it also keeps unsubmitted old-version plans unretired.
        provenance["transition_contract"] = "paper-exit-policy-only-mixed-v1"
        provenance["existing_contracts"] = "PRESERVE_IMMUTABLE"
    request_hash = promotion._hash_json(provenance)
    provenance["request_hash"] = request_hash
    with factory.begin() as session:
        for lock in ("paper-strategy-activation", "portfolio-entry-claim:CHAMPION_PAPER"):
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": lock}
            )
        active = promotion._latest_activation(session)
        if active is None:
            raise RuntimeError("Existing Paper authority is required.")
        promotion._validate_active_identity(active)
        if active["version"] == VERSION and active["action"] == "EXPERIMENTAL":
            if active["parameter_hash"] != parameters.parameter_hash:
                raise RuntimeError("Conditional hold identity is inconsistent.")
            bound_request: bool = session.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM audit_events WHERE "
                    "action='CONDITIONAL_HOLD_RESEARCH_AUTHORIZED' "
                    "AND idempotency_key=:key AND event_data->>'request_hash'=:hash)"
                ),
                {"key": f"conditional-hold-activated:{request_hash}", "hash": request_hash},
            ).scalar_one()
            if bound_request is not True:
                raise RuntimeError("Active research belongs to a different approval request.")
            return promotion.StrategyActivationCycleResult(
                "IDLE",
                ("CONDITIONAL_HOLD_ALREADY_ACTIVE",),
                action="EXPERIMENTAL",
                strategy_version=VERSION,
            )
        if (
            active["version"] != expected_base_version
            or active["parameter_hash"] != expected_base_parameter_hash
            or active["action"] != "EXPERIMENTAL"
        ):
            raise RuntimeError("Paper authority changed; request must be reviewed again.")
        if session.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM strategy_versions "
                "WHERE strategy_id=:strategy AND version=:version)"
            ),
            {"strategy": STRATEGY_ID, "version": VERSION},
        ).scalar_one():
            raise RuntimeError("This research version already ran; cannot restart it.")
        # One generic gate: open positions keep their immutable plan contracts.
        reasons = promotion._switch_safety_reasons(session, now=occurred_at)
        if reasons:
            if execute:
                waiting = {
                    **provenance,
                    "status": "WAITING_SAFE_WINDOW",
                    "reason_codes": list(reasons),
                    "automatic_retry": False,
                }
                promotion._append_audit(
                    session,
                    action="CONDITIONAL_HOLD_WAITING_SAFE_WINDOW",
                    entity_type="paper_research_request",
                    entity_id=uuid.uuid5(promotion.ACTIVATION_NAMESPACE, request_hash),
                    event_data=waiting,
                    idempotency_key=f"conditional-hold-wait:{request_hash}",
                    now=occurred_at,
                )
            return promotion.StrategyActivationCycleResult(
                "WAITING_SAFE_WINDOW", reasons, strategy_version=VERSION
            )
        if not execute:
            return promotion.StrategyActivationCycleResult(
                "READY", ("CONDITIONAL_HOLD_PREFLIGHT_ONLY",), strategy_version=VERSION
            )
        result, activation_id = promotion._activate_parameters(
            session,
            active=active,
            parameters=parameters,
            hypothesis_id=None,
            source_trial_id=None,
            evidence_hash=request_hash,
            reason_code="OWNER_AUTHORIZED_UNPROVEN_PAPER_RESEARCH",
            now=occurred_at,
            assessment=None,
            version=VERSION,
            activation_action="EXPERIMENTAL",
            retire_unsubmitted=not preserve_existing_contracts,
        )
        promotion._append_audit(
            session,
            action="CONDITIONAL_HOLD_RESEARCH_AUTHORIZED",
            entity_type="paper_strategy_activation",
            entity_id=activation_id,
            event_data={**provenance, "paper_authority": True, "status": "COMPLETE"},
            idempotency_key=f"conditional-hold-activated:{request_hash}",
            now=occurred_at,
        )
        return result
