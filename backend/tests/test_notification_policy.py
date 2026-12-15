"""T3 notification policy: mapping, config overrides and enqueue-time enforcement."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from swing_trading_assistant import notifier
from swing_trading_assistant.config import ConfigurationError, Settings
from swing_trading_assistant.notification_policy import (
    DEFAULTS,
    DIGEST,
    IMMEDIATE,
    OFF,
    NotificationPolicy,
    NotificationPolicyError,
    activation_key,
    exit_key,
    intent_key,
)
from swing_trading_assistant.notifier import (
    PendingNotification,
    PostgresNotificationRepository,
    run_notification_cycle,
)

NOW = datetime(2042, 1, 3, 15, tzinfo=UTC)
RECIPIENT = "a" * 64


def test_default_policy_matches_owner_email_policy_t3b() -> None:
    policy = NotificationPolicy.default()
    immediate = {key for key, mode in DEFAULTS.items() if mode == IMMEDIATE}
    assert immediate == {
        "STRATEGY_ACTIVATION_EXPERIMENTAL", "STRATEGY_ACTIVATION_PROMOTED",
        "STRATEGY_ACTIVATION_FROZEN", "STRATEGY_ACTIVATION_ROLLED_BACK",
        "OWNER_OPPORTUNITY", "OWNER_OPPORTUNITY_UPDATE", "OWNER_EXIT_ADVICE",
        "INTENT_SAFETY", "EXIT_SAFETY", "HEALTH_INCIDENT", "MONTHLY_SCORECARD",
        # W-47: owner line of 2026-12-14 turned this new type ON.
        "CHECKPOINT_KILL_INCIDENT",
    }
    assert {key for key, mode in DEFAULTS.items() if mode == DIGEST} == set()
    assert {key for key, mode in DEFAULTS.items() if mode == OFF} == {
        "INTENT_ROUTINE", "EXIT_ROUTINE", "DIAGNOSTIC_EARLY_REPLAY",
        "DIAGNOSTIC_EVIDENCE_FAILURE", "DIAGNOSTIC_EXECUTION_STARVATION",
        "DAILY_BRIEF", "DAILY_BRIEF_ACTIONABLE", "WEEKLY_DIGEST",
    }
    assert policy.mode("DAILY_BRIEF") == OFF
    # The weekly digest stays available through config.
    enabled = NotificationPolicy.from_overrides([("WEEKLY_DIGEST", IMMEDIATE)])
    assert enabled.immediate("WEEKLY_DIGEST")
    with pytest.raises(NotificationPolicyError):
        NotificationPolicy.from_overrides([("MONTHLY_SCORECARD", DIGEST)])


@pytest.mark.parametrize(("state", "key"), [
    ("UNKNOWN", "INTENT_SAFETY"), ("QUARANTINED", "INTENT_SAFETY"),
    *[(state, "INTENT_ROUTINE") for state in (
        "ACKNOWLEDGED", "PARTIALLY_FILLED", "FILLED", "PROTECTED", "CLOSED",
        "REJECTED", "EXPIRED", "CANCELED",
    )],
])
def test_intent_states_map_to_safety_or_routine(state: str, key: str) -> None:
    assert intent_key(state) == key


def test_exit_phase_is_safety_only_for_quarantine_or_discrepancy() -> None:
    assert exit_key("QUARANTINED", []) == "EXIT_SAFETY"
    assert exit_key("RUNNER", ["PROTECTION_MISMATCH"]) == "EXIT_SAFETY"
    for phase in ("INITIAL_PROTECTION", "FIRST_REDUCTION_PENDING", "RUNNER",
                  "FULL_EXIT_PENDING", "PROTECTIVE_EXIT_PENDING", "CLOSED"):
        assert exit_key(phase, []) == "EXIT_ROUTINE"
        assert exit_key(phase, None) == "EXIT_ROUTINE"
    assert activation_key("ROLLED_BACK") == "STRATEGY_ACTIVATION_ROLLED_BACK"
    with pytest.raises(NotificationPolicyError):
        activation_key("BASELINE")


def test_env_overrides_are_validated_and_safety_cannot_be_silenced() -> None:
    settings = Settings.from_env({
        "NOTIFICATION_POLICY_INTENT_ROUTINE": "immediate",
        "NOTIFICATION_POLICY_DAILY_BRIEF": "IMMEDIATE",
    })
    assert settings.notification_policy.immediate("INTENT_ROUTINE")
    assert settings.notification_policy.immediate("DAILY_BRIEF")
    assert settings.notification_policy.mode("EXIT_ROUTINE") == OFF
    for env in (
        {"NOTIFICATION_POLICY_NOT_A_SOURCE": "OFF"},
        {"NOTIFICATION_POLICY_EXIT_ROUTINE": "SOMETIMES"},
        {"NOTIFICATION_POLICY_INTENT_SAFETY": "OFF"},
        {"NOTIFICATION_POLICY_HEALTH_INCIDENT": "OFF"},
        {"NOTIFICATION_POLICY_WEEKLY_DIGEST": "DIGEST"},
        # NB3: intent/exit safety is IMMEDIATE-only; DIGEST is rejected like OFF.
        {"NOTIFICATION_POLICY_INTENT_SAFETY": "DIGEST"},
        {"NOTIFICATION_POLICY_EXIT_SAFETY": "DIGEST"},
        {"NOTIFICATION_POLICY_EXIT_SAFETY": "OFF"},
        # T12: critical host health incidents are IMMEDIATE-only as well.
        {"NOTIFICATION_POLICY_HEALTH_INCIDENT": "DIGEST"},
    ):
        with pytest.raises(ConfigurationError):
            Settings.from_env(env)
    assert Settings.from_env(
        {"NOTIFICATION_POLICY_INTENT_SAFETY": "IMMEDIATE"}
    ).notification_policy.immediate("INTENT_SAFETY")
    assert Settings.from_env(
        {"NOTIFICATION_POLICY_HEALTH_INCIDENT": "IMMEDIATE"}
    ).notification_policy.immediate("HEALTH_INCIDENT")


# ---------------------------------------------------------------------------
# Enqueue-time enforcement over a scripted session (no PostgreSQL needed).


class _Result:
    def __init__(self, rows: Sequence[dict[str, Any]]) -> None:
        self.rows = list(rows)

    def mappings(self) -> _Result:
        return self

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self.rows)

    def scalars(self) -> Iterator[Any]:
        return iter(next(iter(row.values())) for row in self.rows)

    def first(self) -> dict[str, Any] | None:
        return self.rows[0] if self.rows else None


class _Session:
    def __init__(self, script: Sequence[tuple[str, Sequence[dict[str, Any]]]]) -> None:
        self.script = script

    def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        for needle, rows in self.script:
            if needle in sql:
                return _Result(rows)
        return _Result([])


class _Factory:
    def __init__(self, script: Sequence[tuple[str, Sequence[dict[str, Any]]]]) -> None:
        self.session = _Session(script)

    @contextmanager
    def begin(self) -> Iterator[_Session]:
        yield self.session


@pytest.fixture
def inserted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def record(_session: object, **values: Any) -> int:
        calls.append(values)
        return 1

    monkeypatch.setattr(
        PostgresNotificationRepository, "_insert_notification", staticmethod(record)
    )
    return calls


def _lifecycle(**values: Any) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(), "symbol": "AAPL", "signal_session": date(2042, 1, 2),
        "occurred_at": NOW, "quantity": 5, "entry_trigger": "101", "maximum_entry": "102",
        "initial_stop": "98", "decision_hash": "a" * 64, "purpose": "ENTRY",
        "reason_code": "BROKER", **values,
    }


LIFECYCLE_SCRIPT = [
    ("FROM order_intent_events AS event", [
        _lifecycle(state=state) for state in ("FILLED", "PROTECTED", "UNKNOWN", "QUARANTINED")
    ]),
    ("FROM first_phase AS event", [
        _lifecycle(phase="INITIAL_PROTECTION", discrepancy_codes=[]),
        _lifecycle(phase="RUNNER", discrepancy_codes=["STOP_MISMATCH"]),
        _lifecycle(phase="QUARANTINED", discrepancy_codes=[]),
        _lifecycle(phase="CLOSED", discrepancy_codes=[]),
    ]),
]


def _repo(script: Any, policy: NotificationPolicy | None = None) -> PostgresNotificationRepository:
    return PostgresNotificationRepository(_Factory(script), policy=policy)  # type: ignore[arg-type]


def test_routine_lifecycle_events_are_not_enqueued_but_safety_events_are(
    inserted: list[dict[str, Any]],
) -> None:
    created = _repo(LIFECYCLE_SCRIPT).enqueue_paper_lifecycle_events(
        recipient_hash=RECIPIENT, not_before=NOW, now=NOW,
    )
    assert created == 4
    assert sorted(call["subject"].split(" — ")[0] for call in inserted) == [
        "[Swing Paper] Paper exit quarantined",
        "[Swing Paper] Paper exit runner",
        "[Swing Paper] Paper quarantined",
        "[Swing Paper] Paper unknown",
    ]
    assert {call["priority"] for call in inserted} == {"P1"}


def test_all_immediate_policy_restores_per_event_mail(inserted: list[dict[str, Any]]) -> None:
    created = _repo(LIFECYCLE_SCRIPT, NotificationPolicy.all_immediate())\
        .enqueue_paper_lifecycle_events(recipient_hash=RECIPIENT, not_before=NOW, now=NOW)
    assert created == 8


def test_activation_actions_are_immediate_unless_overridden(
    inserted: list[dict[str, Any]],
) -> None:
    rows = [
        {"id": uuid.uuid4(), "action": action, "version": f"v-{action}", "prior_version": "1",
         "reason_codes": [], "occurred_at": NOW, "trial_hash": None,
         "shadow_evidence_hash": None, "paper_authority": True, "live_authority": False}
        for action in ("EXPERIMENTAL", "PROMOTED", "FROZEN", "ROLLED_BACK")
    ]
    script = [("paper_strategy_activation_events activation", rows)]
    assert _repo(script).enqueue_strategy_activation_events(
        recipient_hash=RECIPIENT, not_before=NOW, now=NOW) == 4
    policy = NotificationPolicy.from_overrides([("STRATEGY_ACTIVATION_EXPERIMENTAL", DIGEST)])
    inserted.clear()
    assert _repo(script, policy).enqueue_strategy_activation_events(
        recipient_hash=RECIPIENT, not_before=NOW, now=NOW) == 3
    assert "experimental" not in " ".join(call["subject"] for call in inserted)


def test_diagnostics_and_starvation_are_digest_only_by_default(
    inserted: list[dict[str, Any]],
) -> None:
    failure = {
        "id": uuid.uuid4(), "action": "EXECUTION_DIAGNOSTIC_FAILED_CLOSED", "occurred_at": NOW,
        "event_data": {"failure_code": "SHADOW_FAILED", "promotable": False,
                       "paper_authority": False, "live_authority": False},
    }
    script = [("FROM audit_events event", [failure]),
              ("FROM paper_execution_starvation_assessments", [{"id": uuid.uuid4()}])]
    repository = _repo(script)
    args = {"recipient_hash": RECIPIENT, "not_before": NOW, "now": NOW}
    assert repository.enqueue_strategy_diagnostics(**args) == 0  # type: ignore[arg-type]
    assert repository.enqueue_execution_starvation_assessments(**args) == 0  # type: ignore[arg-type]
    assert inserted == []
    immediate = _repo(script, NotificationPolicy.from_overrides(
        [("DIAGNOSTIC_EVIDENCE_FAILURE", IMMEDIATE)]))
    assert immediate.enqueue_strategy_diagnostics(**args) == 1  # type: ignore[arg-type]
    assert inserted[0]["priority"] == "P1"


def _report(created_at: datetime, report_hash: str) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(), "signal_session": created_at.date(), "strategy_id": "champion",
        "strategy_version": "1.3.0", "model": "m", "prompt_version": "p",
        "report_hash": report_hash, "report": {"executive_summary": "x"},
        "input_tokens": 1, "output_tokens": 1, "created_at": created_at,
    }


BRIEF_ON = NotificationPolicy.from_overrides([("DAILY_BRIEF_ACTIONABLE", IMMEDIATE)])


def _advisor(
    monkeypatch: pytest.MonkeyPatch, *, references: list[dict[str, Any]],
    reports: list[dict[str, Any]], changes: list[datetime],
    policy: NotificationPolicy | None = BRIEF_ON,
) -> PostgresNotificationRepository:
    monkeypatch.setattr(notifier.PostgresOpportunityRepository, "latest",
                        lambda self, now: None)
    monkeypatch.setattr(notifier, "prepare_references",
                        lambda session, snapshot, now: (references, "OK"))
    monkeypatch.setattr(notifier, "render_buy_email",
                        lambda reference: (f"[Swing] BUY {reference['symbol']} \u2264 1", "b"))
    monkeypatch.setattr(notifier, "render_advisor_email",
                        lambda row: (f"[Swing Paper] Daily brief — {row['report_hash']}", "b"))
    return _repo([
        ("SELECT occurred_at FROM paper_strategy_activation_events",
         [{"occurred_at": value} for value in changes]),
        ("FROM advisor_reports", reports),
    ], policy)


def test_daily_brief_without_actionable_content_is_not_enqueued(
    monkeypatch: pytest.MonkeyPatch, inserted: list[dict[str, Any]],
) -> None:
    repository = _advisor(monkeypatch, references=[], changes=[],
                          reports=[_report(NOW - timedelta(hours=1), "plain")])
    assert repository.enqueue_advisor_reports(
        recipient_hash=RECIPIENT, not_before=NOW - timedelta(days=2), now=NOW) == 0
    assert inserted == []


def test_daily_brief_with_qualified_opportunity_is_p2_and_also_sends_reference(
    monkeypatch: pytest.MonkeyPatch, inserted: list[dict[str, Any]],
) -> None:
    reference = {"id": uuid.uuid4(), "symbol": "NVDA", "created_at": NOW}
    reports = [_report(NOW - timedelta(days=1, hours=1), "older"),
               _report(NOW - timedelta(hours=1), "latest")]
    repository = _advisor(monkeypatch, references=[reference], changes=[], reports=reports)
    assert repository.enqueue_advisor_reports(
        recipient_hash=RECIPIENT, not_before=NOW - timedelta(days=2), now=NOW) == 2
    kinds = sorted((call["source_type"], call["priority"], call["subject"]) for call in inserted)
    assert kinds == [
        ("ADVISOR_REPORT", "P2", "[Swing Paper] Daily brief — latest"),
        ("OWNER_REFERENCE", "P2", "[Swing] BUY NVDA \u2264 1"),
    ]


def test_default_policy_sends_buy_email_but_never_the_daily_brief(
    monkeypatch: pytest.MonkeyPatch, inserted: list[dict[str, Any]],
) -> None:
    reference = {"id": uuid.uuid4(), "symbol": "NVDA", "created_at": NOW}
    repository = _advisor(monkeypatch, references=[reference], policy=None,
                          changes=[NOW - timedelta(hours=2)],
                          reports=[_report(NOW - timedelta(hours=1), "latest")])
    assert repository.enqueue_advisor_reports(
        recipient_hash=RECIPIENT, not_before=NOW - timedelta(days=2), now=NOW) == 1
    assert [call["source_type"] for call in inserted] == ["OWNER_REFERENCE"]


def test_stale_brief_is_not_resurfaced_by_a_later_reference(
    monkeypatch: pytest.MonkeyPatch, inserted: list[dict[str, Any]],
) -> None:
    reference = {"id": uuid.uuid4(), "symbol": "NVDA", "created_at": NOW}
    repository = _advisor(monkeypatch, references=[reference], changes=[],
                          reports=[_report(NOW - timedelta(hours=30), "stale")])
    repository.enqueue_advisor_reports(
        recipient_hash=RECIPIENT, not_before=NOW - timedelta(days=2), now=NOW)
    assert [call["source_type"] for call in inserted] == ["OWNER_REFERENCE"]


def test_daily_brief_after_strategy_change_is_sent(
    monkeypatch: pytest.MonkeyPatch, inserted: list[dict[str, Any]],
) -> None:
    reports = [_report(NOW - timedelta(days=2), "before"),
               _report(NOW - timedelta(days=1), "after")]
    repository = _advisor(monkeypatch, references=[], reports=reports,
                          changes=[NOW - timedelta(days=1, hours=3)])
    assert repository.enqueue_advisor_reports(
        recipient_hash=RECIPIENT, not_before=NOW - timedelta(days=3), now=NOW) == 1
    assert inserted[0]["subject"].endswith("after") and inserted[0]["priority"] == "P2"
    # W-17: the daily brief carries the signal-loss block (UNKNOWN: nothing stored).
    assert inserted[0]["body"] == (
        "b\n\nSIGNAL LOSS (Paper telemetry; measures only, changes no gate)\n"
        "UNKNOWN: no signal-loss rollup is stored yet."
    )


def test_digest_failure_does_not_block_immediate_mail() -> None:
    pending = PendingNotification(uuid.uuid4(), "[Swing Paper] P1", "body", 1)

    class _Repository:
        sent = False

        def __getattr__(self, name: str) -> Any:
            if name.startswith("enqueue_"):
                return lambda **_: 0
            raise AttributeError(name)

        def enqueue_weekly_digest(self, **_: Any) -> int:
            raise RuntimeError("digest defect")

        def claim(self, *, now: datetime) -> PendingNotification:
            return pending

        def mark_sent(self, **_: Any) -> None:
            self.sent = True

    class _Sender:
        def send(self, *, subject: str, body: str) -> None:
            assert subject == pending.subject

    repository = _Repository()
    settings = Settings.from_env({
        "NOTIFICATION_EMAIL_ENABLED": "true", "SMTP_USERNAME": "o@example.com",
        "SMTP_PASSWORD": "x", "NOTIFICATION_EMAIL_FROM": "o@example.com",
        "NOTIFICATION_EMAIL_TO": "o@example.com",
        "NOTIFICATION_EMAIL_NOT_BEFORE": "2042-01-01T00:00:00Z",
    })
    result = run_notification_cycle(
        settings=settings, repository=repository, sender=_Sender(), now=NOW,  # type: ignore[arg-type]
    )
    assert result.status == "COMPLETE"
    assert result.reason_codes == ("WEEKLY_DIGEST_FAILED",)
    assert repository.sent
