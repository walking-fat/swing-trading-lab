"""Versioned action-specific evidence; no orders or external capabilities."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum


class ExitEvidenceAction(StrEnum):
    BROKER_RECONCILIATION = "BROKER_RECONCILIATION"
    TRADE_TARGET = "TRADE_TARGET"
    MANDATORY_EXIT = "MANDATORY_EXIT"
    RUNNER_STOP = "RUNNER_STOP"
    RESTORE_PRIOR_PROTECTION = "RESTORE_PRIOR_PROTECTION"


def _aware(value: datetime | None) -> bool:
    return (
        isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None
    )


def _price(value: Decimal | None) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


@dataclass(frozen=True, slots=True)
class ExitActionEvidence:
    """Original source timestamps; evaluated time never refreshes a source clock."""

    action: ExitEvidenceAction
    plan_decision_hash: str
    symbol: str
    evaluated_at: datetime
    broker_observed_at: datetime
    quote_at: datetime | None
    bid: Decimal | None
    ask: Decimal | None
    trade_at: datetime | None
    last_trade: Decimal | None
    events_valid_until: datetime
    session_close_at: datetime
    complete_close_at: datetime | None = None
    complete_close: Decimal | None = None
    complete_history_verified: bool = False
    version: int = 1

    def trade_current(self, now: datetime) -> bool:
        return bool(
            _aware(now)
            and _aware(self.trade_at)
            and _price(self.last_trade)
            and self.trade_at is not None
            and timedelta(0) <= now - self.trade_at <= timedelta(seconds=5)
        )

    def validation_codes(self, now: datetime) -> tuple[str, ...]:
        if (
            type(self.version) is not int
            or self.version != 1
            or not isinstance(self.action, ExitEvidenceAction)
            or not isinstance(self.plan_decision_hash, str)
            or len(self.plan_decision_hash) != 64
            or any(c not in "0123456789abcdef" for c in self.plan_decision_hash)
            or not isinstance(self.symbol, str)
            or not self.symbol
            or not all(
                _aware(t)
                for t in (
                    now,
                    self.evaluated_at,
                    self.broker_observed_at,
                    self.events_valid_until,
                    self.session_close_at,
                )
            )
        ):
            return ("ACTION_EVIDENCE_INVALID",)
        codes = []
        if not self.broker_observed_at <= self.evaluated_at <= now:
            codes.append("ACTION_EVIDENCE_CLOCK_INVALID")
        if not timedelta(0) <= now - self.broker_observed_at <= timedelta(seconds=5):
            codes.append("ACTION_BROKER_EVIDENCE_STALE")
        if (self.action is not ExitEvidenceAction.RESTORE_PRIOR_PROTECTION
                and now >= min(self.events_valid_until, self.session_close_at)):
            codes.append("ACTION_CONTEXT_EXPIRED")
        if self.action not in {
            ExitEvidenceAction.BROKER_RECONCILIATION,
            ExitEvidenceAction.RESTORE_PRIOR_PROTECTION,
        } and (
            not _aware(self.quote_at)
            or self.quote_at is None
            or not timedelta(0) <= now - self.quote_at <= timedelta(seconds=5)
            or not _price(self.bid)
            or not _price(self.ask)
            or self.bid is None
            or self.ask is None
            or self.ask <= self.bid
        ):
            codes.append("ACTION_QUOTE_EVIDENCE_INVALID")
        if self.action is ExitEvidenceAction.TRADE_TARGET and not self.trade_current(now):
            codes.append("ACTION_TRADE_EVIDENCE_STALE")
        if self.action is ExitEvidenceAction.RUNNER_STOP and (
            self.complete_history_verified is not True
            or not _aware(self.complete_close_at)
            or self.complete_close_at is None
            or self.complete_close_at > self.evaluated_at
            or not _price(self.complete_close)
        ):
            codes.append("ACTION_COMPLETE_BAR_INVALID")
        return tuple(codes)

    def command_codes(
        self,
        command_kind: str,
        *,
        plan_decision_hash: str,
        symbol: str,
        now: datetime,
        proposed_stop: Decimal | None = None,
    ) -> tuple[str, ...]:
        codes = list(self.validation_codes(now))
        if self.plan_decision_hash != plan_decision_hash or self.symbol != symbol:
            codes.append("ACTION_EVIDENCE_IDENTITY_MISMATCH")
        allowed = {
            ExitEvidenceAction.BROKER_RECONCILIATION: set(),
            ExitEvidenceAction.TRADE_TARGET: {
                "CANCEL_ENTRY_REMAINDER",
                "FIRST_REDUCTION",
                "RAISE_RUNNER_STOP",
            },
            ExitEvidenceAction.MANDATORY_EXIT: {"TIME_EXIT", "EVENT_EXIT", "EMERGENCY_EXIT"},
            ExitEvidenceAction.RUNNER_STOP: {"RAISE_RUNNER_STOP"},
            ExitEvidenceAction.RESTORE_PRIOR_PROTECTION: {"RESTORE_PRIOR_PROTECTION"},
        }
        if command_kind not in allowed.get(self.action, set()):
            codes.append("ACTION_EVIDENCE_COMMAND_MISMATCH")
        if command_kind == "RAISE_RUNNER_STOP" and (
            not _price(proposed_stop)
            or not _price(self.bid)
            or proposed_stop is None
            or self.bid is None
            or proposed_stop >= self.bid
            or self.complete_history_verified is not True
            or not _aware(self.complete_close_at)
            or self.complete_close_at is None
            or self.complete_close_at > self.evaluated_at
            or not _price(self.complete_close)
        ):
            codes.append("RUNNER_STOP_NOT_BELOW_EXECUTABLE_BID")
        return tuple(dict.fromkeys(codes))
