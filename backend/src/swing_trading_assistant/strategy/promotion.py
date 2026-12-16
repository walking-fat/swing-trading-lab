"""Deterministic Paper-only Champion/Challenger activation and rollback."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import Settings
from swing_trading_assistant.paper_performance import (
    PaperPerformanceError,
    PaperPerformanceFill,
    calculate_closed_paper_trade,
)
from swing_trading_assistant.strategy import checkpoint_kill, paper_autopilot
from swing_trading_assistant.strategy.champion_v1.identity import CODE_HASH, STRATEGY_ID
from swing_trading_assistant.strategy.champion_v1.models import (
    PARAMETER_SCHEMA_VERSION,
    TrendPullbackParameters,
)
from swing_trading_assistant.strategy.release import BASELINE_RELEASE
from swing_trading_assistant.strategy.shadow_challenger import (
    GENERATION_SCHEMA_VERSION,
    PRODUCTION_PLANNING_POLICY_HASH,
    PRODUCTION_RISK_ENVELOPE_HASH,
    SHADOW_EVALUATOR_VERSION,
    SHADOW_SCHEMA_VERSION,
    shadow_promotion_link_hash,
)
from swing_trading_assistant.strategy.shadow_generation_manifest import (
    GENERATION_EVALUATOR_VERSION,
)
from swing_trading_assistant.strategy.shadow_repository import QualifiedShadowPromotion
from swing_trading_assistant.strategy.trials import (
    EVALUATOR_VERSION,
    TRIAL_GOVERNANCE_SCHEMA_VERSION,
    is_valid_trial_ordinal,
)

ACTIVATION_NAMESPACE = uuid.UUID("b126d4e8-b04a-4e03-a7ac-5c48b23dfdc1")
MINIMUM_RUNTIME_CLOSED_TRADES = 8
MAXIMUM_ACCEPTABLE_AVERAGE_R = Decimal("-0.25")
MAXIMUM_ACCEPTABLE_DRAWDOWN_R = Decimal("4.00")
MAXIMUM_CONSECUTIVE_LOSSES = 5
MAXIMUM_CHECKPOINT_AGE = timedelta(minutes=10)
RESEARCH_VERSION = "research-shallow-pullback-v1"
RESEARCH_PARAMETERS = replace(BASELINE_RELEASE.parameters, pullback_depth_min=Decimal("0.02"))
# W-27 (owner-delegated, 2026-11-20): a FROZEN release is never rolled back
# automatically; it stays FROZEN until an explicit owner re-activation.
FROZEN_AWAITING_OWNER_REACTIVATION = "FROZEN_AWAITING_OWNER_REACTIVATION"
# W-28: the owner's explicit re-activation of a frozen release (operator-only
# tool, never called by the scheduler). Its activation row also opens the
# runtime guard window of that strategy version.
OWNER_REACTIVATION_REASON = "OWNER_REACTIVATED_FROZEN_PAPER_RELEASE"
OWNER_RESEARCH_REASON = "OWNER_AUTHORIZED_UNPROVEN_PAPER_RESEARCH"
REACTIVATION_NOT_OWNER_RESEARCH = "REACTIVATION_REQUIRES_OWNER_RESEARCH_RELEASE"
REACTIVATION_NOT_EXPERIMENTAL = "REACTIVATION_REQUIRES_EXPERIMENTAL_RELEASE"
REACTIVATION_REFERENCE_ALREADY_USED = "REACTIVATION_APPROVAL_REFERENCE_ALREADY_USED"
REACTIVATION_NO_AUTHORITY = "REACTIVATION_REQUIRES_EXISTING_PAPER_AUTHORITY"
REACTIVATION_NOT_FROZEN = "REACTIVATION_REQUIRES_FROZEN_RELEASE"
REACTIVATION_HARD_FREEZE = "REACTIVATION_REFUSED_ACCOUNT_HARD_FREEZE"
REACTIVATION_IDENTITY_MISMATCH = "REACTIVATION_RELEASE_IDENTITY_MISMATCH"
REACTIVATION_CLOCK_BEFORE_FREEZE = "REACTIVATION_CLOCK_NOT_AFTER_FREEZE"
REACTIVATION_DRAWDOWN_AT_HARD_FREEZE = "REACTIVATION_REFUSED_ACCOUNT_DRAWDOWN_AT_HARD_FREEZE_LEVEL"
REACTIVATION_ALREADY_APPLIED = "OWNER_PAPER_REACTIVATION_ALREADY_APPLIED"
REACTIVATION_PREFLIGHT_ONLY = "OWNER_PAPER_REACTIVATION_PREFLIGHT_ONLY"

# W-36 amendment B (two-model concurrence 2026-12-03, sections 12 and 14 of
# docs/reviews/2026-12-01-paper-evidence-rate.md; owner approved 2026-12-03;
# build note docs/reviews/2026-12-w36b-guard-pause.md). From this New York calendar date of
# the governor's clock, the runtime guard of the version under assessment is
# `paper-runtime-pause-v2`: a performance trip (>= 30 distinct closed plans in the
# window, equally weighted mean realized R <= -0.25) is a timed pause of five
# scheduled signal sessions with an automatic resume for the first two trips; the
# third trip freezes until the owner acts. Before the date every path is
# `paper-runtime-rollback-v1`, exactly as before.
RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION = date(2026, 12, 7)
RUNTIME_GUARD_V1_POLICY_VERSION = "paper-runtime-rollback-v1"
RUNTIME_GUARD_PAUSE_POLICY_VERSION = "paper-runtime-pause-v2"
PAUSE_MINIMUM_CLOSED_PLANS = 30
PAUSE_MAXIMUM_ACCEPTABLE_AVERAGE_R = Decimal("-0.25")
PAUSE_SIGNAL_SESSIONS = 5
AUTOMATIC_RESUME_TRIP_LIMIT = 2
# The scheduled planning cut of signal session S starts at S's close plus this
# delay (plan_only_runtime._BAR_CLOSE_DELAY; equality is pinned by a test).
PLANNING_CUT_DELAY = timedelta(minutes=20)
# Largest gap between consecutive stored sessions the pause schedule accepts
# (a weekend plus a holiday is four days); a larger gap means a missing row.
_MAXIMUM_SESSION_GAP = timedelta(days=5)
PAUSE_TRIGGER_REASON = "PROMOTED_WINDOW_AVERAGE_R_PAUSE_TRIGGER"
RUNTIME_GUARD_TIMED_PAUSE = "PAPER_RUNTIME_GUARD_TIMED_PAUSE"
RUNTIME_GUARD_THIRD_TRIP_FREEZE = "PAPER_RUNTIME_GUARD_THIRD_TRIP_AWAITING_OWNER"
RUNTIME_GUARD_AUTOMATIC_RESUME = "PAPER_RUNTIME_GUARD_AUTOMATIC_RESUME"
RUNTIME_GUARD_PAUSED_AWAITING_RESUME = "PAPER_RUNTIME_GUARD_PAUSED_AWAITING_RESUME"
RESUME_CALENDAR_UNKNOWN = "PAPER_RUNTIME_GUARD_RESUME_CALENDAR_UNKNOWN"
RESUME_IDENTITY_MISMATCH = "PAPER_RUNTIME_GUARD_RESUME_IDENTITY_MISMATCH"
RESUME_PAUSE_RECORD_INVALID = "PAPER_RUNTIME_GUARD_RESUME_PAUSE_RECORD_INVALID"
RESUME_TRIP_LIMIT_REACHED = "PAPER_RUNTIME_GUARD_RESUME_TRIP_LIMIT_REACHED"
RESUME_CLOCK_NOT_AFTER_PAUSE = "PAPER_RUNTIME_GUARD_RESUME_CLOCK_NOT_AFTER_PAUSE"
RESUME_DRAWDOWN_AT_HARD_FREEZE = (
    "PAPER_RUNTIME_GUARD_RESUME_REFUSED_ACCOUNT_DRAWDOWN_AT_HARD_FREEZE_LEVEL"
)
GUARD_PAUSED_AUDIT_ACTION = "PAPER_RUNTIME_GUARD_PAUSED"
GUARD_TRIP_FROZEN_AUDIT_ACTION = "PAPER_RUNTIME_GUARD_TRIP_FROZEN"
GUARD_RESUMED_AUDIT_ACTION = "PAPER_RUNTIME_GUARD_RESUMED"
GUARD_RESUME_DEFERRED_AUDIT_ACTION = "PAPER_RUNTIME_GUARD_RESUME_DEFERRED"
# W-36 B addendum (section 14): E2 (account drawdown above 8 % since the latest
# owner-side authorization) ends a pause as an owner freeze; an unknown E2
# measurement defers the resume. E1 is a reported number under v2.
RUNTIME_GUARD_PAUSE_ENDED_OWNER_FREEZE = "PAPER_RUNTIME_GUARD_PAUSE_ENDED_OWNER_FREEZE"
RESUME_EQUITY_DRAWDOWN_UNKNOWN = "PAPER_RUNTIME_GUARD_RESUME_EQUITY_DRAWDOWN_UNKNOWN"
GUARD_PAUSE_OWNER_FREEZE_AUDIT_ACTION = "PAPER_RUNTIME_GUARD_PAUSE_OWNER_FREEZE"
E1_REPORT_ONLY_MARKER = "REPORT_ONLY_UNDER_PAPER_RUNTIME_PAUSE_V2"
# W-47 Part A (CP1-4, owner 2026-12-12 and 2026-12-14; design
# docs/reviews/2026-12-14-w47-kill-record-design.md). From this New York calendar
# date of the governor's clock, every cycle evaluates the Kill 2 record before any
# pause or resume decision, and a recorded breach appends a FROZEN kill row that no
# automatic path lifts. The placeholder keeps the block off; the coordinator sets
# the real date at release.
CHECKPOINT_KILL_EFFECTIVE_SESSION = date(2026, 12, 16)
REACTIVATION_CHECKPOINT_KILL = "REACTIVATION_REFUSED_CHECKPOINT_KILL"
_NEW_YORK = ZoneInfo("America/New_York")
_EXIT_PURPOSES = frozenset(
    {
        "ENSURE_PROTECTIVE_STOP",
        "EXIT_SUBMIT_MARKET_SELL",
        "EXIT_SUBMIT_STOP_SELL",
        "EXIT_REPLACE_STOP_SELL",
    }
)


@dataclass(frozen=True, slots=True)
class StrategyActivationCycleResult:
    status: str
    reason_codes: tuple[str, ...]
    action: str | None = None
    strategy_version: str | None = None
    trial_hash: str | None = None
    assessment_status: str | None = None


@dataclass(frozen=True, slots=True)
class RuntimeAssessment:
    status: str
    reason_codes: tuple[str, ...]
    evidence_cutoff: datetime
    evidence_hash: str
    metrics: Mapping[str, object]


class PaperStrategyGovernor(Protocol):
    def reconcile(self, *, now: datetime) -> StrategyActivationCycleResult: ...


class QualifiedShadowSource(Protocol):
    def qualified_for_promotion(
        self, *, session: Session, active: Mapping[str, Any], now: datetime
    ) -> QualifiedShadowPromotion | None: ...


class PostgresPaperStrategyGovernor:
    """Serialize one activation decision and preserve every decision fact."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        shadow_repository: QualifiedShadowSource | None = None,
    ) -> None:
        self._factory = factory
        self._shadow_repository = shadow_repository

    def activate_owner_research(
        self, *, now: datetime, approval_reference: str,
        expected_base_version: str, expected_base_parameter_hash: str,
        execute: bool = False,
    ) -> StrategyActivationCycleResult:
        """Explicit one-shot owner authorization, never an earned promotion.

        Only the fixed shallow-pullback experiment is supported. The scheduler
        never invokes this entry point; default preflight performs no writes.
        A previously ended experiment cannot be silently restarted by retrying.
        """
        _require_aware(now)
        _require_approval_reference(approval_reference)
        if (
            expected_base_version != BASELINE_RELEASE.version
            or expected_base_parameter_hash != BASELINE_RELEASE.parameter_hash
        ):
            raise ValueError("Research activation requires the unchanged baseline identity.")
        occurred_at = now.astimezone(UTC)
        with self._factory.begin() as session:
            session.execute(text(
                "SELECT pg_advisory_xact_lock(hashtextextended('paper-strategy-activation', 0))"
            ))
            session.execute(text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('portfolio-entry-claim:CHAMPION_PAPER', 0))"
            ))
            active = _latest_activation(session)
            if active is None:
                raise RuntimeError("Research activation requires existing Paper authority.")
            _validate_active_identity(active)
            if active["version"] == RESEARCH_VERSION and active["action"] == "EXPERIMENTAL":
                if active["parameter_hash"] != RESEARCH_PARAMETERS.parameter_hash:
                    raise RuntimeError("Research release identity is inconsistent.")
                return StrategyActivationCycleResult(
                    "IDLE", ("OWNER_PAPER_RESEARCH_ALREADY_ACTIVE",),
                    action="EXPERIMENTAL", strategy_version=RESEARCH_VERSION,
                )
            if (
                active["version"] != expected_base_version
                or active["parameter_hash"] != expected_base_parameter_hash
                or active["action"] == "FROZEN"
            ):
                raise RuntimeError("Paper authority changed; research activation was not applied.")
            if session.execute(text(
                "SELECT EXISTS (SELECT 1 FROM strategy_versions "
                "WHERE strategy_id=:strategy_id AND version=:version)"
            ), {"strategy_id": STRATEGY_ID, "version": RESEARCH_VERSION}).scalar_one():
                raise RuntimeError("This research release already ran; a new approval is required.")
            safety_reasons = _switch_safety_reasons(session, now=occurred_at)
            if safety_reasons:
                return StrategyActivationCycleResult("DEFERRED", safety_reasons)
            if not execute:
                return StrategyActivationCycleResult(
                    "READY", ("OWNER_PAPER_RESEARCH_PREFLIGHT_ONLY",),
                    action="EXPERIMENTAL", strategy_version=RESEARCH_VERSION,
                )
            provenance = {
                "approval_reference": approval_reference,
                "base_strategy_version": expected_base_version,
                "base_parameter_hash": expected_base_parameter_hash,
                "parameters": RESEARCH_PARAMETERS.as_json_value(),
                "qualification": "UNPROVEN_OWNER_AUTHORIZED_RESEARCH",
                "paper_authority": True, "live_authority": False,
            }
            evidence_hash = _hash_json(provenance)
            result, activation_id = _activate_parameters(
                session, active=active, parameters=RESEARCH_PARAMETERS,
                hypothesis_id=None, source_trial_id=None, evidence_hash=evidence_hash,
                reason_code=OWNER_RESEARCH_REASON,
                now=occurred_at, assessment=None, version=RESEARCH_VERSION,
                activation_action="EXPERIMENTAL",
            )
            _append_audit(
                session, action="OWNER_PAPER_RESEARCH_AUTHORIZED",
                entity_type="paper_strategy_activation", entity_id=activation_id,
                event_data=provenance,
                idempotency_key=f"owner-paper-research:{evidence_hash}", now=occurred_at,
            )
            return result

    def reactivate_frozen_release(
        self, *, now: datetime, approval_reference: str,
        expected_version: str, expected_parameter_hash: str,
        execute: bool = False,
    ) -> StrategyActivationCycleResult:
        """W-28: explicit owner re-activation of the same frozen Paper release.

        Operator-only: the scheduler and the governor loop never invoke it.
        Default preflight performs no writes. The appended EXPERIMENTAL row
        keeps the frozen release's identity, so the runtime assessment runs
        again, counting only trades closed from this row onward. A hard freeze
        is never re-activated here, and one freeze event is re-activated once.
        """
        _require_aware(now)
        _require_approval_reference(approval_reference)
        occurred_at = now.astimezone(UTC)
        with self._factory.begin() as session:
            session.execute(text(
                "SELECT pg_advisory_xact_lock(hashtextextended('paper-strategy-activation', 0))"
            ))
            session.execute(text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('portfolio-entry-claim:CHAMPION_PAPER', 0))"
            ))
            active = _latest_activation(session)
            if active is None:
                return StrategyActivationCycleResult("REFUSED", (REACTIVATION_NO_AUTHORITY,))
            _validate_active_identity(active)
            version = str(active["version"])
            trial_hash = _optional_string(active["trial_hash"])

            def outcome(
                status: str, reasons: tuple[str, ...], action: str = "FROZEN"
            ) -> StrategyActivationCycleResult:
                return StrategyActivationCycleResult(
                    status, reasons, action=action, strategy_version=version,
                    trial_hash=trial_hash,
                )

            matches = (
                active["version"] == expected_version
                and active["parameter_hash"] == expected_parameter_hash
            )
            if (
                active["action"] == "EXPERIMENTAL"
                and OWNER_REACTIVATION_REASON in (active.get("reason_codes") or ())
                and matches
            ):
                return outcome("IDLE", (REACTIVATION_ALREADY_APPLIED,), "EXPERIMENTAL")
            if active["action"] != "FROZEN":
                return outcome("REFUSED", (REACTIVATION_NOT_FROZEN,), str(active["action"]))
            freeze_reasons = tuple(str(code) for code in active.get("reason_codes") or ())
            # W-47 (Q4): a checkpoint kill is never re-activated by this tool; the
            # hard-freeze refusal stays independent, so a combined row gives both.
            # K3-5, K3-8: a Kill 3 row is refused as a Kill 2 row is.
            refusals = tuple(
                code for condition, code in (
                    (checkpoint_kill.is_kill_row(active["action"], freeze_reasons),
                     REACTIVATION_CHECKPOINT_KILL),
                    (paper_autopilot.HARD_FREEZE_REASON in freeze_reasons,
                     REACTIVATION_HARD_FREEZE),
                ) if condition
            )
            if refusals:
                return outcome("REFUSED", refusals)
            if not matches:
                return outcome("REFUSED", (REACTIVATION_IDENTITY_MISMATCH,))
            if active["trial_id"] is not None or active["prior_strategy_version_id"] is None:
                # Migration 0029 admits an EXPERIMENTAL row only for an owner
                # research release (no trial, a prior version). A frozen
                # PROMOTED release cannot be re-activated by this tool.
                return outcome("REFUSED", (REACTIVATION_NOT_OWNER_RESEARCH,))
            if _last_authorizing_action(
                session, strategy_version_id=active["strategy_version_id"]
            ) != "EXPERIMENTAL":
                # A Shadow generation promotion can have no source trial; the
                # trial/prior check alone would relabel it as research.
                return outcome("REFUSED", (REACTIVATION_NOT_EXPERIMENTAL,))
            if _reactivation_reference_used(session, approval_reference=approval_reference):
                # One owner decision re-activates one freeze: a re-run from
                # shell history after a later freeze needs a new reference.
                return outcome("REFUSED", (REACTIVATION_REFERENCE_ALREADY_USED,))
            frozen_at = active["occurred_at"].astimezone(UTC)
            if occurred_at <= frozen_at:
                # The new row must become the latest journal entry.
                return outcome("REFUSED", (REACTIVATION_CLOCK_BEFORE_FREEZE,))
            account_drawdown = _account_drawdown(session, since=None)
            if account_drawdown is None:
                return outcome("REFUSED", (paper_autopilot.ACCOUNT_DRAWDOWN_UNKNOWN_REASON,))
            if paper_autopilot.hard_freeze_required(account_drawdown):
                return outcome("REFUSED", (REACTIVATION_DRAWDOWN_AT_HARD_FREEZE,))
            safety_reasons = _switch_safety_reasons(session, now=occurred_at)
            if safety_reasons:
                return outcome("DEFERRED", safety_reasons)
            if not execute:
                return outcome("READY", (REACTIVATION_PREFLIGHT_ONLY,), "EXPERIMENTAL")
            frozen_event_id = str(active["activation_event_id"])
            activation_id = _append_activation(
                session,
                strategy_version_id=active["strategy_version_id"],
                prior_strategy_version_id=active["prior_strategy_version_id"],
                trial_id=active["trial_id"],
                action="EXPERIMENTAL",
                # The research code keeps the row inside the journal's
                # EXPERIMENTAL check (0029); the release is still that research.
                reason_codes=(OWNER_RESEARCH_REASON, OWNER_REACTIVATION_REASON),
                paper_authority=True,
                now=occurred_at,
                identity_suffix=f"owner-reactivation:{frozen_event_id}",
            )
            _append_audit(
                session, action="OWNER_PAPER_REACTIVATION_AUTHORIZED",
                entity_type="paper_strategy_activation", entity_id=activation_id,
                event_data={
                    "approval_reference": approval_reference,
                    "strategy_version": expected_version,
                    "parameter_hash": expected_parameter_hash,
                    "frozen_activation_event_id": frozen_event_id,
                    "frozen_at": frozen_at.isoformat(),
                    "freeze_reason_codes": list(freeze_reasons),
                    "guard_window_start": occurred_at.isoformat(),
                    "paper_authority": True, "live_authority": False,
                },
                idempotency_key=f"owner-paper-reactivation:{frozen_event_id}",
                now=occurred_at,
            )
            return outcome("COMPLETE", (OWNER_REACTIVATION_REASON,), "EXPERIMENTAL")

    def reconcile(self, *, now: datetime) -> StrategyActivationCycleResult:
        _require_aware(now)
        occurred_at = now.astimezone(UTC)
        with self._factory.begin() as session:
            session.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtextextended('paper-strategy-activation', 0))"
                )
            )
            # Serialize switching with entry claims, checkpoint persistence and
            # exit closure, not just with other governors. Read safety evidence
            # only after this lock so a waiting governor sees the completed claim.
            session.execute(
                text(
                    "SELECT pg_advisory_xact_lock("
                    "hashtextextended('portfolio-entry-claim:CHAMPION_PAPER', 0))"
                )
            )
            active = _latest_activation(session)
            if active is None:
                return StrategyActivationCycleResult("IDLE", ("NO_PAPER_STRATEGY_AUTHORITY",))
            _validate_active_identity(active)

            incident_codes: tuple[str, ...] = ()
            if checkpoint_kill_active(occurred_at):
                # W-47: Kill 2 and Kill 3 before the hard-freeze early return and
                # before any W-36 B pause or resume decision (CP1-4 item 6, K3-5).
                killed, incident_codes = _checkpoint_kill_cycle(
                    session, active=active, now=occurred_at,
                )
                if killed is not None:
                    return killed
            result = self._reconcile_unkilled(session, active=active, occurred_at=occurred_at)
            missing = tuple(code for code in incident_codes if code not in result.reason_codes)
            if missing:
                # Visible in the governor cycle report until resolved (Q2, K3-7).
                result = replace(result, reason_codes=(*result.reason_codes, *missing))
            return result

    def _reconcile_unkilled(
        self, session: Session, *, active: dict[str, Any], occurred_at: datetime,
    ) -> StrategyActivationCycleResult:
        """The governor cycle as before W-47, inside the caller's two locks."""
        if active["action"] == "FROZEN" and (
            paper_autopilot.HARD_FREEZE_REASON in (active.get("reason_codes") or ())
        ):
            # Account-level hard freeze never auto-unfreezes (owner action).
            # DEFERRED keeps host health green; the freeze already mailed.
            return StrategyActivationCycleResult(
                "DEFERRED",
                (paper_autopilot.HARD_FREEZE_REASON,),
                action="FROZEN",
                strategy_version=str(active["version"]),
            )
        # The account hard freeze is evaluated before any promotion, and on
        # a FROZEN release too, so a hard freeze always records its reason.
        account_drawdown = _account_drawdown(session, since=None)
        if paper_autopilot.hard_freeze_required(account_drawdown):
            return _freeze(
                session, active=active, now=occurred_at,
                reason_codes=(paper_autopilot.HARD_FREEZE_REASON,),
                identity_suffix=f"hard-freeze:{active['activation_event_id']}",
                assessment_status="ACCOUNT_DRAWDOWN",
            )
        if active["action"] == "FROZEN":
            # W-36 B: a timed performance pause (switch on) resumes the same
            # version by itself once its five sessions passed and every
            # check holds; any other freeze waits for the owner as before.
            paused = _paused_release_cycle(
                session, active=active, now=occurred_at,
                account_drawdown=account_drawdown,
            )
            if paused is not None:
                return paused
            # W-27: never roll back automatically; new entries stay stopped
            # until the owner re-activates. Open positions keep their exits.
            # DEFERRED keeps host health green; the freeze already mailed.
            return StrategyActivationCycleResult(
                "DEFERRED",
                (FROZEN_AWAITING_OWNER_REACTIVATION,),
                action="FROZEN",
                strategy_version=str(active["version"]),
                trial_hash=_optional_string(active["trial_hash"]),
            )

        assessment: RuntimeAssessment | None = None
        if active["action"] in {"PROMOTED", "EXPERIMENTAL"}:
            assessment = _assess_promoted_release(session, active=active, now=occurred_at)
            assessment = _apply_autopilot_rollback(
                session, active=active, assessment=assessment, now=occurred_at
            )
            _persist_assessment(session, active=active, assessment=assessment, now=occurred_at)
            if assessment.status in {"DEGRADED", "INVARIANT_FAILED"}:
                freeze_codes = assessment.reason_codes
                trip_number: int | None = None
                if _is_performance_trip(assessment):
                    # W-36 B: the trip number comes from the append-only
                    # journal, so it survives resumes and restarts.
                    trip_number = 1 + _performance_trips_since_authorization(
                        session, strategy_version_id=active["strategy_version_id"],
                    )
                    freeze_codes = (
                        RUNTIME_GUARD_TIMED_PAUSE
                        if trip_number <= AUTOMATIC_RESUME_TRIP_LIMIT
                        else RUNTIME_GUARD_THIRD_TRIP_FREEZE,
                        *assessment.reason_codes,
                    )
                _retire_unsubmitted_plans(
                    session,
                    strategy_version_id=active["strategy_version_id"],
                    action="PAPER_TRADE_PLAN_CANCELED_FOR_STRATEGY_FREEZE",
                    reason_codes=freeze_codes,
                    now=occurred_at,
                )
                frozen_id = _append_activation(
                    session,
                    strategy_version_id=active["strategy_version_id"],
                    prior_strategy_version_id=active["prior_strategy_version_id"],
                    trial_id=active["trial_id"],
                    action="FROZEN",
                    reason_codes=freeze_codes,
                    paper_authority=False,
                    now=occurred_at,
                    identity_suffix=assessment.evidence_hash,
                )
                if trip_number is not None:
                    _record_performance_trip(
                        session, active=active, assessment=assessment,
                        frozen_event_id=frozen_id, trip_number=trip_number,
                        now=occurred_at,
                    )
                return StrategyActivationCycleResult(
                    "COMPLETE",
                    freeze_codes,
                    action="FROZEN",
                    strategy_version=str(active["version"]),
                    trial_hash=_optional_string(active["trial_hash"]),
                    assessment_status=assessment.status,
                )
            # A promoted Paper release with too few closed trades remains
            # safe to run, but must not deadlock a later independently
            # qualified starvation Challenger. Hard degradation and
            # invariant failures were already frozen above.

        challenger = _next_qualified_challenger(session, active=active)
        replay_bar: tuple[str, ...] = ()
        if challenger is not None:
            replay_bar = tuple(challenger.get("promotion_bar_reasons") or ())
            if replay_bar:
                # Below the section 6 bar or without a clean-universe gate
                # record: the replay stays nomination-only; consult Shadow.
                challenger = None
        shadow = (
            self._shadow_repository.qualified_for_promotion(
                session=session, active=active, now=occurred_at,
            )
            if challenger is None and self._shadow_repository is not None
            else None
        )
        if challenger is None and shadow is None:
            reasons = (
                assessment.reason_codes
                if assessment is not None
                else replay_bar or ("NO_QUALIFIED_CHALLENGER",)
            )
            return StrategyActivationCycleResult(
                "IDLE",
                reasons,
                strategy_version=str(active["version"]),
                assessment_status=(assessment.status if assessment else None),
            )
        if account_drawdown is None:
            # Fail closed: never promote without drawdown evidence. A
            # runtime freeze above still applies; exits are unaffected.
            return StrategyActivationCycleResult(
                "DEFERRED",
                (paper_autopilot.ACCOUNT_DRAWDOWN_UNKNOWN_REASON,),
                strategy_version=str(active["version"]),
                assessment_status=(assessment.status if assessment else None),
            )
        # One promotion at a time: >= 10 closed sessions since the last one.
        cooldown = paper_autopilot.promotion_cooldown_reasons(
            _sessions_since_last_promotion(session, now=occurred_at)
        )
        if cooldown:
            return StrategyActivationCycleResult(
                "DEFERRED",
                cooldown,
                strategy_version=str(active["version"]),
                assessment_status=(assessment.status if assessment else None),
            )
        safety_reasons = _switch_safety_reasons(session, now=occurred_at)
        if safety_reasons:
            return StrategyActivationCycleResult(
                "DEFERRED",
                safety_reasons,
                strategy_version=str(active["version"]),
                trial_hash=(
                    str(challenger["trial_hash"]) if challenger is not None
                    else shadow.assessment.evidence_hash if shadow is not None else None
                ),
                assessment_status=(assessment.status if assessment else None),
            )
        if shadow is not None:
            return _promote_shadow(
                session, active=active, shadow=shadow, now=occurred_at,
                assessment=assessment,
            )
        assert challenger is not None
        return _promote(
            session,
            active=active,
            challenger=challenger,
            now=occurred_at,
            assessment=assessment,
        )


def run_strategy_activation_cycle(
    *,
    settings: Settings,
    governor: PaperStrategyGovernor,
    now: datetime,
) -> StrategyActivationCycleResult:
    if not settings.strategy_activation_enabled:
        return StrategyActivationCycleResult("IDLE", ("PAPER_STRATEGY_ACTIVATION_DISABLED",))
    try:
        return governor.reconcile(now=now)
    except Exception as error:
        return StrategyActivationCycleResult(
            "FAILED_CLOSED",
            (f"PAPER_STRATEGY_GOVERNOR_{type(error).__name__.upper()}",),
        )


def _latest_activation(session: Session) -> dict[str, Any] | None:
    row = (
        session.execute(
            text(
                """
                SELECT activation.id AS activation_event_id, activation.action,
                       activation.strategy_version_id,
                       activation.prior_strategy_version_id,
                       activation.trial_id, activation.paper_authority,
                       activation.live_authority, activation.occurred_at,
                       activation.reason_codes,
                       strategy.strategy_id, strategy.version,
                       strategy.parameter_hash, strategy.code_hash,
                       parameters.schema_version, parameters.family,
                       parameters.parameter_hash AS stored_parameter_hash,
                       parameters.parameters,
                       COALESCE(shadow_assessment.evidence_hash, trial.trial_hash) AS trial_hash
                FROM paper_strategy_activation_events activation
                JOIN strategy_versions strategy
                  ON strategy.id = activation.strategy_version_id
                JOIN strategy_parameter_sets parameters
                  ON parameters.strategy_version_id = strategy.id
                LEFT JOIN strategy_trials trial ON trial.id = activation.trial_id
                LEFT JOIN paper_shadow_challenger_promotions shadow_link
                  ON shadow_link.activated_strategy_version_id = strategy.id
                LEFT JOIN paper_shadow_challenger_assessments shadow_assessment
                  ON shadow_assessment.id = shadow_link.assessment_id
                ORDER BY activation.occurred_at DESC, activation.id DESC
                LIMIT 1
                """
            )
        )
        .mappings()
        .one_or_none()
    )
    return None if row is None else dict(row)


def _validate_active_identity(active: Mapping[str, Any]) -> None:
    values = active["parameters"]
    if not isinstance(values, dict):
        raise RuntimeError("Active Paper strategy parameters are unavailable.")
    parameters = TrendPullbackParameters.from_mapping(values)
    if (
        active["action"] not in {"BASELINE", "PROMOTED", "EXPERIMENTAL", "ROLLED_BACK", "FROZEN"}
        or bool(active["live_authority"])
        or active["strategy_id"] != STRATEGY_ID
        or active["code_hash"] != CODE_HASH
        or active["schema_version"] != PARAMETER_SCHEMA_VERSION
        or active["family"] != "trend_pullback_v1"
        or active["parameter_hash"] != active["stored_parameter_hash"]
        or active["parameter_hash"] != parameters.parameter_hash
        or (active["action"] == "FROZEN") == bool(active["paper_authority"])
    ):
        raise RuntimeError("Active Paper strategy authority is inconsistent.")


def _next_qualified_challenger(
    session: Session, *, active: Mapping[str, Any]
) -> dict[str, Any] | None:
    row = (
        session.execute(
            text(
                """
                SELECT trial.id AS trial_id, trial.trial_hash,
                       trial.evaluator_version, trial.source_set_hash,
                       trial.status, trial.promotable, trial.complete,
                       trial.reason_codes, trial.metrics, trial.data_cutoff,
                       trial.created_at,
                       hypothesis.id AS hypothesis_id,
                       hypothesis.hypothesis_hash,
                       hypothesis.base_strategy_id,
                       hypothesis.base_strategy_version,
                       hypothesis.base_parameter_hash,
                       hypothesis.hypothesis,
                       hypothesis.complete AS hypothesis_complete,
                       hypothesis.executable AS hypothesis_executable
                FROM strategy_trials trial
                JOIN strategy_hypotheses hypothesis
                  ON hypothesis.id = trial.hypothesis_id
                WHERE trial.status = 'QUALIFIED' AND trial.promotable = true
                  AND trial.complete = true
                  AND trial.evaluator_version = :evaluator_version
                  AND hypothesis.complete = true
                  AND hypothesis.executable = false
                  AND hypothesis.base_strategy_id = :strategy_id
                  AND hypothesis.base_strategy_version = :strategy_version
                  AND hypothesis.base_parameter_hash = :parameter_hash
                  AND NOT EXISTS (
                    SELECT 1
                    FROM paper_strategy_activation_events activation
                    WHERE activation.trial_id = trial.id
                  )
                  AND NOT EXISTS (
                    SELECT 1
                    FROM strategy_trials newer
                    JOIN strategy_hypotheses newer_hypothesis
                      ON newer_hypothesis.id = newer.hypothesis_id
                    WHERE newer.evaluator_version = trial.evaluator_version
                      AND newer_hypothesis.base_strategy_id =
                            hypothesis.base_strategy_id
                      AND newer_hypothesis.base_strategy_version =
                            hypothesis.base_strategy_version
                      AND newer_hypothesis.base_parameter_hash =
                            hypothesis.base_parameter_hash
                      AND newer_hypothesis.hypothesis->'parameters' =
                            hypothesis.hypothesis->'parameters'
                      AND (
                        newer.data_cutoff > trial.data_cutoff
                        OR (
                          newer.data_cutoff = trial.data_cutoff
                          AND newer.created_at > trial.created_at
                        )
                        OR (
                          newer.data_cutoff = trial.data_cutoff
                          AND newer.created_at = trial.created_at
                          AND newer.id::text > trial.id::text
                        )
                      )
                  )
                ORDER BY trial.data_cutoff DESC, trial.created_at DESC, trial.id DESC
                LIMIT 1
                """
            ),
            {
                "strategy_id": active["strategy_id"],
                "strategy_version": active["version"],
                "parameter_hash": active["parameter_hash"],
                "evaluator_version": EVALUATOR_VERSION,
            },
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    challenger = dict(row)
    # Autopilot v2 (docs/19 section 6): a QUALIFIED replay is nomination
    # evidence; it promotes only past the evidence bar and the clean-universe
    # gate. The reasons travel with the row so the cycle can report them.
    challenger["promotion_bar_reasons"] = _replay_promotion_reasons(challenger)
    return challenger


def _replay_promotion_reasons(challenger: Mapping[str, Any]) -> tuple[str, ...]:
    metrics = challenger["metrics"]
    if not isinstance(metrics, dict):
        raise RuntimeError("Qualified Challenger evidence is malformed.")
    governance = metrics.get("governance")
    challenger_periods = metrics.get("challenger")
    base_periods = metrics.get("base")
    if not (
        isinstance(governance, dict)
        and isinstance(challenger_periods, dict)
        and isinstance(base_periods, dict)
        and isinstance(challenger_periods.get("all_periods"), dict)
        and isinstance(base_periods.get("all_periods"), dict)
    ):
        raise RuntimeError("Qualified Challenger evidence is incomplete.")
    return paper_autopilot.replay_promotion_reasons(
        status=str(challenger["status"]),
        reason_codes=tuple(challenger.get("reason_codes") or ()),
        challenger=challenger_periods["all_periods"],
        base=base_periods["all_periods"],
        clean_universe_gate=governance.get("clean_universe_gate"),
    )


def _promote(
    session: Session,
    *,
    active: Mapping[str, Any],
    challenger: Mapping[str, Any],
    now: datetime,
    assessment: RuntimeAssessment | None,
) -> StrategyActivationCycleResult:
    if challenger["evaluator_version"] != EVALUATOR_VERSION:
        raise RuntimeError("Qualified Challenger evaluator identity is unsupported.")
    metrics = challenger["metrics"]
    hypothesis = challenger["hypothesis"]
    if not isinstance(metrics, dict) or not isinstance(hypothesis, dict):
        raise RuntimeError("Qualified Challenger evidence is malformed.")
    proposed = hypothesis.get("parameters")
    decision = metrics.get("decision")
    governance = metrics.get("governance")
    if (
        not isinstance(proposed, dict)
        or not isinstance(decision, dict)
        or not isinstance(governance, dict)
    ):
        raise RuntimeError("Qualified Challenger evidence is incomplete.")
    evidence_mode = governance.get("evidence_mode")
    # Autopilot v2: the section 6 bar is re-verified here from the raw metrics
    # so a caller can never promote a row that skipped the cycle's check.
    if _replay_promotion_reasons(challenger):
        raise RuntimeError("Qualified Challenger evidence is below the promotion bar.")
    comparison = governance.get("challenger_paper_shadow_comparison")
    calibration = governance.get("current_champion_calibration")
    parameters = TrendPullbackParameters.from_mapping(proposed)
    expected_hypothesis_hash = _hash_json(hypothesis)
    expected_generation_id = _hash_json(
        {
            "family": "trend_pullback_v1",
            "base_strategy_id": active["strategy_id"],
            "base_strategy_version": active["version"],
            "base_parameter_hash": active["parameter_hash"],
            "data_cutoff": challenger["data_cutoff"],
        }
    )
    expected_holdout_id = _hash_json(
        {
            "family_generation_id": expected_generation_id,
            "source_set_hash": challenger["source_set_hash"],
            "data_cutoff": challenger["data_cutoff"],
        }
    )
    expected_trial_ordinal = _trial_ordinal(
        session,
        active=active,
        challenger=challenger,
    )
    evaluation_trial_hash = _hash_json(
        {
            "source_set_hash": challenger["source_set_hash"],
            "metrics": metrics,
        }
    )
    expected_trial_hash = _hash_json(
        {
            "hypothesis_hash": challenger["hypothesis_hash"],
            "evaluation_trial_hash": evaluation_trial_hash,
        }
    )
    if (
        challenger["hypothesis_hash"] != expected_hypothesis_hash
        or challenger["trial_hash"] != expected_trial_hash
        or metrics.get("evaluator_version") != EVALUATOR_VERSION
        or metrics.get("base_parameter_hash") != active["parameter_hash"]
        or metrics.get("challenger_parameter_hash") != parameters.parameter_hash
        or not paper_autopilot.replay_qualified(
            str(decision.get("status")), tuple(decision.get("reason_codes") or ())
        )
        or decision.get("promotable") is not True
        or governance.get("schema_version") != TRIAL_GOVERNANCE_SCHEMA_VERSION
        or governance.get("family") != "trend_pullback_v1"
        or not _promotion_evidence_mode_is_valid(evidence_mode)
        or (
            evidence_mode == "ELAPSED_EVIDENCE"
            and not _current_champion_calibration_is_valid(calibration)
        )
        or governance.get("family_generation_id") != expected_generation_id
        or governance.get("frozen_holdout_id") != expected_holdout_id
        or not _valid_trial_ordinal_for_promotion(
            governance.get("valid_trial_ordinal"), expected_trial_ordinal
        )
        or governance.get("paper_authority") is not False
        or governance.get("live_authority") is not False
        or not _optional_challenger_comparison_is_valid(comparison)
        or challenger["status"] != "QUALIFIED"
        or challenger["promotable"] is not True
        or challenger["complete"] is not True
        or challenger["hypothesis_complete"] is not True
        or challenger["hypothesis_executable"] is not False
    ):
        raise RuntimeError("Qualified Challenger evidence failed deterministic verification.")

    result, _ = _activate_verified_parameters(
        session,
        active=active,
        parameters=parameters,
        hypothesis_id=challenger["hypothesis_id"],
        source_trial_id=challenger["trial_id"],
        evidence_hash=str(challenger["trial_hash"]),
        reason_code="DETERMINISTIC_CHALLENGER_TRIAL_QUALIFIED",
        now=now,
        assessment=assessment,
    )
    return result


def _promote_shadow(
    session: Session,
    *,
    active: Mapping[str, Any],
    shadow: QualifiedShadowPromotion,
    now: datetime,
    assessment: RuntimeAssessment | None,
) -> StrategyActivationCycleResult:
    """Activate rehydrated prospective evidence without rewriting its source trial."""
    program = shadow.program
    verdict = shadow.assessment
    parameters = TrendPullbackParameters.from_mapping(program.challenger_parameters)
    # A generation winner carries the v3 terminal-read identity; a legacy
    # program keeps its original v2 verdict identity.
    expected_identity = (
        (GENERATION_EVALUATOR_VERSION, GENERATION_SCHEMA_VERSION,
         paper_autopilot.AUTOPILOT_POLICY_VERSION_V3)
        if program.is_generation
        else (SHADOW_EVALUATOR_VERSION, SHADOW_SCHEMA_VERSION,
              verdict.metrics.get("autopilot_policy_version"))
    )
    if (
        program.strategy_id != active["strategy_id"]
        or program.base_strategy_version != active["version"]
        or program.base_parameter_hash != active["parameter_hash"]
        or program.challenger_parameter_hash != parameters.parameter_hash
        or program.risk_envelope_hash != PRODUCTION_RISK_ENVELOPE_HASH
        or program.planning_policy_hash != PRODUCTION_PLANNING_POLICY_HASH
        or shadow.source_trial_id != program.source_trial_id
        or shadow.hypothesis_id != program.hypothesis_id
        or program.paper_authority is not False
        or program.live_authority is not False
        or verdict.status != "QUALIFIED"
        or verdict.promotable is not True
        or verdict.complete is not True
        or verdict.paper_authority is not False
        or verdict.live_authority is not False
        or verdict.metrics.get("program_hash") != program.program_hash
        or verdict.metrics.get("evaluator_version") != expected_identity[0]
        or verdict.metrics.get("schema_version") != expected_identity[1]
        or verdict.metrics.get("autopilot_policy_version") != expected_identity[2]
        or verdict.reason_codes
        or not program.frozen_at < verdict.evidence_cutoff <= now
    ):
        raise RuntimeError("Prospective Shadow promotion identity is inconsistent.")
    result, activation_id = _activate_verified_parameters(
        session, active=active, parameters=parameters,
        hypothesis_id=shadow.hypothesis_id, source_trial_id=shadow.source_trial_id,
        evidence_hash=verdict.evidence_hash,
        reason_code=(
            "DETERMINISTIC_SHADOW_GENERATION_ELIGIBLE"
            if program.is_generation
            else "DETERMINISTIC_PROSPECTIVE_SHADOW_QUALIFIED"
        ),
        now=now, assessment=assessment,
    )
    version_id = uuid.uuid5(
        ACTIVATION_NAMESPACE, f"strategy-version:{STRATEGY_ID}:{result.strategy_version}"
    )
    link_hash = shadow_promotion_link_hash(
        program=program, assessment_id=shadow.assessment_id,
        assessment_evidence_hash=verdict.evidence_hash,
        activation_event_id=activation_id, activated_strategy_version_id=version_id,
    )
    # No conflict suppression: a duplicate program/assessment/activation is an
    # invariant failure and must roll back the release in the same transaction.
    session.execute(text(
        """
        INSERT INTO paper_shadow_challenger_promotions
          (id, program_id, assessment_id, activation_event_id,
           activated_strategy_version_id, link_hash,
           paper_authority, live_authority, created_at)
        VALUES
          (:id, :program_id, :assessment_id, :activation_event_id,
           :version_id, :link_hash, true, false, :now)
        """
    ), {
        "id": uuid.uuid5(ACTIVATION_NAMESPACE, f"shadow-promotion:{link_hash}"),
        "program_id": program.id, "assessment_id": shadow.assessment_id,
        "activation_event_id": activation_id, "version_id": version_id,
        "link_hash": link_hash, "now": now,
    })
    return result


def _activate_verified_parameters(
    session: Session,
    *,
    active: Mapping[str, Any],
    parameters: TrendPullbackParameters,
    hypothesis_id: object,
    source_trial_id: object,
    evidence_hash: str,
    reason_code: str,
    now: datetime,
    assessment: RuntimeAssessment | None,
) -> tuple[StrategyActivationCycleResult, uuid.UUID]:
    """Persist a verified release inside its caller's locked safety transaction.

    Evidence-specific verification stays in the caller: historical replay and
    prospective Shadow must never borrow each other's qualification verdict.
    The returned activation ID allows atomic linkage to that exact evidence.
    """
    return _activate_parameters(
        session, active=active, parameters=parameters, hypothesis_id=hypothesis_id,
        source_trial_id=source_trial_id, evidence_hash=evidence_hash,
        reason_code=reason_code, now=now, assessment=assessment,
        version=f"paper-{evidence_hash[:20]}", activation_action="PROMOTED",
    )


def _activate_parameters(
    session: Session, *, active: Mapping[str, Any], parameters: TrendPullbackParameters,
    hypothesis_id: object, source_trial_id: object, evidence_hash: str,
    reason_code: str, now: datetime, assessment: RuntimeAssessment | None,
    version: str, activation_action: str, retire_unsubmitted: bool = True,
) -> tuple[StrategyActivationCycleResult, uuid.UUID]:
    """Common atomic persistence; callers establish their distinct authority."""
    if not _is_digest(evidence_hash):
        raise RuntimeError("Paper activation evidence identity is invalid.")
    if activation_action not in {"PROMOTED", "EXPERIMENTAL"}:
        raise RuntimeError("Paper activation action is invalid.")
    from swing_trading_assistant.strategy.exit_policy import CHAMPION_ACTIVATABLE_EXIT_POLICIES

    if parameters.exit_policy not in CHAMPION_ACTIVATABLE_EXIT_POLICIES:
        # Design-only exit policies (trailing-dead-money-v1) are replay research;
        # trailing-dead-money-v2 is executable (W-04) but becomes a Champion exit
        # only through N-03 terminal qualification and the authority gates.
        raise RuntimeError("Exit policy is research-only and cannot be activated.")
    strategy_version_id = uuid.uuid5(
        ACTIVATION_NAMESPACE, f"strategy-version:{STRATEGY_ID}:{version}"
    )
    if retire_unsubmitted:
        _retire_unsubmitted_plans(
            session,
            strategy_version_id=active["strategy_version_id"],
            action=("PAPER_TRADE_PLAN_CANCELED_FOR_RESEARCH_ACTIVATION"
                    if activation_action == "EXPERIMENTAL"
                    else "PAPER_TRADE_PLAN_CANCELED_FOR_STRATEGY_PROMOTION"),
            reason_codes=(reason_code,),
            now=now,
        )
    session.execute(
        text(
            """
            INSERT INTO strategy_versions
              (id, strategy_id, version, parameter_hash, code_hash, status, activated_at)
            VALUES
              (:id, :strategy_id, :version, :parameter_hash, :code_hash,
               'ACTIVE', :activated_at)
            ON CONFLICT (strategy_id, version) DO NOTHING
            """
        ),
        {
            "id": strategy_version_id,
            "strategy_id": STRATEGY_ID,
            "version": version,
            "parameter_hash": parameters.parameter_hash,
            "code_hash": CODE_HASH,
            "activated_at": now,
        },
    )
    session.execute(
        text(
            """
            INSERT INTO strategy_parameter_sets
              (id, strategy_version_id, source_hypothesis_id, schema_version,
               family, parameter_hash, parameters, created_at)
            VALUES
              (:id, :strategy_version_id, :source_hypothesis_id, :schema_version,
               'trend_pullback_v1', :parameter_hash,
               CAST(:parameters AS jsonb), :created_at)
            ON CONFLICT (strategy_version_id) DO NOTHING
            """
        ),
        {
            "id": uuid.uuid5(ACTIVATION_NAMESPACE, f"strategy-parameters:{strategy_version_id}"),
            "strategy_version_id": strategy_version_id,
            "source_hypothesis_id": hypothesis_id,
            "schema_version": PARAMETER_SCHEMA_VERSION,
            "parameter_hash": parameters.parameter_hash,
            "parameters": _json(parameters.as_json_value()),
            "created_at": now,
        },
    )
    stored_release = (
        session.execute(
            text(
                """
                SELECT strategy.id AS strategy_version_id, strategy.strategy_id,
                       strategy.version, strategy.parameter_hash,
                       strategy.code_hash, strategy.status,
                       parameters.source_hypothesis_id,
                       parameters.schema_version, parameters.family,
                       parameters.parameter_hash AS stored_parameter_hash,
                       parameters.parameters
                FROM strategy_versions strategy
                JOIN strategy_parameter_sets parameters
                  ON parameters.strategy_version_id = strategy.id
                WHERE strategy.id = :strategy_version_id
                """
            ),
            {"strategy_version_id": strategy_version_id},
        )
        .mappings()
        .one_or_none()
    )
    if (
        stored_release is None
        or stored_release["version"] != version
        or stored_release["status"] != "ACTIVE"
        or stored_release["source_hypothesis_id"] != hypothesis_id
    ):
        raise RuntimeError("Promoted Paper strategy release is inconsistent.")
    _validate_target_identity(dict(stored_release))
    activation_id = _append_activation(
        session,
        strategy_version_id=strategy_version_id,
        prior_strategy_version_id=active["strategy_version_id"],
        trial_id=source_trial_id,
        action=activation_action,
        reason_codes=(reason_code,),
        paper_authority=True,
        now=now,
        identity_suffix=evidence_hash,
    )
    return StrategyActivationCycleResult(
        "COMPLETE",
        (reason_code,),
        action=activation_action,
        strategy_version=version,
        trial_hash=evidence_hash,
        assessment_status=(assessment.status if assessment else None),
    ), activation_id


def _validate_target_identity(target: Mapping[str, Any]) -> None:
    values = target["parameters"]
    if not isinstance(values, dict):
        raise RuntimeError("Rollback target parameters are unavailable.")
    parameters = TrendPullbackParameters.from_mapping(values)
    if (
        target["strategy_id"] != STRATEGY_ID
        or target["code_hash"] != CODE_HASH
        or target["schema_version"] != PARAMETER_SCHEMA_VERSION
        or target["family"] != "trend_pullback_v1"
        or target["parameter_hash"] != target["stored_parameter_hash"]
        or target["parameter_hash"] != parameters.parameter_hash
    ):
        raise RuntimeError("Rollback target identity is inconsistent.")


def _last_authorizing_action(session: Session, *, strategy_version_id: object) -> str | None:
    """The version's latest non-FROZEN activation action (W-28 research check)."""
    value = session.execute(
        text(
            """
            SELECT action
            FROM paper_strategy_activation_events
            WHERE strategy_version_id = :strategy_version_id
              AND action <> 'FROZEN'
            ORDER BY occurred_at DESC, id DESC
            LIMIT 1
            """
        ),
        {"strategy_version_id": strategy_version_id},
    ).scalar_one_or_none()
    return None if value is None else str(value)


def _reactivation_reference_used(session: Session, *, approval_reference: str) -> bool:
    """True when an earlier re-activation already consumed this owner reference."""
    return bool(
        session.execute(
            text(
                """
                SELECT EXISTS (
                  SELECT 1 FROM audit_events
                  WHERE action = 'OWNER_PAPER_REACTIVATION_AUTHORIZED'
                    AND event_data->>'approval_reference' = :approval_reference
                )
                """
            ),
            {"approval_reference": approval_reference},
        ).scalar_one()
    )


def _guard_window_start(session: Session, *, strategy_version_id: object) -> datetime | None:
    """W-28: start of the runtime guard window, the latest owner re-activation.

    None (no re-activation of this version in the journal) means no window:
    every closed trade of the version counts, exactly as before W-28.
    """
    value = session.execute(
        text(
            """
            SELECT max(occurred_at)
            FROM paper_strategy_activation_events
            WHERE strategy_version_id = :strategy_version_id
              AND reason_codes @> CAST(:reason_codes AS jsonb)
            """
        ),
        {
            "strategy_version_id": strategy_version_id,
            "reason_codes": _json([OWNER_REACTIVATION_REASON]),
        },
    ).scalar_one()
    if value is None:
        return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise RuntimeError("Paper re-activation time is invalid.")
    return value.astimezone(UTC)


def _assess_promoted_release(
    session: Session, *, active: Mapping[str, Any], now: datetime,
    guard_window: bool = True,
) -> RuntimeAssessment:
    # W-28: an owner re-activation restarts the guards; earlier trades of the
    # version (the streak that froze it) stay in every report but do not count.
    window_start = (
        _guard_window_start(session, strategy_version_id=active["strategy_version_id"])
        if guard_window else None
    )
    # W-36 B: with the switch on, an automatic resume later than the latest owner
    # re-activation opens a window by SIGNAL session (plans signalled on or after
    # the resume session); the owner re-activation window stays by close time.
    pause_rule = guard_window and runtime_guard_pause_active(now)
    window_session: date | None = None
    if pause_rule:
        resume = _latest_guard_resume(
            session, strategy_version_id=active["strategy_version_id"]
        )
        if resume is not None and (window_start is None or resume[0] > window_start):
            window_start, window_session = None, resume[1]
    parameters: dict[str, object] = {
        "strategy_version_id": active["strategy_version_id"],
        "window_start": window_start,
    }
    session_filter = ""
    if window_session is not None:
        session_filter = (
            "\n                  AND signal.signal_session >= "
            "CAST(:window_session AS date)"
        )
        parameters["window_session"] = window_session
    raw_rows = tuple(
        session.execute(
            text(
                """
                SELECT plan.id AS trade_plan_id, plan.initial_stop,
                       closed.closed_at AS lifecycle_closed_at,
                       fill.id AS fill_id, fill.broker, fill.quantity,
                       fill.price, fill.executed_at, intent.purpose
                FROM trade_plans plan
                JOIN signals signal ON signal.id = plan.signal_id
                JOIN LATERAL (
                  SELECT min(event.occurred_at) AS closed_at
                  FROM paper_exit_events event
                  WHERE event.trade_plan_id = plan.id
                    AND event.phase = 'CLOSED'
                ) closed ON closed.closed_at IS NOT NULL
                LEFT JOIN order_intents intent ON intent.trade_plan_id = plan.id
                LEFT JOIN paper_fill_observations fill
                  ON fill.order_intent_id = intent.id
                WHERE plan.portfolio = 'CHAMPION_PAPER'
                  AND signal.strategy_version_id = :strategy_version_id
                  AND (CAST(:window_start AS timestamptz) IS NULL
                       OR closed.closed_at >= CAST(:window_start AS timestamptz))"""
                + session_filter
                + """
                ORDER BY closed.closed_at, plan.id,
                         fill.executed_at NULLS LAST, fill.id NULLS LAST
                """
            ),
            parameters,
        ).mappings()
    )
    rows: tuple[dict[str, Any], ...] = tuple(dict(row) for row in raw_rows)
    evidence_value: dict[str, object] = {
        "activation_event_id": str(active["activation_event_id"]),
        "strategy_version_id": str(active["strategy_version_id"]),
        "fills": [
            {
                "trade_plan_id": str(row["trade_plan_id"]),
                "fill_id": None if row["fill_id"] is None else str(row["fill_id"]),
                "purpose": row["purpose"],
                "quantity": None if row["quantity"] is None else str(row["quantity"]),
                "price": None if row["price"] is None else str(row["price"]),
                "executed_at": (
                    None
                    if row["executed_at"] is None
                    else row["executed_at"].astimezone(UTC).isoformat()
                ),
                "closed_at": row["lifecycle_closed_at"].astimezone(UTC).isoformat(),
            }
            for row in rows
        ],
    }
    if window_start is not None:
        # Only when a window exists: without one the hash is unchanged.
        evidence_value["guard_window_start"] = window_start.isoformat()
    if pause_rule:
        # Only under the v2 rule: the v1 hash is unchanged, and a v2 verdict on
        # the same fills is a distinct persisted assessment.
        evidence_value["runtime_guard_policy"] = RUNTIME_GUARD_PAUSE_POLICY_VERSION
    if window_session is not None:
        evidence_value["guard_window_signal_session"] = window_session.isoformat()
    evidence_hash = _hash_json(evidence_value)
    cutoff_candidates = [active["occurred_at"].astimezone(UTC)]
    cutoff_candidates.extend(
        row["executed_at"].astimezone(UTC) for row in rows if row["executed_at"] is not None
    )
    cutoff_candidates.extend(row["lifecycle_closed_at"].astimezone(UTC) for row in rows)
    evidence_cutoff = max(cutoff_candidates)

    grouped: dict[uuid.UUID, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row["trade_plan_id"]].append(row)
    realized: list[Decimal] = []
    incomplete_codes: list[str] = []
    for plan_rows in grouped.values():
        fill_rows = [row for row in plan_rows if row["fill_id"] is not None]
        if not fill_rows:
            continue
        entry_fills: list[PaperPerformanceFill] = []
        exit_fills: list[PaperPerformanceFill] = []
        seen: set[uuid.UUID] = set()
        for row in fill_rows:
            fill_id = row["fill_id"]
            if fill_id in seen:
                incomplete_codes.append("DUPLICATE_RUNTIME_FILL_EVIDENCE")
                continue
            seen.add(fill_id)
            if row["broker"] != "ALPACA_PAPER":
                incomplete_codes.append("UNSUPPORTED_RUNTIME_FILL_BROKER")
                continue
            fill = PaperPerformanceFill(
                quantity=Decimal(row["quantity"]),
                price=Decimal(row["price"]),
                executed_at=row["executed_at"],
            )
            if row["purpose"] == "ENTRY":
                entry_fills.append(fill)
            elif row["purpose"] in _EXIT_PURPOSES:
                exit_fills.append(fill)
            else:
                incomplete_codes.append("UNSUPPORTED_RUNTIME_INTENT_PURPOSE")
        try:
            performance = calculate_closed_paper_trade(
                entry_fills=tuple(entry_fills),
                exit_fills=tuple(exit_fills),
                initial_stop=Decimal(plan_rows[0]["initial_stop"]),
            )
        except PaperPerformanceError as error:
            incomplete_codes.append(error.code)
            continue
        realized.append(performance.realized_r_multiple)

    average_r = sum(realized, Decimal("0")) / Decimal(len(realized)) if realized else None
    cumulative = peak = Decimal("0")
    maximum_drawdown = Decimal("0")
    losing_streak = maximum_losing_streak = 0
    for value in realized:
        cumulative += value
        peak = max(peak, cumulative)
        maximum_drawdown = max(maximum_drawdown, peak - cumulative)
        losing_streak = losing_streak + 1 if value < 0 else 0
        maximum_losing_streak = max(maximum_losing_streak, losing_streak)
    metrics: dict[str, object] = {
        "policy_version": (
            RUNTIME_GUARD_PAUSE_POLICY_VERSION if pause_rule
            else RUNTIME_GUARD_V1_POLICY_VERSION
        ),
        "minimum_closed_trades": (
            PAUSE_MINIMUM_CLOSED_PLANS if pause_rule else MINIMUM_RUNTIME_CLOSED_TRADES
        ),
        "closed_trades": len(realized),
        "average_realized_r": None if average_r is None else str(average_r),
        "maximum_drawdown_r": str(maximum_drawdown),
        "maximum_consecutive_losses": maximum_losing_streak,
        "incomplete_executed_trades": len(set(incomplete_codes)),
    }
    if window_start is not None:
        metrics["guard_window_start"] = window_start.isoformat()
    if window_session is not None:
        metrics["guard_window_signal_session"] = window_session.isoformat()
    if pause_rule:
        status, reasons = _classify_runtime_evidence_v2(
            closed_trades=len(realized),
            average_r=average_r,
            incomplete_codes=incomplete_codes,
        )
    else:
        status, reasons = _classify_runtime_evidence(
            closed_trades=len(realized),
            average_r=average_r,
            maximum_drawdown=maximum_drawdown,
            maximum_losing_streak=maximum_losing_streak,
            incomplete_codes=incomplete_codes,
        )
    return RuntimeAssessment(
        status=status,
        reason_codes=tuple(reasons),
        evidence_cutoff=evidence_cutoff,
        evidence_hash=evidence_hash,
        metrics=metrics,
    )


def _classify_runtime_evidence(
    *,
    closed_trades: int,
    average_r: Decimal | None,
    maximum_drawdown: Decimal,
    maximum_losing_streak: int,
    incomplete_codes: list[str],
) -> tuple[str, tuple[str, ...]]:
    if incomplete_codes:
        return "INVARIANT_FAILED", tuple(sorted(set(incomplete_codes)))
    if maximum_losing_streak >= MAXIMUM_CONSECUTIVE_LOSSES:
        return "DEGRADED", ("PROMOTED_CONSECUTIVE_LOSS_LIMIT_BREACHED",)
    if closed_trades < MINIMUM_RUNTIME_CLOSED_TRADES:
        return "INSUFFICIENT", ("PROMOTED_RUNTIME_SAMPLE_INSUFFICIENT",)

    reasons: list[str] = []
    if average_r is not None and average_r <= MAXIMUM_ACCEPTABLE_AVERAGE_R:
        reasons.append("PROMOTED_AVERAGE_R_DEGRADED")
    if maximum_drawdown >= MAXIMUM_ACCEPTABLE_DRAWDOWN_R:
        reasons.append("PROMOTED_DRAWDOWN_LIMIT_BREACHED")
    if reasons:
        return "DEGRADED", tuple(reasons)
    return "HEALTHY", ("PROMOTED_RUNTIME_EVIDENCE_HEALTHY",)


def _classify_runtime_evidence_v2(
    *,
    closed_trades: int,
    average_r: Decimal | None,
    incomplete_codes: list[str],
) -> tuple[str, tuple[str, ...]]:
    """W-36 B: one trigger, the window's equally weighted mean R per closed plan.

    The losing streak and the cumulative-R drawdown stay in the metrics and are
    not triggers. Incomplete executed trades still fail the invariant first.
    """
    if incomplete_codes:
        return "INVARIANT_FAILED", tuple(sorted(set(incomplete_codes)))
    if closed_trades < PAUSE_MINIMUM_CLOSED_PLANS:
        return "INSUFFICIENT", ("PROMOTED_RUNTIME_SAMPLE_INSUFFICIENT",)
    if average_r is not None and average_r <= PAUSE_MAXIMUM_ACCEPTABLE_AVERAGE_R:
        return "DEGRADED", (PAUSE_TRIGGER_REASON,)
    return "HEALTHY", ("PROMOTED_RUNTIME_EVIDENCE_HEALTHY",)


def runtime_guard_pause_active(now: datetime) -> bool:
    """W-36 B switch, keyed on the New York calendar date of the governor clock."""
    _require_aware(now)
    return now.astimezone(_NEW_YORK).date() >= RUNTIME_GUARD_PAUSE_EFFECTIVE_SESSION


def checkpoint_kill_active(now: datetime) -> bool:
    """W-47 switch, keyed on the New York calendar date of the governor clock."""
    _require_aware(now)
    return now.astimezone(_NEW_YORK).date() >= CHECKPOINT_KILL_EFFECTIVE_SESSION


def _is_performance_trip(assessment: RuntimeAssessment) -> bool:
    """Only the v2 mean-R trigger pauses; invariant and envelope reasons freeze."""
    return (
        assessment.status == "DEGRADED"
        and assessment.metrics.get("policy_version") == RUNTIME_GUARD_PAUSE_POLICY_VERSION
        and assessment.reason_codes == (PAUSE_TRIGGER_REASON,)
    )


def _performance_trips_since_authorization(
    session: Session, *, strategy_version_id: object
) -> int:
    """Performance trips of the version since its latest owner-side authorization.

    Derived from the append-only journal: the FROZEN rows carrying a pause or a
    third-trip code after the version's latest PROMOTED or EXPERIMENTAL row that
    is not an automatic resume (an activation or an owner re-activation, which
    starts a new count).
    """
    return int(
        session.execute(
            text(
                """
                SELECT count(*)
                FROM paper_strategy_activation_events trip
                WHERE trip.strategy_version_id = :strategy_version_id
                  AND trip.action = 'FROZEN'
                  AND (trip.reason_codes @> CAST(:pause AS jsonb)
                       OR trip.reason_codes @> CAST(:third AS jsonb))
                  AND trip.occurred_at > COALESCE((
                    SELECT max(authorized.occurred_at)
                    FROM paper_strategy_activation_events authorized
                    WHERE authorized.strategy_version_id = :strategy_version_id
                      AND authorized.action IN ('PROMOTED', 'EXPERIMENTAL')
                      AND NOT authorized.reason_codes @> CAST(:resume AS jsonb)
                  ), '-infinity'::timestamptz)
                """
            ),
            {
                "strategy_version_id": strategy_version_id,
                "pause": _json([RUNTIME_GUARD_TIMED_PAUSE]),
                "third": _json([RUNTIME_GUARD_THIRD_TRIP_FREEZE]),
                "resume": _json([RUNTIME_GUARD_AUTOMATIC_RESUME]),
            },
        ).scalar_one()
    )


@dataclass(frozen=True, slots=True)
class PauseSchedule:
    """The five paused signal sessions and the session the version may resume on."""

    paused_sessions: tuple[date, ...]
    resume_session: date
    resume_not_before: datetime


def _pause_schedule(session: Session, *, paused_at: datetime) -> PauseSchedule | None:
    """W-36 B rule (a): the next five sessions whose planning cut starts after the trip.

    Reads the provider calendar the planner stores (`market_sessions`, holidays
    absent, early closes in `close_at`), so scheduled sessions count, not the
    sessions on which the planner ran. None when the calendar is incomplete.
    """
    rows = tuple(
        session.execute(
            text(
                """
                SELECT session_date, close_at
                FROM market_sessions
                WHERE close_at > :threshold
                ORDER BY session_date
                LIMIT :limit
                """
            ),
            {
                "threshold": paused_at.astimezone(UTC) - PLANNING_CUT_DELAY,
                "limit": PAUSE_SIGNAL_SESSIONS + 1,
            },
        ).mappings()
    )
    if len(rows) != PAUSE_SIGNAL_SESSIONS + 1:
        return None
    dates = [row["session_date"] for row in rows]
    closes = [row["close_at"] for row in rows]
    if (
        any(not isinstance(value, date) for value in dates)
        or any(not isinstance(value, datetime) or value.tzinfo is None for value in closes)
        or closes[0] - paused_at > _MAXIMUM_SESSION_GAP + timedelta(days=1)
        or any(
            later - earlier > _MAXIMUM_SESSION_GAP or later <= earlier
            for earlier, later in zip(dates, dates[1:], strict=False)
        )
    ):
        return None
    return PauseSchedule(
        paused_sessions=tuple(dates[:PAUSE_SIGNAL_SESSIONS]),
        resume_session=dates[PAUSE_SIGNAL_SESSIONS],
        resume_not_before=closes[PAUSE_SIGNAL_SESSIONS].astimezone(UTC) + PLANNING_CUT_DELAY,
    )


def _current_signal_session(session: Session, *, now: datetime) -> date | None:
    """The latest stored session whose planning cut has started by ``now``."""
    value = session.execute(
        text(
            """
            SELECT max(session_date) FROM market_sessions
            WHERE close_at <= :threshold
            """
        ),
        {"threshold": now.astimezone(UTC) - PLANNING_CUT_DELAY},
    ).scalar_one()
    return value if isinstance(value, date) else None


def _latest_guard_resume(
    session: Session, *, strategy_version_id: object
) -> tuple[datetime, date] | None:
    """The version's latest automatic resume: (time, resume signal session)."""
    row = session.execute(
        text(
            """
            SELECT activation.occurred_at,
                   audit.event_data->>'resume_signal_session' AS resume_signal_session
            FROM paper_strategy_activation_events activation
            LEFT JOIN audit_events audit
              ON audit.entity_id = activation.id
             AND audit.action = :audit_action
            WHERE activation.strategy_version_id = :strategy_version_id
              AND activation.reason_codes @> CAST(:resume AS jsonb)
            ORDER BY activation.occurred_at DESC, activation.id DESC
            LIMIT 1
            """
        ),
        {
            "strategy_version_id": strategy_version_id,
            "resume": _json([RUNTIME_GUARD_AUTOMATIC_RESUME]),
            "audit_action": GUARD_RESUMED_AUDIT_ACTION,
        },
    ).mappings().one_or_none()
    if row is None:
        return None
    occurred_at = row["occurred_at"]
    raw_session = row["resume_signal_session"]
    if not isinstance(occurred_at, datetime) or occurred_at.tzinfo is None:
        raise RuntimeError("Paper runtime guard resume time is invalid.")
    try:
        resume_session = date.fromisoformat(str(raw_session))
    except ValueError as error:
        raise RuntimeError("Paper runtime guard resume session is missing.") from error
    return occurred_at.astimezone(UTC), resume_session


def _record_performance_trip(
    session: Session, *, active: Mapping[str, Any], assessment: RuntimeAssessment,
    frozen_event_id: uuid.UUID, trip_number: int, now: datetime,
) -> None:
    """Facts of one performance trip for the owner mail, explain and the resume."""
    schedule = _pause_schedule(session, paused_at=now)
    automatic = trip_number <= AUTOMATIC_RESUME_TRIP_LIMIT
    _append_audit(
        session,
        action=GUARD_PAUSED_AUDIT_ACTION if automatic else GUARD_TRIP_FROZEN_AUDIT_ACTION,
        entity_type="paper_strategy_activation",
        entity_id=frozen_event_id,
        event_data={
            "policy_version": RUNTIME_GUARD_PAUSE_POLICY_VERSION,
            "trip_number": trip_number,
            "automatic_resume_trip_limit": AUTOMATIC_RESUME_TRIP_LIMIT,
            "automatic_resume_possible": automatic,
            "strategy_version": str(active["version"]),
            "parameter_hash": str(active["parameter_hash"]),
            "paused_signal_sessions": (
                None if schedule is None
                else [value.isoformat() for value in schedule.paused_sessions]
            ),
            "first_resume_signal_session": (
                None if schedule is None or not automatic
                else schedule.resume_session.isoformat()
            ),
            "resume_not_before": (
                None if schedule is None or not automatic
                else schedule.resume_not_before.isoformat()
            ),
            "evidence_hash": assessment.evidence_hash,
            "metrics": dict(assessment.metrics),
            "paper_authority": False,
            "live_authority": False,
        },
        idempotency_key=f"paper-runtime-guard-trip:{frozen_event_id}",
        now=now,
    )


def _last_authorizing_row(session: Session) -> dict[str, Any] | None:
    """The journal's latest non-FROZEN row (any version)."""
    row = session.execute(
        text(
            """
            SELECT id, action, strategy_version_id, prior_strategy_version_id,
                   trial_id, reason_codes, occurred_at
            FROM paper_strategy_activation_events
            WHERE action <> 'FROZEN'
            ORDER BY occurred_at DESC, id DESC
            LIMIT 1
            """
        )
    ).mappings().one_or_none()
    return None if row is None else dict(row)


def _pause_record(session: Session, *, frozen_event_id: object) -> dict[str, Any] | None:
    value = session.execute(
        text(
            """
            SELECT event_data FROM audit_events
            WHERE action = :action AND entity_id = :entity_id
            """
        ),
        {"action": GUARD_PAUSED_AUDIT_ACTION, "entity_id": frozen_event_id},
    ).scalar_one_or_none()
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, dict) else None


def _paused_release_cycle(
    session: Session, *, active: Mapping[str, Any], now: datetime,
    account_drawdown: Decimal | None,
) -> StrategyActivationCycleResult | None:
    """W-36 B: hold, or automatically resume, a timed performance pause.

    None means "not a timed pause under the active rule": the caller keeps the
    standing freeze that waits for the owner (W-27). Runs inside the governor's
    two advisory locks, so one resume row is appended at most once; its
    idempotency key is the pause row, so a second writer fails and rolls back.
    """
    codes = tuple(str(code) for code in active.get("reason_codes") or ())
    if (
        RUNTIME_GUARD_TIMED_PAUSE not in codes
        or RUNTIME_GUARD_THIRD_TRIP_FREEZE in codes
        or paper_autopilot.HARD_FREEZE_REASON in codes
        or not runtime_guard_pause_active(now)
    ):
        return None
    version = str(active["version"])
    trial_hash = _optional_string(active["trial_hash"])
    pause_id = active["activation_event_id"]
    paused_at = active["occurred_at"].astimezone(UTC)

    def held(reasons: tuple[str, ...]) -> StrategyActivationCycleResult:
        return StrategyActivationCycleResult(
            "DEFERRED", (RUNTIME_GUARD_PAUSED_AWAITING_RESUME, *reasons),
            action="FROZEN", strategy_version=version, trial_hash=trial_hash,
        )

    # Section 14 item 2: E2 is checked on every cycle of a pause, before the
    # "not yet time" hold. The measure is the worst drawdown since the anchor, so
    # a recovery of equity does not clear a breach.
    anchor, equity_drawdown = _equity_drawdown_since_authorization(
        session, strategy_version_id=active["strategy_version_id"]
    )
    if (
        equity_drawdown is not None
        and equity_drawdown > paper_autopilot.ROLLBACK_EQUITY_DRAWDOWN
        and now > paused_at
    ):
        return _end_pause_with_owner_freeze(
            session, active=active, now=now, anchor=anchor, drawdown=equity_drawdown,
        )
    schedule = _pause_schedule(session, paused_at=paused_at)
    current = _current_signal_session(session, now=now)
    if schedule is not None and now < schedule.resume_not_before:
        return held(())
    reasons: list[str] = []
    if equity_drawdown is None:
        reasons.append(RESUME_EQUITY_DRAWDOWN_UNKNOWN)
    if schedule is None or current is None or current < schedule.resume_session:
        reasons.append(RESUME_CALENDAR_UNKNOWN)
    if _performance_trips_since_authorization(
        session, strategy_version_id=active["strategy_version_id"]
    ) > AUTOMATIC_RESUME_TRIP_LIMIT:
        reasons.append(RESUME_TRIP_LIMIT_REACHED)
    record = _pause_record(session, frozen_event_id=pause_id)
    trip_number = None if record is None else record.get("trip_number")
    if (
        record is None
        or type(trip_number) is not int
        or not 1 <= trip_number <= AUTOMATIC_RESUME_TRIP_LIMIT
        or record.get("automatic_resume_possible") is not True
    ):
        reasons.append(RESUME_PAUSE_RECORD_INVALID)
    authorizing = _last_authorizing_row(session)
    if (
        record is None
        or record.get("strategy_version") != version
        or record.get("parameter_hash") != active["parameter_hash"]
        or authorizing is None
        or authorizing["strategy_version_id"] != active["strategy_version_id"]
        or authorizing["action"] not in {"PROMOTED", "EXPERIMENTAL"}
        or authorizing["prior_strategy_version_id"] != active["prior_strategy_version_id"]
        or authorizing["trial_id"] != active["trial_id"]
        or authorizing["occurred_at"].astimezone(UTC) >= paused_at
    ):
        reasons.append(RESUME_IDENTITY_MISMATCH)
    if now <= paused_at:
        reasons.append(RESUME_CLOCK_NOT_AFTER_PAUSE)
    if account_drawdown is None:
        reasons.append(paper_autopilot.ACCOUNT_DRAWDOWN_UNKNOWN_REASON)
    elif paper_autopilot.hard_freeze_required(account_drawdown):
        reasons.append(RESUME_DRAWDOWN_AT_HARD_FREEZE)
    reasons.extend(_switch_safety_reasons(session, now=now))
    if reasons:
        _record_resume_deferral(
            session, pause_id=pause_id, current=current, reasons=tuple(reasons), now=now,
        )
        return held(tuple(reasons))
    assert authorizing is not None and schedule is not None and current is not None
    action = str(authorizing["action"])
    # Migration 0029 admits an EXPERIMENTAL row only with the owner-research code;
    # the release under assessment is still that owner research.
    resume_codes = (
        (OWNER_RESEARCH_REASON, RUNTIME_GUARD_AUTOMATIC_RESUME)
        if action == "EXPERIMENTAL" else (RUNTIME_GUARD_AUTOMATIC_RESUME,)
    )
    resume_id = _append_activation(
        session,
        strategy_version_id=active["strategy_version_id"],
        prior_strategy_version_id=active["prior_strategy_version_id"],
        trial_id=active["trial_id"],
        action=action,
        reason_codes=resume_codes,
        paper_authority=True,
        now=now,
        identity_suffix=f"runtime-guard-resume:{pause_id}",
    )
    _append_audit(
        session,
        action=GUARD_RESUMED_AUDIT_ACTION,
        entity_type="paper_strategy_activation",
        entity_id=resume_id,
        event_data={
            "policy_version": RUNTIME_GUARD_PAUSE_POLICY_VERSION,
            "pause_activation_event_id": str(pause_id),
            "paused_at": paused_at.isoformat(),
            "trip_number": trip_number,
            "paused_signal_sessions": [
                value.isoformat() for value in schedule.paused_sessions
            ],
            "first_resume_signal_session": schedule.resume_session.isoformat(),
            "resume_signal_session": current.isoformat(),
            "strategy_version": version,
            "parameter_hash": str(active["parameter_hash"]),
            "account_drawdown": str(account_drawdown),
            "paper_authority": True,
            "live_authority": False,
        },
        idempotency_key=f"paper-runtime-guard-resume:{pause_id}",
        now=now,
    )
    return StrategyActivationCycleResult(
        "COMPLETE", resume_codes, action=action, strategy_version=version,
        trial_hash=trial_hash,
    )


def _end_pause_with_owner_freeze(
    session: Session, *, active: Mapping[str, Any], now: datetime,
    anchor: datetime | None, drawdown: Decimal,
) -> StrategyActivationCycleResult:
    """E2 breached during a pause: a FROZEN row without the pause code (owner acts).

    Idempotent per pause (identity from the pause row); it becomes the latest
    row, so later cycles answer FROZEN_AWAITING_OWNER_REACTIVATION.
    """
    pause_id = active["activation_event_id"]
    codes = (paper_autopilot.ROLLBACK_EQUITY_REASON, RUNTIME_GUARD_PAUSE_ENDED_OWNER_FREEZE)
    _retire_unsubmitted_plans(
        session,
        strategy_version_id=active["strategy_version_id"],
        action="PAPER_TRADE_PLAN_CANCELED_FOR_STRATEGY_FREEZE",
        reason_codes=codes,
        now=now,
    )
    frozen_id = _append_activation(
        session,
        strategy_version_id=active["strategy_version_id"],
        prior_strategy_version_id=active["prior_strategy_version_id"],
        trial_id=active["trial_id"],
        action="FROZEN",
        reason_codes=codes,
        paper_authority=False,
        now=now,
        identity_suffix=f"runtime-guard-pause-owner-freeze:{pause_id}",
    )
    record = _pause_record(session, frozen_event_id=pause_id)
    _append_audit(
        session,
        action=GUARD_PAUSE_OWNER_FREEZE_AUDIT_ACTION,
        entity_type="paper_strategy_activation",
        entity_id=frozen_id,
        event_data={
            "policy_version": RUNTIME_GUARD_PAUSE_POLICY_VERSION,
            "pause_activation_event_id": str(pause_id),
            "trip_number": None if record is None else record.get("trip_number"),
            "equity_drawdown_anchor": None if anchor is None else anchor.isoformat(),
            "equity_drawdown_since_anchor": str(drawdown),
            "equity_drawdown_limit": str(paper_autopilot.ROLLBACK_EQUITY_DRAWDOWN),
            "paper_authority": False,
            "live_authority": False,
        },
        idempotency_key=f"paper-runtime-guard-pause-owner-freeze:{pause_id}",
        now=now,
    )
    return StrategyActivationCycleResult(
        "COMPLETE", codes, action="FROZEN", strategy_version=str(active["version"]),
        trial_hash=_optional_string(active["trial_hash"]),
        assessment_status="ACCOUNT_DRAWDOWN",
    )


def _record_resume_deferral(
    session: Session, *, pause_id: object, current: date | None,
    reasons: tuple[str, ...], now: datetime,
) -> None:
    """Why a due resume waits: one audit row per pause, signal session and reasons."""
    digest = _hash_json(sorted(reasons))[:16]
    _append_audit(
        session,
        action=GUARD_RESUME_DEFERRED_AUDIT_ACTION,
        entity_type="paper_strategy_activation",
        entity_id=pause_id,
        event_data={
            "reason_codes": list(reasons),
            "signal_session": None if current is None else current.isoformat(),
            "paper_authority": False,
            "live_authority": False,
        },
        idempotency_key=(
            f"paper-runtime-guard-resume-deferred:{pause_id}:"
            f"{'unknown' if current is None else current.isoformat()}:{digest}"
        ),
        now=now,
    )


def _persist_assessment(
    session: Session,
    *,
    active: Mapping[str, Any],
    assessment: RuntimeAssessment,
    now: datetime,
) -> None:
    assessment_id = uuid.uuid5(
        ACTIVATION_NAMESPACE, f"runtime-assessment:{assessment.evidence_hash}"
    )
    inserted = session.execute(
        text(
            """
            INSERT INTO paper_strategy_runtime_assessments
              (id, strategy_version_id, activation_event_id, evidence_cutoff,
               evidence_hash, status, reason_codes, metrics, complete,
               paper_authority, live_authority, created_at)
            VALUES
              (:id, :strategy_version_id, :activation_event_id, :evidence_cutoff,
               :evidence_hash, :status, CAST(:reason_codes AS jsonb),
               CAST(:metrics AS jsonb), true, :paper_authority, false, :created_at)
            ON CONFLICT (evidence_hash) DO NOTHING
            RETURNING id
            """
        ),
        {
            "id": assessment_id,
            "strategy_version_id": active["strategy_version_id"],
            "activation_event_id": active["activation_event_id"],
            "evidence_cutoff": assessment.evidence_cutoff,
            "evidence_hash": assessment.evidence_hash,
            "status": assessment.status,
            "reason_codes": _json(list(assessment.reason_codes)),
            "metrics": _json(assessment.metrics),
            "paper_authority": assessment.status not in {"DEGRADED", "INVARIANT_FAILED"},
            "created_at": now,
        },
    ).scalar_one_or_none()
    if inserted is not None:
        _append_audit(
            session,
            action="PAPER_STRATEGY_RUNTIME_ASSESSED",
            entity_type="paper_strategy_runtime_assessment",
            entity_id=assessment_id,
            event_data={
                "status": assessment.status,
                "reason_codes": list(assessment.reason_codes),
                "evidence_hash": assessment.evidence_hash,
                "live_authority": False,
            },
            idempotency_key=f"paper-strategy-runtime:{assessment.evidence_hash}",
            now=now,
        )


def _switch_safety_reasons(session: Session, *, now: datetime) -> tuple[str, ...]:
    from swing_trading_assistant.strategy.switch_safety import complete_switch_checkpoint

    reasons: list[str] = []
    checkpoint = (
        session.execute(
            text(
                """
                SELECT checkpoint.*, snapshot.is_complete,
                       snapshot.broker AS snapshot_broker,
                       snapshot.broker_observed_at AS snapshot_observed_at,
                       EXISTS (SELECT 1 FROM paper_position_snapshot_items item
                               WHERE item.snapshot_id = snapshot.id
                                 AND item.quantity <> 0) AS snapshot_has_positions
                FROM paper_broker_checkpoints checkpoint
                JOIN portfolios portfolio ON portfolio.id = checkpoint.portfolio_id
                JOIN paper_position_snapshots snapshot
                  ON snapshot.id = checkpoint.position_snapshot_id
                 AND snapshot.portfolio_id = checkpoint.portfolio_id
                WHERE portfolio.portfolio_key = 'CHAMPION_PAPER'
                ORDER BY checkpoint.broker_observed_at DESC, checkpoint.id DESC
                LIMIT 1
                """
            )
        )
        .mappings()
        .one_or_none()
    )
    fresh = not (
        checkpoint is None
        or checkpoint["status"] != "CLEAR"
        or checkpoint["broker"] != "ALPACA_PAPER"
        or checkpoint["is_complete"] is not True
        or checkpoint["broker_observed_at"] < now - MAXIMUM_CHECKPOINT_AGE
        or checkpoint["broker_observed_at"] > now
        or not complete_switch_checkpoint(checkpoint)
    )
    if not fresh:
        reasons.append("PAPER_STRATEGY_SWITCH_REQUIRES_FRESH_CLEAR_CHECKPOINT")
    # The legacy `positions` table is never written; open exposure comes only
    # from the broker-observed snapshot and the portfolio commitment evidence.
    # Open positions no longer block a switch: each keeps its immutable plan
    # contract, but every one must be verifiably protected with an intact journal.
    protected_hashes: frozenset[str] = frozenset()
    if checkpoint is not None and (
        checkpoint["snapshot_has_positions"]
        or checkpoint["actual_positions"] != {}
        or checkpoint["expected_positions"] != {}
    ):
        from swing_trading_assistant.persistence.paper_execution import PersistenceConflict
        from swing_trading_assistant.strategy.switch_safety import protected_open_contracts

        protected = None
        if fresh:
            try:
                protected = protected_open_contracts(session, now=now)
            except (ArithmeticError, KeyError, TypeError, ValueError, PersistenceConflict):
                protected = None
        if protected is None:
            reasons.append("PAPER_STRATEGY_SWITCH_DEFERRED_UNPROTECTED_POSITIONS")
        else:
            protected_hashes = protected[1]
    from swing_trading_assistant.strategy.switch_safety import unresolved_entries

    if unresolved_entries(
        session, checkpoint=checkpoint, protected_plan_hashes=protected_hashes
    ):
        reasons.append("PAPER_STRATEGY_SWITCH_DEFERRED_NONTERMINAL_ENTRY")
    open_breakers: int = session.execute(
        text(
            """
            WITH latest AS (
              SELECT DISTINCT ON (scope_type, scope_key, breaker_type) state
              FROM circuit_breaker_events
              WHERE (scope_type = 'PORTFOLIO' AND scope_key = 'CHAMPION_PAPER')
                 OR (scope_type = 'SYSTEM' AND scope_key = 'PAPER_EXECUTION')
              ORDER BY scope_type, scope_key, breaker_type, event_version DESC
            )
            SELECT count(*) FROM latest WHERE state IN ('OPEN', 'HALF_OPEN')
            """
        )
    ).scalar_one()
    if open_breakers:
        reasons.append("PAPER_STRATEGY_SWITCH_DEFERRED_CIRCUIT_BREAKER")
    return tuple(reasons)


def _retire_unsubmitted_plans(
    session: Session,
    *,
    strategy_version_id: object,
    action: str,
    reason_codes: tuple[str, ...],
    now: datetime,
) -> None:
    plans = tuple(
        session.execute(
            text(
                """
                SELECT plan.id, plan.decision_hash
                FROM trade_plans plan
                JOIN signals signal ON signal.id = plan.signal_id
                WHERE plan.portfolio = 'CHAMPION_PAPER'
                  AND plan.state = 'PUBLISHED_NO_SUBMISSION'
                  AND signal.strategy_version_id = :strategy_version_id
                  AND NOT EXISTS (
                    SELECT 1 FROM order_intents intent
                    WHERE intent.trade_plan_id = plan.id
                      AND intent.purpose = 'ENTRY'
                  )
                FOR UPDATE OF plan
                """
            ),
            {"strategy_version_id": strategy_version_id},
        ).mappings()
    )
    for plan in plans:
        _append_audit(
            session,
            action=action,
            entity_type="trade_plan",
            entity_id=plan["id"],
            event_data={
                "decision_hash": plan["decision_hash"],
                "reason_codes": list(reason_codes),
                "paper_authority": False,
                "live_authority": False,
            },
            idempotency_key=f"{action.lower()}:{plan['id']}",
            now=now,
        )
    if plans:
        session.execute(
            text(
                """
                UPDATE trade_plans plan
                SET state = 'CANCELED'
                FROM signals signal
                WHERE signal.id = plan.signal_id
                  AND plan.portfolio = 'CHAMPION_PAPER'
                  AND plan.state = 'PUBLISHED_NO_SUBMISSION'
                  AND signal.strategy_version_id = :strategy_version_id
                  AND NOT EXISTS (
                    SELECT 1 FROM order_intents intent
                    WHERE intent.trade_plan_id = plan.id
                      AND intent.purpose = 'ENTRY'
                  )
                """
            ),
            {"strategy_version_id": strategy_version_id},
        )


def _append_activation(
    session: Session,
    *,
    strategy_version_id: object,
    prior_strategy_version_id: object | None,
    trial_id: object | None,
    action: str,
    reason_codes: tuple[str, ...],
    paper_authority: bool,
    now: datetime,
    identity_suffix: str,
) -> uuid.UUID:
    idempotency_key = f"paper-strategy-{action.lower()}:{identity_suffix}"
    event_id = uuid.uuid5(ACTIVATION_NAMESPACE, f"activation:{idempotency_key}")
    inserted = session.execute(
        text(
            """
            INSERT INTO paper_strategy_activation_events
              (id, strategy_version_id, prior_strategy_version_id, trial_id,
               action, reason_codes, idempotency_key, paper_authority,
               live_authority, occurred_at)
            VALUES
              (:id, :strategy_version_id, :prior_strategy_version_id, :trial_id,
               :action, CAST(:reason_codes AS jsonb), :idempotency_key,
               :paper_authority, false, :occurred_at)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "id": event_id,
            "strategy_version_id": strategy_version_id,
            "prior_strategy_version_id": prior_strategy_version_id,
            "trial_id": trial_id,
            "action": action,
            "reason_codes": _json(list(reason_codes)),
            "idempotency_key": idempotency_key,
            "paper_authority": paper_authority,
            "occurred_at": now,
        },
    ).scalar_one_or_none()
    if inserted is None:
        raise RuntimeError("Paper strategy activation event already exists.")
    _append_audit(
        session,
        action=f"PAPER_STRATEGY_{action}",
        entity_type="paper_strategy_activation",
        entity_id=event_id,
        event_data={
            "reason_codes": list(reason_codes),
            "paper_authority": paper_authority,
            "live_authority": False,
        },
        idempotency_key=f"audit:{idempotency_key}",
        now=now,
    )
    return event_id


def _append_audit(
    session: Session,
    *,
    action: str,
    entity_type: str,
    entity_id: object,
    event_data: Mapping[str, object],
    idempotency_key: str,
    now: datetime,
) -> None:
    session.execute(
        text(
            """
            INSERT INTO audit_events
              (id, actor, action, entity_type, entity_id, event_data,
               occurred_at, idempotency_key)
            VALUES
              (:id, 'system:deterministic-governor', :action, :entity_type,
               :entity_id, CAST(:event_data AS jsonb), :occurred_at,
               :idempotency_key)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "id": uuid.uuid5(ACTIVATION_NAMESPACE, f"audit:{idempotency_key}"),
            "action": action,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "event_data": _json(event_data),
            "occurred_at": now,
            "idempotency_key": idempotency_key,
        },
    )


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _hash_json(value: object) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _require_aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("now must be timezone-aware.")


def _require_approval_reference(value: str) -> None:
    """Owner approval references are short, printable ASCII identifiers."""
    if not value or len(value) > 128 or any(
        not (character.isascii() and (character.isalnum() or character in "-_.:"))
        for character in value
    ):
        raise ValueError("A bounded owner approval reference is required.")


def _optional_string(value: object) -> str | None:
    return None if value is None else str(value)


def _is_digest(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _trial_ordinal(
    session: Session,
    *,
    active: Mapping[str, Any],
    challenger: Mapping[str, Any],
) -> int:
    return int(
        session.execute(
            text(
                """
                SELECT count(*)
                FROM strategy_trials trial
                JOIN strategy_hypotheses hypothesis
                  ON hypothesis.id = trial.hypothesis_id
                WHERE trial.evaluator_version = :evaluator_version
                  AND trial.data_cutoff = :data_cutoff
                  AND hypothesis.base_strategy_id = :strategy_id
                  AND hypothesis.base_strategy_version = :strategy_version
                  AND hypothesis.base_parameter_hash = :parameter_hash
                  AND (
                    trial.created_at < :created_at
                    OR (
                      trial.created_at = :created_at
                      AND trial.id::text <= :trial_id
                    )
                  )
                """
            ),
            {
                "evaluator_version": EVALUATOR_VERSION,
                "data_cutoff": challenger["data_cutoff"],
                "strategy_id": active["strategy_id"],
                "strategy_version": active["version"],
                "parameter_hash": active["parameter_hash"],
                "created_at": challenger["created_at"],
                "trial_id": str(challenger["trial_id"]),
            },
        ).scalar_one()
    )


def _valid_trial_ordinal_for_promotion(value: object, expected: int) -> bool:
    return is_valid_trial_ordinal(value) and is_valid_trial_ordinal(expected) and value == expected


def _promotion_evidence_mode_is_valid(value: object) -> bool:
    """Explicitly exclude five-day diagnostic replay from promotion authority."""
    return value in {"ELAPSED_EVIDENCE", "SIGNAL_STARVATION_REPLAY"}


def _finite_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except ArithmeticError:
        return None
    return parsed if parsed.is_finite() else None


def _comparison_returns_are_valid(comparison: Mapping[str, Any], *, require_positive: bool) -> bool:
    paper_return = _finite_decimal(comparison.get("paper_average_gross_return"))
    shadow_return = _finite_decimal(comparison.get("shadow_average_close_return"))
    return_delta = _finite_decimal(comparison.get("return_delta"))
    return (
        paper_return is not None
        and shadow_return is not None
        and return_delta is not None
        and (not require_positive or paper_return > 0)
        and (not require_positive or shadow_return > 0)
        and return_delta == paper_return - shadow_return
    )


def _optional_challenger_comparison_is_valid(value: object) -> bool:
    if value is None:
        return True
    return (
        isinstance(value, dict)
        and value.get("complete") is True
        and type(value.get("paper_closed_trades")) is int
        and int(value["paper_closed_trades"]) >= 1
        and type(value.get("shadow_observations")) is int
        and int(value["shadow_observations"]) >= 1
        and value.get("matched_horizon_sessions") == 10
        and _comparison_returns_are_valid(value, require_positive=True)
        and _is_digest(value.get("evidence_hash"))
    )


def _current_champion_calibration_is_valid(value: object) -> bool:
    return (
        isinstance(value, dict)
        and value.get("scope") == "CURRENT_CHAMPION_PAPER_AND_ACCEPTED_SHADOW"
        and value.get("complete") is True
        and value.get("qualifies_challenger") is False
        and type(value.get("paper_closed_trades")) is int
        and int(value["paper_closed_trades"]) >= 1
        and type(value.get("shadow_observations")) is int
        and int(value["shadow_observations"]) >= 1
        and value.get("matched_horizon_sessions") == 10
        and _comparison_returns_are_valid(value, require_positive=False)
        and _is_digest(value.get("evidence_hash"))
    )


def _account_drawdown(session: Session, *, since: datetime | None) -> Decimal | None:
    """Paper account peak-to-latest drawdown from complete broker observations.

    `since=None` measures from the all-time Paper peak (hard freeze); otherwise
    the maximum peak-to-trough drawdown observed since `since` (rollback).
    """
    row = session.execute(
        text(
            """
            WITH series AS (
              SELECT observation.equity,
                     max(observation.equity) OVER (
                       ORDER BY observation.broker_observed_at, observation.id
                     ) AS running_peak,
                     row_number() OVER (
                       ORDER BY observation.broker_observed_at DESC, observation.id DESC
                     ) AS recency
              FROM paper_account_observations observation
              JOIN portfolios portfolio ON portfolio.id = observation.portfolio_id
              WHERE portfolio.portfolio_key = 'CHAMPION_PAPER'
                AND observation.broker = 'ALPACA_PAPER'
                AND observation.is_complete = true
                AND observation.equity > 0
                AND (CAST(:since AS timestamptz) IS NULL
                     OR observation.broker_observed_at >= CAST(:since AS timestamptz))
            )
            SELECT
              (SELECT (running_peak - equity) / running_peak FROM series
               WHERE recency = 1) AS latest_drawdown,
              (SELECT max((running_peak - equity) / running_peak) FROM series)
                AS maximum_drawdown
            """
        ),
        {"since": since},
    ).mappings().one()
    value = row["latest_drawdown"] if since is None else row["maximum_drawdown"]
    return None if value is None else Decimal(str(value))


def _sessions_since_last_promotion(session: Session, *, now: datetime) -> int | None:
    return cast_optional_int(
        session.execute(
            text(
                """
                WITH last_promotion AS (
                  SELECT max(occurred_at) AS occurred_at
                  FROM paper_strategy_activation_events
                  WHERE action IN ('PROMOTED', 'EXPERIMENTAL')
                )
                SELECT CASE WHEN last_promotion.occurred_at IS NULL THEN NULL ELSE (
                  SELECT count(*) FROM market_sessions market
                  WHERE market.close_at > last_promotion.occurred_at
                    AND market.close_at <= :now
                ) END
                FROM last_promotion
                """
            ),
            {"now": now},
        ).scalar_one()
    )


def cast_optional_int(value: object) -> int | None:
    return None if value is None else int(str(value))


def _apply_autopilot_rollback(
    session: Session,
    *,
    active: Mapping[str, Any],
    assessment: RuntimeAssessment,
    now: datetime,
) -> RuntimeAssessment:
    """Add the envelope rollback rules (docs/18 T5) on top of the runtime gates."""
    if assessment.metrics.get("policy_version") == RUNTIME_GUARD_PAUSE_POLICY_VERSION:
        return _apply_envelope_v2(session, active=active, assessment=assessment, now=now)
    if assessment.status in {"DEGRADED", "INVARIANT_FAILED"}:
        return assessment
    base_average: Decimal | None = None
    if active["prior_strategy_version_id"] is not None:
        base = _assess_promoted_release(
            session,
            active={
                "activation_event_id": active["activation_event_id"],
                "strategy_version_id": active["prior_strategy_version_id"],
                "occurred_at": active["occurred_at"],
            },
            now=now,
            # The prior release is a benchmark, not a guarded release: its
            # average keeps every closed trade, as before W-28.
            guard_window=False,
        )
        raw = base.metrics.get("average_realized_r")
        base_average = None if raw is None else Decimal(str(raw))
    raw_average = assessment.metrics.get("average_realized_r")
    closed = assessment.metrics.get("closed_trades")
    reasons = paper_autopilot.rollback_reasons(
        closed_trades=closed if isinstance(closed, int) else 0,
        average_r=None if raw_average is None else Decimal(str(raw_average)),
        base_average_r=base_average,
        equity_drawdown_since_promotion=_account_drawdown(
            session, since=active["occurred_at"]
        ),
    )
    metrics = {
        **assessment.metrics,
        "autopilot_policy_version": paper_autopilot.AUTOPILOT_POLICY_VERSION,
        "base_average_realized_r": None if base_average is None else str(base_average),
    }
    if not reasons:
        return replace(assessment, metrics=metrics)
    return replace(
        assessment,
        status="DEGRADED",
        reason_codes=reasons,
        evidence_hash=_hash_json(
            {"runtime": assessment.evidence_hash, "autopilot": list(reasons), "metrics": metrics}
        ),
        metrics=metrics,
    )


def _owner_authorization_time(session: Session, *, strategy_version_id: object) -> datetime | None:
    """W-36 B: the version's latest owner-side authorization (the E2 anchor).

    Its latest PROMOTED or EXPERIMENTAL row that is not an automatic resume: an
    activation or an owner re-activation. A pause and resume never move it.
    """
    value = session.execute(
        text(
            """
            SELECT max(authorized.occurred_at)
            FROM paper_strategy_activation_events authorized
            WHERE authorized.strategy_version_id = :strategy_version_id
              AND authorized.action IN ('PROMOTED', 'EXPERIMENTAL')
              AND NOT authorized.reason_codes @> CAST(:resume AS jsonb)
            """
        ),
        {
            "strategy_version_id": strategy_version_id,
            "resume": _json([RUNTIME_GUARD_AUTOMATIC_RESUME]),
        },
    ).scalar_one()
    if value is None:
        return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise RuntimeError("Paper owner authorization time is invalid.")
    return value.astimezone(UTC)


def _equity_drawdown_since_authorization(
    session: Session, *, strategy_version_id: object
) -> tuple[datetime | None, Decimal | None]:
    """(anchor, maximum account drawdown since it); None where unknown."""
    anchor = _owner_authorization_time(session, strategy_version_id=strategy_version_id)
    return anchor, None if anchor is None else _account_drawdown(session, since=anchor)


def _apply_envelope_v2(
    session: Session,
    *,
    active: Mapping[str, Any],
    assessment: RuntimeAssessment,
    now: datetime,
) -> RuntimeAssessment:
    """W-36 B addendum: E1 is reported only; E2 is evaluated first and freezes.

    E2 is measured from the owner-side authorization, never from an automatic
    resume, and is evaluated even when the runtime status is already DEGRADED
    from the performance trigger: a breach then is an owner freeze (the E2 code
    comes first, so `_is_performance_trip` is false). INVARIANT_FAILED returns
    unchanged, as in v1.
    """
    if assessment.status == "INVARIANT_FAILED":
        return assessment
    base_average: Decimal | None = None
    base_closed: int | None = None
    if active["prior_strategy_version_id"] is not None:
        base = _assess_promoted_release(
            session,
            active={
                "activation_event_id": active["activation_event_id"],
                "strategy_version_id": active["prior_strategy_version_id"],
                "occurred_at": active["occurred_at"],
            },
            now=now,
            guard_window=False,
        )
        raw = base.metrics.get("average_realized_r")
        base_average = None if raw is None else Decimal(str(raw))
        raw_closed = base.metrics.get("closed_trades")
        base_closed = raw_closed if isinstance(raw_closed, int) else None
    raw_average = assessment.metrics.get("average_realized_r")
    average = None if raw_average is None else Decimal(str(raw_average))
    closed_value = assessment.metrics.get("closed_trades")
    closed = closed_value if isinstance(closed_value, int) else 0
    anchor, drawdown = _equity_drawdown_since_authorization(
        session, strategy_version_id=active["strategy_version_id"]
    )
    reasons = paper_autopilot.rollback_reasons(
        closed_trades=closed,
        average_r=average,
        base_average_r=base_average,
        equity_drawdown_since_promotion=drawdown,
        average_rule_enforced=False,
    )
    gap = None if average is None or base_average is None else average - base_average
    metrics = {
        **assessment.metrics,
        "autopilot_policy_version": paper_autopilot.AUTOPILOT_POLICY_VERSION,
        "base_average_realized_r": None if base_average is None else str(base_average),
        # E1 (average below base) is a reported number under this policy.
        "average_below_base_rule": E1_REPORT_ONLY_MARKER,
        "base_closed_trades": base_closed,
        "window_closed_trades": closed,
        "average_r_gap_to_base": None if gap is None else str(gap),
        "average_below_base_level_reached": bool(
            closed >= paper_autopilot.ROLLBACK_MINIMUM_TRADES
            and gap is not None
            and gap < -paper_autopilot.ROLLBACK_AVERAGE_R_MARGIN
        ),
        "equity_drawdown_anchor": None if anchor is None else anchor.isoformat(),
        "equity_drawdown_since_anchor": None if drawdown is None else str(drawdown),
        "equity_drawdown_limit": str(paper_autopilot.ROLLBACK_EQUITY_DRAWDOWN),
    }
    if not reasons:
        return replace(assessment, metrics=metrics)
    codes = (
        *reasons,
        *(assessment.reason_codes if assessment.status == "DEGRADED" else ()),
    )
    return replace(
        assessment,
        status="DEGRADED",
        reason_codes=codes,
        evidence_hash=_hash_json(
            {"runtime": assessment.evidence_hash, "autopilot": list(codes), "metrics": metrics}
        ),
        metrics=metrics,
    )


def _freeze(
    session: Session,
    *,
    active: Mapping[str, Any],
    now: datetime,
    reason_codes: tuple[str, ...],
    identity_suffix: str,
    assessment_status: str,
) -> StrategyActivationCycleResult:
    """Stop new entries: retire unsubmitted plans and append FROZEN (IMMEDIATE mail).

    Open positions keep their broker GTC stops and exit lifecycle.
    """
    _retire_unsubmitted_plans(
        session,
        strategy_version_id=active["strategy_version_id"],
        action="PAPER_TRADE_PLAN_CANCELED_FOR_STRATEGY_FREEZE",
        reason_codes=reason_codes,
        now=now,
    )
    _append_activation(
        session,
        strategy_version_id=active["strategy_version_id"],
        prior_strategy_version_id=active["prior_strategy_version_id"],
        trial_id=active["trial_id"],
        action="FROZEN",
        reason_codes=reason_codes,
        paper_authority=False,
        now=now,
        identity_suffix=identity_suffix,
    )
    return StrategyActivationCycleResult(
        "COMPLETE",
        reason_codes,
        action="FROZEN",
        strategy_version=str(active["version"]),
        trial_hash=_optional_string(active["trial_hash"]),
        assessment_status=assessment_status,
    )


def _checkpoint_kill_cycle(
    session: Session, *, active: Mapping[str, Any], now: datetime,
) -> tuple[StrategyActivationCycleResult | None, tuple[str, ...]]:
    """W-47 A4 and K3-8: the Kill 2 and Kill 3 record steps, then the kill and
    hard-freeze step.

    Returns (result, open-incident codes). A None result is case (d): the caller
    runs the cycle exactly as before. Runs inside the governor's two advisory locks.
    Each rule evaluates every complete prefix and keeps its own records; the
    version is killed once (one kill activation per version, enforced here).
    """
    population = checkpoint_kill.load_kill2_population(
        checkpoint_kill.session_runner(session), as_of=now,
    )
    records = (
        (checkpoint_kill.KILL2, checkpoint_kill.record_kill2(
            session, active=active, now=now, population=population)),
        (checkpoint_kill.KILL3, checkpoint_kill.record_kill3(
            session, active=active, now=now, population=population)),
    )
    incident_codes = tuple(
        rule.incident_open_code for rule, record in records if record.open_incident is not None
    )
    codes = tuple(str(code) for code in active.get("reason_codes") or ())
    killed = checkpoint_kill.is_kill_row(active["action"], codes)
    hard_frozen = active["action"] == "FROZEN" and paper_autopilot.HARD_FREEZE_REASON in codes
    breached = tuple(
        (rule, record.breach) for rule, record in records if record.breach is not None
    )
    if not breached and not killed:
        return None, incident_codes

    def hard_due() -> bool:
        # 14.1 item 1: a hard freeze already on the latest row is kept without
        # recomputing its trigger; otherwise the same call as the unkilled cycle.
        return paper_autopilot.hard_freeze_required(_account_drawdown(session, since=None))

    if not killed:
        # K3-8: one kill activation per version. Distinct breach ids give distinct
        # activation keys, so this is checked explicitly: with any kill activation
        # already in the journal, a breach never writes a second one. (A latest
        # row that is not a kill row after a kill is a replacement, which has no
        # agreed design: W-47 section 16.)
        prior = _checkpoint_kill_activation(session)
        if prior is not None:
            raise RuntimeError(
                "A checkpoint kill activation already exists "
                f"({prior['id']}); one kill per version, and replacement after a "
                "kill is not supported."
            )
        extra = (
            (paper_autopilot.HARD_FREEZE_REASON,) if hard_frozen or hard_due() else ()
        )
        return _checkpoint_kill(
            session, breaches=breached, active=active, extra_codes=extra, now=now,
        ), incident_codes
    # Killed. K3-8: a later first breach of the other rule is linked to the
    # original kill activation; no activation, no state change, the active
    # identity stored at detection on the breach row is left as it is.
    original = _checkpoint_kill_activation(
        session, strategy_version_id=active["strategy_version_id"],
    ) or {"id": active["activation_event_id"], "reason_codes": list(codes)}
    original_rules = checkpoint_kill.killed_rules(original["reason_codes"])
    for rule, breach in breached:
        if rule not in original_rules:
            _link_checkpoint_kill_breach(
                session, rule=rule, breach=breach, kill=original, active=active, now=now,
            )
    kill_rules = checkpoint_kill.killed_rules(codes)
    if not hard_frozen and hard_due():
        # Case (b): a hard freeze first arises after the kill. One combined row
        # keeps the kill identity (the kill row's own rule codes); _freeze with only
        # the hard-freeze code would make a row without the kill codes the latest.
        combined = (*checkpoint_kill.kill_codes(kill_rules), paper_autopilot.HARD_FREEZE_REASON)
        kill_row_id = str(active["activation_event_id"])
        breach_ids = {rule.rule: str(breach["id"]) for rule, breach in breached}
        primary = kill_rules[0]
        _retire_unsubmitted_plans(
            session, strategy_version_id=active["strategy_version_id"],
            action=checkpoint_kill.RETIRED_PLAN_AUDIT_ACTION, reason_codes=combined, now=now,
        )
        combined_id = _append_activation(
            session,
            strategy_version_id=active["strategy_version_id"],
            prior_strategy_version_id=active["prior_strategy_version_id"],
            trial_id=active["trial_id"],
            action="FROZEN",
            reason_codes=combined,
            paper_authority=False,
            now=now,
            identity_suffix=f"checkpoint-kill-hard-freeze:{kill_row_id}",
        )
        _append_audit(
            session, action=checkpoint_kill.KILL_HARD_FREEZE_AUDIT_ACTION,
            entity_type="paper_strategy_activation", entity_id=combined_id,
            event_data={
                "rule": primary.rule,
                "breach_record_id": breach_ids.get(primary.rule),
                "rules": [rule.rule for rule in kill_rules],
                "breach_record_ids": {
                    rule.rule: breach_ids.get(rule.rule) for rule in kill_rules
                },
                "kill_activation_event_id": kill_row_id,
                "reason_codes": list(combined),
                "account_drawdown_hard_freeze": True,
                "paper_authority": False, "live_authority": False,
            },
            idempotency_key=f"paper-checkpoint-kill-hard-freeze:{kill_row_id}", now=now,
        )
        return StrategyActivationCycleResult(
            "COMPLETE", combined, action="FROZEN", strategy_version=str(active["version"]),
            trial_hash=_optional_string(active["trial_hash"]),
            assessment_status="ACCOUNT_DRAWDOWN",
        ), incident_codes
    # Case (c): idle after the kill. The latest row alone decides, on a restart too.
    return StrategyActivationCycleResult(
        "DEFERRED",
        (checkpoint_kill.CHAMPION_PAPER_IDLE_AFTER_KILL,
         *((paper_autopilot.HARD_FREEZE_REASON,) if hard_frozen else ())),
        action="FROZEN", strategy_version=str(active["version"]),
        trial_hash=_optional_string(active["trial_hash"]),
    ), incident_codes


def _checkpoint_kill_activation(
    session: Session, *, strategy_version_id: object | None = None,
) -> dict[str, Any] | None:
    """The first kill activation (either rule's code), of one version or of any."""
    row = session.execute(
        text(
            """
            SELECT id, strategy_version_id, reason_codes, occurred_at
            FROM paper_strategy_activation_events
            WHERE action = 'FROZEN'
              AND (reason_codes @> CAST(:kill2 AS jsonb)
                   OR reason_codes @> CAST(:kill3 AS jsonb))
              AND (CAST(:strategy_version_id AS uuid) IS NULL
                   OR strategy_version_id = CAST(:strategy_version_id AS uuid))
            ORDER BY occurred_at, id
            LIMIT 1
            """
        ),
        {
            "kill2": _json([checkpoint_kill.CHECKPOINT_KILL_2_REASON]),
            "kill3": _json([checkpoint_kill.CHECKPOINT_KILL_3_REASON]),
            "strategy_version_id": (
                None if strategy_version_id is None else str(strategy_version_id)
            ),
        },
    ).mappings().one_or_none()
    return None if row is None else dict(row)


def _breach_facts(rule: checkpoint_kill.KillRule, breach: Mapping[str, Any]) -> dict[str, Any]:
    """One rule's breach record, as the kill and link audits carry it (K3-8)."""
    return {
        "rule": rule.rule,
        "policy_version": rule.policy_version,
        "breach_record_id": str(breach["id"]),
        "evidence_hash": breach["evidence_hash"],
        "triggering_trade_count": int(breach["triggering_trade_count"]),
        "triggering_plan_id": str(breach["triggering_plan_id"]),
        "triggering_closed_at": _iso(breach["triggering_closed_at"]),
        "triggering_strategy_version_id": str(breach["triggering_strategy_version_id"]),
        "cumulative_r": str(breach["cumulative_r"]),
        "average_r": str(breach["average_r"]),
        "breach_detected_at": _iso(breach["detected_at"]),
        # The active identity stored on the breach row at detection (Q6).
        "breach_activation_event_id": (
            None if breach.get("activation_event_id") is None
            else str(breach["activation_event_id"])
        ),
    }


def _link_checkpoint_kill_breach(
    session: Session,
    *,
    rule: checkpoint_kill.KillRule,
    breach: Mapping[str, Any],
    kill: Mapping[str, Any],
    active: Mapping[str, Any],
    now: datetime,
) -> None:
    """K3-8: a later first breach of the other rule on an already killed version.

    Its breach record is already written by its own record step; this links it to
    the original kill activation in the audit trail. No activation is appended, so
    nothing changes state and the first kill cannot be softened. Idempotent.
    """
    kill_id = str(kill["id"])
    _append_audit(
        session, action=checkpoint_kill.KILL_BREACH_LINKED_AUDIT_ACTION,
        entity_type="paper_strategy_activation", entity_id=kill_id,
        event_data={
            **_breach_facts(rule, breach),
            "kill_activation_event_id": kill_id,
            "kill_reason_codes": [str(code) for code in kill.get("reason_codes") or ()],
            "latest_activation_event_id": str(active["activation_event_id"]),
            "linked_at": now.astimezone(UTC).isoformat(),
            "activation_appended": False,
            "paper_authority": False, "live_authority": False,
        },
        idempotency_key=f"paper-checkpoint-kill-breach-link:{breach['id']}", now=now,
    )


def _checkpoint_kill(
    session: Session,
    *,
    breaches: Sequence[tuple[checkpoint_kill.KillRule, Mapping[str, Any]]],
    active: Mapping[str, Any],
    extra_codes: tuple[str, ...],
    now: datetime,
) -> StrategyActivationCycleResult:
    """CP1-4 items 1-3 (K3-5): zero budget, no new entries, unsubmitted plans retired.

    A sibling of ``_freeze``. The codes are the breached rules' kill codes and the
    hard-freeze code only, never from ``active``: a kill row on top of a W-36 B pause
    carries no pause or third-trip code, so no automatic resume path can lift it and
    the trip count never sees it. Open positions keep their GTC stops and exits.
    ``breaches`` holds each rule whose first breach this assessment found: two
    rules breaching in the same assessment give one activation carrying both
    reason codes, and its audit identifies both breach records (K3-8).
    """
    if not breaches:
        raise ValueError("A checkpoint kill needs a breach record.")
    ordered = sorted(breaches, key=lambda item: checkpoint_kill.RULES.index(item[0]))
    rules = tuple(rule for rule, _ in ordered)
    codes = (*checkpoint_kill.kill_codes(rules), *extra_codes)
    primary_rule, primary = ordered[0]
    identity = ":".join(str(breach["id"]) for _, breach in ordered)
    # A4a item 4: the outstanding ENTRY commitments of the version at detection.
    outstanding = checkpoint_kill.outstanding_entries(
        checkpoint_kill.session_runner(session),
        strategy_version_id=active["strategy_version_id"],
    )
    _retire_unsubmitted_plans(
        session, strategy_version_id=active["strategy_version_id"],
        action=checkpoint_kill.RETIRED_PLAN_AUDIT_ACTION, reason_codes=codes, now=now,
    )
    kill_id = _append_activation(
        session,
        strategy_version_id=active["strategy_version_id"],
        prior_strategy_version_id=active["prior_strategy_version_id"],
        trial_id=active["trial_id"],
        action="FROZEN",
        reason_codes=codes,
        paper_authority=False,
        now=now,
        identity_suffix=f"checkpoint-kill:{identity}",
    )
    facts = _breach_facts(primary_rule, primary)
    _append_audit(
        session, action=checkpoint_kill.KILL_RECORDED_AUDIT_ACTION,
        entity_type="paper_strategy_activation", entity_id=kill_id,
        event_data={
            **{key: value for key, value in facts.items()
               if key != "breach_activation_event_id"},
            "rules": [rule.rule for rule in rules],
            "breach_records": [_breach_facts(rule, breach) for rule, breach in ordered],
            "kill_recorded_at": now.astimezone(UTC).isoformat(),
            "active_strategy_version_id": str(active["strategy_version_id"]),
            "active_strategy_version": str(active["version"]),
            "active_parameter_hash": str(active["parameter_hash"]),
            "active_activation_event_id": str(active["activation_event_id"]),
            "active_reason_codes": [str(code) for code in active.get("reason_codes") or ()],
            "reason_codes": list(codes),
            "outstanding_entries_at_detection": {
                "count": outstanding["count"], "by_class": outstanding["by_class"],
                "entries": [
                    {key: entry[key] for key in (
                        "order_intent_id", "trade_plan_id", "execution_state",
                        "latest_attempt_event", "entry_class")}
                    for entry in outstanding["entries"]
                ],
                "note": "A detection snapshot; it does not establish the eventual "
                        "late-fill count.",
            },
            "paper_authority": False, "live_authority": False,
        },
        idempotency_key=f"paper-checkpoint-kill:{identity}", now=now,
    )
    return StrategyActivationCycleResult(
        "COMPLETE", codes, action="FROZEN", strategy_version=str(active["version"]),
        trial_hash=_optional_string(active["trial_hash"]),
        assessment_status="CHECKPOINT_KILL",
    )


def _iso(value: object) -> str:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)
