"""Durable, email-only owner notifications over stored Paper evidence."""

from __future__ import annotations

import hashlib
import html
import json
import re
import smtplib
import ssl
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant.config import Settings
from swing_trading_assistant.database import build_session_factory
from swing_trading_assistant.event_analysis import event_email_text
from swing_trading_assistant.learning_activity import cancellation_study_lines
from swing_trading_assistant.notification_policy import (
    CHECKPOINT_KILL_INCIDENT,
    DAILY_BRIEF,
    DAILY_BRIEF_ACTIONABLE,
    DIAGNOSTIC_EARLY_REPLAY,
    DIAGNOSTIC_EVIDENCE_FAILURE,
    DIAGNOSTIC_EXECUTION_STARVATION,
    MONTHLY_SCORECARD,
    OWNER_EXIT_ADVICE,
    OWNER_OPPORTUNITY,
    OWNER_OPPORTUNITY_UPDATE,
    WEEKLY_DIGEST,
    NotificationPolicy,
    activation_key,
    exit_key,
    intent_key,
)
from swing_trading_assistant.opportunities import (
    OpportunityError,
    OpportunitySnapshot,
    PostgresOpportunityRepository,
)
from swing_trading_assistant.owner_advice import (
    record_assumed_advice,
    render_buy_email,
    render_exit_email,
    render_withdrawal_email,
)
from swing_trading_assistant.owner_opportunities import (
    prepare_references,
    render_reference_section,
    withdrawal_status,
)
from swing_trading_assistant.recommendations import (
    DailyNotificationFacts,
    RecommendationContractError,
    RecommendationSnapshot,
    effective_recommendation_snapshot,
    parse_daily_notification_facts,
    parse_recommendation_snapshot,
    recommendation_snapshot_is_current,
)
from swing_trading_assistant.scorecard import (
    CostInputs,
    collect_scorecard_facts,
    due_scorecard_slot,
    render_scorecard_email,
)
from swing_trading_assistant.signal_loss import append_daily_mail_block
from swing_trading_assistant.strategy import checkpoint_kill
from swing_trading_assistant.strategy.paper_autopilot import (
    AUTOPILOT_POLICY_VERSION,
    CORE_SYMBOL,
    HARD_FREEZE_REASON,
    PROMOTION_MINIMUM_AVERAGE_R,
    PROMOTION_MINIMUM_AVERAGE_R_IMPROVEMENT,
    PROMOTION_MINIMUM_PROFIT_FACTOR,
    PROMOTION_MINIMUM_TRADES,
)
from swing_trading_assistant.weekly_digest import (
    collect_digest_facts,
    due_slot,
    render_weekly_digest,
)

CLAIM_TTL = timedelta(minutes=10)
# A qualified opportunity only makes the most recent brief actionable, and only
# while that brief is fresh; older briefs never resurface for a later reference.
ACTIONABLE_BRIEF_MAX_AGE = timedelta(hours=24)
EXIT_ADVICE_MAX_AGE_DAYS = 3
MAX_BODY_CHARACTERS = 24_000
MAX_ADVISOR_EMAIL_CHARACTERS = 4_000
EMAIL_SUBJECT_PREFIX = "[Swing Paper]"
SHORT_SUBJECT_PREFIX = "[Swing]"
# Lower-case prefix used before 2026-10-01; still accepted for in-flight outbox rows.
LEGACY_SHORT_SUBJECT_PREFIX = "[swing]"
# Legacy Paper mail and T3b owner-action mail (owner_advice, scorecard, strategy).
OWNER_SUBJECT_PREFIXES = (
    EMAIL_SUBJECT_PREFIX,
    SHORT_SUBJECT_PREFIX,
    LEGACY_SHORT_SUBJECT_PREFIX,
)
SIGNAL_COHORT_SCOPE_NOTICE = (
    "Signal-cohort activity covers plans originating on the signal date, not trades "
    "executed that day. Zero cohort fills does not mean no trading today; older plans "
    "may execute today."
)
STALE_RECOMMENDATION_WARNING = (
    "Current Paper evidence could not verify this recommendation snapshot. "
    "Do not take any real-account action from this email; wait for a fresh, "
    "reconciled recommendation brief."
)
PAPER_INTENT_NOTIFICATION_STATES = (
    "ACKNOWLEDGED",
    "PARTIALLY_FILLED",
    "FILLED",
    "PROTECTED",
    "CLOSED",
    "REJECTED",
    "EXPIRED",
    "CANCELED",
    "UNKNOWN",
    "QUARANTINED",
)
PAPER_EXIT_NOTIFICATION_PHASES = (
    "INITIAL_PROTECTION",
    "FIRST_REDUCTION_PENDING",
    "RUNNER",
    "FULL_EXIT_PENDING",
    "PROTECTIVE_EXIT_PENDING",
    "CLOSED",
    "QUARANTINED",
)


@dataclass(frozen=True, slots=True)
class PendingNotification:
    id: uuid.UUID
    subject: str
    body: str
    attempt: int


@dataclass(frozen=True, slots=True)
class NotificationCycleResult:
    status: str
    reason_codes: tuple[str, ...]
    enqueued: int = 0
    notification_id: str | None = None
    delivery_diagnostic: dict[str, str | int] | None = None


class NotificationRepository(Protocol):
    def enqueue_advisor_reports(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int: ...

    def enqueue_paper_lifecycle_events(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int: ...

    def enqueue_strategy_activation_events(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int: ...

    def enqueue_strategy_diagnostics(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int: ...

    def enqueue_execution_starvation_assessments(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int: ...

    def enqueue_weekly_digest(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int: ...

    def enqueue_owner_exit_advice(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int: ...

    def enqueue_monthly_scorecard(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int: ...

    def claim(self, *, now: datetime) -> PendingNotification | None: ...

    def mark_sent(self, *, notification: PendingNotification, now: datetime) -> None: ...

    def mark_failed(
        self,
        *,
        notification: PendingNotification,
        error_class: str,
        now: datetime,
    ) -> None: ...


class EmailSender(Protocol):
    def send(self, *, subject: str, body: str) -> None: ...


class PostgresNotificationRepository:
    """Outbox writer. Every enqueue path consults the per-source delivery policy:
    only IMMEDIATE sources are inserted; DIGEST/OFF sources leave their audit or
    journal rows untouched and add nothing to the outbox."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        policy: NotificationPolicy | None = None,
        health_incident_log: Path | None = None,
        cost_inputs: CostInputs | None = None,
        benchmark_dividend_source: str | None = None,
    ) -> None:
        self._factory = factory
        self._policy = policy or NotificationPolicy.default()
        self._health_incident_log = health_incident_log
        self._cost_inputs = cost_inputs
        self._benchmark_dividend_source = benchmark_dividend_source

    def enqueue_advisor_reports(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        created = 0
        # Reuses the configured owner and the existing durable outbox. Research-only
        # cohorts create no alert and no allocation, even if the Paper worker bought.
        try:
            snapshot = PostgresOpportunityRepository(self._factory).latest(now=now)
        except (OpportunityError, SQLAlchemyError):
            snapshot = None
        with self._factory.begin() as session:
            references, reason = prepare_references(session, snapshot, now=now)
            if self._policy.immediate(OWNER_OPPORTUNITY):
                for reference in references:
                    if reference["created_at"] < not_before:
                        continue
                    subject, body = render_buy_email(reference)
                    created += self._insert_notification(
                        session,
                        dedupe_key=f"owner-reference:{reference['id']}:{recipient_hash}",
                        source_type="OWNER_REFERENCE", source_id=reference["id"],
                        priority="P2", recipient_hash=recipient_hash,
                        subject=subject, body=body, now=now,
                    )
            current_ids = {reference["id"] for reference in references}
            prior = session.execute(text("""
                SELECT allocation.* FROM owner_reference_allocations allocation
                WHERE allocation.created_at>=:boundary AND EXISTS (
                  SELECT 1 FROM notification_outbox n WHERE n.source_id=allocation.id
                    AND n.source_type='OWNER_REFERENCE' AND n.state='SENT'
                    AND n.recipient_hash=:recipient
                )
            """), {"boundary": not_before, "recipient": recipient_hash}).mappings()
            for old in prior if self._policy.immediate(OWNER_OPPORTUNITY_UPDATE) else ():
                if old["id"] in current_ids:
                    continue
                status = withdrawal_status(old, now=now)
                # Stable reason distinguishes later expiry from temporary evidence suppression.
                subject, body = render_withdrawal_email(old, status)
                created += self._insert_notification(
                    session,
                    dedupe_key=f"owner-update:{old['id']}:{status}:{recipient_hash}",
                    source_type="OWNER_REFERENCE", source_id=old["id"], priority="P2",
                    recipient_hash=recipient_hash, subject=subject, body=body, now=now,
                )
        with self._factory.begin() as session:
            rows = [dict(row) for row in session.execute(
                text(
                    """
                    SELECT id, signal_session, strategy_id, strategy_version, model,
                           prompt_version, report_hash, report, input_tokens,
                           output_tokens, created_at
                    FROM advisor_reports
                    WHERE created_at >= :not_before
                    ORDER BY signal_session DESC, created_at DESC
                    """
                ),
                {"not_before": not_before.astimezone(UTC)},
            ).mappings()]
            changes: list[datetime] = list(
                session.execute(text(
                    """
                    SELECT occurred_at FROM paper_strategy_activation_events
                    WHERE occurred_at >= :boundary
                      AND action IN ('EXPERIMENTAL', 'PROMOTED', 'FROZEN', 'ROLLED_BACK')
                    """
                ), {"boundary": not_before.astimezone(UTC) - timedelta(days=7)}).scalars()
            )
            by_time = sorted(rows, key=lambda item: (item["created_at"], str(item["id"])))
            latest = by_time[-1]["id"] if by_time else None
            for index, row in enumerate(by_time):
                report = row["report"]
                if not isinstance(report, dict):
                    continue
                previous_at = (
                    by_time[index - 1]["created_at"] if index
                    else row["created_at"] - timedelta(days=1)
                )
                strategy_changed = any(
                    previous_at < changed_at <= row["created_at"] for changed_at in changes
                )
                qualified = (
                    row["id"] == latest and bool(references)
                    and now - row["created_at"] <= ACTIONABLE_BRIEF_MAX_AGE
                )
                actionable = strategy_changed or qualified
                if not self._policy.immediate(
                    DAILY_BRIEF_ACTIONABLE if actionable else DAILY_BRIEF
                ):
                    continue
                subject, body = render_advisor_email(row)
                body = append_daily_mail_block(session, body, signal_session=row["signal_session"])
                dedupe_key = f"advisor:{row['report_hash']}:email:{recipient_hash}"
                created += self._insert_notification(
                    session, dedupe_key=dedupe_key, source_type="ADVISOR_REPORT",
                    source_id=row["id"], priority="P2" if actionable else "P3",
                    recipient_hash=recipient_hash, subject=subject, body=body,
                    now=now.astimezone(UTC),
                )
        return created

    def enqueue_paper_lifecycle_events(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        created = 0
        observed_at = now.astimezone(UTC)
        boundary = not_before.astimezone(UTC)
        with self._factory.begin() as session:
            intent_rows = session.execute(
                text(
                    """
                    SELECT event.id, event.state, event.reason_code, event.occurred_at,
                           intent.purpose, plan.quantity, plan.entry_trigger,
                           plan.maximum_entry, plan.initial_stop, plan.decision_hash,
                           signal.signal_session, instrument.symbol
                    FROM order_intent_events AS event
                    JOIN order_intents AS intent ON intent.id = event.order_intent_id
                    JOIN trade_plans AS plan ON plan.id = intent.trade_plan_id
                    JOIN signals AS signal ON signal.id = plan.signal_id
                    JOIN instruments AS instrument
                      ON instrument.id = signal.instrument_id
                    WHERE event.occurred_at >= :not_before
                      AND event.state IN (
                        'ACKNOWLEDGED', 'PARTIALLY_FILLED', 'FILLED', 'PROTECTED',
                        'CLOSED', 'REJECTED', 'EXPIRED', 'CANCELED', 'UNKNOWN',
                        'QUARANTINED'
                      )
                    ORDER BY event.occurred_at, event.id
                    """
                ),
                {"not_before": boundary},
            ).mappings()
            for row in intent_rows:
                if not self._policy.immediate(intent_key(str(row["state"]))):
                    continue  # Journal row stays; the weekly digest aggregates it.
                subject, body, priority = render_paper_intent_email(dict(row))
                created += self._insert_notification(
                    session,
                    dedupe_key=f"paper-intent:{row['id']}:email:{recipient_hash}",
                    source_type="PAPER_INTENT_EVENT",
                    source_id=row["id"],
                    priority=priority,
                    recipient_hash=recipient_hash,
                    subject=subject,
                    body=body,
                    now=observed_at,
                )

            exit_rows = session.execute(
                text(
                    """
                    WITH first_phase AS (
                      SELECT event.*,
                             row_number() OVER (
                               PARTITION BY event.trade_plan_id, event.phase
                               ORDER BY event.event_version, event.id
                             ) AS phase_occurrence
                      FROM paper_exit_events AS event
                    )
                    SELECT event.id, event.phase, event.discrepancy_codes,
                           event.occurred_at, plan.quantity, plan.entry_trigger,
                           plan.maximum_entry, plan.initial_stop, plan.decision_hash,
                           signal.signal_session, instrument.symbol
                    FROM first_phase AS event
                    JOIN trade_plans AS plan ON plan.id = event.trade_plan_id
                    JOIN signals AS signal ON signal.id = plan.signal_id
                    JOIN instruments AS instrument
                      ON instrument.id = signal.instrument_id
                    WHERE event.phase_occurrence = 1
                      AND event.occurred_at >= :not_before
                      AND event.phase IN (
                        'INITIAL_PROTECTION', 'FIRST_REDUCTION_PENDING', 'RUNNER',
                        'FULL_EXIT_PENDING', 'PROTECTIVE_EXIT_PENDING', 'CLOSED',
                        'QUARANTINED'
                      )
                    ORDER BY event.occurred_at, event.id
                    """
                ),
                {"not_before": boundary},
            ).mappings()
            for row in exit_rows:
                if not self._policy.immediate(
                    exit_key(str(row["phase"]), row["discrepancy_codes"])
                ):
                    continue
                subject, body, priority = render_paper_exit_email(dict(row))
                created += self._insert_notification(
                    session,
                    dedupe_key=f"paper-exit:{row['id']}:email:{recipient_hash}",
                    source_type="PAPER_EXIT_EVENT",
                    source_id=row["id"],
                    priority=priority,
                    recipient_hash=recipient_hash,
                    subject=subject,
                    body=body,
                    now=observed_at,
                )
        return created

    def enqueue_strategy_activation_events(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        created = 0
        observed_at = now.astimezone(UTC)
        with self._factory.begin() as session:
            rows = session.execute(
                text(
                    """
                    SELECT activation.id, activation.action,
                           activation.reason_codes, activation.paper_authority,
                           activation.live_authority, activation.occurred_at,
                           strategy.strategy_id, strategy.version,
                           prior.version AS prior_version, trial.trial_hash,
                           shadow_assessment.evidence_hash AS shadow_evidence_hash,
                           hypothesis.hypothesis->>'thesis' AS hypothesis_thesis,
                           trial.status AS trial_status,
                           trial.reason_codes AS trial_reason_codes,
                           trial.metrics->'challenger'->'all_periods' AS trial_all_periods,
                           trial.metrics->'base'->'all_periods' AS trial_base_all_periods,
                           shadow_assessment.metrics->'challenger' AS shadow_challenger,
                           shadow_assessment.metrics->'base' AS shadow_base,
                           shadow_assessment.metrics->'core_only' AS shadow_core_only,
                           parameters.parameters AS parameters,
                           prior_parameters.parameters AS prior_parameters,
                           (SELECT count(*) FROM strategy_trials tried
                            WHERE tried.created_at <= activation.occurred_at
                              AND tried.created_at > COALESCE((
                                SELECT max(previous.occurred_at)
                                FROM paper_strategy_activation_events previous
                                WHERE previous.action IN ('PROMOTED', 'EXPERIMENTAL')
                                  AND previous.occurred_at < activation.occurred_at),
                                '-infinity'::timestamptz)
                           ) + (
                            -- W-01g: experiments REGISTERED in the disposition
                            -- ledger outside the hypothesis/trial path (weekly
                            -- critique, manual). Hypotheses are already counted
                            -- by their trials; an empty ledger adds 0, i.e.
                            -- the trial count alone (the previous figure).
                            SELECT count(DISTINCT (registered.proposal_source,
                                                   registered.proposal_id))
                            FROM research_dispositions registered
                            WHERE registered.disposition = 'REGISTERED'
                              AND registered.proposal_source <> 'HYPOTHESIS'
                              AND registered.recorded_at <= activation.occurred_at
                              AND registered.recorded_at > COALESCE((
                                SELECT max(previous.occurred_at)
                                FROM paper_strategy_activation_events previous
                                WHERE previous.action IN ('PROMOTED', 'EXPERIMENTAL')
                                  AND previous.occurred_at < activation.occurred_at),
                                '-infinity'::timestamptz)
                           ) AS variants_tried_since_last_promotion,
                           (SELECT max(frozen.occurred_at)
                            FROM paper_strategy_activation_events frozen
                            WHERE frozen.strategy_version_id = activation.strategy_version_id
                              AND frozen.action = 'FROZEN'
                              AND frozen.occurred_at < activation.occurred_at
                           ) AS last_frozen_at,
                           -- W-36 B: trip or resume facts written with the row.
                           (SELECT guard.event_data
                            FROM audit_events guard
                            WHERE guard.entity_id = activation.id
                              AND guard.action IN (
                                'PAPER_RUNTIME_GUARD_PAUSED',
                                'PAPER_RUNTIME_GUARD_TRIP_FROZEN',
                                'PAPER_RUNTIME_GUARD_RESUMED',
                                'PAPER_RUNTIME_GUARD_PAUSE_OWNER_FREEZE')
                            ORDER BY guard.occurred_at DESC, guard.id DESC
                            LIMIT 1
                           ) AS runtime_guard_event,
                           -- W-47: the kill facts written with a kill or combined row.
                           (SELECT kill.event_data
                            FROM audit_events kill
                            WHERE kill.entity_id = activation.id
                              AND kill.action IN (
                                'PAPER_CHECKPOINT_KILL_RECORDED',
                                'PAPER_CHECKPOINT_KILL_HARD_FREEZE_RECORDED')
                            ORDER BY kill.occurred_at DESC, kill.id DESC
                            LIMIT 1
                           ) AS checkpoint_kill_event,
                           -- A combined row's figures and outstanding snapshot live on
                           -- the original kill row's audit: fetched through its id.
                           (SELECT original.event_data
                            FROM audit_events link
                            JOIN audit_events original
                              ON original.entity_id
                                 = CAST(link.event_data->>'kill_activation_event_id' AS uuid)
                             AND original.action = 'PAPER_CHECKPOINT_KILL_RECORDED'
                            WHERE link.entity_id = activation.id
                              AND link.action = 'PAPER_CHECKPOINT_KILL_HARD_FREEZE_RECORDED'
                            ORDER BY original.occurred_at DESC, original.id DESC
                            LIMIT 1
                           ) AS original_checkpoint_kill_event
                    FROM paper_strategy_activation_events activation
                    JOIN strategy_versions strategy
                      ON strategy.id = activation.strategy_version_id
                    LEFT JOIN strategy_versions prior
                      ON prior.id = activation.prior_strategy_version_id
                    LEFT JOIN strategy_parameter_sets parameters
                      ON parameters.strategy_version_id = strategy.id
                    LEFT JOIN strategy_parameter_sets prior_parameters
                      ON prior_parameters.strategy_version_id = prior.id
                    LEFT JOIN strategy_trials trial ON trial.id = activation.trial_id
                    LEFT JOIN strategy_hypotheses hypothesis
                      ON hypothesis.id = trial.hypothesis_id
                    LEFT JOIN paper_shadow_challenger_promotions shadow_link
                      ON shadow_link.activated_strategy_version_id = strategy.id
                    LEFT JOIN paper_shadow_challenger_assessments shadow_assessment
                      ON shadow_assessment.id = shadow_link.assessment_id
                    WHERE activation.occurred_at >= :not_before
                      AND activation.action IN ('EXPERIMENTAL', 'PROMOTED', 'FROZEN', 'ROLLED_BACK')
                    ORDER BY activation.occurred_at, activation.id
                    """
                ),
                {"not_before": not_before.astimezone(UTC)},
            ).mappings()
            for row in rows:
                if not self._policy.immediate(activation_key(str(row["action"]))):
                    continue
                subject, body, priority = render_strategy_activation_email(dict(row))
                created += self._insert_notification(
                    session,
                    dedupe_key=f"paper-strategy:{row['id']}:email:{recipient_hash}",
                    source_type="PAPER_STRATEGY_ACTIVATION",
                    source_id=row["id"],
                    priority=priority,
                    recipient_hash=recipient_hash,
                    subject=subject,
                    body=body,
                    now=observed_at,
                )
            created += self._enqueue_checkpoint_kill_incidents(
                session, recipient_hash=recipient_hash, not_before=not_before,
                observed_at=observed_at,
            )
        return created

    def _enqueue_checkpoint_kill_incidents(
        self, session: Session, *, recipient_hash: str, not_before: datetime,
        observed_at: datetime,
    ) -> int:
        """W-47 (owner line 3 of 2026-12-14): one P1 mail per unresolved Kill 2
        UNKNOWN incident (a GAP_OPENED row, written only at 100 or more eligible
        closes), deduplicated by the incident row id."""
        if not self._policy.immediate(CHECKPOINT_KILL_INCIDENT):
            return 0
        rows = list(session.execute(
            text(
                """
                SELECT incident.id, incident.triggering_trade_count, incident.detected_at,
                       incident.triggering_plan_id, incident.unknown_reasons,
                       incident.evidence_hash
                FROM paper_checkpoint_kill_assessments incident
                WHERE incident.rule = 'DOCS19_KILL_2' AND incident.kind = 'GAP_OPENED'
                  AND incident.detected_at >= :not_before
                  AND NOT EXISTS (
                    SELECT 1 FROM paper_checkpoint_kill_assessments resolved
                    WHERE resolved.kind = 'GAP_RESOLVED'
                      AND resolved.resolves_id = incident.id)
                ORDER BY incident.detected_at, incident.id
                """
            ),
            {"not_before": not_before.astimezone(UTC)},
        ).mappings())
        created = 0
        for row in rows:
            deadline = checkpoint_kill.escalation_deadline(
                checkpoint_kill.session_runner(session), detected_at=row["detected_at"],
            )
            subject, body, priority = render_checkpoint_kill_incident_email(
                dict(row), deadline=deadline,
            )
            created += self._insert_notification(
                session,
                dedupe_key=f"checkpoint-kill-incident:{row['id']}:email:{recipient_hash}",
                source_type="PAPER_CHECKPOINT_KILL_INCIDENT",
                source_id=row["id"],
                priority=priority,
                recipient_hash=recipient_hash,
                subject=subject,
                body=body,
                now=observed_at,
            )
        return created

    def enqueue_strategy_diagnostics(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        created = 0
        observed_at = now.astimezone(UTC)
        with self._factory.begin() as session:
            rows = session.execute(
                text(
                    """
                    SELECT event.id, event.action, event.event_data, event.occurred_at
                    FROM audit_events event
                    WHERE event.action IN (
                      'EARLY_DIAGNOSTIC_REPLAY', 'EXECUTION_DIAGNOSTIC_FAILED_CLOSED'
                    )
                      AND event.occurred_at >= :not_before
                    ORDER BY event.occurred_at, event.id
                    """
                ),
                {"not_before": not_before.astimezone(UTC)},
            ).mappings()
            for row in rows:
                key = (
                    DIAGNOSTIC_EVIDENCE_FAILURE
                    if row["action"] == "EXECUTION_DIAGNOSTIC_FAILED_CLOSED"
                    else DIAGNOSTIC_EARLY_REPLAY
                )
                if not self._policy.immediate(key):
                    continue
                try:
                    if row["action"] == "EXECUTION_DIAGNOSTIC_FAILED_CLOSED":
                        subject, body, priority = render_evidence_failure_email(dict(row))
                        code = row["event_data"]["failure_code"]
                        day = row["occurred_at"].astimezone(UTC).date().isoformat()
                        failure_hash = hashlib.sha256(f"{code}:{day}".encode()).hexdigest()
                        identity = f"evidence-failure:{failure_hash}"
                    else:
                        subject, body, priority = render_strategy_diagnostic_email(dict(row))
                        identity = str(row["id"])
                except ValueError:
                    continue
                created += self._insert_notification(
                    session,
                    dedupe_key=(f"paper-strategy-diagnostic:{identity}:email:{recipient_hash}"),
                    source_type="PAPER_STRATEGY_DIAGNOSTIC",
                    source_id=row["id"],
                    priority=priority,
                    recipient_hash=recipient_hash,
                    subject=subject,
                    body=body,
                    now=observed_at,
                )
        return created

    def enqueue_execution_starvation_assessments(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        if not self._policy.immediate(DIAGNOSTIC_EXECUTION_STARVATION):
            return 0
        created = 0
        observed_at = now.astimezone(UTC)
        with self._factory.begin() as session:
            rows = session.execute(
                text(
                    """
                    SELECT id, strategy_id, strategy_version, window_ended_on,
                           window_sessions, status, reason_codes, metrics,
                           evidence_hash, complete, promotable, paper_authority,
                           live_authority, created_at
                    FROM paper_execution_starvation_assessments
                    WHERE created_at >= :not_before
                      AND status IN ('DAY5_DIAGNOSTIC', 'DAY10_STARVATION')
                    ORDER BY created_at, id
                    """
                ),
                {"not_before": not_before.astimezone(UTC)},
            ).mappings()
            for row in rows:
                subject, body, priority = render_execution_starvation_email(dict(row))
                created += self._insert_notification(
                    session,
                    dedupe_key=(
                        f"paper-execution-starvation:{row['evidence_hash']}:email:{recipient_hash}"
                    ),
                    source_type="PAPER_EXECUTION_STARVATION",
                    source_id=row["id"],
                    priority=priority,
                    recipient_hash=recipient_hash,
                    subject=subject,
                    body=body,
                    now=observed_at,
                )
        return created

    def enqueue_weekly_digest(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        """Enqueue this ISO week's digest once, from Saturday 08:00 PT."""
        slot = due_slot(now)
        if (
            slot is None or not self._policy.immediate(WEEKLY_DIGEST)
            or slot.scheduled_at < not_before.astimezone(UTC)
        ):
            return 0
        with self._factory.begin() as session:
            exists = session.execute(
                text("SELECT 1 FROM notification_outbox WHERE dedupe_key = :key"),
                {"key": slot.dedupe_key},
            ).first()
            if exists is not None:
                return 0

            def run(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
                return [dict(row) for row in session.execute(text(sql), dict(params)).mappings()]

            facts = collect_digest_facts(
                run, slot=slot, policy=self._policy,
                incident_log=self._health_incident_log, generated_at=now,
            )
            subject, body = render_weekly_digest(facts)
            return self._insert_notification(
                session, dedupe_key=slot.dedupe_key, source_type="WEEKLY_DIGEST",
                source_id=slot.source_id, priority="P2", recipient_hash=recipient_hash,
                subject=subject, body=body[:MAX_BODY_CHARACTERS], now=now.astimezone(UTC),
            )

    def enqueue_owner_exit_advice(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        """ASSUMED exit advice for sent owner opportunities (T3b)."""
        created = 0
        with self._factory.begin() as session:
            fresh = record_assumed_advice(session, now=now)
            if not self._policy.immediate(OWNER_EXIT_ADVICE):
                return 0
            today = now.astimezone(UTC).date()
            for allocation, event, current in fresh:
                if (today - event.session).days > EXIT_ADVICE_MAX_AGE_DAYS:
                    continue  # Recorded, but too old to be actionable mail.
                subject, body = render_exit_email(
                    str(allocation["symbol"]), event, current_price=current,
                    allocation_id=allocation["id"],
                )
                created += self._insert_notification(
                    session,
                    dedupe_key=f"owner-exit:{allocation['id']}:{event.code}:{recipient_hash}",
                    source_type="OWNER_EXIT_ADVICE", source_id=allocation["id"],
                    priority="P2", recipient_hash=recipient_hash, subject=subject,
                    body=body, now=now.astimezone(UTC),
                )
        return created

    def enqueue_monthly_scorecard(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        """Monthly Paper-vs-benchmark scorecard, first trading day 08:00 PT (T3c)."""
        slot = due_scorecard_slot(now)
        if (
            slot is None or not self._policy.immediate(MONTHLY_SCORECARD)
            or slot.scheduled_at < not_before.astimezone(UTC)
        ):
            return 0
        with self._factory.begin() as session:
            exists = session.execute(
                text("SELECT 1 FROM notification_outbox WHERE dedupe_key = :key"),
                {"key": slot.dedupe_key},
            ).first()
            if exists is not None:
                return 0

            def run(sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
                # Savepoint per read: a read the scorecard degrades on (the W-01g
                # ledger block) must not abort the transaction that stores the mail.
                with session.begin_nested():
                    return [dict(row)
                            for row in session.execute(text(sql), dict(params)).mappings()]

            facts = collect_scorecard_facts(run, month_end=slot.as_of, generated_at=now,
                                            cost_inputs=self._cost_inputs,
                                            dividend_source=self._benchmark_dividend_source)
            subject, body = render_scorecard_email(facts, month=slot.month)
            return self._insert_notification(
                session, dedupe_key=slot.dedupe_key, source_type="MONTHLY_SCORECARD",
                source_id=slot.source_id, priority="P2", recipient_hash=recipient_hash,
                subject=subject, body=body, now=now.astimezone(UTC),
            )

    @staticmethod
    def _insert_notification(
        session: Session,
        *,
        dedupe_key: str,
        source_type: str,
        source_id: uuid.UUID,
        priority: str,
        recipient_hash: str,
        subject: str,
        body: str,
        now: datetime,
    ) -> int:
        inserted = session.execute(
            text(
                """
                INSERT INTO notification_outbox
                  (id, dedupe_key, source_type, source_id, priority, channel,
                   recipient_hash, subject, body, state, attempt_count,
                   next_attempt_at, created_at, updated_at)
                VALUES
                  (:id, :dedupe_key, :source_type, :source_id, :priority,
                   'EMAIL', :recipient_hash, :subject, :body, 'PENDING', 0,
                   :now, :now, :now)
                ON CONFLICT (dedupe_key) DO NOTHING
                RETURNING id
                """
            ),
            {
                "id": uuid.uuid4(),
                "dedupe_key": dedupe_key,
                "source_type": source_type,
                "source_id": source_id,
                "priority": priority,
                "recipient_hash": recipient_hash,
                "subject": subject,
                "body": body,
                "now": now,
            },
        ).scalar_one_or_none()
        return int(inserted is not None)

    def claim(self, *, now: datetime) -> PendingNotification | None:
        observed_at = now.astimezone(UTC)
        claim_expires_at = observed_at + CLAIM_TTL
        with self._factory.begin() as session:
            row = (
                session.execute(
                    text(
                        """
                    WITH candidate AS (
                      SELECT id
                      FROM notification_outbox
                      WHERE attempt_count < 50
                        AND (
                          (state IN ('PENDING', 'RETRY') AND next_attempt_at <= :now)
                          OR (state = 'SENDING' AND claim_expires_at <= :now)
                        )
                      ORDER BY priority, created_at, id
                      FOR UPDATE SKIP LOCKED
                      LIMIT 1
                    )
                    UPDATE notification_outbox AS notification
                    SET state = 'SENDING',
                        attempt_count = notification.attempt_count + 1,
                        claim_expires_at = :claim_expires_at,
                        updated_at = :now,
                        last_error_class = NULL
                    FROM candidate
                    WHERE notification.id = candidate.id
                    RETURNING notification.id, notification.subject, notification.body,
                              notification.attempt_count, notification.source_type,
                              notification.source_id, notification.dedupe_key
                    """
                    ),
                    {"now": observed_at, "claim_expires_at": claim_expires_at},
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            subject = str(row["subject"])
            body = str(row["body"])
            if row["source_type"] == "ADVISOR_REPORT":
                advisor_row = (
                    session.execute(
                        text(
                            """
                        SELECT id, signal_session, strategy_id, strategy_version, model,
                               prompt_version, report, input_tokens, output_tokens
                        FROM advisor_reports
                        WHERE id = :id
                        """
                        ),
                        {"id": row["source_id"]},
                    )
                    .mappings()
                    .one_or_none()
                )
                if advisor_row is None:
                    raise RuntimeError("Advisor report for notification is missing.")
                report = advisor_row["report"]
                effective_snapshot: RecommendationSnapshot | None = None
                if isinstance(report, dict) and report.get("owner_recommendations"):
                    try:
                        persisted_snapshot = parse_recommendation_snapshot(
                            report["owner_recommendations"]
                        )
                    except RecommendationContractError:
                        persisted_snapshot = None
                    if persisted_snapshot is not None:
                        effective_snapshot = effective_recommendation_snapshot(
                            persisted_snapshot,
                            now=observed_at,
                            current_state_verified=recommendation_snapshot_is_current(
                                session, persisted_snapshot, now=observed_at
                            ),
                        )
                # Signal research has its own consistent read snapshot. A stale Paper
                # checkpoint must not erase otherwise valid conditional opportunities.
                try:
                    opportunities = PostgresOpportunityRepository(self._factory).latest(
                        now=observed_at
                    )
                except (OpportunityError, SQLAlchemyError):
                    opportunities = None
                references, reference_reason = prepare_references(
                    session, opportunities, now=observed_at
                )
                subject, body = render_advisor_email(
                    dict(advisor_row),
                    effective_recommendations=effective_snapshot,
                    signal_opportunities=opportunities,
                    manual_reference_section=render_reference_section(
                        references, reference_reason, now=observed_at,
                        learning=(report.get("learning_health")
                                  if isinstance(report, dict) else None),
                    ),
                )
                updated = session.execute(
                    text(
                        """
                        UPDATE notification_outbox
                        SET subject = :subject, body = :body, updated_at = :now
                        WHERE id = :id AND state = 'SENDING'
                          AND attempt_count = :attempt
                        RETURNING id
                        """
                    ),
                    {
                        "id": row["id"],
                        "attempt": row["attempt_count"],
                        "subject": subject,
                        "body": body,
                        "now": observed_at,
                    },
                ).scalar_one_or_none()
                if updated is None:
                    raise RuntimeError("Notification claim no longer matches.")
            if row["source_type"] == "OWNER_REFERENCE" and str(row["dedupe_key"]).startswith(
                "owner-reference:"
            ):
                # Re-check at send time: a BUY is only sent while still current.
                snapshot = PostgresOpportunityRepository(self._factory).latest(now=observed_at)
                references, reason = prepare_references(session, snapshot, now=observed_at)
                current = [item for item in references if item["id"] == row["source_id"]]
                if current:
                    subject, body = render_buy_email(current[0])
                else:
                    allocation = session.execute(text(
                        "SELECT * FROM owner_reference_allocations WHERE id=:id"
                    ), {"id": row["source_id"]}).mappings().one()
                    subject, body = render_withdrawal_email(
                        allocation, withdrawal_status(allocation, now=observed_at)
                    )
                session.execute(text("UPDATE notification_outbox SET subject=:subject, body=:body "
                                     "WHERE id=:id"),
                                {"subject": subject, "body": body, "id": row["id"]})
            session.execute(
                text(
                    """
                    INSERT INTO notification_delivery_events
                      (id, notification_id, attempt, phase, outcome_code, occurred_at)
                    VALUES (:id, :notification_id, :attempt, 'STARTED',
                            'SMTP_SEND_STARTED', :now)
                    """
                ),
                {
                    "id": uuid.uuid4(),
                    "notification_id": row["id"],
                    "attempt": row["attempt_count"],
                    "now": observed_at,
                },
            )
            return PendingNotification(
                id=row["id"],
                subject=subject,
                body=body,
                attempt=int(row["attempt_count"]),
            )

    def mark_sent(self, *, notification: PendingNotification, now: datetime) -> None:
        observed_at = now.astimezone(UTC)
        with self._factory.begin() as session:
            updated = session.execute(
                text(
                    """
                    UPDATE notification_outbox
                    SET state = 'SENT', delivered_at = :now, claim_expires_at = NULL,
                        updated_at = :now, last_error_class = NULL
                    WHERE id = :id AND state = 'SENDING' AND attempt_count = :attempt
                    RETURNING id
                    """
                ),
                {"id": notification.id, "attempt": notification.attempt, "now": observed_at},
            ).scalar_one_or_none()
            if updated is None:
                raise RuntimeError("Notification claim no longer matches.")
            self._append_event(
                session,
                notification=notification,
                phase="SUCCEEDED",
                outcome_code="SMTP_ACCEPTED",
                now=observed_at,
            )

    def mark_failed(
        self,
        *,
        notification: PendingNotification,
        error_class: str,
        now: datetime,
    ) -> None:
        observed_at = now.astimezone(UTC)
        delay_minutes = min(60, 2 ** min(notification.attempt, 5))
        with self._factory.begin() as session:
            updated = session.execute(
                text(
                    """
                    UPDATE notification_outbox
                    SET state = 'RETRY', next_attempt_at = :next_attempt_at,
                        claim_expires_at = NULL, updated_at = :now,
                        last_error_class = :error_class
                    WHERE id = :id AND state = 'SENDING' AND attempt_count = :attempt
                    RETURNING id
                    """
                ),
                {
                    "id": notification.id,
                    "attempt": notification.attempt,
                    "error_class": error_class,
                    "now": observed_at,
                    "next_attempt_at": observed_at + timedelta(minutes=delay_minutes),
                },
            ).scalar_one_or_none()
            if updated is None:
                raise RuntimeError("Notification claim no longer matches.")
            self._append_event(
                session,
                notification=notification,
                phase="FAILED",
                outcome_code=error_class,
                now=observed_at,
            )

    @staticmethod
    def _append_event(
        session: Session,
        *,
        notification: PendingNotification,
        phase: str,
        outcome_code: str,
        now: datetime,
    ) -> None:
        session.execute(
            text(
                """
                INSERT INTO notification_delivery_events
                  (id, notification_id, attempt, phase, outcome_code, occurred_at)
                VALUES (:id, :notification_id, :attempt, :phase, :outcome_code, :now)
                """
            ),
            {
                "id": uuid.uuid4(),
                "notification_id": notification.id,
                "attempt": notification.attempt,
                "phase": phase,
                "outcome_code": outcome_code,
                "now": now,
            },
        )


class OwnerSubjectRejected(ValueError):
    """Subject lacks a product prefix; raised before any network I/O."""


def require_owner_subject_prefix(subject: str) -> None:
    if not subject.startswith(tuple(f"{prefix} " for prefix in OWNER_SUBJECT_PREFIXES)):
        raise OwnerSubjectRejected(
            "Owner email subject is missing the required product prefix."
        )


class SmtpEmailSender:
    def __init__(self, settings: Settings) -> None:
        assert settings.smtp_username
        assert settings.smtp_password
        assert settings.notification_email_from
        assert settings.notification_email_to
        self._host = settings.smtp_host
        self._port = settings.smtp_port
        self._username = settings.smtp_username
        self._password = settings.smtp_password
        self._sender = settings.notification_email_from
        self._recipient = settings.notification_email_to

    def send(self, *, subject: str, body: str) -> None:
        require_owner_subject_prefix(subject)
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = self._sender
        message["To"] = self._recipient
        message.set_content(body)
        message.add_alternative(_render_email_html(body), subtype="html")
        with smtplib.SMTP_SSL(
            self._host,
            self._port,
            timeout=20,
            context=ssl.create_default_context(),
        ) as smtp:
            smtp.login(self._username, self._password)
            smtp.send_message(message)


def render_advisor_email(
    row: Mapping[str, Any],
    *,
    now: datetime | None = None,
    effective_recommendations: RecommendationSnapshot | None = None,
    signal_opportunities: OpportunitySnapshot | None = None,
    manual_reference_section: str | None = None,
) -> tuple[str, str]:
    research = (
        _format_signal_opportunities(signal_opportunities)
        if signal_opportunities is not None else ""
    )
    subject, body = _render_paper_advisor_email(
        row, now=now, effective_recommendations=effective_recommendations,
        character_budget=MAX_ADVISOR_EMAIL_CHARACTERS - len(research) - (2 if research else 0),
    )
    if manual_reference_section is not None:
        body += "\n\n" + manual_reference_section
    elif research:
        body += "\n\n" + research
    event_text = event_email_text(row["report"], budget=1498)
    if event_text:
        body += "\n\n" + event_text
    return subject, body


def _format_signal_opportunities(snapshot: OpportunitySnapshot) -> str:
    lines = [
        "SIGNAL OPPORTUNITIES — CONDITIONAL RESEARCH ONLY",
        "Independent of Paper fills/holdings. Current prices and real-account suitability "
        "are not verified. No real-money BUY is endorsed.",
    ]
    if snapshot.status != "AVAILABLE":
        lines.append("Signal evidence is unavailable or inconsistent; no entry window is asserted.")
    elif not snapshot.items:
        lines.append("No qualifying setups in the latest complete signal cohort.")
    else:
        for item in snapshot.items[:4]:
            expiry = _utc_text(item.expires_at) if item.expires_at is not None else "unverified"
            lines.append(
                f"{item.rank}. {item.symbol} [{item.entry_status}] — conditional entry "
                f"{_short_evidence_value(item.entry_trigger)}–"
                f"{_short_evidence_value(item.maximum_entry)}; "
                f"initial stop {_short_evidence_value(item.initial_stop)}; "
                f"expires {expiry}."
            )
    lines.append("Full source, session windows and conditions: private API /review/opportunities.")
    return "\n".join(lines)


def _render_paper_advisor_email(
    row: Mapping[str, Any],
    *,
    now: datetime | None = None,
    effective_recommendations: RecommendationSnapshot | None = None,
    character_budget: int = MAX_ADVISOR_EMAIL_CHARACTERS,
) -> tuple[str, str]:
    report = row["report"]
    if not isinstance(report, dict):
        raise ValueError("Advisor report must be an object.")
    signal_session = str(row["signal_session"])
    artifact_present = "owner_recommendations" in report
    artifact_invalid = False
    notes = report.get("candidate_notes", [])
    actionable_notes = [
        note
        for note in notes
        if isinstance(note, dict) and str(note.get("deterministic_status")) != "REJECTED"
    ]
    recommendations = effective_recommendations
    if recommendations is None and artifact_present:
        try:
            persisted_snapshot = parse_recommendation_snapshot(report["owner_recommendations"])
        except RecommendationContractError:
            persisted_snapshot = None
            artifact_invalid = True
        if persisted_snapshot is not None:
            recommendations = (
                effective_recommendation_snapshot(
                    persisted_snapshot,
                    now=now,
                    current_state_verified=None,
                )
                if now is not None
                else persisted_snapshot
            )
    recommendations_unavailable = (
        not artifact_present
        or artifact_invalid
        or recommendations is None
        or recommendations.evidence_status != "VERIFIED"
    )
    notification_facts = (
        _validated_notification_facts(row, report) if recommendations_unavailable else None
    )
    if recommendations_unavailable and notification_facts is None:
        return _render_minimal_unavailable_card(
            row, signal_session=signal_session, now=now, character_budget=character_budget,
        )
    recommendation_lines = (
        []
        if recommendations_unavailable
        else _format_owner_recommendations(recommendations, limit=8)
    )
    if recommendations_unavailable:
        decision = STALE_RECOMMENDATION_WARNING
    elif recommendation_lines:
        decision = _owner_recommendation_decision(recommendations)
    else:
        decision = _bounded_text(report.get("executive_summary"), 700)
    lines = [
        f"Swing Trading Assistant — daily Paper brief ({signal_session})",
        SIGNAL_COHORT_SCOPE_NOTICE,
        "",
        "DECISION",
        decision,
        "",
        (
            "RECOMMENDATIONS UNAVAILABLE"
            if recommendations_unavailable
            else "PAPER LIFECYCLE REFERENCES — NOT REAL-ACCOUNT INSTRUCTIONS"
            if recommendation_lines
            else "PAPER PLANS / WATCHLIST"
        ),
    ]
    if recommendations_unavailable:
        assert notification_facts is not None
        lines.extend(
            (
                "No actionable recommendation, sizing, or position instruction from "
                "the persisted snapshot is included. A fresh reconciliation is required.",
                "",
                "DETERMINISTIC PAPER EVIDENCE",
                *_format_notification_facts(notification_facts),
            )
        )
    elif recommendation_lines:
        lines.append(
            "Paper-derived advice only. Paper quantities are reference-only; verify "
            "real holdings and size manually. The system cannot send real orders."
        )
        lines.extend(recommendation_lines)
        lines.extend(
            (
                "",
                "AI CONTEXT",
                _bounded_text(report.get("executive_summary"), 500),
            )
        )
    else:
        lines.extend(_format_candidate_brief(actionable_notes))

    if not recommendations_unavailable:
        strategy_items = _format_items(report.get("strategy_observations"), limit=2)
        risk_items = _format_items(report.get("risk_observations"), limit=2)
        data_items = _format_material_data_issues(report.get("data_quality_observations"), limit=2)
        if strategy_items:
            lines.extend(("", "STRATEGY SIGNALS", *strategy_items))
        if risk_items:
            lines.extend(("", "RISKS / BLOCKERS", *risk_items))
        if data_items:
            lines.extend(("", "DATA ISSUES", *data_items))
    footer = "\n".join((
        "PAPER LEARNING", *_paper_learning_lines(row, report, now=now), "",
        *_weekly_review_lines(report),
        "AUTOMATED NEXT",
        "Paper automation is subject to coded evidence and safety gates; "
        "this brief does not verify current execution readiness.",
        "Real-account execution remains MANUAL_ONLY; no real order is authorized.",
        "Paper quantities are reference-only; verify real holdings and size manually.",
        "",
        f"System: {_bounded_text(row['strategy_id'], 80)} "
        f"{_bounded_text(row['strategy_version'], 80)} · {_bounded_text(row['model'], 80)} · "
        f"{row['input_tokens']} in / {row['output_tokens']} out tokens",
        "Full evidence: private PostgreSQL/API. Paper only; no real order authorized.",
    ))
    # Reserve factual activity, weekly assessment and caveats; omit whole optional
    # lines instead of cutting away the safety footer or half an instruction.
    body = _fit_email_lines(lines, character_budget - len(footer) - 2) + "\n\n" + footer
    subject_suffix = " — recommendations unavailable" if recommendations_unavailable else ""
    return (
        f"{EMAIL_SUBJECT_PREFIX} Daily brief — {signal_session}{subject_suffix}",
        body,
    )


def _fit_email_lines(lines: Sequence[str], budget: int) -> str:
    marker = "More details in the private report."
    selected: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > budget - len(marker) - 1:
            selected.append(marker)
            break
        selected.append(line)
        used += len(line) + 1
    return "\n".join(selected)


def _short_evidence_value(value: object, limit: int = 24) -> str:
    rendered = str(value)
    return rendered if len(rendered) <= limit else "UNAVAILABLE"


def _paper_learning_lines(
    row: Mapping[str, Any], report: Mapping[str, Any], *, now: datetime | None,
) -> tuple[str, ...]:
    activity = report.get("learning_activity")
    if not isinstance(activity, Mapping) or (
        activity.get("schema_version") != "learning-activity-v1"
        or activity.get("strategy_id") != str(row["strategy_id"])
        or activity.get("strategy_version") != str(row["strategy_version"])
        or not _activity_timestamp_valid(activity.get("as_of"), now=now)
    ):
        return (
            "Recorded learning activity: UNKNOWN (no valid dated activity snapshot). "
            "Legacy prose does not establish completed exploration or replay.",
            "Paid provider calls: UNKNOWN; absence of saved results is not zero calls.",
            "Current eligibility / waiting reason: UNKNOWN. "
            "No strategy-conservatism conclusion is made from this brief.",
        )
    counts = activity.get("weekly_counts")
    counts = counts if isinstance(counts, Mapping) else {}

    def count(key: str) -> str:
        value = counts.get(key)
        return _short_evidence_value(value, 16) if type(value) is int and value >= 0 else "UNKNOWN"

    lines = [
        f"Recorded evidence as of {_bounded_text(activity['as_of'], 32)}; "
        f"week from {_bounded_text(activity.get('week_start'), 32)} (New York).",
        "Saved hypotheses=" + count("new_saved_hypotheses")
        + "; unique hypotheses replayed=" + count("unique_hypotheses_replayed")
        + "; persisted replay attempts=" + count("persisted_replay_attempts")
        + "; terminal replay attempts=" + count("terminal_replay_attempts") + ".",
        "New prospective programs=" + count("new_prospective_programs")
        + "; first completed programs=" + count("first_completed_prospective_programs") + ".",
    ]
    for key, label in (("last_saved_daily_report", "Last saved daily report"),
                       ("last_saved_hypothesis", "Last saved hypothesis")):
        saved = activity.get(key)
        if isinstance(saved, Mapping):
            lines.append(
                f"{label}: {_bounded_text(saved.get('recorded_at'), 32)} · "
                f"{_bounded_text(saved.get('model'), 30)} / "
                f"{_bounded_text(saved.get('reasoning_effort'), 15)}."
            )
        else:
            lines.append(f"{label}: none recorded in this version through as-of.")
    lines.extend((
        "Source: advisor_reports, strategy_hypotheses, strategy_trials, "
        "Shadow records; counts use first-persisted time.",
        "Paid provider calls: UNKNOWN (saved records are not a call ledger). "
        "Completion is not a profitability or promotion endorsement.",
        "Current eligibility / waiting reason: UNKNOWN (not durably recorded).",
    ))
    lines.extend(cancellation_study_lines(activity.get("cancellation_floor_experiment")))
    return tuple(lines)


def _activity_timestamp_valid(value: object, *, now: datetime | None) -> bool:
    try:
        timestamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return timestamp.utcoffset() is not None and (now is None or timestamp <= now)
    except (TypeError, ValueError):
        return False


def _weekly_review_lines(report: Mapping[str, Any]) -> tuple[str, ...]:
    if not isinstance(report.get("weekly_review"), Mapping) and not isinstance(
        report.get("weekly_critique"), Mapping,
    ):
        return ()
    critique = report.get("weekly_critique")
    lines = ["WEEKLY REVIEW — RESEARCH ONLY",
             "No strategy change or real-money trade is authorized by this assessment."]
    facts = report.get("weekly_review")
    if (isinstance(facts, Mapping) and facts.get("schema_version") == "weekly-review-v1"
            and _activity_timestamp_valid(facts.get("as_of"), now=None)):
        lines.append(
            f"Weekly evidence as of {_bounded_text(facts.get('as_of'), 32)}; "
            f"version {_bounded_text(facts.get('strategy_version'), 30)}. "
            "Source: evaluation/fill/lifecycle records."
        )
        lines.append("Net return / week-end marking / attributable costs: UNKNOWN.")
    else:
        lines.append("Dated weekly evidence coverage: UNKNOWN; see private report limitations.")
    if not isinstance(critique, Mapping) or critique.get("verdict") not in {
        "KEEP", "CHANGE", "INCONCLUSIVE",
    }:
        return (*lines, "INCONCLUSIVE: a valid weekly critique is unavailable.", "")
    lines.append(f"{critique['verdict']}: {_bounded_text(critique.get('assessment'), 120)}")
    for key, label in (("supporting_evidence", "Evidence"), ("counterevidence", "Counterevidence"),
                       ("limitations", "Limits")):
        values = critique.get(key)
        if isinstance(values, list) and values:
            lines.append(f"{label}: {_bounded_text(values[0], 65)}")
    experiment = critique.get("next_experiment")
    if isinstance(experiment, Mapping):
        lines.append("Proposed test (not activated): " + "; ".join(
            f"{label}={_bounded_text(experiment.get(key), 40)}"
            for key, label in (("hypothesis", "hypothesis"), ("comparator", "compare"),
                               ("measurement", "measure"), ("checkpoint", "checkpoint"))
        ))
    return (*lines, "")


def _validated_notification_facts(
    row: Mapping[str, Any], report: Mapping[str, Any]
) -> DailyNotificationFacts | None:
    try:
        facts = parse_daily_notification_facts(report.get("notification_facts"))
    except RecommendationContractError:
        return None
    if (
        facts.signal_session.isoformat() != str(row["signal_session"])
        or facts.strategy_id != str(row["strategy_id"])
        or facts.strategy_version != str(row["strategy_version"])
    ):
        return None
    return facts


def _format_notification_facts(facts: DailyNotificationFacts) -> tuple[str, ...]:
    statuses = facts.candidate_status_counts
    return (
        f"Signal-cohort evaluations: {facts.evaluations} total; accepted={statuses.ACCEPTED}, "
        f"capacity-skipped={statuses.CAPACITY_SKIPPED}, "
        f"quarantined={statuses.QUARANTINED}, rejected={statuses.REJECTED}.",
        f"Signal-cohort lifecycle ({facts.signal_session.isoformat()}): "
        f"plans={facts.plans}, entry intents={facts.entries}, "
        f"fills={facts.fills}, closed trades={facts.closed_trades}.",
        f"Open Paper positions (portfolio snapshot): {facts.open_paper_positions}.",
    )


def _render_minimal_unavailable_card(
    row: Mapping[str, Any], *, signal_session: str, now: datetime | None = None,
    character_budget: int = MAX_ADVISOR_EMAIL_CHARACTERS,
) -> tuple[str, str]:
    body = "\n".join(
        (
            f"Swing Trading Assistant — daily Paper brief ({signal_session})",
            SIGNAL_COHORT_SCOPE_NOTICE,
            "",
            "RECOMMENDATIONS UNAVAILABLE",
            STALE_RECOMMENDATION_WARNING,
            "",
            "PAPER LEARNING",
            *_paper_learning_lines(row, row["report"], now=now),
            "",
            *_weekly_review_lines(row["report"]),
            f"System: {row['strategy_id']} {row['strategy_version']} · {row['model']}",
            "",
            "Full evidence: private PostgreSQL/API. Paper only; no real order authorized.",
        )
    )
    return (
        f"{EMAIL_SUBJECT_PREFIX} Daily brief — {signal_session} — recommendations unavailable",
        body if len(body) <= character_budget else _fit_email_lines(
            body.splitlines(), character_budget - 100,
        ) + "\nPaper only; no real order authorized. Full evidence: private PostgreSQL/API.",
    )


def render_paper_intent_email(row: Mapping[str, Any]) -> tuple[str, str, str]:
    state = str(row["state"])
    if state not in PAPER_INTENT_NOTIFICATION_STATES:
        raise ValueError("Unsupported Paper intent notification state.")
    symbol = str(row["symbol"])
    priority = "P1" if state in {"UNKNOWN", "QUARANTINED"} else "P2"
    action = "Owner review required." if priority == "P1" else "No owner action is required."
    subject = f"{EMAIL_SUBJECT_PREFIX} Paper {state.lower()} — {symbol}"
    body = _paper_lifecycle_body(
        row,
        lifecycle_name="Order intent state",
        lifecycle_value=state,
        detail_name="Reason code",
        detail_value=str(row["reason_code"]),
        action=action,
    )
    return subject, body, priority


def render_paper_exit_email(row: Mapping[str, Any]) -> tuple[str, str, str]:
    phase = str(row["phase"])
    if phase not in PAPER_EXIT_NOTIFICATION_PHASES:
        raise ValueError("Unsupported Paper exit notification phase.")
    symbol = str(row["symbol"])
    discrepancies = row.get("discrepancy_codes")
    priority = "P1" if phase == "QUARANTINED" or bool(discrepancies) else "P2"
    action = "Owner review required." if priority == "P1" else "No owner action is required."
    subject = f"{EMAIL_SUBJECT_PREFIX} Paper exit {phase.lower()} — {symbol}"
    detail = (
        ", ".join(str(value) for value in discrepancies)
        if isinstance(discrepancies, Sequence) and not isinstance(discrepancies, (str, bytes))
        else "None"
    )
    body = _paper_lifecycle_body(
        row,
        lifecycle_name="Exit lifecycle phase",
        lifecycle_value=phase,
        detail_name="Discrepancy codes",
        detail_value=detail or "None",
        action=action,
    )
    return subject, body, priority


ACTIVATION_MAX_LINES = 8
# Mirrors strategy.promotion.OWNER_REACTIVATION_REASON (W-28; pinned by a test).
OWNER_REACTIVATION_REASON = "OWNER_REACTIVATED_FROZEN_PAPER_RELEASE"
# Mirror strategy.promotion's W-36 B codes (pinned by a test).
RUNTIME_GUARD_TIMED_PAUSE = "PAPER_RUNTIME_GUARD_TIMED_PAUSE"
RUNTIME_GUARD_THIRD_TRIP_FREEZE = "PAPER_RUNTIME_GUARD_THIRD_TRIP_AWAITING_OWNER"
RUNTIME_GUARD_AUTOMATIC_RESUME = "PAPER_RUNTIME_GUARD_AUTOMATIC_RESUME"
RUNTIME_GUARD_PAUSE_ENDED_OWNER_FREEZE = "PAPER_RUNTIME_GUARD_PAUSE_ENDED_OWNER_FREEZE"


def render_strategy_activation_email(row: Mapping[str, Any]) -> tuple[str, str, str]:
    """Short activation mail (T3b): <= 8 lines, what/why/diff/evidence."""
    action = str(row["action"])
    if action not in {"EXPERIMENTAL", "PROMOTED", "FROZEN", "ROLLED_BACK"}:
        raise ValueError("Unsupported Paper strategy activation action.")
    version = str(row["version"])
    priority = "P1" if action == "FROZEN" else "P2"
    reasons = row.get("reason_codes")
    reason_text = (
        ", ".join(str(value) for value in reasons)
        if isinstance(reasons, Sequence) and not isinstance(reasons, (str, bytes))
        else ""
    )
    if (
        action == "EXPERIMENTAL"
        and isinstance(reasons, Sequence) and not isinstance(reasons, (str, bytes))
        and OWNER_REACTIVATION_REASON in reasons
    ):
        return _render_owner_reactivation_email(row, version=version)
    if isinstance(reasons, Sequence) and not isinstance(reasons, (str, bytes)):
        if checkpoint_kill.is_kill_row(action, reasons):
            return _render_checkpoint_kill_email(row, version=version, reasons=reasons)
        if action == "FROZEN" and RUNTIME_GUARD_TIMED_PAUSE in reasons:
            return _render_guard_pause_email(row, version=version)
        if action == "FROZEN" and RUNTIME_GUARD_PAUSE_ENDED_OWNER_FREEZE in reasons:
            return _render_guard_pause_owner_freeze_email(row, version=version)
        if action == "FROZEN" and RUNTIME_GUARD_THIRD_TRIP_FREEZE in reasons:
            return _render_guard_third_trip_email(row, version=version)
        if action in {"EXPERIMENTAL", "PROMOTED"} and RUNTIME_GUARD_AUTOMATIC_RESUME in reasons:
            return _render_guard_resume_email(row, version=version)
    thesis = row.get("hypothesis_thesis")
    why = (
        " ".join(thesis.split())[:200] if isinstance(thesis, str) and thesis.strip()
        else reason_text[:200] or "not recorded"
    )
    if action == "EXPERIMENTAL":
        why = "Owner-approved Paper research; not a qualified promotion. " + why
    lines = [
        f"Changed: {row.get('prior_version') or 'none'} -> {version} ({action}, "
        f"{row['occurred_at']})",
        f"Why: {why}",
        "Params: " + _activation_diff_text(row),
        "Evidence: " + _activation_evidence_text(row),
        "Paper authority: " + ("ENABLED" if bool(row["paper_authority"]) else "FROZEN")
        + "; real-account authority: DISABLED",
    ]
    if reason_text and why != reason_text[:200]:
        lines.append(f"Codes: {reason_text[:200]}")
    bar = _activation_bar_text(row)
    if bar is not None:
        lines.append(bar)
    return (
        f"{SHORT_SUBJECT_PREFIX} Strategy {action}: {version}",
        "\n".join(lines[:ACTIVATION_MAX_LINES]),
        priority,
    )


def _render_owner_reactivation_email(
    row: Mapping[str, Any], *, version: str
) -> tuple[str, str, str]:
    """W-28: the owner switched a frozen release back on; not new research."""
    frozen_at = row.get("last_frozen_at")
    freeze_day = (
        frozen_at.astimezone(UTC).date().isoformat() + " (UTC)"
        if isinstance(frozen_at, datetime) else "an earlier date"
    )
    lines = [
        f"Paper strategy {version} was switched back on by the owner after the freeze "
        f"of {freeze_day}.",
        "Same strategy and settings as before the freeze; nothing was changed.",
        "The automatic safety checks start over now: trades closed before this "
        "point no longer count toward them.",
        f"When: {row['occurred_at']}",
        "Paper authority: " + ("ENABLED" if bool(row["paper_authority"]) else "FROZEN")
        + "; real-account authority: DISABLED",
    ]
    return (
        f"{SHORT_SUBJECT_PREFIX} Strategy switched back on: {version}",
        "\n".join(lines[:ACTIVATION_MAX_LINES]),
        "P2",
    )


def _render_checkpoint_kill_email(
    row: Mapping[str, Any], *, version: str, reasons: Sequence[object],
) -> tuple[str, str, str]:
    """W-47 A5, K3-5: a kill row (or a combined kill + hard-freeze row) is a freeze.

    The wording is rule-specific: Kill 2, Kill 3, or both found in one assessment.
    """
    def _event(key: str) -> Mapping[str, Any]:
        value = row.get(key)
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                value = None
        return value if isinstance(value, Mapping) else {}

    event = _event("checkpoint_kill_event")
    original = _event("original_checkpoint_kill_event")
    if original and not event.get("breach_records"):
        # A combined kill + hard-freeze row (W-47 section 16, nonblocking): its own audit
        # names the original kill activation; the Kill figures and the outstanding-entry
        # snapshot come from that original kill row's record, never shown as n/a.
        event = {**event, **{
            key: original[key]
            for key in ("breach_records", "outstanding_entries_at_detection", "rule",
                        "triggering_trade_count", "cumulative_r", "average_r")
            if key in original
        }}
    hard = HARD_FREEZE_REASON in reasons
    rules = checkpoint_kill.killed_rules(str(code) for code in reasons)
    records = event.get("breach_records")
    by_rule: dict[str, Mapping[str, Any]] = {}
    if isinstance(records, list):
        by_rule = {str(item.get("rule")): item for item in records if isinstance(item, Mapping)}
    elif event:
        by_rule = {str(event.get("rule") or checkpoint_kill.KILL_RULE_2): event}
    rule_text = {
        checkpoint_kill.KILL_RULE_2: (
            "the CP1-4 Kill 2 rule: the cumulative average realized R fell strictly "
            "below -0.10 R"),
        checkpoint_kill.KILL_RULE_3: (
            "the Kill 3 rule: the cumulative average realized R was at or below 0 R"),
    }

    def at_trade(rule: checkpoint_kill.KillRule) -> str:
        count = by_rule.get(rule.rule, {}).get("triggering_trade_count")
        return f"closed trade {count if type(count) is int else 'n/a'}"

    def figures(rule: checkpoint_kill.KillRule) -> str:
        facts = by_rule.get(rule.rule, {})
        try:
            cumulative = f"{Decimal(str(facts.get('cumulative_r'))):+.4f} R"
            average = f"{Decimal(str(facts.get('average_r'))):+.4f} R"
        except (ArithmeticError, ValueError):
            cumulative = average = "see the kill record"
        return f"cumulative R {cumulative}; average R {average}"

    if len(rules) > 1:
        first = (
            f"Paper strategy {version} is KILLED by both average-R kill rules in the same "
            "assessment: "
            + "; ".join(f"{rule.label} at {at_trade(rule)}" for rule in rules) + "."
        )
        numbers = "; ".join(f"{rule.label} {figures(rule)}" for rule in rules)
    else:
        rule = rules[0] if rules else checkpoint_kill.KILL2
        first = (f"Paper strategy {version} is KILLED by {rule_text[rule.rule]} at "
                 f"{at_trade(rule)}.")
        numbers = figures(rule)[0].upper() + figures(rule)[1:]
    outstanding = event.get("outstanding_entries_at_detection")
    outstanding = outstanding if isinstance(outstanding, Mapping) else {}
    by_class = outstanding.get("by_class")
    classes = (
        ", ".join(f"{key} {value}" for key, value in by_class.items())
        if isinstance(by_class, Mapping) and by_class else "none"
    )
    lines = [
        first,
        f"{numbers} (full precision in the record).",
        "Paper stays idle until a separately registered and approved replacement.",
        "Open positions keep their exits and stops; no forced liquidation.",
        f"Outstanding entries at detection: {outstanding.get('count', 'n/a')} ({classes}); "
        "later fills are reported by the kill render script.",
    ]
    if hard:
        lines.append("The account hard freeze also applies (account drawdown); both stay "
                     "recorded and neither clears the other.")
    lines += [
        f"When: {row['occurred_at']}",
        "Paper authority: FROZEN (killed); real-account authority: DISABLED",
    ]
    labels = " + ".join(rule.label for rule in rules) or "Kill 2"
    subject = (
        f"{SHORT_SUBJECT_PREFIX} Strategy KILLED ({labels}"
        + (" + account hard freeze" if hard else "") + f"): {version}"
    )
    return subject, "\n".join(lines[:ACTIVATION_MAX_LINES]), "P1"


def render_checkpoint_kill_incident_email(
    row: Mapping[str, Any], *, deadline: datetime | None,
) -> tuple[str, str, str]:
    """W-47: an unresolved Kill 2 UNKNOWN incident at 100 or more eligible closes."""
    reasons = row.get("unknown_reasons")
    if isinstance(reasons, str):
        try:
            reasons = json.loads(reasons)
        except ValueError:
            reasons = None
    missing = len(reasons) if isinstance(reasons, list) else "n/a"
    codes = sorted({
        str(code) for item in (reasons if isinstance(reasons, list) else ())
        if isinstance(item, Mapping) for code in item.get("reasons") or ()
    })
    detected = row["detected_at"]
    detected_text = (
        detected.astimezone(UTC).isoformat() if isinstance(detected, datetime) else str(detected)
    )
    lines = [
        "The Kill 2 reading is UNKNOWN: a closed Champion Paper plan has no usable "
        f"actual R (first at closed trade {row['triggering_trade_count']}; "
        f"{missing} plan(s) missing).",
        "Reasons: " + (", ".join(codes)[:200] if codes else "not recorded"),
        "UNKNOWN never counts as a pass and never clears a kill. Nothing was paused.",
        f"Detected: {detected_text} (UTC).",
        "Resolve or escalate within two completed market sessions of detection: by "
        + (deadline.astimezone(UTC).isoformat() + " (UTC)" if deadline else "not known yet")
        + ".",
        "Details: scripts/render_kill_assessment.py on the Paper host.",
        f"Incident: {row['id']}",
    ]
    return (
        f"{SHORT_SUBJECT_PREFIX} Kill 2 reading UNKNOWN: incident open",
        "\n".join(lines),
        "P1",
    )


def _guard_event(row: Mapping[str, Any]) -> Mapping[str, Any]:
    value = row.get("runtime_guard_event")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    return value if isinstance(value, Mapping) else {}


def _guard_trip_text(event: Mapping[str, Any]) -> str:
    metrics = event.get("metrics")
    metrics = metrics if isinstance(metrics, Mapping) else {}
    closed = metrics.get("closed_trades")
    try:
        average = f"{Decimal(str(metrics.get('average_realized_r'))):+.2f} R"
    except (ArithmeticError, ValueError):
        average = "n/a"
    return (
        f"Why: the guard window's {closed if isinstance(closed, int) else 'n/a'} closed "
        f"plans averaged {average}, at or below -0.25 R (30 closed plans or more)."
    )


def _guard_trip_number(event: Mapping[str, Any]) -> str:
    number = event.get("trip_number")
    return str(number) if type(number) is int else "n/a"


def _render_guard_pause_email(row: Mapping[str, Any], *, version: str) -> tuple[str, str, str]:
    """W-36 B: a timed pause, not a freeze that waits for the owner."""
    event = _guard_event(row)
    sessions = event.get("paused_signal_sessions")
    paused = (
        f"{sessions[0]} to {sessions[-1]}"
        if isinstance(sessions, Sequence) and not isinstance(sessions, (str, bytes)) and sessions
        else "the next five (calendar not known yet)"
    )
    first = event.get("first_resume_signal_session") or "not known yet"
    trip = _guard_trip_number(event)
    lines = [
        f"Paper strategy {version} is on a timed pause by its runtime guard "
        f"(trip {trip}; the automatic resume covers trips 1 and 2 only).",
        _guard_trip_text(event),
        f"No new plans for five scheduled signal sessions: {paused}. Open positions "
        "keep their stops and planned exits.",
        f"First signal session it can resume: {first}, only if identity, account "
        "drawdown, protection and reconciliation checks pass; otherwise it stays paused.",
        "This is not a freeze that waits for the owner; the owner can still re-activate.",
        f"When: {row['occurred_at']}",
        "Paper authority: PAUSED; real-account authority: DISABLED",
    ]
    return (
        f"{SHORT_SUBJECT_PREFIX} Strategy paused (timed, trip {trip}): {version}",
        "\n".join(lines[:ACTIVATION_MAX_LINES]),
        "P1",
    )


def _render_guard_third_trip_email(
    row: Mapping[str, Any], *, version: str
) -> tuple[str, str, str]:
    """W-36 B: the third performance trip freezes until the owner acts."""
    event = _guard_event(row)
    lines = [
        f"Paper strategy {version} is frozen by its runtime guard: trip "
        f"{_guard_trip_number(event)}, past the two trips that resume automatically.",
        _guard_trip_text(event),
        "No automatic resume: new plans stay stopped until the owner re-activates it.",
        "Open positions keep their stops and planned exits.",
        f"When: {row['occurred_at']}",
        "Paper authority: FROZEN; real-account authority: DISABLED",
    ]
    return (
        f"{SHORT_SUBJECT_PREFIX} Strategy FROZEN (third guard trip): {version}",
        "\n".join(lines[:ACTIVATION_MAX_LINES]),
        "P1",
    )


def _render_guard_pause_owner_freeze_email(
    row: Mapping[str, Any], *, version: str
) -> tuple[str, str, str]:
    """W-36 B addendum: E2 breached during a timed pause; the pause no longer applies."""
    event = _guard_event(row)
    try:
        drawdown = f"{Decimal(str(event.get('equity_drawdown_since_anchor'))) * 100:.2f} %"
    except (ArithmeticError, ValueError):
        drawdown = "n/a"
    anchor = event.get("equity_drawdown_anchor") or "the latest owner authorization"
    lines = [
        f"Paper strategy {version} is frozen until the owner acts. Its timed pause "
        "has ended without an automatic resume.",
        f"Why: account drawdown {drawdown} since {anchor}, above the 8 % limit. "
        "A later recovery of equity does not lift this freeze.",
        "No new plans until the owner re-activates it. Open positions keep their "
        "stops and planned exits.",
        f"When: {row['occurred_at']}",
        "Paper authority: FROZEN; real-account authority: DISABLED",
    ]
    return (
        f"{SHORT_SUBJECT_PREFIX} Strategy FROZEN (account drawdown during pause): {version}",
        "\n".join(lines[:ACTIVATION_MAX_LINES]),
        "P1",
    )


def _render_guard_resume_email(
    row: Mapping[str, Any], *, version: str
) -> tuple[str, str, str]:
    """W-36 B: the governor resumed the same version after a timed pause."""
    event = _guard_event(row)
    resume_session = event.get("resume_signal_session") or "n/a"
    lines = [
        f"Paper strategy {version} resumed by itself after the timed pause "
        f"(trip {_guard_trip_number(event)}); every resume check passed.",
        "Same strategy and settings as before the pause; nothing was changed.",
        f"New guard window: plans signalled on or after {resume_session}. Plans from "
        "before the pause count in the cumulative record only.",
        f"When: {row['occurred_at']}",
        "Paper authority: " + ("ENABLED" if bool(row["paper_authority"]) else "FROZEN")
        + "; real-account authority: DISABLED",
    ]
    return (
        f"{SHORT_SUBJECT_PREFIX} Strategy resumed after timed pause: {version}",
        "\n".join(lines[:ACTIVATION_MAX_LINES]),
        "P2",
    )


def _activation_bar_text(row: Mapping[str, Any]) -> str | None:
    """Evidence bar, multiplicity (docs/19 section 6 Bonferroni note), core-only challenger."""
    tried = row.get("variants_tried_since_last_promotion")
    if isinstance(tried, bool) or not isinstance(tried, int) or tried < 0:
        return None
    parts = [
        f"Bar: {AUTOPILOT_POLICY_VERSION} (>={PROMOTION_MINIMUM_TRADES} trades, "
        f"avg R >=+{PROMOTION_MINIMUM_AVERAGE_R} and "
        f"base+{PROMOTION_MINIMUM_AVERAGE_R_IMPROVEMENT}, "
        f"PF >={PROMOTION_MINIMUM_PROFIT_FACTOR}, clean-universe gate)",
        f"variants tried since last promotion: {tried}"
        + (f" (Bonferroni 0.05/{tried} = {Decimal('0.05') / tried:.4f})" if tried else ""),
    ]
    core = row.get("shadow_core_only")
    challenger = row.get("shadow_challenger")
    if isinstance(core, Mapping) and isinstance(challenger, Mapping):
        parts.append(
            f"core-only {core.get('symbol', CORE_SYMBOL)} {_percent(core.get('return'))}"
            f" vs challenger {_percent(challenger.get('portfolio_return'))}"
        )
    return "; ".join(parts)[:400]


def _percent(value: object) -> str:
    try:
        return f"{Decimal(str(value)) * 100:+.1f}%"
    except (ArithmeticError, ValueError):
        return "n/a"


def _activation_diff_text(row: Mapping[str, Any]) -> str:
    current = row.get("parameters")
    prior = row.get("prior_parameters")
    if not isinstance(current, Mapping) or not isinstance(prior, Mapping):
        return "n/a"
    diff = [
        f"{key} {prior.get(key)}->{current.get(key)}"
        for key in sorted(set(current) | set(prior))
        if current.get(key) != prior.get(key)
    ]
    return ("; ".join(diff) or "none")[:300]


def _activation_evidence_text(row: Mapping[str, Any]) -> str:
    parts = [
        item
        for item in (
            _cohort_summary("replay", row.get("trial_all_periods")),
            _cohort_summary("replay base", row.get("trial_base_all_periods")),
            _cohort_summary("shadow", row.get("shadow_challenger")),
            _cohort_summary("shadow base", row.get("shadow_base")),
        )
        if item is not None
    ]
    if row.get("trial_status"):
        parts.insert(0, f"trial {row['trial_status']}")
    if not parts:
        evidence = row.get("shadow_evidence_hash") or row.get("trial_hash")
        parts.append(f"hash {str(evidence)[:12]}" if evidence else "none recorded")
    return " | ".join(parts)[:300]


def _short_decimal(value: object) -> str:
    try:
        return f"{Decimal(str(value)):.3f}"
    except (ArithmeticError, ValueError):
        return "n/a"


def _cohort_summary(label: str, value: object) -> str | None:
    if not isinstance(value, Mapping):
        return None
    drawdown = value.get("maximum_drawdown", value.get("portfolio_drawdown_fraction"))
    return (
        f"{label}: trades {value.get('trades', 'n/a')}, "
        f"avg R {_short_decimal(value.get('average_r'))}, "
        f"max DD {_short_decimal(drawdown)}"
    )


def render_evidence_failure_email(
    row: Mapping[str, Any],
) -> tuple[str, str, str]:
    """Notify a sanitized evidence outage without granting or claiming authority."""
    facts = row.get("event_data")
    occurred_at = row.get("occurred_at")
    if not isinstance(facts, Mapping):
        raise ValueError("Evidence failure facts are invalid.")
    code = facts.get("failure_code")
    if (
        not isinstance(code, str)
        or not 1 <= len(code) <= 96
        or any(character not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for character in code)
        or facts.get("promotable") is not False
        or facts.get("paper_authority") is not False
        or facts.get("live_authority") is not False
        or not isinstance(occurred_at, datetime)
        or occurred_at.tzinfo is None
        or occurred_at.utcoffset() is None
    ):
        raise ValueError("Evidence failure identity or authority is invalid.")
    body = "\n".join((
        "Paper learning evidence could not be collected or verified.",
        f"Check: {code}",
        f"Observed at: {occurred_at.astimezone(UTC).isoformat()}",
        "",
        "Missing evidence is not evidence that the strategy is too conservative. "
        "It cannot qualify a Challenger for promotion.",
        "Paper execution remains governed by its existing safety gates; this "
        "diagnostic does not by itself stop trading or authorize any order.",
        "Action: inspect the cloud evidence collector and its dependencies. "
        "Repeated failures with this code are emailed at most once per UTC day.",
        "Real-account execution remains disabled.",
    ))
    return f"{EMAIL_SUBJECT_PREFIX} Paper evidence collection issue — {code}", body, "P1"


def render_strategy_diagnostic_email(
    row: Mapping[str, Any],
) -> tuple[str, str, str]:
    event_data = row.get("event_data")
    if not isinstance(event_data, Mapping):
        raise ValueError("Strategy diagnostic evidence is invalid.")
    if (
        event_data.get("evidence_mode") != "EARLY_DIAGNOSTIC_REPLAY"
        or event_data.get("promotable") is not False
        or event_data.get("paper_authority") is not False
        or event_data.get("live_authority") is not False
    ):
        raise ValueError("Strategy diagnostic authority boundary is invalid.")
    assessment = event_data.get("assessment")
    window = assessment.get("window") if isinstance(assessment, Mapping) else None
    if (
        not isinstance(assessment, Mapping)
        or assessment.get("status") != "READY"
        or assessment.get("minimum_sessions") != 5
        or not isinstance(window, Mapping)
        or window.get("closed_market_sessions") != 5
        or window.get("fully_evaluated_sessions") != 5
        or window.get("latest_session_matches_report") is not True
        or window.get("candidate_evaluations") != 0
        or window.get("quarantined_evaluations") != 0
        or window.get("published_plans") != 0
    ):
        raise ValueError("Strategy diagnostic population evidence is invalid.")
    signal_session = str(event_data.get("signal_session") or "unknown")
    strategy = f"{event_data.get('strategy_id')} {event_data.get('strategy_version')}"
    body = "\n".join(
        (
            "Swing Trading Assistant — early Paper strategy diagnostic",
            "",
            "Five consecutive closed sessions each had a complete, healthy, "
            "exact-100-symbol evaluation and produced no accepted candidate or "
            "published plan.",
            "",
            "Automated action: create one bounded Challenger hypothesis and run "
            "deterministic historical replay.",
            "Promotion authority: DISABLED for this early diagnostic. The strict "
            "10-session SIGNAL_STARVATION_REPLAY gate remains unchanged.",
            "Execution starvation: NOT INFERRED; no-fill evidence cannot authorize "
            "strategy promotion.",
            "Real-account authority: DISABLED.",
            "",
            f"Signal session: {signal_session}",
            f"Strategy: {strategy}",
            f"Observed at: {row['occurred_at']}",
        )
    )
    return (
        f"{EMAIL_SUBJECT_PREFIX} Early strategy diagnostic — {signal_session}",
        body,
        "P2",
    )


def render_execution_starvation_email(
    row: Mapping[str, object],
) -> tuple[str, str, str]:
    status = str(row.get("status"))
    raw_sessions = row.get("window_sessions")
    sessions = raw_sessions if isinstance(raw_sessions, int) else 0
    if (
        status not in {"DAY5_DIAGNOSTIC", "DAY10_STARVATION"}
        or sessions not in {5, 10}
        or row.get("complete") is not True
        or row.get("promotable") is not False
        or row.get("paper_authority") is not False
        or row.get("live_authority") is not False
    ):
        raise ValueError("Execution-starvation notification evidence is invalid.")
    metrics = row.get("metrics")
    if not isinstance(metrics, dict):
        raise ValueError("Execution-starvation notification metrics are invalid.")
    body = "\n".join(
        (
            "Swing Trading Assistant — Paper execution diagnostic",
            "",
            f"{sessions} complete, healthy trading sessions had published Paper plans "
            "but no entry intent or fill.",
            "",
            "Automated action: diagnose quote/trigger coverage and run bounded "
            "Challenger replay only.",
            "Promotion authority: DISABLED. This observation does not justify "
            "loosening risk controls or activating a strategy.",
            "Real-account authority: DISABLED.",
            "",
            f"Window ended: {row.get('window_ended_on')}",
            f"Strategy: {row.get('strategy_id')} {row.get('strategy_version')}",
            f"Published-plan sessions: {metrics.get('published_plans')}",
            f"Observed at: {row.get('created_at')}",
        )
    )
    label = "Day 5" if sessions == 5 else "Day 10"
    return (
        f"{EMAIL_SUBJECT_PREFIX} {label} Paper execution diagnostic",
        body,
        "P2" if sessions == 5 else "P1",
    )


def smtp_failure_diagnostic(error: Exception) -> dict[str, str | int]:
    """Emit fixed protocol metadata only, never arbitrary exception/server text."""
    allowed = (
        smtplib.SMTPAuthenticationError, smtplib.SMTPServerDisconnected,
        smtplib.SMTPConnectError, smtplib.SMTPHeloError, smtplib.SMTPSenderRefused,
        smtplib.SMTPDataError, smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError,
        smtplib.SMTPResponseException, smtplib.SMTPException, TimeoutError, OSError,
    )
    label = next((kind.__name__ for kind in allowed if type(error) is kind), "OTHER")
    result: dict[str, str | int] = {"exception_class": label}
    code = getattr(error, "smtp_code", None)
    if type(code) is int and 100 <= code <= 599:
        result["reply_code"] = code
    reply = getattr(error, "smtp_error", None)
    if isinstance(reply, bytes):
        reply = reply[:32].decode("ascii", errors="replace")
    if isinstance(reply, str):
        match = re.match(r"^([245]\.[0-9]{1,3}\.[0-9]{1,3})(?=[ \t\r\n]|$)", reply[:32])
        if match:
            result["enhanced_status"] = match.group(1)
    return result


def run_notification_cycle(
    *,
    settings: Settings,
    repository: NotificationRepository,
    sender: EmailSender | None,
    now: datetime,
) -> NotificationCycleResult:
    if not settings.notification_email_enabled:
        return NotificationCycleResult("IDLE", ("EMAIL_NOTIFICATIONS_DISABLED",))
    if sender is None:
        return NotificationCycleResult("FAILED_CLOSED", ("EMAIL_SENDER_UNAVAILABLE",))
    assert settings.notification_email_to is not None
    assert settings.notification_email_not_before is not None
    recipient_hash = hashlib.sha256(
        settings.notification_email_to.strip().lower().encode()
    ).hexdigest()
    not_before = datetime.fromisoformat(
        settings.notification_email_not_before.replace("Z", "+00:00")
    )
    try:
        enqueued = repository.enqueue_advisor_reports(
            recipient_hash=recipient_hash,
            not_before=not_before,
            now=now,
        )
        enqueued += repository.enqueue_paper_lifecycle_events(
            recipient_hash=recipient_hash,
            not_before=not_before,
            now=now,
        )
        enqueued += repository.enqueue_strategy_activation_events(
            recipient_hash=recipient_hash,
            not_before=not_before,
            now=now,
        )
        enqueued += repository.enqueue_strategy_diagnostics(
            recipient_hash=recipient_hash,
            not_before=not_before,
            now=now,
        )
        enqueued += repository.enqueue_execution_starvation_assessments(
            recipient_hash=recipient_hash,
            not_before=not_before,
            now=now,
        )
        digest_codes: tuple[str, ...] = ()
        # A defect in these optional mails must not block IMMEDIATE safety mail;
        # each is retried next cycle.
        for enqueue, failure_code in (
            (repository.enqueue_owner_exit_advice, "OWNER_EXIT_ADVICE_FAILED"),
            (repository.enqueue_weekly_digest, "WEEKLY_DIGEST_FAILED"),
            (repository.enqueue_monthly_scorecard, "MONTHLY_SCORECARD_FAILED"),
        ):
            try:
                enqueued += enqueue(
                    recipient_hash=recipient_hash, not_before=not_before, now=now,
                )
            except Exception:
                digest_codes = (*digest_codes, failure_code)
        notification = repository.claim(now=now)
        if notification is None:
            return NotificationCycleResult(
                "IDLE", ("NO_PENDING_NOTIFICATION", *digest_codes), enqueued
            )
        try:
            sender.send(subject=notification.subject, body=notification.body)
        except OwnerSubjectRejected:
            # A template defect: record it (bounded retries) instead of leaving
            # the row in SENDING to be silently reclaimed.
            repository.mark_failed(
                notification=notification,
                error_class="SUBJECT_PREFIX_REJECTED",
                now=now,
            )
            return NotificationCycleResult(
                "FAILED_CLOSED",
                ("SUBJECT_PREFIX_REJECTED", *digest_codes),
                enqueued,
                str(notification.id),
            )
        except (OSError, smtplib.SMTPException) as error:
            repository.mark_failed(
                notification=notification,
                error_class="SMTP_DELIVERY_FAILED",
                now=now,
            )
            return NotificationCycleResult(
                "FAILED_CLOSED",
                ("SMTP_DELIVERY_FAILED", *digest_codes),
                enqueued,
                str(notification.id),
                smtp_failure_diagnostic(error),
            )
        repository.mark_sent(notification=notification, now=now)
        return NotificationCycleResult(
            "COMPLETE", digest_codes, enqueued, str(notification.id)
        )
    except Exception:
        return NotificationCycleResult("FAILED_CLOSED", ("NOTIFICATION_CYCLE_FAILED",))


def run_notification_loop(
    *,
    settings: Settings,
    repository: NotificationRepository,
    sender: EmailSender | None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    emit: Callable[[str], None] = print,
    max_cycles: int | None = None,
) -> None:
    completed = 0
    while max_cycles is None or completed < max_cycles:
        result = run_notification_cycle(
            settings=settings,
            repository=repository,
            sender=sender,
            now=clock(),
        )
        emit(json.dumps(asdict(result), sort_keys=True))
        completed += 1
        if max_cycles is None or completed < max_cycles:
            sleep(float(settings.notification_poll_seconds))


def main() -> None:
    settings = Settings.from_env()
    repository = PostgresNotificationRepository(
        build_session_factory(settings),
        policy=settings.notification_policy,
        health_incident_log=Path(settings.notification_health_incident_log),
        cost_inputs=CostInputs.from_settings(settings),
        benchmark_dividend_source=settings.benchmark_dividend_source,
    )
    sender = SmtpEmailSender(settings) if settings.notification_email_enabled else None
    run_notification_loop(settings=settings, repository=repository, sender=sender)


def _bounded_text(value: object, limit: int = 4_000) -> str:
    return str(value or "Not available.")[:limit]


def _render_email_html(body: str) -> str:
    section_headings = {
        "DECISION",
        "RECOMMENDATIONS UNAVAILABLE",
        "DETERMINISTIC PAPER EVIDENCE",
        "MANUAL RECOMMENDATIONS",
        "AI CONTEXT",
        "PAPER PLANS / WATCHLIST",
        "STRATEGY SIGNALS",
        "RISKS / BLOCKERS",
        "DATA ISSUES",
        "PAPER LEARNING",
        "AUTOMATED NEXT",
        "WEEKLY REVIEW — RESEARCH ONLY",
    }
    rendered: list[str] = []
    open_list: str | None = None

    def close_list() -> None:
        nonlocal open_list
        if open_list is not None:
            rendered.append(f"</{open_list}>")
            open_list = None

    for index, raw_line in enumerate(body.splitlines()):
        line = raw_line.strip()
        if not line:
            close_list()
            continue
        escaped = html.escape(line)
        if index == 0:
            rendered.append(f"<h1>{escaped}</h1>")
        elif line in section_headings:
            close_list()
            rendered.append(f"<h2>{escaped}</h2>")
        elif line.startswith("- "):
            if open_list != "ul":
                close_list()
                rendered.append("<ul>")
                open_list = "ul"
            rendered.append(f"<li>{html.escape(line[2:])}</li>")
        elif (numbered := line.partition(". "))[0].isdigit() and numbered[1]:
            if open_list != "ol":
                close_list()
                rendered.append("<ol>")
                open_list = "ol"
            rendered.append(f"<li>{html.escape(numbered[2])}</li>")
        else:
            close_list()
            css_class = (
                "meta" if line.startswith(("Evidence gate:", "Full evidence:", "System:")) else ""
            )
            class_attribute = f' class="{css_class}"' if css_class else ""
            rendered.append(f"<p{class_attribute}>{escaped}</p>")
    close_list()
    content = "\n".join(rendered)
    return f"""<!doctype html>
<html>
<head>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    body {{ margin: 0; padding: 24px; background: #f6f7f9; color: #172033;
            font: 16px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
    main {{ max-width: 720px; margin: 0 auto; padding: 28px; background: #ffffff;
            border: 1px solid #e3e7ee; border-radius: 12px; }}
    h1 {{ margin: 0 0 24px; font-size: 22px; line-height: 1.3; }}
    h2 {{ margin: 24px 0 8px; color: #526078; font-size: 13px;
          letter-spacing: .06em; }}
    p {{ margin: 8px 0; }}
    ul, ol {{ margin: 8px 0 8px 22px; padding: 0; }}
    li {{ margin: 7px 0; }}
    .meta {{ color: #6a7486; font-size: 13px; }}
  </style>
</head>
<body><main>{content}</main></body>
</html>"""


def _paper_lifecycle_body(
    row: Mapping[str, Any],
    *,
    lifecycle_name: str,
    lifecycle_value: str,
    detail_name: str,
    detail_value: str,
    action: str,
) -> str:
    lines = (
        "Swing Trading Assistant — Paper lifecycle update",
        "",
        f"Symbol: {row['symbol']}",
        f"Signal session: {row['signal_session']}",
        f"{lifecycle_name}: {lifecycle_value}",
        f"{detail_name}: {detail_value}",
        f"Observed at: {row['occurred_at']}",
        f"Plan quantity: {row['quantity']}",
        f"Entry trigger: {row['entry_trigger']}",
        f"Maximum entry: {row['maximum_entry']}",
        f"Initial stop: {row['initial_stop']}",
        f"Plan decision hash: {row['decision_hash']}",
        "",
        action,
        "This message reports Paper-account evidence only. It is not a real-account "
        "order instruction; real-account execution remains manual.",
    )
    return "\n".join(lines)[:MAX_BODY_CHARACTERS]


def _format_items(value: object, *, limit: int = 3) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [f"- {_bounded_text(item, 500)}" for item in value[:limit]]


def _format_material_data_issues(value: object, *, limit: int) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    issue_markers = (
        "conflict",
        "error",
        "gap",
        "incomplete",
        "mismatch",
        "missing",
        "stale",
        "unavailable",
    )
    material = [
        item for item in value if any(marker in str(item).lower() for marker in issue_markers)
    ]
    return _format_items(material, limit=limit)


def _format_candidate_brief(notes: Sequence[Mapping[str, Any]]) -> list[str]:
    if not notes:
        return ["- None."]
    return [
        f"- {_bounded_text(note.get('symbol'), 32)} "
        f"[{_bounded_text(note.get('deterministic_status'), 64)}] — "
        f"{_bounded_text(note.get('observation'), 320)}"
        for note in notes
    ]


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _format_owner_recommendations(value: RecommendationSnapshot | None, *, limit: int) -> list[str]:
    if value is None:
        return []
    lines: list[str] = []
    for item in value.items[:limit]:
        action = item.action
        symbol = item.symbol
        evidence_status = item.evidence_status
        details: list[str] = []
        quantity = item.paper_quantity_reference
        average_entry = item.average_entry
        trigger = item.entry_trigger
        maximum = item.maximum_entry
        stop = item.initial_stop
        valid_from = item.valid_from
        expires_at = item.expires_at
        context = item.holding_context
        held_reference = context is not None or action in {"HOLD", "SELL"} or (
            item.exit_event_id is not None
        )
        if quantity is not None:
            details.append(f"Paper ref {quantity} sh")
        if average_entry is not None:
            details.append(f"avg {average_entry}")
        if trigger is not None and maximum is not None and not held_reference:
            details.append(f"entry {trigger}–{maximum}")
        if stop is not None:
            details.append(f"stop {stop}")
        if valid_from is not None and action in {"BUY", "WATCH"} and not held_reference:
            details.append(f"valid from {_utc_text(valid_from)}")
        if expires_at is not None and action in {"BUY", "WATCH"} and not held_reference:
            details.append(f"expires {_utc_text(expires_at)}")
        if held_reference:
            if context is not None:
                details.append(f"exit lifecycle {context.exit_phase}")
                if context.quantity_evidence_status == "VERIFIED":
                    details.append(
                        f"held {context.held_quantity} / available {context.available_quantity} "
                        f"/ broker unavailable {context.broker_unavailable_quantity} sh "
                        f"as of {_utc_text(context.observed_at)}"
                        if context.observed_at is not None else "holding quantities UNKNOWN"
                    )
                else:
                    details.append(
                        "current held / available / broker unavailable quantities UNKNOWN"
                    )
            else:
                details.append(
                    "current holding quantities and exit lifecycle UNKNOWN (legacy report)"
                )
            details.append(
                "protection / reservation reason UNKNOWN; entry expiry does not exit holdings"
            )
        evidence = " · ".join(details)
        prefix = f"{item.rank}. {action} {symbol} [{evidence_status}; PAPER REFERENCE ONLY]"
        if evidence:
            prefix += f" — {evidence}"
        rationale = _bounded_text(item.rationale, 180)
        lines.append(f"{prefix}. {rationale}")
    if len(value.items) > limit:
        lines.append(f"- {len(value.items) - limit} more ranked items remain in private evidence.")
    return lines


def _owner_recommendation_decision(value: RecommendationSnapshot | None) -> str:
    if value is None:
        return "No deterministic owner recommendation is available."
    actions = [item.action for item in value.items]
    counts = [
        f"{action} {actions.count(action)}"
        for action in ("SELL", "BUY", "HOLD", "WATCH")
        if action in actions
    ]
    summary = ", ".join(counts) if counts else "none"
    return (
        f"Deterministic Paper evidence produced {len(actions)} ranked manual-review "
        f"items ({summary}). These describe Paper context only; real holdings and "
        "real-account suitability have not been assessed. Real-account execution remains disabled."
    )


if __name__ == "__main__":
    main()
