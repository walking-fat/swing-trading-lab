from __future__ import annotations

from pathlib import Path

import pytest

from scripts.configure_owner_email import (
    MANAGED_VALUES,
    update_env_text,
    validate_configuration,
)


def test_owner_email_configuration_updates_without_printing_secret() -> None:
    values = {name: f"value-{index}" for index, name in enumerate(MANAGED_VALUES)}
    values["SMTP_PASSWORD"] = "hidden-secret"
    rendered = update_env_text(
        "APP_ENV=paper\nSMTP_HOST=old.example\nOPENAI_API_KEY=keep-me\n",
        values,
    )
    assert "APP_ENV=paper" in rendered
    assert "OPENAI_API_KEY=keep-me" in rendered
    assert "SMTP_HOST=value-2" in rendered
    assert rendered.count("SMTP_HOST=") == 1
    assert rendered.count("SMTP_PASSWORD=hidden-secret") == 1


def test_owner_email_configuration_rejects_duplicate_managed_keys() -> None:
    values = {name: "value" for name in MANAGED_VALUES}
    with pytest.raises(ValueError, match="Duplicate managed setting"):
        update_env_text("SMTP_HOST=one\nSMTP_HOST=two\n", values)


def test_owner_email_configuration_validates_standalone_values() -> None:
    validate_configuration(
        email="owner@example.com",
        password="app-password",
        not_before="2042-01-01T00:00:00Z",
    )
    with pytest.raises(ValueError, match="timezone"):
        validate_configuration(
            email="owner@example.com",
            password="app-password",
            not_before="2042-01-01T00:00:00",
        )


def test_empty_notification_env_can_be_rendered(tmp_path: Path) -> None:
    path = tmp_path / ".env.notification"
    values = {name: "value" for name in MANAGED_VALUES}
    original = path.read_text() if path.exists() else ""
    assert update_env_text(original, values).startswith(
        "NOTIFICATION_EMAIL_ENABLED=value\n"
    )
