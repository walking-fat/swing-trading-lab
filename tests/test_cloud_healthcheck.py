from scripts.cloud_healthcheck import _gates_match, _runtime_report_healthy


def test_advisor_has_analysis_only_authority() -> None:
    expected = {
        "ADVISOR_ANALYSIS_ENABLED": "true",
        "STRATEGY_HYPOTHESIS_ENABLED": "true",
        "OPENAI_RESEARCH_ENABLED": "true",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    }
    assert _gates_match("advisor", expected)
    assert not _gates_match("advisor", {**expected, "PAPER_ORDER_SUBMISSION_ENABLED": "true"})
    assert not _gates_match("advisor", {**expected, "STRATEGY_HYPOTHESIS_ENABLED": "false"})


def test_planner_cannot_hold_order_submission_authority() -> None:
    assert _gates_match(
        "planner",
        {
            "UNIVERSE_DISCOVERY_ENABLED": "true",
            "PROVIDER_CONNECTIVITY_ENABLED": "true",
            "PAPER_ORDER_SUBMISSION_ENABLED": "false",
            "LIVE_EXECUTION_ENABLED": "false",
        },
    )
    assert not _gates_match(
        "planner",
        {
            "UNIVERSE_DISCOVERY_ENABLED": "true",
            "PROVIDER_CONNECTIVITY_ENABLED": "true",
            "PAPER_ORDER_SUBMISSION_ENABLED": "true",
            "LIVE_EXECUTION_ENABLED": "false",
        },
    )


def test_governor_has_paper_activation_but_no_broker_authority() -> None:
    expected = {
        "STRATEGY_TRIAL_ENABLED": "true",
        "STRATEGY_ACTIVATION_ENABLED": "true",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    }
    assert _gates_match("governor", expected)
    assert not _gates_match("governor", {**expected, "STRATEGY_ACTIVATION_ENABLED": "false"})
    assert not _gates_match("governor", {**expected, "LIVE_EXECUTION_ENABLED": "true"})
    assert not _gates_match("governor", {**expected, "PROVIDER_CONNECTIVITY_ENABLED": "true"})
    assert not _gates_match("governor", {**expected, "PAPER_ORDER_SUBMISSION_ENABLED": "true"})
    assert _runtime_report_healthy(
        "governor",
        {"status": "IDLE", "trial_created": False},
    )
    assert not _runtime_report_healthy(
        "governor",
        {"status": "FAILED_CLOSED", "trial_created": False},
    )
    assert _runtime_report_healthy(
        "governor",
        {
            "status": "DEFERRED",
            "trial": {"status": "IDLE", "trial_created": False},
            "activation": {"status": "DEFERRED"},
        },
    )
    assert not _runtime_report_healthy(
        "governor",
        {
            "status": "FAILED_CLOSED",
            "trial": {"status": "IDLE", "trial_created": False},
            "activation": {"status": "FAILED_CLOSED"},
        },
    )


def test_worker_requires_exact_paper_only_authority() -> None:
    expected = {
        "APP_ENV": "paper",
        "PROVIDER_CONNECTIVITY_ENABLED": "true",
        "PAPER_ORDER_SUBMISSION_ENABLED": "true",
        "LIVE_EXECUTION_ENABLED": "false",
    }
    assert _gates_match("worker", expected)
    assert not _gates_match("worker", {**expected, "LIVE_EXECUTION_ENABLED": "true"})


def test_notifier_has_no_market_data_or_execution_authority() -> None:
    expected = {
        "NOTIFICATION_EMAIL_ENABLED": "true",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    }
    assert _gates_match("notifier", expected)
    assert not _gates_match("notifier", {**expected, "PAPER_ORDER_SUBMISSION_ENABLED": "true"})


def test_worker_health_distinguishes_expected_idle_from_p1_freeze() -> None:
    base = {
        "mode": "PAPER",
        "status": "BLOCKED",
        "submission_attempted": False,
    }
    assert _runtime_report_healthy("worker", {**base, "reason_codes": ["MARKET_SESSION_CLOSED"]})
    assert _runtime_report_healthy("worker", {**base, "reason_codes": ["NO_TRIGGERED_PLAN"]})
    assert _runtime_report_healthy("worker", {**base, "reason_codes": ["NO_PENDING_PLAN"]})
    assert not _runtime_report_healthy(
        "worker", {**base, "reason_codes": ["RECONCILIATION_NOT_CLEAR"]}
    )
    assert not _runtime_report_healthy("worker", {**base, "reason_codes": ["KILL_SWITCH_ENGAGED"]})


def test_worker_health_allows_only_explicit_normal_and_recovery_states() -> None:
    common = {
        "mode": "PAPER",
        "submission_attempted": False,
    }
    assert _runtime_report_healthy(
        "worker",
        {
            **common,
            "status": "RECOVERY_COMPLETE",
            "reason_codes": ["EXISTING_INTENTS_RECOVERED"],
        },
    )
    assert _runtime_report_healthy(
        "worker",
        {
            **common,
            "status": "PAPER_CYCLE_COMPLETE",
            "reason_codes": [],
        },
    )
    assert not _runtime_report_healthy(
        "worker",
        {
            **common,
            "status": "BLOCKED",
            "reason_codes": ["UNKNOWN_FUTURE_BLOCK"],
        },
    )


def test_worker_exit_evidence_failures_are_unhealthy() -> None:
    base = {
        "mode": "PAPER",
        "status": "BLOCKED",
        "submission_attempted": False,
    }
    for reason in (
        "EXIT_FACTS_UNAVAILABLE",
        "EXIT_FACTS_INCOMPLETE_OR_STALE",
        "EXISTING_EXIT_QUARANTINED",
    ):
        assert not _runtime_report_healthy("worker", {**base, "reason_codes": [reason]})


def test_planner_and_analysis_fail_closed_reports_are_unhealthy() -> None:
    assert not _runtime_report_healthy(
        "planner",
        {
            "mode": "PLAN_ONLY",
            "status": "FAILED_CLOSED",
            "reason_codes": ["PROVIDER_FAILURE"],
            "submission_attempted": False,
        },
    )
    assert not _runtime_report_healthy(
        "advisor", {"status": "FAILED_CLOSED", "report_created": False}
    )
    assert not _runtime_report_healthy("notifier", {"status": "FAILED_CLOSED", "enqueued": 0})


def test_advisor_combined_report_and_hypothesis_heartbeat_is_healthy() -> None:
    assert _runtime_report_healthy(
        "advisor",
        {
            "report": {"status": "IDLE", "report_created": False},
            "hypothesis": {"status": "COMPLETE", "hypothesis_created": True},
        },
    )
    assert not _runtime_report_healthy(
        "advisor",
        {
            "report": {"status": "IDLE", "report_created": False},
            "hypothesis": {
                "status": "FAILED_CLOSED",
                "hypothesis_created": False,
            },
        },
    )


def test_advisor_in_progress_heartbeat_is_healthy() -> None:
    assert _runtime_report_healthy(
        "advisor",
        {
            "report": {"status": "RUNNING", "report_created": False},
            "hypothesis": {"status": "IDLE", "hypothesis_created": False},
        },
    )
    assert _runtime_report_healthy(
        "advisor", {"status": "RUNNING", "report_created": False}
    )
