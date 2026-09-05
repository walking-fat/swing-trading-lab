from __future__ import annotations

from scripts.run_champion_v1 import _plan_only_settings
from swing_trading_assistant.config import Settings


def test_one_shot_plan_command_removes_execution_and_discovery_authority() -> None:
    settings = Settings(
        app_env="paper",
        massive_api_key="massive",
        alpha_vantage_api_key="alpha-vantage",
        alpaca_paper_api_key="alpaca-key",
        alpaca_paper_api_secret="alpaca-secret",
        provider_connectivity_enabled=True,
        universe_discovery_enabled=False,
        paper_order_submission_enabled=True,
        live_execution_enabled=False,
    )

    safe = _plan_only_settings(settings)

    assert safe.provider_connectivity_enabled
    assert not safe.universe_discovery_enabled
    assert not safe.paper_order_submission_enabled
    assert not safe.live_execution_enabled
    safe.validate()
