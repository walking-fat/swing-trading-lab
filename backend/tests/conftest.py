import pytest

from swing_trading_assistant import http_retry


@pytest.fixture(autouse=True)
def _no_read_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read-retry jitter must not slow the offline suite."""
    monkeypatch.setattr(http_retry, "_sleep", lambda _seconds: None)
