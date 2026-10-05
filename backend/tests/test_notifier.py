from __future__ import annotations

import os
import smtplib
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from swing_trading_assistant import notifier
from swing_trading_assistant.config import Settings
from swing_trading_assistant.execution_starvation import PostgresExecutionDiagnosticFailureSink
from swing_trading_assistant.notification_policy import NotificationPolicy
from swing_trading_assistant.notifier import (
    EMAIL_SUBJECT_PREFIX,
    SHORT_SUBJECT_PREFIX,
    PendingNotification,
    PostgresNotificationRepository,
    SmtpEmailSender,
    _render_email_html,
    render_advisor_email,
    render_evidence_failure_email,
    render_execution_starvation_email,
    render_paper_exit_email,
    render_paper_intent_email,
    render_strategy_activation_email,
    render_strategy_diagnostic_email,
    run_notification_cycle,
)
from swing_trading_assistant.owner_advice import (
    AdviceEvent,
    render_buy_email,
    render_exit_email,
    render_withdrawal_email,
)
from swing_trading_assistant.recommendations import (
    canonical_positions_hash,
    parse_recommendation_snapshot,
    recommendation_snapshot_is_current,
)
from swing_trading_assistant.scorecard import ScorecardFacts, render_scorecard_email


def test_evidence_failure_email_is_sanitized_and_not_an_execution_instruction() -> None:
    facts = {
        "failure_code": "SHADOW_OBSERVATION_FAILED",
        "promotable": False, "paper_authority": False, "live_authority": False,
    }
    row = {"occurred_at": datetime(2050, 1, 1, tzinfo=UTC), "event_data": facts}
    subject, body, priority = render_evidence_failure_email(row)
    assert subject.startswith("[Swing Paper]")
    assert priority == "P1"
    assert "does not by itself stop trading" in body
    assert "cannot qualify a Challenger" in body
    assert "once per UTC day" in body
    for invalid in ("secret@email", "provider error: sk-private", "x\nInjected", ""):
        with pytest.raises(ValueError):
            render_evidence_failure_email({**row, "event_data": {**facts, "failure_code": invalid}})
    with pytest.raises(ValueError):
        render_evidence_failure_email({**row, "event_data": {**facts, "promotable": True}})


@pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
    reason="requires migrated local PostgreSQL",
)
def test_evidence_failure_audit_enqueues_once_per_code_per_utc_day() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.connect() as connection:
            outer = connection.begin()
            try:
                factory = sessionmaker(
                    bind=connection, class_=Session,
                    join_transaction_mode="create_savepoint",
                )
                start = datetime(2050, 1, 1, tzinfo=UTC)
                sink = PostgresExecutionDiagnosticFailureSink(factory)
                code = f"SHADOW_TEST_{uuid.uuid4().hex.upper()}".ljust(96, "X")
                for elapsed in (0, 1, 25):
                    sink.record(failure_code=code, observed_at=start + timedelta(hours=elapsed))
                repository = PostgresNotificationRepository(
                    factory,
                    policy=NotificationPolicy.from_overrides(
                        [("DIAGNOSTIC_EVIDENCE_FAILURE", "IMMEDIATE")]
                    ),
                )
                args = {
                    "recipient_hash": "d" * 64,
                    "not_before": start,
                    "now": start + timedelta(hours=26),
                }
                assert repository.enqueue_strategy_diagnostics(**args) == 2  # type: ignore[arg-type]
                assert repository.enqueue_strategy_diagnostics(**args) == 0  # type: ignore[arg-type]
                rows = connection.execute(text(
                    "SELECT priority, subject, body FROM notification_outbox "
                    "WHERE subject LIKE :subject ORDER BY created_at, id"
                ), {"subject": f"%{code}"}).mappings().all()
                assert len(rows) == 2
                assert all(row["priority"] == "P1" for row in rows)
                assert all(str(row["subject"]).startswith("[Swing Paper]") for row in rows)
            finally:
                outer.rollback()
    finally:
        engine.dispose()


def _notification_facts() -> dict[str, object]:
    return {
        "schema_version": "daily-notification-facts-v1",
        "signal_session": "2042-01-02",
        "strategy_id": "champion-v1",
        "strategy_version": "1.1.0",
        "evaluations": 100,
        "candidate_status_counts": {
            "ACCEPTED": 4,
            "CAPACITY_SKIPPED": 1,
            "QUARANTINED": 0,
            "REJECTED": 95,
        },
        "plans": 4,
        "entries": 0,
        "fills": 0,
        "closed_trades": 0,
        "open_paper_positions": 0,
        "sample_sufficient_for_strategy_change": False,
    }


class _Repository:
    def __init__(self, pending: PendingNotification | None) -> None:
        self.pending = pending
        self.enqueued = False
        self.paper_enqueued = False
        self.diagnostics_enqueued = False
        self.execution_starvation_enqueued = False
        self.digest_checked = False
        self.sent = False
        self.failed: str | None = None

    def enqueue_advisor_reports(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        assert len(recipient_hash) == 64
        assert not_before.tzinfo is not None
        assert now.tzinfo is not None
        self.enqueued = True
        return 1

    def enqueue_paper_lifecycle_events(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        assert len(recipient_hash) == 64
        assert not_before.tzinfo is not None
        assert now.tzinfo is not None
        self.paper_enqueued = True
        return 0

    def claim(self, *, now: datetime) -> PendingNotification | None:
        assert now.tzinfo is not None
        return self.pending

    def enqueue_strategy_activation_events(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        assert len(recipient_hash) == 64
        assert not_before.tzinfo is not None
        assert now.tzinfo is not None
        return 0

    def enqueue_strategy_diagnostics(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        assert len(recipient_hash) == 64
        assert not_before.tzinfo is not None
        assert now.tzinfo is not None
        self.diagnostics_enqueued = True
        return 0

    def enqueue_execution_starvation_assessments(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        assert len(recipient_hash) == 64
        assert not_before.tzinfo is not None
        assert now.tzinfo is not None
        self.execution_starvation_enqueued = True
        return 0

    def enqueue_weekly_digest(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        assert len(recipient_hash) == 64
        self.digest_checked = True
        return 0

    def enqueue_owner_exit_advice(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        self.exit_advice_checked = True
        return 0

    def enqueue_monthly_scorecard(
        self, *, recipient_hash: str, not_before: datetime, now: datetime
    ) -> int:
        self.scorecard_checked = True
        return 0

    def mark_sent(self, *, notification: PendingNotification, now: datetime) -> None:
        assert notification is self.pending
        assert now.tzinfo is not None
        self.sent = True

    def mark_failed(
        self,
        *,
        notification: PendingNotification,
        error_class: str,
        now: datetime,
    ) -> None:
        assert notification is self.pending
        assert now.tzinfo is not None
        self.failed = error_class


class _Sender:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.messages: list[tuple[str, str]] = []

    def send(self, *, subject: str, body: str) -> None:
        if self.fail:
            raise smtplib.SMTPException("provider details must not escape")
        self.messages.append((subject, body))


def _settings(**overrides: str) -> Settings:
    values = {
        "NOTIFICATION_EMAIL_ENABLED": "true",
        "SMTP_USERNAME": "owner@example.com",
        "SMTP_PASSWORD": "application-specific-secret",
        "NOTIFICATION_EMAIL_FROM": "owner@example.com",
        "NOTIFICATION_EMAIL_TO": "owner@example.com",
        "NOTIFICATION_EMAIL_NOT_BEFORE": "2042-01-01T00:00:00Z",
    }
    values.update(overrides)
    return Settings.from_env(values)


def test_disabled_notifier_has_no_side_effects() -> None:
    repository = _Repository(None)
    result = run_notification_cycle(
        settings=Settings.from_env({}),
        repository=repository,
        sender=None,
        now=datetime(2042, 1, 2, tzinfo=UTC),
    )
    assert result.status == "IDLE"
    assert result.reason_codes == ("EMAIL_NOTIFICATIONS_DISABLED",)
    assert not repository.enqueued
    assert not repository.paper_enqueued


def test_notification_cycle_enqueues_and_sends_one_claim() -> None:
    pending = PendingNotification(uuid.uuid4(), "subject", "body", 1)
    repository = _Repository(pending)
    sender = _Sender()
    result = run_notification_cycle(
        settings=_settings(),
        repository=repository,
        sender=sender,
        now=datetime(2042, 1, 2, tzinfo=UTC),
    )
    assert result.status == "COMPLETE"
    assert result.enqueued == 1
    assert result.notification_id == str(pending.id)
    assert repository.sent
    assert repository.failed is None
    assert repository.paper_enqueued
    assert repository.diagnostics_enqueued
    assert repository.execution_starvation_enqueued
    assert sender.messages == [("subject", "body")]


def test_early_strategy_diagnostic_is_visible_but_non_promotable() -> None:
    subject, body, priority = render_strategy_diagnostic_email(
        {
            "occurred_at": datetime(2042, 1, 6, tzinfo=UTC),
            "event_data": {
                "signal_session": "2042-01-06",
                "strategy_id": "champion-v1",
                "strategy_version": "1.3.0",
                "evidence_mode": "EARLY_DIAGNOSTIC_REPLAY",
                "assessment": {
                    "status": "READY",
                    "reason_codes": [],
                    "minimum_sessions": 5,
                    "promotable": False,
                    "window": {
                        "closed_market_sessions": 5,
                        "fully_evaluated_sessions": 5,
                        "latest_session_matches_report": True,
                        "candidate_evaluations": 0,
                        "quarantined_evaluations": 0,
                        "published_plans": 0,
                    },
                },
                "promotable": False,
                "paper_authority": False,
                "live_authority": False,
            },
        }
    )

    assert subject == "[Swing Paper] Early strategy diagnostic — 2042-01-06"
    assert priority == "P2"
    assert "exact-100-symbol" in body
    assert "Promotion authority: DISABLED" in body
    assert "strict 10-session SIGNAL_STARVATION_REPLAY gate remains unchanged" in body
    assert "Execution starvation: NOT INFERRED" in body


def test_execution_starvation_email_cannot_grant_strategy_authority() -> None:
    subject, body, priority = render_execution_starvation_email(
        {
            "status": "DAY10_STARVATION",
            "window_sessions": 10,
            "window_ended_on": date(2042, 1, 10),
            "strategy_id": "champion-v1",
            "strategy_version": "1.3.0",
            "metrics": {"published_plans": 10},
            "complete": True,
            "promotable": False,
            "paper_authority": False,
            "live_authority": False,
            "created_at": datetime(2042, 1, 10, 21, 0, tzinfo=UTC),
        }
    )

    assert subject == "[Swing Paper] Day 10 Paper execution diagnostic"
    assert priority == "P1"
    assert "Promotion authority: DISABLED" in body
    assert "loosening risk controls" in body


def test_smtp_failure_is_bounded_and_journaled_for_retry() -> None:
    pending = PendingNotification(uuid.uuid4(), "subject", "body", 2)
    repository = _Repository(pending)
    result = run_notification_cycle(
        settings=_settings(),
        repository=repository,
        sender=_Sender(fail=True),
        now=datetime(2042, 1, 2, tzinfo=UTC),
    )
    assert result.status == "FAILED_CLOSED"
    assert result.reason_codes == ("SMTP_DELIVERY_FAILED",)
    assert repository.failed == "SMTP_DELIVERY_FAILED"
    assert not repository.sent


def test_smtp_auth_diagnostic_preserves_existing_retry_contract() -> None:
    import smtplib

    class AuthFailure:
        def send(self, *, subject: str, body: str) -> None:
            raise smtplib.SMTPAuthenticationError(535, b"5.7.8 SECRET owner@example.com")

    repository = _Repository(PendingNotification(uuid.uuid4(), "subject", "body", 2))
    result = run_notification_cycle(
        settings=_settings(), repository=repository, sender=AuthFailure(),
        now=datetime(2042, 1, 2, tzinfo=UTC),
    )
    assert result.reason_codes == ("SMTP_DELIVERY_FAILED",)
    assert repository.failed == "SMTP_DELIVERY_FAILED" and not repository.sent
    assert result.delivery_diagnostic == {
        "exception_class": "SMTPAuthenticationError", "reply_code": 535,
        "enhanced_status": "5.7.8",
    }


def test_missing_owner_artifact_suppresses_model_actions_but_keeps_facts() -> None:
    row: dict[str, Any] = {
        "signal_session": date(2042, 1, 2),
        "strategy_id": "champion-v1",
        "strategy_version": "1.1.0",
        "model": "test-model",
        "prompt_version": "prompt-v1",
        "input_tokens": 123,
        "output_tokens": 456,
        "report": {
            "executive_summary": "MODEL_EXEC_BUY size 50.",
            "paper_activity_summary": "MODEL_ACTIVITY_SELL size 75.",
            "sample_sufficient_for_strategy_change": False,
            "candidate_notes": [
                {
                    "symbol": "AAA",
                    "deterministic_status": "ACCEPTED",
                    "observation": "MODEL_NOTE_BUY size 90.",
                },
                {"symbol": "BBB", "deterministic_status": "REJECTED"},
            ],
            "strategy_observations": ["MODEL_STRATEGY_BUY."],
            "risk_observations": ["MODEL_RISK_SELL."],
            "data_quality_observations": [
                "Candidate population is complete.",
                "MODEL_DATA_BUY.",
            ],
            "next_review_actions": ["MODEL_NEXT_SELL."],
            "notification_facts": _notification_facts(),
        },
    }
    subject, body = render_advisor_email(row)
    assert subject.endswith("recommendations unavailable")
    assert "DECISION" in body
    assert "RECOMMENDATIONS UNAVAILABLE" in body
    assert (
        "Signal-cohort evaluations: 100 total; accepted=4, capacity-skipped=1, "
        "quarantined=0, rejected=95."
    ) in body
    assert "Signal-cohort lifecycle (2042-01-02): plans=4, entry intents=0, fills=0" in body
    assert "Zero cohort fills does not mean no trading today" in body
    for injected in (
        "MODEL_EXEC_BUY",
        "MODEL_ACTIVITY_SELL",
        "MODEL_NOTE_BUY",
        "MODEL_STRATEGY_BUY",
        "MODEL_RISK_SELL",
        "MODEL_DATA_BUY",
        "MODEL_NEXT_SELL",
    ):
        assert injected not in body
    assert "AAA" not in body
    assert "Recorded learning activity: UNKNOWN" in body
    assert "Paid provider calls: UNKNOWN" in body
    assert "Current eligibility / waiting reason: UNKNOWN" in body
    assert "strategy-conservatism conclusion" in body
    assert "Governor continues" not in body
    assert "Real-account execution remains MANUAL_ONLY" in body
    assert "Full evidence: private PostgreSQL/API" in body
    assert "Paper only" in body
    assert len(body) <= 4_000


def test_unavailable_recommendations_show_quarantined_evaluation_count() -> None:
    facts = _notification_facts()
    facts["candidate_status_counts"] = {
        "ACCEPTED": 3,
        "CAPACITY_SKIPPED": 1,
        "QUARANTINED": 1,
        "REJECTED": 95,
    }
    row: dict[str, Any] = {
        "signal_session": date(2042, 1, 2),
        "strategy_id": "champion-v1",
        "strategy_version": "1.1.0",
        "model": "test-model",
        "prompt_version": "prompt-v10",
        "input_tokens": 1,
        "output_tokens": 1,
        "report": {
            "executive_summary": "MODEL_BUY must remain hidden.",
            "notification_facts": facts,
        },
    }

    subject, body = render_advisor_email(row)

    assert subject.endswith("recommendations unavailable")
    assert "quarantined=1" in body
    assert "MODEL_BUY" not in body


def test_advisor_email_uses_deterministic_ranked_manual_recommendations() -> None:
    row: dict[str, Any] = {
        "signal_session": date(2042, 1, 2),
        "strategy_id": "champion-v1",
        "strategy_version": "1.1.0",
        "model": "test-model",
        "prompt_version": "prompt-v1",
        "input_tokens": 123,
        "output_tokens": 456,
        "report": {
            "executive_summary": "Two owner-facing actions are supported by Paper evidence.",
            "sample_sufficient_for_strategy_change": False,
            "candidate_notes": [
                {
                    "symbol": "MODEL_ONLY",
                    "deterministic_status": "ACCEPTED",
                    "observation": "This model prose must not become a recommendation.",
                }
            ],
            "owner_recommendations": {
                "schema_version": "owner-recommendations-v1",
                "generated_at": "2042-01-03T14:45:00Z",
                "valid_until": "2042-01-03T14:55:00Z",
                "checkpoint_id": str(uuid.UUID(int=1)),
                "checkpoint_observed_at": "2042-01-03T14:45:00Z",
                "checkpoint_actual_positions_hash": canonical_positions_hash({}),
                "evidence_status": "VERIFIED",
                "evidence_reasons": [],
                "open_paper_positions": 1,
                "nonterminal_current_session_plans": 1,
                "capacity_skipped_setups": 0,
                "ranking_rule": "SELL_THEN_BUY_THEN_HOLD_THEN_WATCH;STRATEGY_PRIORITY;SYMBOL",
                "real_account_execution": "MANUAL_ONLY",
                "real_account_sizing": "REFERENCE_ONLY",
                "items": [
                    {
                        "rank": 1,
                        "action": "SELL",
                        "evidence_status": "VERIFIED",
                        "evidence_reasons": [],
                        "symbol": "EXIT",
                        "rationale": "Paper exit lifecycle requires a manual review.",
                        "paper_quantity_reference": "5",
                        "average_entry": "50.25",
                        "entry_trigger": None,
                        "maximum_entry": None,
                        "initial_stop": "47.00",
                        "valid_from": None,
                        "expires_at": None,
                        "plan_id": str(uuid.UUID(int=2)),
                        "exit_event_id": str(uuid.UUID(int=3)),
                    },
                    {
                        "rank": 2,
                        "action": "BUY",
                        "evidence_status": "VERIFIED",
                        "evidence_reasons": [],
                        "symbol": "ENTRY",
                        "rationale": "Conditional manual buy; no real order is sent.",
                        "paper_quantity_reference": "10",
                        "average_entry": None,
                        "entry_trigger": "100.00",
                        "maximum_entry": "102.00",
                        "initial_stop": "95.00",
                        "valid_from": "2042-01-03T14:45:00Z",
                        "expires_at": "2042-01-06T20:45:00Z",
                        "plan_id": str(uuid.UUID(int=4)),
                        "exit_event_id": None,
                    },
                ],
            },
            "strategy_observations": [],
            "risk_observations": [],
            "data_quality_observations": [],
            "next_review_actions": [],
        },
    }

    subject, body = render_advisor_email(row)

    assert subject == "[Swing Paper] Daily brief — 2042-01-02"
    assert "not trades executed that day" in body
    assert body.index("Signal-cohort activity") < body.index("AI CONTEXT")
    assert "PAPER LIFECYCLE REFERENCES — NOT REAL-ACCOUNT INSTRUCTIONS" in body
    assert "Deterministic Paper evidence produced 2 ranked manual-review items" in body
    assert "SELL 1, BUY 1" in body
    assert "1. SELL EXIT [VERIFIED; PAPER REFERENCE ONLY] — Paper ref 5 sh" in body
    assert "avg 50.25 · stop 47.00" in body
    assert "2. BUY ENTRY [VERIFIED; PAPER REFERENCE ONLY] — Paper ref 10 sh" in body
    assert "entry 100.00–102.00" in body
    assert "real-account suitability have not been assessed" in body
    assert "valid from 2042-01-03T14:45:00Z" in body
    assert "expires 2042-01-06T20:45:00Z" in body
    assert "MODEL_ONLY" not in body
    assert "verify real holdings and size manually" in body
    assert "Paper quantities are reference-only" in body
    assert "cannot send real orders" in body
    assert body.index("PAPER LIFECYCLE REFERENCES") < body.index("AI CONTEXT")
    assert body.index("AI CONTEXT") < body.index(
        "Two owner-facing actions are supported by Paper evidence."
    )
    assert len(body) <= 4_000


def test_advisor_email_downgrades_actionable_items_after_snapshot_expiry() -> None:
    row: dict[str, Any] = {
        "signal_session": date(2042, 1, 2),
        "strategy_id": "champion-v1",
        "strategy_version": "1.1.0",
        "model": "test-model",
        "prompt_version": "prompt-v9",
        "input_tokens": 1,
        "output_tokens": 1,
        "report": {
            "executive_summary": "MODEL_EXEC_BUY ENTRY now.",
            "paper_activity_summary": "MODEL_ACTIVITY_SELL and size 99.",
            "sample_sufficient_for_strategy_change": False,
            "candidate_notes": [
                {
                    "symbol": "MODELNOTE",
                    "deterministic_status": "ACCEPTED",
                    "observation": "MODEL_NOTE_BUY size 66.",
                    "uncertainties": ["MODEL_UNCERTAINTY_SELL."],
                }
            ],
            "owner_recommendations": {
                "schema_version": "owner-recommendations-v1",
                "generated_at": "2042-01-03T14:45:00Z",
                "valid_until": "2042-01-03T14:55:00Z",
                "checkpoint_id": str(uuid.UUID(int=1)),
                "checkpoint_observed_at": "2042-01-03T14:45:00Z",
                "checkpoint_actual_positions_hash": canonical_positions_hash({}),
                "evidence_status": "VERIFIED",
                "evidence_reasons": [],
                "open_paper_positions": 0,
                "nonterminal_current_session_plans": 1,
                "capacity_skipped_setups": 0,
                "ranking_rule": "SELL_THEN_BUY_THEN_HOLD_THEN_WATCH;STRATEGY_PRIORITY;SYMBOL",
                "real_account_execution": "MANUAL_ONLY",
                "real_account_sizing": "REFERENCE_ONLY",
                "items": [
                    {
                        "rank": 1,
                        "action": "BUY",
                        "evidence_status": "VERIFIED",
                        "evidence_reasons": [],
                        "symbol": "ENTRY",
                        "rationale": "Conditional buy.",
                        "paper_quantity_reference": "10",
                        "average_entry": None,
                        "entry_trigger": "100.00",
                        "maximum_entry": "102.00",
                        "initial_stop": "95.00",
                        "valid_from": "2042-01-03T14:45:00Z",
                        "expires_at": "2042-01-06T20:45:00Z",
                        "plan_id": str(uuid.UUID(int=4)),
                        "exit_event_id": None,
                    }
                ],
            },
            "strategy_observations": ["MODEL_STRATEGY_HOLD with size 88."],
            "risk_observations": ["MODEL_RISK_BUY."],
            "data_quality_observations": ["MODEL_DATA_SELL."],
            "next_review_actions": ["MODEL_NEXT_BUY."],
            "strategy_change_rationale": "MODEL_RATIONALE_BUY.",
            "notification_facts": _notification_facts(),
        },
    }

    subject, body = render_advisor_email(
        row,
        now=datetime(2042, 1, 3, 14, 55, tzinfo=UTC),
    )

    for injected in (
        "MODEL_EXEC_BUY",
        "MODEL_ACTIVITY_SELL",
        "MODEL_STRATEGY_HOLD",
        "MODEL_RISK_BUY",
        "MODEL_DATA_SELL",
        "MODEL_NEXT_BUY",
        "MODEL_NOTE_BUY",
        "MODEL_UNCERTAINTY_SELL",
        "MODEL_RATIONALE_BUY",
    ):
        assert injected not in body
    assert subject.endswith("recommendations unavailable")
    assert "RECOMMENDATIONS UNAVAILABLE" in body
    assert "Current Paper evidence could not verify" in body
    assert (
        "Signal-cohort evaluations: 100 total; accepted=4, capacity-skipped=1, "
        "quarantined=0, rejected=95."
    ) in body
    assert "Signal-cohort lifecycle (2042-01-02): plans=4, entry intents=0, fills=0" in body
    assert "Zero cohort fills does not mean no trading today" in body


def test_invalid_owner_artifact_never_falls_back_to_actionable_legacy_digest() -> None:
    row: dict[str, Any] = {
        "signal_session": date(2042, 1, 2),
        "strategy_id": "champion-v1",
        "strategy_version": "1.1.0",
        "model": "test-model",
        "prompt_version": "prompt-v9",
        "input_tokens": 1,
        "output_tokens": 1,
        "report": {
            "executive_summary": "BUY MODEL_ONLY immediately.",
            "candidate_notes": [{"symbol": "MODEL_ONLY", "deterministic_status": "ACCEPTED"}],
            "owner_recommendations": {"schema_version": "invalid"},
            "notification_facts": {"schema_version": "invalid"},
        },
    }

    subject, body = render_advisor_email(row)

    assert subject == ("[Swing Paper] Daily brief — 2042-01-02 — recommendations unavailable")
    assert "RECOMMENDATIONS UNAVAILABLE" in body
    assert "BUY" not in body
    assert "MODEL_ONLY" not in body
    assert "Signal-cohort evaluations:" not in body
    assert "not trades executed that day" in body


def test_unverified_empty_snapshot_keeps_non_actionable_paper_evidence() -> None:
    row: dict[str, Any] = {
        "signal_session": date(2042, 1, 2),
        "strategy_id": "champion-v1",
        "strategy_version": "1.1.0",
        "model": "test-model",
        "prompt_version": "prompt-v10",
        "input_tokens": 1,
        "output_tokens": 1,
        "report": {
            "executive_summary": "MODEL_EMPTY_BUY.",
            "paper_activity_summary": "MODEL_EMPTY_SELL size 77.",
            "sample_sufficient_for_strategy_change": False,
            "candidate_notes": [],
            "owner_recommendations": {
                "schema_version": "owner-recommendations-v1",
                "generated_at": "2042-01-03T14:45:00Z",
                "valid_until": "2042-01-03T14:45:00Z",
                "checkpoint_id": None,
                "checkpoint_observed_at": None,
                "checkpoint_actual_positions_hash": None,
                "evidence_status": "UNVERIFIED",
                "evidence_reasons": ["BROKER_CHECKPOINT_MISSING"],
                "open_paper_positions": 0,
                "nonterminal_current_session_plans": 0,
                "capacity_skipped_setups": 0,
                "ranking_rule": "SELL_THEN_BUY_THEN_HOLD_THEN_WATCH;STRATEGY_PRIORITY;SYMBOL",
                "real_account_execution": "MANUAL_ONLY",
                "real_account_sizing": "REFERENCE_ONLY",
                "items": [],
            },
            "strategy_observations": ["MODEL_EMPTY_HOLD."],
            "risk_observations": ["MODEL_EMPTY_RISK_BUY."],
            "data_quality_observations": ["MODEL_EMPTY_DATA_SELL."],
            "next_review_actions": ["MODEL_EMPTY_NEXT_BUY."],
            "notification_facts": _notification_facts(),
        },
    }

    _, body = render_advisor_email(row)

    assert "RECOMMENDATIONS UNAVAILABLE" in body
    assert "Signal-cohort evaluations: 100 total" in body
    assert "Open Paper positions (portfolio snapshot): 0." in body
    assert "MODEL_EMPTY" not in body


def test_delivery_revalidation_rejects_buy_after_plan_lifecycle_changes() -> None:
    checkpoint_id = uuid.UUID(int=101)
    plan_id = uuid.UUID(int=102)
    observed_at = datetime(2042, 1, 3, 14, 50, tzinfo=UTC)

    class _Result:
        def __init__(self, value: dict[str, object]) -> None:
            self.value = value

        def mappings(self) -> _Result:
            return self

        def one_or_none(self) -> dict[str, object]:
            return self.value

        def all(self) -> list[dict[str, object]]:
            return [self.value]

    class _Session:
        def __init__(self) -> None:
            self.results = iter(
                (
                    {
                        "id": checkpoint_id,
                        "status": "CLEAR",
                        "broker": "ALPACA_PAPER",
                        "broker_observed_at": observed_at,
                        "actual_positions": {},
                        "position_snapshot_complete": True,
                        "position_snapshot_broker": "ALPACA_PAPER",
                        "position_snapshot_observed_at": observed_at,
                    },
                    {
                        "id": plan_id,
                        "state": "ACTIVE",
                        "initial_stop": 95,
                        "expires_at": datetime(2042, 1, 6, tzinfo=UTC),
                        "has_entry_intent": True,
                        "exit_event_id": None,
                        "exit_phase": None,
                        "exit_discrepancy_codes": None,
                    },
                )
            )

        def execute(self, *_: object, **__: object) -> _Result:
            return _Result(next(self.results))

    report = {
        "owner_recommendations": {
            "schema_version": "owner-recommendations-v1",
            "generated_at": "2042-01-03T14:50:00Z",
            "evidence_status": "VERIFIED",
            "evidence_reasons": [],
            "valid_until": "2042-01-03T15:00:00Z",
            "checkpoint_id": str(checkpoint_id),
            "checkpoint_observed_at": "2042-01-03T14:50:00Z",
            "checkpoint_actual_positions_hash": canonical_positions_hash({}),
            "open_paper_positions": 0,
            "nonterminal_current_session_plans": 1,
            "capacity_skipped_setups": 0,
            "ranking_rule": "SELL_THEN_BUY_THEN_HOLD_THEN_WATCH;STRATEGY_PRIORITY;SYMBOL",
            "real_account_execution": "MANUAL_ONLY",
            "real_account_sizing": "REFERENCE_ONLY",
            "items": [
                {
                    "rank": 1,
                    "action": "BUY",
                    "evidence_status": "VERIFIED",
                    "evidence_reasons": [],
                    "symbol": "ENTRY",
                    "rationale": "Conditional manual buy.",
                    "paper_quantity_reference": "10",
                    "average_entry": None,
                    "entry_trigger": "100",
                    "maximum_entry": "102",
                    "initial_stop": "95",
                    "valid_from": "2042-01-03T14:45:00Z",
                    "expires_at": "2042-01-06T00:00:00Z",
                    "plan_id": str(plan_id),
                    "exit_event_id": None,
                }
            ],
        }
    }

    snapshot = parse_recommendation_snapshot(report["owner_recommendations"])
    assert not recommendation_snapshot_is_current(
        _Session(),  # type: ignore[arg-type]
        snapshot,
        now=observed_at,
    )


def test_smtp_sender_fails_closed_before_network_without_product_prefix() -> None:
    sender = SmtpEmailSender(_settings())
    for subject in ("Daily evidence", "[swing]BUY", "[Swing]BUY", "[Swing Paper]x", "[SWING] BUY"):
        with pytest.raises(ValueError, match="required product prefix"):
            sender.send(subject=subject, body="Must not be delivered")
    assert EMAIL_SUBJECT_PREFIX == "[Swing Paper]"
    assert SHORT_SUBJECT_PREFIX == "[Swing]"


class _FakeSmtp:
    sent: list[str] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None: ...
    def __enter__(self) -> _FakeSmtp:
        return self

    def __exit__(self, *args: Any) -> None: ...
    def login(self, username: str, password: str) -> None: ...
    def send_message(self, message: Any) -> None:
        _FakeSmtp.sent.append(str(message["Subject"]))


def _immediate_subjects() -> dict[str, str]:
    """Rendered subjects of every T3b IMMEDIATE owner email source."""
    opportunity = {
        "symbol": "NVDA", "entry_trigger": "100", "maximum_entry": "101",
        "initial_stop": "96", "pullback_low": "95.5", "fixed_signal_atr14": "2",
        "exit_policy": "trend-pullback-v1-conditional-exits",
        "strategy_version": "paper-v5", "signal_session": "2026-10-01",
        "entry_windows": [{"opens_at": "2026-10-02T13:30:00+00:00",
                           "closes_at": "2026-10-02T20:00:00+00:00"}],
        "expires_at": "2026-10-02T20:00:00+00:00",
    }
    allocation = {
        "id": uuid.uuid4(), "symbol": "NVDA", "reserved_cash": Decimal("2525"),
        "reserved_risk": Decimal("125"), "state": "RESERVED",
        "source": {"opportunity": opportunity, "quantity": 25},
    }
    subjects = {
        "buy": render_buy_email(allocation)[0],
        "withdrawn": render_withdrawal_email(allocation, "EVIDENCE_OR_BUDGET_CHANGED")[0],
        "expired": render_withdrawal_email(allocation, "EXPIRED_EXECUTION_UNKNOWN")[0],
        "exit": render_exit_email(
            "NVDA", AdviceEvent("STOP_HIT", date(2026, 10, 5), Decimal("96"), 25, 0, None, "x"),
            current_price=Decimal("95"), allocation_id=allocation["id"],
        )[0],
        "scorecard": render_scorecard_email(
            ScorecardFacts(datetime(2026, 10, 1, tzinfo=UTC), ()),
            month="2026-09",
        )[0],
    }
    for action in ("PROMOTED", "ROLLED_BACK", "FROZEN"):
        subjects[action] = render_strategy_activation_email({
            "action": action, "version": "paper-abc", "prior_version": "1.3.0",
            "reason_codes": [], "occurred_at": datetime(2042, 1, 3, tzinfo=UTC),
            "trial_hash": "a" * 64, "paper_authority": action != "FROZEN",
            "live_authority": False,
        })[0]
    return subjects


def test_every_immediate_owner_subject_passes_the_smtp_sender(monkeypatch) -> None:
    monkeypatch.setattr(notifier.smtplib, "SMTP_SSL", _FakeSmtp)
    _FakeSmtp.sent = []
    sender = SmtpEmailSender(_settings())
    subjects = _immediate_subjects()
    assert all(s.startswith(f"{SHORT_SUBJECT_PREFIX} ") for s in subjects.values())
    for subject in subjects.values():
        sender.send(subject=subject, body="body")
    assert _FakeSmtp.sent == list(subjects.values())


def test_lab_signal_subjects_pass_the_prefix_guard(monkeypatch) -> None:
    """Ledger N-05/R-01: relabeled BUY/withdrawal subjects keep the "[Swing] " guard prefix."""
    subjects = _immediate_subjects()
    lab = {key: subjects[key] for key in ("buy", "withdrawn", "expired")}
    assert lab == {
        "buy": "[Swing] LAB signal (unproven): BUY NVDA \u2264 101",
        "withdrawn": "[Swing] LAB signal (unproven): WITHDRAWN NVDA",
        "expired": "[Swing] LAB signal (unproven): EXPIRED NVDA",
    }
    for subject in lab.values():
        notifier.require_owner_subject_prefix(subject)  # raises OwnerSubjectRejected if not
    # Exit advice and the scorecard are not relabeled.
    assert not subjects["exit"].startswith("[Swing] LAB")
    assert not subjects["scorecard"].startswith("[Swing] LAB")
    monkeypatch.setattr(notifier.smtplib, "SMTP_SSL", _FakeSmtp)
    _FakeSmtp.sent = []
    for subject in lab.values():
        repository = _Repository(PendingNotification(uuid.uuid4(), subject, "body", 1))
        result = run_notification_cycle(
            settings=_settings(), repository=repository, sender=SmtpEmailSender(_settings()),
            now=datetime(2042, 1, 2, tzinfo=UTC),
        )
        assert "SUBJECT_PREFIX_REJECTED" not in result.reason_codes
        assert repository.failed is None and repository.sent
    assert _FakeSmtp.sent == list(lab.values())


def test_smtp_sender_still_accepts_legacy_lowercase_prefix(monkeypatch) -> None:
    monkeypatch.setattr(notifier.smtplib, "SMTP_SSL", _FakeSmtp)
    _FakeSmtp.sent = []
    SmtpEmailSender(_settings()).send(subject="[swing] BUY NVDA \u2264 1", body="body")
    assert _FakeSmtp.sent == ["[swing] BUY NVDA \u2264 1"]


def test_rejected_subject_is_recorded_as_retry_not_left_sending() -> None:
    repository = _Repository(PendingNotification(uuid.uuid4(), "subject", "body", 1))
    result = run_notification_cycle(
        settings=_settings(), repository=repository, sender=SmtpEmailSender(_settings()),
        now=datetime(2042, 1, 2, tzinfo=UTC),
    )
    assert result.status == "FAILED_CLOSED"
    assert result.reason_codes == ("SUBJECT_PREFIX_REJECTED",)
    assert repository.failed == "SUBJECT_PREFIX_REJECTED" and not repository.sent


def test_email_html_is_readable_bounded_markup_and_escapes_content() -> None:
    rendered = _render_email_html(
        "Swing Paper <brief>\n\nDECISION\nNo fill.\n\nPAPER PLANS / WATCHLIST\n"
        "- AAPL [ACCEPTED]\n\nNEXT\n1. Monitor & reconcile.\n\n"
        "Evidence gate: WAITING"
    )
    assert "font: 16px/1.55" in rendered
    assert "<h1>Swing Paper &lt;brief&gt;</h1>" in rendered
    assert "<h2>DECISION</h2>" in rendered
    assert "<ul>" in rendered and "<ol>" in rendered
    assert "Monitor &amp; reconcile." in rendered
    assert '<p class="meta">Evidence gate: WAITING</p>' in rendered


def test_paper_lifecycle_emails_are_bounded_paper_only_updates() -> None:
    common: dict[str, Any] = {
        "symbol": "AAPL",
        "signal_session": date(2042, 1, 2),
        "occurred_at": datetime(2042, 1, 3, 15, tzinfo=UTC),
        "quantity": 5,
        "entry_trigger": "101.00",
        "maximum_entry": "102.00",
        "initial_stop": "98.00",
        "decision_hash": "a" * 64,
    }
    intent_subject, intent_body, intent_priority = render_paper_intent_email(
        {**common, "state": "FILLED", "reason_code": "BROKER_TERMINAL_ORDER_OBSERVED"}
    )
    exit_subject, exit_body, exit_priority = render_paper_exit_email(
        {**common, "phase": "QUARANTINED", "discrepancy_codes": ["PROTECTION_MISMATCH"]}
    )

    assert intent_subject == "[Swing Paper] Paper filled — AAPL"
    assert intent_priority == "P2"
    assert "Plan quantity: 5" in intent_body
    assert "Paper-account evidence only" in intent_body
    assert "real-account execution remains manual" in intent_body
    assert exit_subject == "[Swing Paper] Paper exit quarantined — AAPL"
    assert exit_priority == "P1"
    assert "PROTECTION_MISMATCH" in exit_body

    with pytest.raises(ValueError, match="Unsupported Paper intent"):
        render_paper_intent_email({**common, "state": "INVENTED", "reason_code": "NONE"})
    with pytest.raises(ValueError, match="Unsupported Paper exit"):
        render_paper_exit_email({**common, "phase": "INVENTED", "discrepancy_codes": []})


@pytest.mark.parametrize("action", ["PROMOTED", "FROZEN", "ROLLED_BACK"])
def test_shadow_activation_email_names_prospective_not_nomination_evidence(action: str) -> None:
    _, body, _ = render_strategy_activation_email({
        "action": action, "version": "paper-shadow", "prior_version": "1.3.0",
        "reason_codes": [], "occurred_at": datetime(2050, 1, 1, tzinfo=UTC),
        "trial_hash": "a" * 64, "shadow_evidence_hash": "b" * 64,
        "paper_authority": action != "FROZEN", "live_authority": False,
    })
    assert "hash " + "b" * 12 in body
    assert "a" * 12 not in body
    assert len(body.splitlines()) <= 8


def test_strategy_activation_email_is_paper_only_and_freeze_is_urgent() -> None:
    subject, body, priority = render_strategy_activation_email(
        {
            "action": "FROZEN",
            "version": "paper-abc",
            "prior_version": "1.3.0",
            "reason_codes": ["PROMOTED_DRAWDOWN_LIMIT_BREACHED"],
            "occurred_at": datetime(2042, 1, 3, tzinfo=UTC),
            "trial_hash": "a" * 64,
            "paper_authority": False,
            "live_authority": False,
        }
    )
    assert subject == "[Swing] Strategy FROZEN: paper-abc"
    assert priority == "P1"
    assert "Paper authority: FROZEN" in body
    assert "real-account authority: DISABLED" in body
    assert len(body.splitlines()) <= 8
    assert "PROMOTED_DRAWDOWN_LIMIT_BREACHED" in body

    with pytest.raises(ValueError, match="Unsupported Paper strategy"):
        render_strategy_activation_email({"action": "BASELINE"})


def test_promotion_email_carries_hypothesis_evidence_and_parameter_diff() -> None:
    subject, body, priority = render_strategy_activation_email(
        {
            "action": "PROMOTED",
            "version": "paper-abc",
            "prior_version": "1.3.0",
            "reason_codes": ["DETERMINISTIC_PROSPECTIVE_SHADOW_QUALIFIED"],
            "occurred_at": datetime(2042, 1, 3, tzinfo=UTC),
            "trial_hash": "a" * 64,
            "paper_authority": True,
            "live_authority": False,
            "hypothesis_thesis": "Shallower pullbacks add trades   without worse R.",
            "trial_status": "INCOMPLETE",
            "trial_reason_codes": ["BOUNDED_RESEARCH_REPLAY_NON_PROMOTABLE"],
            "trial_all_periods": {"trades": 34, "average_r": "0.2", "maximum_drawdown": "0.03"},
            "trial_base_all_periods": {"trades": 30, "average_r": "0.1"},
            "shadow_challenger": {"trades": 260, "average_r": "0.31", "profit_factor": "1.4",
                                  "portfolio_drawdown_fraction": "0.04",
                                  "portfolio_return": "0.0825"},
            "shadow_base": {"trades": 240, "average_r": "0.12",
                            "portfolio_drawdown_fraction": "0.05"},
            "shadow_core_only": {"symbol": "QQQ", "return": "0.0612"},
            "variants_tried_since_last_promotion": 7,
            "parameters": {"pullback_depth_min": "0.02", "exit_policy": "fixed-10-v1"},
            "prior_parameters": {"pullback_depth_min": "0.03", "exit_policy": "fixed-10-v1"},
        }
    )
    assert subject == "[Swing] Strategy PROMOTED: paper-abc"
    assert priority == "P2"
    lines = body.splitlines()
    assert len(lines) <= 8
    assert lines[0].startswith("Changed: 1.3.0 -> paper-abc (PROMOTED")
    assert lines[1] == "Why: Shallower pullbacks add trades without worse R."
    assert lines[2] == "Params: pullback_depth_min 0.03->0.02"
    assert lines[3].startswith("Evidence: trial INCOMPLETE | replay: trades 34, avg R 0.200")
    assert "shadow: trades 260, avg R 0.310" in lines[3]
    assert "real-account authority: DISABLED" in body
    # docs/19 section 6: the bar, the multiplicity (Bonferroni) note and the
    # core-only standing challenger travel with every promotion mail.
    assert lines[-1] == (
        "Bar: paper-auto-promotion-v2 (>=250 trades, avg R >=+0.15 and base+0.10, PF >=1.0, "
        "clean-universe gate); variants tried since last promotion: 7 "
        "(Bonferroni 0.05/7 = 0.0071); core-only QQQ +6.1% vs challenger +8.2%"
    )


def test_activation_bar_line_needs_a_variant_count() -> None:
    row = {
        "action": "ROLLED_BACK", "version": "1.3.0", "prior_version": "paper-abc",
        "reason_codes": ["PROMOTED_AVERAGE_R_BELOW_BASE"],
        "occurred_at": datetime(2042, 2, 3, tzinfo=UTC), "trial_hash": "a" * 64,
        "paper_authority": True, "live_authority": False,
    }
    _, body, _ = render_strategy_activation_email(row)
    assert "Bar:" not in body
    _, body, _ = render_strategy_activation_email(
        {**row, "variants_tried_since_last_promotion": 0}
    )
    assert body.splitlines()[-1].endswith("variants tried since last promotion: 0")
    assert len(body.splitlines()) <= 8
