"""N-02 generation manifest: B0 plus V1/V2/V3, one start date, frozen identity.

Pure, no database. The repository reads the actual Paper authority from the
activation table and passes it in; the builder archives both the documented B0
hash and that active-authority hash. When they differ, B0 is a research
reference and no winner may automatically replace the different incumbent.
Each cohort is its own program with an independent USD 100,000 ledger under the
same frozen sizing, funding and risk envelope.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from swing_trading_assistant.strategy.champion_v1.models import TrendPullbackParameters
from swing_trading_assistant.strategy.exit_policy import (
    CONDITIONAL_EXIT_POLICY,
    EXECUTABLE_EXIT_POLICIES,
    TRAILING_V2_POLICY,
)
from swing_trading_assistant.strategy.paper_autopilot import AUTOPILOT_POLICY_VERSION_V3
from swing_trading_assistant.strategy.shadow_challenger import (
    GENERATION_ADMISSION_SESSIONS,
    GENERATION_COHORT_LABELS,
    GENERATION_DESCRIPTIVE_READ_INDEXES,
    GENERATION_INITIAL_EQUITY,
    GENERATION_LIFECYCLE_VERSION,
    GENERATION_MATURATION_SESSIONS,
    GENERATION_TERMINAL_SESSION_INDEX,
    PRODUCTION_PLANNING_POLICY_HASH,
    PRODUCTION_RISK_ENVELOPE_HASH,
    FrozenShadowProgram,
    generation_program_id,
)
from swing_trading_assistant.strategy.shadow_generation import (
    GenerationCalendar,
    GenerationIdentityError,
    canonical_hash,
)

MANIFEST_SCHEMA_VERSION = "shadow-generation-manifest-v1"
GENERATION_NAMESPACE = uuid.UUID("5d7c2a64-8f0b-4f9e-9d61-2f4f3b1c0a55")
GENERATION_EVALUATOR_VERSION = "trend-pullback-shadow-generation-v1"
# N-02 B0, verbatim: shallow pullback, conditional hold, 15-v2 sizing.
B0_PARAMETERS = TrendPullbackParameters(
    pullback_depth_min=Decimal("0.02"),
    pullback_depth_max=Decimal("0.10"),
    confirmation_minimum=2,
    close_location_minimum=Decimal("0.65"),
    maximum_entry_atr_multiple=Decimal("0.50"),
    maximum_entry_close_fraction=Decimal("0.02"),
    stop_atr_multiple=Decimal("0.25"),
    maximum_risk_fraction=Decimal("0.08"),
    exit_policy=CONDITIONAL_EXIT_POLICY,
)
WIDE_STOP_ATR_MULTIPLE = Decimal("0.50")
B0_SIZING_POLICY_VERSION = "champion-paper-research-15-v2"
COST_PER_SIDE = Decimal("0.001")

ADMISSION_ALREADY_OPEN = "SHADOW_GENERATION_ALREADY_OPEN"
ADMISSION_LEGACY_PROGRAM_OPEN = "SHADOW_LEGACY_PROGRAM_OPEN"
ADMISSION_NOT_PROSPECTIVE = "SHADOW_GENERATION_NOT_PROSPECTIVE"
ADMISSION_CALENDAR_MISMATCH = "SHADOW_GENERATION_CALENDAR_MISMATCH"
ADMISSION_AUTHORITY_UNAVAILABLE = "SHADOW_GENERATION_AUTHORITY_UNAVAILABLE"
ADMISSION_IDENTITY_CONFLICT = "SHADOW_GENERATION_IDENTITY_CONFLICT"


class GenerationAdmissionRefused(RuntimeError):
    """Admission fails closed; nothing is written."""

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware.")
    return value.astimezone(UTC)


def _digest_ok(value: str) -> bool:
    return len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def derived_parameter_sets(
    b0: TrendPullbackParameters = B0_PARAMETERS,
) -> dict[str, TrendPullbackParameters]:
    """N-02: V1 changes only the exit; V2 is V1 with the wide stop; V3 is B0 with it."""
    v1 = replace(b0, exit_policy=TRAILING_V2_POLICY)
    return {
        "B0": b0,
        "V1": v1,
        "V2": replace(v1, stop_atr_multiple=WIDE_STOP_ATR_MULTIPLE),
        "V3": replace(b0, stop_atr_multiple=WIDE_STOP_ATR_MULTIPLE),
    }


def verify_parameter_sets(sets: Mapping[str, TrendPullbackParameters]) -> None:
    """Exactly B0 plus three variants, each derived exactly as N-02 states."""
    if tuple(sorted(sets)) != GENERATION_COHORT_LABELS:
        raise GenerationIdentityError("A generation registers exactly B0, V1, V2 and V3.")
    if sets["B0"] != B0_PARAMETERS:
        raise GenerationIdentityError("B0 must be the documented N-02 parameter set.")
    expected = derived_parameter_sets(sets["B0"])
    if any(sets[label] != expected[label] for label in GENERATION_COHORT_LABELS):
        raise GenerationIdentityError("A variant is not derived from B0 exactly as N-02 states.")
    if (
        sets["V1"].changed_fields(sets["B0"]) != ("exit_policy",)
        or sets["V2"].changed_fields(sets["V1"]) != ("stop_atr_multiple",)
        or sets["V3"].changed_fields(sets["B0"]) != ("stop_atr_multiple",)
    ):
        raise GenerationIdentityError("A variant changes more than its registered field.")
    if any(item.exit_policy not in EXECUTABLE_EXIT_POLICIES for item in sets.values()):
        raise GenerationIdentityError("Every generation program needs an executable exit.")


@dataclass(frozen=True, slots=True)
class ActiveAuthority:
    """The Paper authority read from the activation table at admission."""

    strategy_id: str
    strategy_version: str
    parameter_hash: str


@dataclass(frozen=True, slots=True)
class GenerationRegistration:
    """What W-11 supplies; ``frozen_at`` is fixed so a retry is idempotent."""

    strategy_id: str
    registration_doc_path: str
    registration_doc_hash: str
    parameter_sets: Mapping[str, TrendPullbackParameters]
    calendar: GenerationCalendar
    universe_release_hash: str
    frozen_at: datetime
    risk_envelope_hash: str = PRODUCTION_RISK_ENVELOPE_HASH
    planning_policy_hash: str = PRODUCTION_PLANNING_POLICY_HASH


@dataclass(frozen=True, slots=True)
class GenerationManifest:
    generation_id: uuid.UUID
    manifest: Mapping[str, object]
    manifest_hash: str
    registration: GenerationRegistration
    authority: ActiveAuthority
    programs: tuple[FrozenShadowProgram, ...]

    @property
    def b0_documented_hash(self) -> str:
        return self.registration.parameter_sets["B0"].parameter_hash

    @property
    def b0_active_authority_hash(self) -> str:
        return self.authority.parameter_hash

    @property
    def b0_is_research_reference(self) -> bool:
        return self.b0_documented_hash != self.b0_active_authority_hash

    def program(self, label: str) -> FrozenShadowProgram:
        return next(item for item in self.programs if item.cohort_label == label)


def registration_document_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def generation_id_for(manifest_hash: str) -> uuid.UUID:
    return uuid.uuid5(GENERATION_NAMESPACE, f"generation:{manifest_hash}")


def build_generation_manifest(
    registration: GenerationRegistration, *, authority: ActiveAuthority
) -> GenerationManifest:
    """Freeze B0 + V1/V2/V3, the calendar and the B0-versus-authority check (N-02)."""
    verify_parameter_sets(registration.parameter_sets)
    frozen_at = _aware(registration.frozen_at, "frozen_at")
    calendar = registration.calendar
    if (
        not registration.registration_doc_path
        or not _digest_ok(registration.registration_doc_hash)
        or not _digest_ok(registration.universe_release_hash)
        or not _digest_ok(authority.parameter_hash)
        or authority.strategy_id != registration.strategy_id
        or frozen_at >= _aware(calendar.sessions[0].open_at, "open_at")
    ):
        raise GenerationIdentityError("Generation registration identity is invalid.")
    sets = registration.parameter_sets
    manifest: dict[str, object] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "lifecycle_version": GENERATION_LIFECYCLE_VERSION,
        "evaluator_version": GENERATION_EVALUATOR_VERSION,
        "autopilot_policy_version": AUTOPILOT_POLICY_VERSION_V3,
        "strategy_id": registration.strategy_id,
        "registration_doc_path": registration.registration_doc_path,
        "registration_doc_hash": registration.registration_doc_hash,
        "cohorts": {
            label: {
                "parameters": sets[label].as_json_value(),
                "parameter_hash": sets[label].parameter_hash,
            }
            for label in GENERATION_COHORT_LABELS
        },
        "b0_documented_hash": sets["B0"].parameter_hash,
        "b0_active_authority": {
            "strategy_id": authority.strategy_id,
            "strategy_version": authority.strategy_version,
            "parameter_hash": authority.parameter_hash,
        },
        "b0_is_research_reference": sets["B0"].parameter_hash != authority.parameter_hash,
        "sizing_policy_version": B0_SIZING_POLICY_VERSION,
        "risk_envelope_hash": registration.risk_envelope_hash,
        "planning_policy_hash": registration.planning_policy_hash,
        "universe_release_hash": registration.universe_release_hash,
        "initial_equity_per_program": str(GENERATION_INITIAL_EQUITY),
        "cost_per_side": str(COST_PER_SIDE),
        "admission_sessions": GENERATION_ADMISSION_SESSIONS,
        "maturation_sessions": GENERATION_MATURATION_SESSIONS,
        "terminal_session_index": GENERATION_TERMINAL_SESSION_INDEX,
        "descriptive_read_indexes": list(GENERATION_DESCRIPTIVE_READ_INDEXES),
        "frozen_calendar_hash": calendar.calendar_hash,
        "start_session": calendar.start_session.isoformat(),
        "admission_end_session": calendar.admission_end_session.isoformat(),
        "terminal_session": calendar.terminal_session.isoformat(),
        "frozen_at": frozen_at.isoformat(),
    }
    manifest_hash = canonical_hash(manifest)
    generation_id = generation_id_for(manifest_hash)
    programs = tuple(
        FrozenShadowProgram(
            id=generation_program_id(generation_id=generation_id, cohort_label=label),
            hypothesis_id=None,
            source_trial_id=None,
            strategy_id=registration.strategy_id,
            base_strategy_version=authority.strategy_version,
            base_parameter_hash=authority.parameter_hash,
            challenger_parameter_hash=sets[label].parameter_hash,
            challenger_parameters=sets[label].as_json_value(),
            risk_envelope_hash=registration.risk_envelope_hash,
            universe_release_hash=registration.universe_release_hash,
            market_calendar_hash=calendar.calendar_hash,
            planning_policy_hash=registration.planning_policy_hash,
            historical_evidence_hash=manifest_hash,
            initial_checkpoint_hash=canonical_hash(
                {
                    "manifest_hash": manifest_hash,
                    "cohort_label": label,
                    "independent_ledger": True,
                    "initial_equity": GENERATION_INITIAL_EQUITY,
                }
            ),
            initial_equity=GENERATION_INITIAL_EQUITY,
            initial_cash=GENERATION_INITIAL_EQUITY,
            initial_buying_power=GENERATION_INITIAL_EQUITY,
            holdout_started_on=calendar.start_session,
            holdout_planning_ends_on=calendar.admission_end_session,
            frozen_at=frozen_at,
            lifecycle_version=GENERATION_LIFECYCLE_VERSION,
            admission_sessions=GENERATION_ADMISSION_SESSIONS,
            maturation_sessions=GENERATION_MATURATION_SESSIONS,
            terminal_session_index=GENERATION_TERMINAL_SESSION_INDEX,
            descriptive_read_indexes=GENERATION_DESCRIPTIVE_READ_INDEXES,
            frozen_calendar_hash=calendar.calendar_hash,
            generation_id=generation_id,
            cohort_label=label,
        )
        for label in GENERATION_COHORT_LABELS
    )
    return GenerationManifest(
        generation_id=generation_id,
        manifest=manifest,
        manifest_hash=manifest_hash,
        registration=registration,
        authority=authority,
        programs=programs,
    )


def verify_generation_members(
    *,
    manifest_row: Mapping[str, object],
    programs: Sequence[FrozenShadowProgram],
    stored_program_hashes: Mapping[uuid.UUID, str],
) -> None:
    """Membership is the manifest: four programs, one start, one calendar, one hash.

    A program with a different manifest hash, a recomputed program hash that
    differs from the stored one (a mid-run identity change) or a missing or
    extra member fails closed.
    """
    manifest = manifest_row["manifest"]
    manifest_hash = manifest_row["manifest_hash"]
    if not isinstance(manifest, Mapping) or canonical_hash(manifest) != manifest_hash:
        raise GenerationIdentityError("Stored generation manifest does not recompute.")
    generation_id = manifest_row["generation_id"]
    if not isinstance(generation_id, uuid.UUID) or generation_id != generation_id_for(
        str(manifest_hash)
    ):
        raise GenerationIdentityError("Generation id does not bind its manifest hash.")
    labels = tuple(sorted(str(program.cohort_label) for program in programs))
    if labels != GENERATION_COHORT_LABELS:
        raise GenerationIdentityError("A generation has exactly the B0, V1, V2, V3 programs.")
    cohorts = manifest["cohorts"]
    authority = manifest["b0_active_authority"]
    if not isinstance(cohorts, Mapping) or not isinstance(authority, Mapping):
        raise GenerationIdentityError("Stored generation manifest is malformed.")
    for program in programs:
        cohort = cohorts.get(str(program.cohort_label))
        if (
            not isinstance(cohort, Mapping)
            or not program.is_generation
            or program.generation_id != generation_id
            or program.cohort_label is None
            or program.id
            != generation_program_id(generation_id=generation_id, cohort_label=program.cohort_label)
            or stored_program_hashes.get(program.id) != program.program_hash
            or program.historical_evidence_hash != manifest_hash
            or program.frozen_calendar_hash != manifest_row["frozen_calendar_hash"]
            or program.challenger_parameter_hash != cohort.get("parameter_hash")
            or program.base_parameter_hash != authority.get("parameter_hash")
            or program.base_parameter_hash != manifest_row["b0_active_authority_hash"]
            or program.holdout_started_on != manifest_row["start_session"]
            or program.holdout_planning_ends_on != manifest_row["admission_end_session"]
            or program.initial_equity != GENERATION_INITIAL_EQUITY
        ):
            raise GenerationIdentityError(
                f"Generation program {program.cohort_label} does not match its manifest."
            )
