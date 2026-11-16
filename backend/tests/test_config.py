import json
import unittest
from datetime import date
from decimal import Decimal

from swing_trading_assistant.config import ConfigurationError, Settings
from swing_trading_assistant.model_usage import BUILTIN_MODEL_PRICES, ModelPrice


class SettingsTest(unittest.TestCase):
    def test_defaults_keep_all_external_side_effects_disabled(self) -> None:
        settings = Settings.from_env({})
        self.assertEqual(settings.openai_advisor_model, "gpt-5.6-terra")
        self.assertEqual(settings.openai_strategy_model, "gpt-6-astra")
        self.assertEqual(settings.openai_reasoning_effort, "medium")
        self.assertEqual(settings.openai_advisor_max_output_tokens, 8000)
        self.assertFalse(settings.provider_connectivity_enabled)
        self.assertFalse(settings.universe_discovery_enabled)
        self.assertFalse(settings.advisor_analysis_enabled)
        self.assertFalse(settings.strategy_trial_enabled)
        self.assertFalse(settings.strategy_activation_enabled)
        self.assertFalse(settings.notification_email_enabled)
        self.assertFalse(settings.paper_order_submission_enabled)
        self.assertFalse(settings.live_execution_enabled)

    def test_daily_advisor_and_strategy_models_are_independently_configurable(self) -> None:
        settings = Settings.from_env(
            {
                "OPENAI_ADVISOR_MODEL": "daily-summary-model",
                "OPENAI_STRATEGY_MODEL": "strategy-governance-model",
                "OPENAI_ADVISOR_MAX_OUTPUT_TOKENS": "7000",
            }
        )
        self.assertEqual(settings.openai_advisor_model, "daily-summary-model")
        self.assertEqual(settings.openai_strategy_model, "strategy-governance-model")
        self.assertEqual(settings.openai_advisor_max_output_tokens, 7000)

        with self.assertRaisesRegex(ConfigurationError, "OPENAI_ADVISOR_MODEL"):
            Settings.from_env({"OPENAI_ADVISOR_MODEL": " "})
        with self.assertRaisesRegex(ConfigurationError, "OPENAI_STRATEGY_MODEL"):
            Settings.from_env({"OPENAI_STRATEGY_MODEL": " "})

    def test_live_execution_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "must remain disabled"):
            Settings.from_env({"LIVE_EXECUTION_ENABLED": "true"})

    def test_workflow_efforts_fall_back_to_legacy_shared_setting(self) -> None:
        for settings in (
            Settings.from_env({"OPENAI_REASONING_EFFORT": "high"}),
            Settings(openai_reasoning_effort="high"),
        ):
            self.assertEqual(settings.effective_advisor_reasoning_effort, "high")
            self.assertEqual(settings.effective_strategy_reasoning_effort, "high")

    def test_workflow_efforts_are_isolated_and_explicit(self) -> None:
        settings = Settings.from_env({
            "OPENAI_REASONING_EFFORT": "high",
            "OPENAI_ADVISOR_REASONING_EFFORT": "medium",
            "OPENAI_STRATEGY_REASONING_EFFORT": "low",
        })
        self.assertEqual(settings.effective_advisor_reasoning_effort, "medium")
        self.assertEqual(settings.effective_strategy_reasoning_effort, "low")
        self.assertEqual(settings.openai_max_output_tokens, 24000)
        self.assertEqual(settings.openai_advisor_max_output_tokens, 8000)
        for name in ("OPENAI_ADVISOR_REASONING_EFFORT", "OPENAI_STRATEGY_REASONING_EFFORT"):
            for value in ("", "xhigh", "invalid"):
                with (
                    self.subTest(name=name, value=value),
                    self.assertRaisesRegex(ConfigurationError, name),
                ):
                    Settings.from_env({name: value})

    def test_strategy_input_budget_is_positive_and_bounded(self) -> None:
        self.assertEqual(Settings.from_env({}).openai_strategy_max_input_tokens, 16000)
        self.assertEqual(Settings.from_env({
            "OPENAI_STRATEGY_MAX_INPUT_TOKENS": "12000",
        }).openai_strategy_max_input_tokens, 12000)
        for value in ("0", "-1", "16001", "bad"):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ConfigurationError, "OPENAI_STRATEGY_MAX_INPUT_TOKENS"),
            ):
                Settings.from_env({"OPENAI_STRATEGY_MAX_INPUT_TOKENS": value})

    def test_strategy_trial_service_has_no_execution_authority(self) -> None:
        settings = Settings.from_env({"STRATEGY_TRIAL_ENABLED": "true"})
        self.assertTrue(settings.strategy_trial_enabled)
        self.assertFalse(settings.provider_connectivity_enabled)
        self.assertFalse(settings.paper_order_submission_enabled)

        with self.assertRaisesRegex(ConfigurationError, "without Paper or Live"):
            Settings.from_env(
                {
                    "APP_ENV": "paper",
                    "STRATEGY_TRIAL_ENABLED": "true",
                    "PROVIDER_CONNECTIVITY_ENABLED": "true",
                    "PAPER_ORDER_SUBMISSION_ENABLED": "true",
                    "MASSIVE_API_KEY": "configured",
                    "ALPACA_PAPER_API_KEY": "configured",
                    "ALPACA_PAPER_API_SECRET": "configured",
                }
            )

    def test_strategy_activation_requires_trials_and_has_no_order_authority(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "requires deterministic"):
            Settings.from_env({"STRATEGY_ACTIVATION_ENABLED": "true"})
        settings = Settings.from_env(
            {
                "STRATEGY_TRIAL_ENABLED": "true",
                "STRATEGY_ACTIVATION_ENABLED": "true",
            }
        )
        self.assertTrue(settings.strategy_activation_enabled)
        self.assertFalse(settings.paper_order_submission_enabled)
        self.assertFalse(settings.live_execution_enabled)

    def test_paper_order_submission_requires_connectivity(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "requires provider connectivity"):
            Settings.from_env(
                {
                    "APP_ENV": "paper",
                    "PAPER_ORDER_SUBMISSION_ENABLED": "true",
                }
            )

    def test_paper_order_submission_requires_paper_environment(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "APP_ENV=paper"):
            Settings.from_env(
                {
                    "PROVIDER_CONNECTIVITY_ENABLED": "true",
                    "PAPER_ORDER_SUBMISSION_ENABLED": "true",
                    "MASSIVE_API_KEY": "configured",
                    "ALPACA_PAPER_API_KEY": "configured",
                    "ALPACA_PAPER_API_SECRET": "configured",
                }
            )

    def test_paper_order_submission_can_be_explicitly_armed(self) -> None:
        settings = Settings.from_env(
            {
                "APP_ENV": "paper",
                "PROVIDER_CONNECTIVITY_ENABLED": "true",
                "PAPER_ORDER_SUBMISSION_ENABLED": "true",
                "MASSIVE_API_KEY": "configured",
                "ALPHA_VANTAGE_API_KEY": "configured",
                "ALPACA_PAPER_API_KEY": "configured",
                "ALPACA_PAPER_API_SECRET": "configured",
            }
        )
        self.assertTrue(settings.paper_order_submission_enabled)
        self.assertFalse(settings.live_execution_enabled)

    def test_non_paper_alpaca_endpoint_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "Paper endpoint"):
            Settings.from_env({"ALPACA_TRADING_BASE_URL": "https://api.alpaca.markets"})

    def test_paper_order_submission_requires_alpha_vantage_earnings_key(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "ALPHA_VANTAGE_API_KEY"):
            Settings.from_env(
                {
                    "APP_ENV": "paper",
                    "PROVIDER_CONNECTIVITY_ENABLED": "true",
                    "PAPER_ORDER_SUBMISSION_ENABLED": "true",
                    "MASSIVE_API_KEY": "configured",
                    "ALPACA_PAPER_API_KEY": "configured",
                    "ALPACA_PAPER_API_SECRET": "configured",
                }
            )

    def test_delayed_activation_feed_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "real-time equity feed"):
            Settings.from_env({"ALPACA_MARKET_DATA_FEED": "delayed_sip"})

    def test_provider_credentials_cannot_be_sent_to_unapproved_hosts(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "Massive"):
            Settings.from_env({"MASSIVE_BASE_URL": "https://example.invalid"})
        with self.assertRaisesRegex(ConfigurationError, "OpenAI"):
            Settings.from_env({"OPENAI_BASE_URL": "https://example.invalid/v1"})
        with self.assertRaisesRegex(ConfigurationError, "Alpha Vantage"):
            Settings.from_env({"ALPHA_VANTAGE_BASE_URL": "https://example.invalid"})

    def test_invalid_boolean_error_does_not_echo_value(self) -> None:
        secret_like_value = "not-a-bool-secret"
        with self.assertRaises(ConfigurationError) as raised:
            Settings.from_env({"PROVIDER_CONNECTIVITY_ENABLED": secret_like_value})
        self.assertNotIn(secret_like_value, str(raised.exception))

    def test_invalid_openai_reasoning_effort_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "OPENAI_REASONING_EFFORT"):
            Settings.from_env({"OPENAI_REASONING_EFFORT": "xhigh"})

    def test_enabled_connectivity_requires_credentials(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "credentials are missing"):
            Settings.from_env({"PROVIDER_CONNECTIVITY_ENABLED": "true"})

    def test_universe_discovery_requires_provider_connectivity(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "requires provider connectivity"):
            Settings.from_env({"UNIVERSE_DISCOVERY_ENABLED": "true"})

    def test_universe_discovery_isolated_from_execution_authority(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "without Paper or Live"):
            Settings.from_env(
                {
                    "APP_ENV": "paper",
                    "UNIVERSE_DISCOVERY_ENABLED": "true",
                    "PROVIDER_CONNECTIVITY_ENABLED": "true",
                    "PAPER_ORDER_SUBMISSION_ENABLED": "true",
                    "MASSIVE_API_KEY": "configured",
                    "ALPACA_PAPER_API_KEY": "configured",
                    "ALPACA_PAPER_API_SECRET": "configured",
                }
            )

    def test_universe_discovery_can_run_without_execution_authority(self) -> None:
        settings = Settings.from_env(
            {
                "UNIVERSE_DISCOVERY_ENABLED": "true",
                "PROVIDER_CONNECTIVITY_ENABLED": "true",
                "MASSIVE_API_KEY": "configured",
                "ALPACA_PAPER_API_KEY": "configured",
                "ALPACA_PAPER_API_SECRET": "configured",
            }
        )
        self.assertTrue(settings.universe_discovery_enabled)
        self.assertFalse(settings.paper_order_submission_enabled)
        self.assertFalse(settings.live_execution_enabled)

    def test_advisor_requires_openai_but_not_broker_connectivity(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "requires OpenAI"):
            Settings.from_env({"ADVISOR_ANALYSIS_ENABLED": "true"})
        settings = Settings.from_env(
            {
                "ADVISOR_ANALYSIS_ENABLED": "true",
                "OPENAI_RESEARCH_ENABLED": "true",
                "OPENAI_API_KEY": "configured",
            }
        )
        self.assertTrue(settings.advisor_analysis_enabled)
        self.assertFalse(settings.provider_connectivity_enabled)
        self.assertFalse(settings.paper_order_submission_enabled)

    def test_safe_summary_never_returns_secret_values(self) -> None:
        settings = Settings.from_env(
            {
                "MASSIVE_API_KEY": "super-secret",
                "ALPHA_VANTAGE_API_KEY": "alpha-secret",
                "SMTP_PASSWORD": "mail-secret",
            }
        )
        self.assertEqual(settings.safe_summary()["massive_api_key"], "configured")
        self.assertNotIn("super-secret", str(settings.safe_summary()))
        self.assertNotIn("mail-secret", str(settings.safe_summary()))
        self.assertNotIn("alpha-secret", str(settings.safe_summary()))

    def test_email_notifications_require_tls_and_complete_configuration(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "configuration is missing"):
            Settings.from_env({"NOTIFICATION_EMAIL_ENABLED": "true"})
        with self.assertRaisesRegex(ConfigurationError, "SMTP_HOST"):
            Settings.from_env(
                {
                    "NOTIFICATION_EMAIL_ENABLED": "true",
                    "SMTP_HOST": "example.invalid",
                    "SMTP_USERNAME": "owner@example.com",
                    "SMTP_PASSWORD": "secret",
                    "NOTIFICATION_EMAIL_FROM": "owner@example.com",
                    "NOTIFICATION_EMAIL_TO": "owner@example.com",
                    "NOTIFICATION_EMAIL_NOT_BEFORE": "2042-01-01T00:00:00Z",
                }
            )
        with self.assertRaisesRegex(ConfigurationError, "port 465"):
            Settings.from_env(
                {
                    "NOTIFICATION_EMAIL_ENABLED": "true",
                    "SMTP_PORT": "587",
                    "SMTP_USERNAME": "owner@example.com",
                    "SMTP_PASSWORD": "secret",
                    "NOTIFICATION_EMAIL_FROM": "owner@example.com",
                    "NOTIFICATION_EMAIL_TO": "owner@example.com",
                    "NOTIFICATION_EMAIL_NOT_BEFORE": "2042-01-01T00:00:00Z",
                }
            )

    def test_notifier_can_be_enabled_without_broker_or_openai_credentials(self) -> None:
        settings = Settings.from_env(
            {
                "NOTIFICATION_EMAIL_ENABLED": "true",
                "SMTP_USERNAME": "owner@example.com",
                "SMTP_PASSWORD": "secret",
                "NOTIFICATION_EMAIL_FROM": "owner@example.com",
                "NOTIFICATION_EMAIL_TO": "owner@example.com",
                "NOTIFICATION_EMAIL_NOT_BEFORE": "2042-01-01T00:00:00Z",
            }
        )
        self.assertTrue(settings.notification_email_enabled)
        self.assertFalse(settings.provider_connectivity_enabled)
        self.assertFalse(settings.openai_research_enabled)


class RunningCostConfigTest(unittest.TestCase):
    """W-01f: dated running-cost and price-table config; absent means UNKNOWN."""

    PRICE = {"model-a": {"input_usd_per_million": "1.5", "output_usd_per_million": 12,
                         "as_of": "2026-10-01"}}

    def test_absent_cost_config_is_none_not_zero(self) -> None:
        for env in ({}, {"RUNNING_COST_USD_MONTHLY": "", "RUNNING_COST_AS_OF": "",
                         "MODEL_PRICE_TABLE_JSON": ""}):
            settings = Settings.from_env(env)
            self.assertIsNone(settings.running_cost_usd_monthly)
            self.assertIsNone(settings.running_cost_as_of)
            self.assertIsNone(settings.model_price_table)
            summary = settings.safe_summary()
            self.assertIsNone(summary["running_cost_usd_monthly"])
            json.dumps(summary)  # still serializable for `make config`

    def test_present_cost_config_is_parsed_exactly(self) -> None:
        settings = Settings.from_env({
            "RUNNING_COST_USD_MONTHLY": " 42.10 ",
            "RUNNING_COST_AS_OF": "2026-10-05",
            "MODEL_PRICE_TABLE_JSON": json.dumps(self.PRICE),
        })
        self.assertEqual(settings.running_cost_usd_monthly, Decimal("42.10"))
        self.assertEqual(settings.running_cost_as_of, date(2026, 10, 5))
        self.assertEqual(settings.model_price_table, {
            **BUILTIN_MODEL_PRICES,
            "model-a": ModelPrice(Decimal("1.5"), Decimal("12"), date(2026, 10, 1))})
        summary = settings.safe_summary()
        self.assertEqual(summary["running_cost_usd_monthly"], "42.10")
        self.assertEqual(summary["running_cost_as_of"], "2026-10-05")
        json.dumps(summary)

    def test_built_in_critique_prices_fill_gaps_and_never_override(self) -> None:
        table = Settings.from_env({"MODEL_PRICE_TABLE_JSON": json.dumps(self.PRICE)}
                                  ).model_price_table
        assert table is not None
        self.assertEqual(table["claude-fable-5-1"].input_usd_per_million, Decimal("10.00"))
        self.assertEqual(table["claude-fable-5-1"].output_usd_per_million, Decimal("50.00"))
        self.assertEqual(table["claude-fable-5-2"].input_usd_per_million, Decimal("8.00"))
        self.assertEqual(table["claude-fable-5-2"].output_usd_per_million, Decimal("40.00"))
        own = {"claude-fable-5-2": {"input_usd_per_million": "7", "output_usd_per_million": "35",
                                    "as_of": "2026-12-01"}}
        table = Settings.from_env({"MODEL_PRICE_TABLE_JSON": json.dumps(own)}).model_price_table
        assert table is not None
        self.assertEqual(table["claude-fable-5-2"].input_usd_per_million, Decimal("7"))

    def test_json_floats_are_read_as_exact_decimals(self) -> None:
        raw = ('{"m": {"input_usd_per_million": 0.1, "output_usd_per_million": 0.3,'
               ' "as_of": "2026-10-01"}}')
        table = Settings.from_env({"MODEL_PRICE_TABLE_JSON": raw}).model_price_table
        assert table is not None
        self.assertEqual(table["m"].input_usd_per_million, Decimal("0.1"))

    def test_running_cost_must_be_dated_and_valid(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "must be set together"):
            Settings.from_env({"RUNNING_COST_USD_MONTHLY": "40"})
        with self.assertRaisesRegex(ConfigurationError, "must be set together"):
            Settings.from_env({"RUNNING_COST_AS_OF": "2026-10-05"})
        for amount in ("forty", "-1", "NaN", "Infinity"):
            with self.assertRaisesRegex(ConfigurationError, "RUNNING_COST_USD_MONTHLY"):
                Settings.from_env({"RUNNING_COST_USD_MONTHLY": amount,
                                   "RUNNING_COST_AS_OF": "2026-10-05"})
        with self.assertRaisesRegex(ConfigurationError, "RUNNING_COST_AS_OF must be an ISO date"):
            Settings.from_env({"RUNNING_COST_USD_MONTHLY": "40",
                               "RUNNING_COST_AS_OF": "10/05/2026"})

    def test_malformed_price_table_is_rejected_with_a_clear_error(self) -> None:
        entry = self.PRICE["model-a"]
        cases = {
            "{not json": "not valid JSON",
            "[]": "non-empty JSON object",
            "{}": "non-empty JSON object",
            json.dumps({"": entry}): "empty model name",
            json.dumps({"m": "1.5"}): "must have exactly",
            json.dumps({"m": {k: v for k, v in entry.items() if k != "as_of"}}): "exactly",
            json.dumps({"m": {**entry, "currency": "USD"}}): "must have exactly",
            json.dumps({"m": {**entry, "as_of": "Oct 1"}}): "as_of must be an ISO date",
            json.dumps({"m": {**entry, "as_of": 20261001}}): "as_of must be an ISO date",
            json.dumps({"m": {**entry, "input_usd_per_million": "cheap"}}):
                "input_usd_per_million must be a decimal",
            json.dumps({"m": {**entry, "output_usd_per_million": True}}):
                "output_usd_per_million must be a decimal",
            json.dumps({"m": {**entry, "output_usd_per_million": None}}):
                "output_usd_per_million must be a decimal",
            json.dumps({"m": {**entry, "input_usd_per_million": -1}}): "non-negative",
        }
        for raw, message in cases.items():
            with self.subTest(raw=raw), self.assertRaisesRegex(ConfigurationError, message):
                Settings.from_env({"MODEL_PRICE_TABLE_JSON": raw})
            with self.subTest(raw=raw), self.assertRaisesRegex(
                    ConfigurationError, "MODEL_PRICE_TABLE_JSON"):
                Settings.from_env({"MODEL_PRICE_TABLE_JSON": raw})
