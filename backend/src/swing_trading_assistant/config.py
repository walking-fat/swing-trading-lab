"""Server-side configuration with explicit execution safety gates."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from swing_trading_assistant.model_usage import (
    ModelPrice,
    ModelPriceTableError,
    parse_model_price_table,
)
from swing_trading_assistant.notification_policy import (
    NotificationPolicy,
    NotificationPolicyError,
    parse_overrides,
)


class ConfigurationError(ValueError):
    """Raised when configuration could permit an unsafe or invalid runtime."""


# W-05c / docs/24 P12. Production is declared, never inferred: the host sets
# SWING_ENVIRONMENT=production in its .env (no compose file or local checkout
# does), and the database URL must be the one every production role uses, the
# Compose ``postgres`` service. The integration database (host
# ``integration-postgres``), a localhost tunnel or a restore container never match.
PRODUCTION_ENVIRONMENT = "production"
PRODUCTION_DATABASE_DRIVER = "postgresql+psycopg"
PRODUCTION_DATABASE_HOST = "postgres"
PRODUCTION_DATABASE_PORT = 5432
PRODUCTION_DATABASE_NAME = "swing"


def is_production_database_url(url: str) -> bool:
    """True only for the production roles' URL: ``postgresql+psycopg://…@postgres:5432/swing``."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == PRODUCTION_DATABASE_DRIVER
        and parts.hostname == PRODUCTION_DATABASE_HOST
        and port in (None, PRODUCTION_DATABASE_PORT)
        and parts.path == f"/{PRODUCTION_DATABASE_NAME}"
        and not parts.query
        and not parts.fragment
    )


def _as_bool(value: str | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ConfigurationError("Invalid boolean value; expected true or false.")


def _as_positive_int(value: str | None, *, default: int, name: str) -> int:
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError as error:
        raise ConfigurationError(f"{name} must be an integer.") from error
    if parsed <= 0:
        raise ConfigurationError(f"{name} must be positive.")
    return parsed


def _as_cost_usd(value: str | None) -> Decimal | None:
    if value is None or not value.strip():
        return None
    try:
        parsed = Decimal(value.strip())
    except InvalidOperation as error:
        raise ConfigurationError(
            "RUNNING_COST_USD_MONTHLY must be a decimal USD amount, e.g. 42.50."
        ) from error
    if not parsed.is_finite() or parsed < 0:
        raise ConfigurationError("RUNNING_COST_USD_MONTHLY must be finite and non-negative.")
    return parsed


def _as_iso_date(value: str | None, *, name: str) -> date | None:
    if value is None or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError as error:
        raise ConfigurationError(f"{name} must be an ISO date (YYYY-MM-DD).") from error


@dataclass(frozen=True, slots=True)
class Settings:
    worker_poll_seconds: float = 30.0
    app_env: str = "development"
    log_level: str = "INFO"
    database_url: str = "postgresql+psycopg://swing:swing@localhost:5432/swing"
    massive_api_key: str | None = None
    massive_base_url: str = "https://api.massive.com"
    alpha_vantage_api_key: str | None = None
    alpha_vantage_base_url: str = "https://www.alphavantage.co"
    alpaca_paper_api_key: str | None = None
    alpaca_paper_api_secret: str | None = None
    alpaca_trading_base_url: str = "https://paper-api.alpaca.markets"
    alpaca_market_data_base_url: str = "https://data.alpaca.markets"
    alpaca_market_data_feed: str = "iex"
    openai_api_key: str | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    # Daily evidence prose and strategy-changing hypotheses deliberately use
    # separate identities so cost tuning can never silently weaken governance.
    openai_advisor_model: str = "gpt-5.6-terra"
    openai_strategy_model: str = "gpt-6-astra"
    openai_reasoning_effort: str = "medium"
    openai_advisor_reasoning_effort: str | None = None
    openai_strategy_reasoning_effort: str | None = None
    openai_strategy_max_input_tokens: int = 16000
    openai_max_output_tokens: int = 24000
    openai_advisor_max_output_tokens: int = 8000
    advisor_analysis_enabled: bool = False
    strategy_hypothesis_enabled: bool = False
    strategy_trial_enabled: bool = False
    strategy_activation_enabled: bool = False
    advisor_poll_seconds: int = 300
    strategy_trial_poll_seconds: int = 900
    notification_email_enabled: bool = False
    notification_poll_seconds: int = 300
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_username: str | None = None
    smtp_password: str | None = None
    notification_email_from: str | None = None
    notification_email_to: str | None = None
    notification_email_not_before: str | None = None
    # NOTIFICATION_POLICY_<KEY>=IMMEDIATE|DIGEST|OFF overrides (docs/18 decision 3).
    notification_policy_overrides: tuple[tuple[str, str], ...] = ()
    # Host health incidents, mirrored read-only into the notifier for the digest.
    notification_health_incident_log: str = (
        "/var/lib/swing-trading-assistant/digest-share/health-incidents.jsonl"
    )
    universe_discovery_enabled: bool = False
    cancellation_study_enabled: bool = False
    event_context_enabled: bool = False
    # W-17 signal-loss telemetry: planner post-cut rollup and the worker's durable
    # cycle-level quote-skip record. Measures only; default on.
    signal_loss_rollup_enabled: bool = True
    provider_connectivity_enabled: bool = False
    openai_research_enabled: bool = False
    paper_order_submission_enabled: bool = False
    action_specific_exit_evidence_enabled: bool = False
    live_execution_enabled: bool = False
    # Running costs (W-01f, ledger M-07/N-05). Host-only values, never in git.
    # Unset means UNKNOWN in the scorecard data, never 0.
    running_cost_usd_monthly: Decimal | None = None  # fixed hosting + data, USD/month
    running_cost_as_of: date | None = None  # date the fixed figure was set
    model_price_table_json: str | None = None  # see model_usage.parse_model_price_table
    # W-01a: which stored dividend source the scorecard's total-return levels use
    # (massive | yahoo). Unset means total-return benchmarks are UNKNOWN (flagged),
    # never a silent price-only fallback.
    benchmark_dividend_source: str | None = None
    # W-05c: SWING_ENVIRONMENT=production is set only in the host's .env; tools
    # that write production evidence (record_exchange_closure) require it.
    swing_environment: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        source = os.environ if env is None else env
        try:
            policy_overrides = parse_overrides(source)
        except NotificationPolicyError as error:
            raise ConfigurationError(str(error)) from error
        settings = cls(
            app_env=source.get("APP_ENV", "development"),
            log_level=source.get("LOG_LEVEL", "INFO"),
            database_url=source.get(
                "DATABASE_URL",
                "postgresql+psycopg://swing:swing@localhost:5432/swing",
            ),
            massive_api_key=source.get("MASSIVE_API_KEY") or None,
            massive_base_url=source.get("MASSIVE_BASE_URL", "https://api.massive.com"),
            alpha_vantage_api_key=source.get("ALPHA_VANTAGE_API_KEY") or None,
            alpha_vantage_base_url=source.get(
                "ALPHA_VANTAGE_BASE_URL", "https://www.alphavantage.co"
            ),
            alpaca_paper_api_key=source.get("ALPACA_PAPER_API_KEY") or None,
            alpaca_paper_api_secret=source.get("ALPACA_PAPER_API_SECRET") or None,
            alpaca_trading_base_url=source.get(
                "ALPACA_TRADING_BASE_URL", "https://paper-api.alpaca.markets"
            ),
            alpaca_market_data_base_url=source.get(
                "ALPACA_MARKET_DATA_BASE_URL", "https://data.alpaca.markets"
            ),
            alpaca_market_data_feed=source.get("ALPACA_MARKET_DATA_FEED", "iex").lower(),
            openai_api_key=source.get("OPENAI_API_KEY") or None,
            openai_base_url=source.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            openai_advisor_model=source.get(
                "OPENAI_ADVISOR_MODEL", "gpt-5.6-terra"
            ),
            openai_strategy_model=source.get(
                "OPENAI_STRATEGY_MODEL", "gpt-6-astra"
            ),
            openai_reasoning_effort=source.get("OPENAI_REASONING_EFFORT", "medium"),
            openai_advisor_reasoning_effort=source.get("OPENAI_ADVISOR_REASONING_EFFORT"),
            openai_strategy_reasoning_effort=source.get("OPENAI_STRATEGY_REASONING_EFFORT"),
            openai_strategy_max_input_tokens=_as_positive_int(
                source.get("OPENAI_STRATEGY_MAX_INPUT_TOKENS"),
                default=16000,
                name="OPENAI_STRATEGY_MAX_INPUT_TOKENS",
            ),
            openai_max_output_tokens=_as_positive_int(
                source.get("OPENAI_MAX_OUTPUT_TOKENS"),
                default=24000,
                name="OPENAI_MAX_OUTPUT_TOKENS",
            ),
            openai_advisor_max_output_tokens=_as_positive_int(
                source.get("OPENAI_ADVISOR_MAX_OUTPUT_TOKENS"),
                default=8000,
                name="OPENAI_ADVISOR_MAX_OUTPUT_TOKENS",
            ),
            advisor_analysis_enabled=_as_bool(source.get("ADVISOR_ANALYSIS_ENABLED")),
            strategy_hypothesis_enabled=_as_bool(source.get("STRATEGY_HYPOTHESIS_ENABLED")),
            strategy_trial_enabled=_as_bool(source.get("STRATEGY_TRIAL_ENABLED")),
            strategy_activation_enabled=_as_bool(
                source.get("STRATEGY_ACTIVATION_ENABLED")
            ),
            advisor_poll_seconds=_as_positive_int(
                source.get("ADVISOR_POLL_SECONDS"),
                default=300,
                name="ADVISOR_POLL_SECONDS",
            ),
            strategy_trial_poll_seconds=_as_positive_int(
                source.get("STRATEGY_TRIAL_POLL_SECONDS"),
                default=900,
                name="STRATEGY_TRIAL_POLL_SECONDS",
            ),
            notification_email_enabled=_as_bool(source.get("NOTIFICATION_EMAIL_ENABLED")),
            notification_poll_seconds=_as_positive_int(
                source.get("NOTIFICATION_POLL_SECONDS"),
                default=300,
                name="NOTIFICATION_POLL_SECONDS",
            ),
            smtp_host=source.get("SMTP_HOST", "smtp.gmail.com").lower(),
            smtp_port=_as_positive_int(source.get("SMTP_PORT"), default=465, name="SMTP_PORT"),
            smtp_username=source.get("SMTP_USERNAME") or None,
            smtp_password=source.get("SMTP_PASSWORD") or None,
            notification_email_from=source.get("NOTIFICATION_EMAIL_FROM") or None,
            notification_email_to=source.get("NOTIFICATION_EMAIL_TO") or None,
            notification_email_not_before=(source.get("NOTIFICATION_EMAIL_NOT_BEFORE") or None),
            notification_policy_overrides=policy_overrides,
            notification_health_incident_log=source.get(
                "NOTIFICATION_HEALTH_INCIDENT_LOG",
                "/var/lib/swing-trading-assistant/digest-share/health-incidents.jsonl",
            ),
            universe_discovery_enabled=_as_bool(source.get("UNIVERSE_DISCOVERY_ENABLED")),
            cancellation_study_enabled=_as_bool(source.get("CANCELLATION_STUDY_ENABLED")),
            event_context_enabled=_as_bool(source.get("EVENT_CONTEXT_ENABLED")),
            signal_loss_rollup_enabled=_as_bool(
                source.get("SIGNAL_LOSS_ROLLUP_ENABLED"), default=True
            ),
            provider_connectivity_enabled=_as_bool(source.get("PROVIDER_CONNECTIVITY_ENABLED")),
            openai_research_enabled=_as_bool(source.get("OPENAI_RESEARCH_ENABLED")),
            paper_order_submission_enabled=_as_bool(source.get("PAPER_ORDER_SUBMISSION_ENABLED")),
            action_specific_exit_evidence_enabled=_as_bool(
                source.get("ACTION_SPECIFIC_EXIT_EVIDENCE_ENABLED")
            ),
            live_execution_enabled=_as_bool(source.get("LIVE_EXECUTION_ENABLED")),
            running_cost_usd_monthly=_as_cost_usd(source.get("RUNNING_COST_USD_MONTHLY")),
            running_cost_as_of=_as_iso_date(
                source.get("RUNNING_COST_AS_OF"), name="RUNNING_COST_AS_OF"
            ),
            model_price_table_json=source.get("MODEL_PRICE_TABLE_JSON") or None,
            benchmark_dividend_source=(
                source.get("BENCHMARK_DIVIDEND_SOURCE") or ""
            ).strip().lower() or None,
            swing_environment=(source.get("SWING_ENVIRONMENT") or "").strip().lower() or None,
        )
        settings.validate()
        return settings

    @property
    def notification_policy(self) -> NotificationPolicy:
        return NotificationPolicy.from_overrides(self.notification_policy_overrides)

    @property
    def model_price_table(self) -> dict[str, ModelPrice] | None:
        """Parsed MODEL_PRICE_TABLE_JSON; None when unset (token cost UNKNOWN)."""
        try:
            return parse_model_price_table(self.model_price_table_json)
        except ModelPriceTableError as error:
            raise ConfigurationError(str(error)) from error

    @property
    def is_production(self) -> bool:
        """Declared production host and the production roles' database URL (W-05c)."""
        return (
            self.swing_environment == PRODUCTION_ENVIRONMENT
            and is_production_database_url(self.database_url)
        )

    @property
    def effective_advisor_reasoning_effort(self) -> str:
        return self.openai_advisor_reasoning_effort or self.openai_reasoning_effort

    @property
    def effective_strategy_reasoning_effort(self) -> str:
        return self.openai_strategy_reasoning_effort or self.openai_reasoning_effort

    def validate(self) -> None:
        try:
            self.notification_policy.validate()
        except NotificationPolicyError as error:
            raise ConfigurationError(str(error)) from error
        if (self.running_cost_usd_monthly is None) != (self.running_cost_as_of is None):
            raise ConfigurationError(
                "RUNNING_COST_USD_MONTHLY and RUNNING_COST_AS_OF must be set together."
            )
        try:  # a malformed price table fails at startup, not at the monthly scorecard
            parse_model_price_table(self.model_price_table_json)
        except ModelPriceTableError as error:
            raise ConfigurationError(str(error)) from error
        if self.benchmark_dividend_source not in (None, "massive", "yahoo"):
            raise ConfigurationError("BENCHMARK_DIVIDEND_SOURCE must be massive or yahoo.")
        for name, model_value in (
            ("OPENAI_ADVISOR_MODEL", self.openai_advisor_model),
            ("OPENAI_STRATEGY_MODEL", self.openai_strategy_model),
        ):
            if not model_value.strip():
                raise ConfigurationError(f"{name} must not be empty.")
        if self.openai_reasoning_effort not in {"low", "medium", "high"}:
            raise ConfigurationError("OPENAI_REASONING_EFFORT must be one of: low, medium, high.")
        for name, effort in (
            ("OPENAI_ADVISOR_REASONING_EFFORT", self.openai_advisor_reasoning_effort),
            ("OPENAI_STRATEGY_REASONING_EFFORT", self.openai_strategy_reasoning_effort),
        ):
            if effort is not None and effort not in {"low", "medium", "high"}:
                raise ConfigurationError(f"{name} must be one of: low, medium, high.")
        if not 0 < self.openai_strategy_max_input_tokens <= 16000:
            raise ConfigurationError("OPENAI_STRATEGY_MAX_INPUT_TOKENS must be 1 through 16000.")
        if self.openai_base_url.rstrip("/") != "https://api.openai.com/v1":
            raise ConfigurationError("V1 OpenAI requests must use the official API endpoint.")
        if self.openai_research_enabled and not self.openai_api_key:
            raise ConfigurationError("OpenAI calls are enabled but OPENAI_API_KEY is missing.")
        if self.advisor_analysis_enabled and not self.openai_research_enabled:
            raise ConfigurationError("Advisor analysis requires OpenAI call gate enablement.")
        if self.strategy_hypothesis_enabled and not self.advisor_analysis_enabled:
            raise ConfigurationError("Strategy hypothesis generation requires advisor analysis.")
        if self.strategy_trial_enabled and (
            self.paper_order_submission_enabled or self.live_execution_enabled
        ):
            raise ConfigurationError(
                "Strategy trials must run without Paper or Live execution authority."
            )
        if self.strategy_activation_enabled and not self.strategy_trial_enabled:
            raise ConfigurationError(
                "Paper strategy activation requires deterministic strategy trials."
            )
        if self.strategy_activation_enabled and (
            self.paper_order_submission_enabled or self.live_execution_enabled
        ):
            raise ConfigurationError(
                "Paper strategy activation must run without order submission authority."
            )
        if self.notification_email_enabled:
            if self.smtp_host not in {
                "smtp.gmail.com",
                "email-smtp.us-west-2.amazonaws.com",
            }:
                raise ConfigurationError("SMTP_HOST is not approved for V1 notifications.")
            if self.smtp_port != 465:
                raise ConfigurationError(
                    "V1 email notifications require SMTP over TLS on port 465."
                )
            missing_email = [
                name
                for name, value in (
                    ("SMTP_USERNAME", self.smtp_username),
                    ("SMTP_PASSWORD", self.smtp_password),
                    ("NOTIFICATION_EMAIL_FROM", self.notification_email_from),
                    ("NOTIFICATION_EMAIL_TO", self.notification_email_to),
                    (
                        "NOTIFICATION_EMAIL_NOT_BEFORE",
                        self.notification_email_not_before,
                    ),
                )
                if not value
            ]
            if missing_email:
                raise ConfigurationError(
                    "Email notifications are enabled but configuration is missing: "
                    + ", ".join(missing_email)
                )
            for value in (self.notification_email_from, self.notification_email_to):
                assert value is not None
                if "@" not in value or any(character in value for character in "\r\n"):
                    raise ConfigurationError("Notification email address is invalid.")
            assert self.notification_email_not_before is not None
            try:
                not_before = datetime.fromisoformat(
                    self.notification_email_not_before.replace("Z", "+00:00")
                )
            except ValueError as error:
                raise ConfigurationError(
                    "NOTIFICATION_EMAIL_NOT_BEFORE must be an ISO-8601 timestamp."
                ) from error
            if not_before.tzinfo is None:
                raise ConfigurationError("NOTIFICATION_EMAIL_NOT_BEFORE must include a timezone.")
        if self.live_execution_enabled:
            raise ConfigurationError("Live execution is not implemented and must remain disabled.")
        if self.universe_discovery_enabled:
            if not self.provider_connectivity_enabled:
                raise ConfigurationError(
                    "Universe discovery requires provider connectivity to be enabled."
                )
            if self.paper_order_submission_enabled or self.live_execution_enabled:
                raise ConfigurationError(
                    "Universe discovery must run without Paper or Live execution authority."
                )
        if self.paper_order_submission_enabled:
            if not self.provider_connectivity_enabled:
                raise ConfigurationError(
                    "Paper order submission requires provider connectivity to be enabled."
                )
            if self.app_env != "paper":
                raise ConfigurationError(
                    "Paper order submission is permitted only when APP_ENV=paper."
                )

        if self.alpaca_trading_base_url.rstrip("/") != "https://paper-api.alpaca.markets":
            raise ConfigurationError("V1 Alpaca trading endpoint must be the Paper endpoint.")
        if self.alpaca_market_data_base_url.rstrip("/") != "https://data.alpaca.markets":
            raise ConfigurationError("V1 Alpaca market-data endpoint must be official.")
        if self.alpaca_market_data_feed not in {"iex", "sip"}:
            raise ConfigurationError(
                "ALPACA_MARKET_DATA_FEED must be a real-time equity feed: iex or sip."
            )
        if self.massive_base_url.rstrip("/") != "https://api.massive.com":
            raise ConfigurationError("V1 Massive requests must use the official API endpoint.")
        if self.alpha_vantage_base_url.rstrip("/") != "https://www.alphavantage.co":
            raise ConfigurationError("Alpha Vantage requests must use the official API endpoint.")

        if self.provider_connectivity_enabled:
            missing = [
                name
                for name, value in (
                    ("MASSIVE_API_KEY", self.massive_api_key),
                    ("ALPACA_PAPER_API_KEY", self.alpaca_paper_api_key),
                    ("ALPACA_PAPER_API_SECRET", self.alpaca_paper_api_secret),
                )
                if not value
            ]
            if missing:
                raise ConfigurationError(
                    "Provider connectivity is enabled but credentials are missing: "
                    + ", ".join(missing)
                )
        if self.paper_order_submission_enabled and not self.alpha_vantage_api_key:
            raise ConfigurationError(
                "Paper order submission requires ALPHA_VANTAGE_API_KEY for the earnings gate."
            )

    def safe_summary(self) -> dict[str, object]:
        values = asdict(self)
        for key in (
            "massive_api_key",
            "alpha_vantage_api_key",
            "alpaca_paper_api_key",
            "alpaca_paper_api_secret",
            "openai_api_key",
            "smtp_password",
        ):
            values[key] = "configured" if values[key] else "missing"
        values["database_url"] = "configured"
        values["smtp_username"] = "configured" if self.smtp_username else "missing"
        values["notification_email_from"] = (
            "configured" if self.notification_email_from else "missing"
        )
        values["notification_email_to"] = "configured" if self.notification_email_to else "missing"
        values["running_cost_usd_monthly"] = (
            None if self.running_cost_usd_monthly is None else str(self.running_cost_usd_monthly)
        )
        values["running_cost_as_of"] = (
            None if self.running_cost_as_of is None else self.running_cost_as_of.isoformat()
        )
        return values


def main() -> None:
    print(json.dumps(Settings.from_env().safe_summary(), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
