from __future__ import annotations

import smtplib
import uuid
from datetime import UTC, date, datetime
from typing import Any

import pytest

from swing_trading_assistant.config import Settings
from swing_trading_assistant.notifier import (
    EMAIL_SUBJECT_PREFIX,
    PendingNotification,
    SmtpEmailSender,
    _render_email_html,
    render_advisor_email,
    render_paper_exit_email,
    render_paper_intent_email,
    render_strategy_activation_email,
    run_notification_cycle,
)


class _Repository:
    def __init__(self, pending: PendingNotification | None) -> None:
        self.pending = pending
        self.enqueued = False
        self.paper_enqueued = False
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
    assert sender.messages == [("subject", "body")]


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


def test_advisor_email_is_a_bounded_digest_not_an_execution_instruction() -> None:
    row: dict[str, Any] = {
        "signal_session": date(2042, 1, 2),
        "strategy_id": "champion-v1",
        "strategy_version": "1.1.0",
        "model": "test-model",
        "prompt_version": "prompt-v1",
        "input_tokens": 123,
        "output_tokens": 456,
        "report": {
            "executive_summary": "Evidence remains incomplete.",
            "paper_activity_summary": "No fills.",
            "sample_sufficient_for_strategy_change": False,
            "candidate_notes": [
                {"symbol": "AAA", "deterministic_status": "ACCEPTED"},
                {"symbol": "BBB", "deterministic_status": "REJECTED"},
            ],
            "strategy_observations": ["Observe more sessions."],
            "risk_observations": [],
            "data_quality_observations": [
                "Candidate population is complete.",
                "One source mismatch requires review.",
            ],
            "next_review_actions": ["Wait for evidence."],
        },
    }
    subject, body = render_advisor_email(row)
    assert subject == "[Swing Paper] Daily brief — 2042-01-02"
    assert "DECISION" in body
    assert "PAPER PLANS / WATCHLIST" in body
    assert "- AAA [ACCEPTED]" in body
    assert "BBB" not in body
    assert "Candidate population is complete" not in body
    assert "One source mismatch requires review" in body
    assert "Evidence gate: WAITING" in body
    assert "Full evidence: private PostgreSQL/API" in body
    assert "Paper only" in body
    assert len(body) <= 4_000


def test_smtp_sender_fails_closed_before_network_without_product_prefix() -> None:
    sender = SmtpEmailSender(_settings())
    with pytest.raises(ValueError, match="required product prefix"):
        sender.send(subject="Daily evidence", body="Must not be delivered")
    assert EMAIL_SUBJECT_PREFIX == "[Swing Paper]"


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
        render_paper_exit_email(
            {**common, "phase": "INVENTED", "discrepancy_codes": []}
        )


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
    assert subject == "[Swing Paper] Strategy frozen — paper-abc"
    assert priority == "P1"
    assert "Paper authority: FROZEN" in body
    assert "Real-account authority: DISABLED" in body
    assert "PROMOTED_DRAWDOWN_LIMIT_BREACHED" in body

    with pytest.raises(ValueError, match="Unsupported Paper strategy"):
        render_strategy_activation_email({"action": "BASELINE"})
