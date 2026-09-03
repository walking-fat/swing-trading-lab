from scripts.cloud_healthcheck import _gates_match


def test_advisor_has_analysis_only_authority() -> None:
    expected = {
        "ADVISOR_ANALYSIS_ENABLED": "true",
        "OPENAI_RESEARCH_ENABLED": "true",
        "PROVIDER_CONNECTIVITY_ENABLED": "false",
        "PAPER_ORDER_SUBMISSION_ENABLED": "false",
        "LIVE_EXECUTION_ENABLED": "false",
    }
    assert _gates_match("advisor", expected)
    assert not _gates_match(
        "advisor", {**expected, "PAPER_ORDER_SUBMISSION_ENABLED": "true"}
    )


def test_planner_cannot_hold_order_submission_authority() -> None:
    assert _gates_match(
        "planner",
        {
            "PROVIDER_CONNECTIVITY_ENABLED": "true",
            "PAPER_ORDER_SUBMISSION_ENABLED": "false",
            "LIVE_EXECUTION_ENABLED": "false",
        },
    )
    assert not _gates_match(
        "planner",
        {
            "PROVIDER_CONNECTIVITY_ENABLED": "true",
            "PAPER_ORDER_SUBMISSION_ENABLED": "true",
            "LIVE_EXECUTION_ENABLED": "false",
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
    assert not _gates_match(
        "notifier", {**expected, "PAPER_ORDER_SUBMISSION_ENABLED": "true"}
    )
