import unittest

from swing_trading_assistant.config import ConfigurationError, Settings


class SettingsTest(unittest.TestCase):
    def test_defaults_keep_all_external_side_effects_disabled(self) -> None:
        settings = Settings.from_env({})
        self.assertEqual(settings.openai_model, "gpt-5.6-sol")
        self.assertEqual(settings.openai_reasoning_effort, "medium")
        self.assertFalse(settings.provider_connectivity_enabled)
        self.assertFalse(settings.paper_order_submission_enabled)
        self.assertFalse(settings.live_execution_enabled)

    def test_live_execution_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "must remain disabled"):
            Settings.from_env({"LIVE_EXECUTION_ENABLED": "true"})

    def test_non_paper_alpaca_endpoint_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "Paper endpoint"):
            Settings.from_env({"ALPACA_TRADING_BASE_URL": "https://api.alpaca.markets"})

    def test_invalid_openai_reasoning_effort_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "OPENAI_REASONING_EFFORT"):
            Settings.from_env({"OPENAI_REASONING_EFFORT": "xhigh"})

    def test_enabled_connectivity_requires_credentials(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "credentials are missing"):
            Settings.from_env({"PROVIDER_CONNECTIVITY_ENABLED": "true"})

    def test_safe_summary_never_returns_secret_values(self) -> None:
        settings = Settings.from_env({"MASSIVE_API_KEY": "super-secret"})
        self.assertEqual(settings.safe_summary()["massive_api_key"], "configured")
        self.assertNotIn("super-secret", str(settings.safe_summary()))
