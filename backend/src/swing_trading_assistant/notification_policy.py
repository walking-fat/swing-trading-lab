"""Per-source owner-notification delivery policy (docs/18 owner decision 3).

Each notification source (and, where the owner distinguished them, subtype) maps
to one delivery mode:

* ``IMMEDIATE``: enqueue into ``notification_outbox`` and email as today.
* ``DIGEST``: do not enqueue. The source record (audit/journal row) is left
  unchanged and the weekly digest aggregates it from the source tables.
* ``OFF``: do not enqueue and do not list it in the weekly digest.

The policy is enforced at enqueue time, so the outbox never holds rows that are
not meant to be sent. Overrides come from ``NOTIFICATION_POLICY_<KEY>`` env
values (the same ``.env.notification`` the host health alert reads).

This module is deliberately dependency-free: ``config`` imports it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

IMMEDIATE = "IMMEDIATE"
DIGEST = "DIGEST"
OFF = "OFF"
MODES = frozenset({IMMEDIATE, DIGEST, OFF})
ENV_PREFIX = "NOTIFICATION_POLICY_"

STRATEGY_ACTIVATION_EXPERIMENTAL = "STRATEGY_ACTIVATION_EXPERIMENTAL"
STRATEGY_ACTIVATION_PROMOTED = "STRATEGY_ACTIVATION_PROMOTED"
STRATEGY_ACTIVATION_FROZEN = "STRATEGY_ACTIVATION_FROZEN"
STRATEGY_ACTIVATION_ROLLED_BACK = "STRATEGY_ACTIVATION_ROLLED_BACK"
OWNER_OPPORTUNITY = "OWNER_OPPORTUNITY"
OWNER_OPPORTUNITY_UPDATE = "OWNER_OPPORTUNITY_UPDATE"
INTENT_SAFETY = "INTENT_SAFETY"
INTENT_ROUTINE = "INTENT_ROUTINE"
EXIT_SAFETY = "EXIT_SAFETY"
EXIT_ROUTINE = "EXIT_ROUTINE"
DIAGNOSTIC_EARLY_REPLAY = "DIAGNOSTIC_EARLY_REPLAY"
DIAGNOSTIC_EVIDENCE_FAILURE = "DIAGNOSTIC_EVIDENCE_FAILURE"
DIAGNOSTIC_EXECUTION_STARVATION = "DIAGNOSTIC_EXECUTION_STARVATION"
DAILY_BRIEF = "DAILY_BRIEF"
DAILY_BRIEF_ACTIONABLE = "DAILY_BRIEF_ACTIONABLE"
HEALTH_INCIDENT = "HEALTH_INCIDENT"
WEEKLY_DIGEST = "WEEKLY_DIGEST"
OWNER_EXIT_ADVICE = "OWNER_EXIT_ADVICE"
MONTHLY_SCORECARD = "MONTHLY_SCORECARD"
CHECKPOINT_KILL_INCIDENT = "CHECKPOINT_KILL_INCIDENT"

DEFAULTS: Mapping[str, str] = MappingProxyType({
    # Owner email policy T3b (2026-09-28): only actionable, short mail.
    STRATEGY_ACTIVATION_EXPERIMENTAL: IMMEDIATE,
    STRATEGY_ACTIVATION_PROMOTED: IMMEDIATE,
    STRATEGY_ACTIVATION_FROZEN: IMMEDIATE,
    STRATEGY_ACTIVATION_ROLLED_BACK: IMMEDIATE,
    OWNER_OPPORTUNITY: IMMEDIATE,
    OWNER_OPPORTUNITY_UPDATE: IMMEDIATE,
    # Exit advice for sent owner opportunities (ASSUMED position until T10).
    OWNER_EXIT_ADVICE: IMMEDIATE,
    # Safety: intent UNKNOWN/QUARANTINED; exit QUARANTINED or any discrepancy.
    # A position without broker protection is a host health incident (HEALTH_INCIDENT).
    INTENT_SAFETY: IMMEDIATE,
    EXIT_SAFETY: IMMEDIATE,
    HEALTH_INCIDENT: IMMEDIATE,
    # Paper fills, exit phases, diagnostics and starvation stay in the DB only.
    INTENT_ROUTINE: OFF,
    EXIT_ROUTINE: OFF,
    DIAGNOSTIC_EARLY_REPLAY: OFF,
    DIAGNOSTIC_EVIDENCE_FAILURE: OFF,
    DIAGNOSTIC_EXECUTION_STARVATION: OFF,
    # The Paper daily brief is never emailed.
    DAILY_BRIEF: OFF,
    DAILY_BRIEF_ACTIONABLE: OFF,
    # Weekly digest code is kept; enable via NOTIFICATION_POLICY_WEEKLY_DIGEST=IMMEDIATE.
    WEEKLY_DIGEST: OFF,
    MONTHLY_SCORECARD: IMMEDIATE,
    # W-47: owner line of 2026-12-14 (owner-decisions "W-47 kill record", line 3):
    # immediate owner-only P1 mail for an unresolved Kill 2 UNKNOWN incident at 100
    # or more eligible closes, once per incident. An exception to the default-OFF
    # rule for new types.
    CHECKPOINT_KILL_INCIDENT: IMMEDIATE,
})
# Safety sources may never be silenced entirely.
NEVER_OFF = frozenset({INTENT_SAFETY, EXIT_SAFETY, HEALTH_INCIDENT})
# Quarantined/UNKNOWN intents, exit discrepancies (authority.md rule 6) and
# critical host health incidents: IMMEDIATE only, never deferred into a digest.
IMMEDIATE_ONLY = frozenset({INTENT_SAFETY, EXIT_SAFETY, HEALTH_INCIDENT})
# The digest itself cannot be deferred into a digest.
NO_DIGEST = frozenset({WEEKLY_DIGEST, MONTHLY_SCORECARD})

INTENT_SAFETY_STATES = frozenset({"UNKNOWN", "QUARANTINED"})
ACTIVATION_KEYS: Mapping[str, str] = MappingProxyType({
    "EXPERIMENTAL": STRATEGY_ACTIVATION_EXPERIMENTAL,
    "PROMOTED": STRATEGY_ACTIVATION_PROMOTED,
    "FROZEN": STRATEGY_ACTIVATION_FROZEN,
    "ROLLED_BACK": STRATEGY_ACTIVATION_ROLLED_BACK,
})


class NotificationPolicyError(ValueError):
    """An override names an unknown source or an unsafe mode."""


@dataclass(frozen=True, slots=True)
class NotificationPolicy:
    modes: Mapping[str, str]

    @classmethod
    def default(cls) -> NotificationPolicy:
        return cls(DEFAULTS)

    @classmethod
    def all_immediate(cls) -> NotificationPolicy:
        """Pre-T3 behaviour: every source emailed individually (tests/tools only)."""
        return cls(MappingProxyType(dict.fromkeys(DEFAULTS, IMMEDIATE)))

    @classmethod
    def from_overrides(cls, overrides: Iterable[tuple[str, str]]) -> NotificationPolicy:
        modes = dict(DEFAULTS)
        for key, mode in overrides:
            modes[key] = mode
        policy = cls(MappingProxyType(modes))
        policy.validate()
        return policy

    def validate(self) -> None:
        for key, mode in self.modes.items():
            if key not in DEFAULTS:
                raise NotificationPolicyError(f"Unknown notification policy key: {key}.")
            if mode not in MODES:
                raise NotificationPolicyError(
                    f"{ENV_PREFIX}{key} must be one of: IMMEDIATE, DIGEST, OFF."
                )
            if key in IMMEDIATE_ONLY and mode != IMMEDIATE:
                raise NotificationPolicyError(
                    f"{ENV_PREFIX}{key} is a safety notification and must be IMMEDIATE."
                )
            if key in NEVER_OFF and mode == OFF:
                raise NotificationPolicyError(
                    f"{ENV_PREFIX}{key} is a safety notification and cannot be OFF."
                )
            if key in NO_DIGEST and mode == DIGEST:
                raise NotificationPolicyError(f"{ENV_PREFIX}{key} cannot be DIGEST.")

    def mode(self, key: str) -> str:
        return self.modes.get(key, DEFAULTS[key])

    def immediate(self, key: str) -> bool:
        return self.mode(key) == IMMEDIATE

    def in_digest(self, key: str) -> bool:
        return self.mode(key) != OFF


def parse_overrides(source: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    """Collect ``NOTIFICATION_POLICY_<KEY>=<MODE>`` values; validation is separate."""
    overrides = []
    for name, raw in source.items():
        if not name.startswith(ENV_PREFIX):
            continue
        key = name[len(ENV_PREFIX):]
        if key not in DEFAULTS:
            raise NotificationPolicyError(f"Unknown notification policy key: {key}.")
        overrides.append((key, raw.strip().upper()))
    return tuple(sorted(overrides))


def intent_key(state: str) -> str:
    return INTENT_SAFETY if state in INTENT_SAFETY_STATES else INTENT_ROUTINE


def exit_key(phase: str, discrepancy_codes: object) -> str:
    has_discrepancy = (
        isinstance(discrepancy_codes, Sequence)
        and not isinstance(discrepancy_codes, (str, bytes))
        and len(discrepancy_codes) > 0
    )
    return EXIT_SAFETY if phase == "QUARANTINED" or has_discrepancy else EXIT_ROUTINE


def activation_key(action: str) -> str:
    try:
        return ACTIVATION_KEYS[action]
    except KeyError as error:
        raise NotificationPolicyError(f"Unsupported activation action: {action}.") from error
