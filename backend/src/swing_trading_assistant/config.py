"""Server-side configuration with explicit execution safety gates."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal
from urllib.parse import urlsplit

from swing_trading_assistant.model_usage import (
    ModelPrice,
    ModelPriceTableError,
    parse_model_price_table,
    with_builtin_prices,
)
from swing_trading_assistant.notification_policy import (
    NotificationPolicy,
    NotificationPolicyError,
    parse_overrides,
)
from swing_trading_assistant.token_budget import MAX_INPUT_LIMIT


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


LLM_PROVIDERS = ("openai", "anthropic")
OPENAI_EFFORTS = frozenset({"low", "medium", "high"})
ANTHROPIC_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
# Provider defaults (W-16): (advisor model, advisor effort, critique effort). The
# critique model defaults to CRITIQUE_MODEL_DEFAULTS, else the advisor model. For
# LLM_PROVIDER=openai the legacy OPENAI_ADVISOR_* settings supply the advisor
# values (aliases).
LLM_PROVIDER_DEFAULTS: dict[str, tuple[str, str, str]] = {
    "openai": ("gpt-5.6-terra", "medium", "medium"),
    "anthropic": ("claude-opus-5-5", "medium", "high"),
}
# Critique model (weekly critique and, on Anthropic, the Friday daily report):
# claude-fable-5-2 (owner, 2026-11-16). OpenAI keeps the advisor model.
CRITIQUE_MODEL_DEFAULTS: dict[str, str] = {"anthropic": "claude-fable-5-2"}
# Per-provider input caps (advisor, critique), in that provider's own token
# count. OpenAI keeps the pre-W-16 16k/10k; Anthropic's tokenizer and structured
# output overhead count the same facts higher, so its advisor cap is doubled.
# The Anthropic weekly critique cap is 64k (owner, 2026-11-16).
# W-35: the daily-advisor input cap used when ADVISOR_MAX_INPUT_TOKENS is unset,
# named so the cap in force does not depend on host env being unset. Anthropic is
# the effective production value; ADVISOR_MAX_INPUT_TOKENS still overrides.
# W-44 (owner, 2026-12-12): 32k to 80k. Busy days (9+ accepted plans) exceeded
# 32k and fell back to the deterministic report; 40 accepted plans (the 40-v5
# maximum) measure about 76k. The weekly critique stays at its 64k ceiling.
ADVISOR_DEFAULT_MAX_INPUT_TOKENS = 80_000
OPENAI_ADVISOR_DEFAULT_MAX_INPUT_TOKENS = 16_000
LLM_INPUT_CAP_DEFAULTS: dict[str, tuple[int, int]] = {
    "openai": (OPENAI_ADVISOR_DEFAULT_MAX_INPUT_TOKENS, 10_000),
    "anthropic": (ADVISOR_DEFAULT_MAX_INPUT_TOKENS, 64_000),
}
# Hard ceiling per path for *_MAX_INPUT_TOKENS (never above token_budget.MAX_INPUT_LIMIT).
ROUTE_INPUT_CEILINGS: dict[str, int] = {"advisor": 80_000, "critique": 64_000}
if max(ROUTE_INPUT_CEILINGS.values()) > MAX_INPUT_LIMIT:  # pragma: no cover
    raise RuntimeError("ROUTE_INPUT_CEILINGS exceeds token_budget.MAX_INPUT_LIMIT")
# Weekly critique output cap (CRITIQUE_MAX_OUTPUT_TOKENS): default and hard
# ceiling 16k on Anthropic (owner, 2026-11-16; adaptive thinking counts against
# it). OpenAI keeps the advisor output cap it always shared.
CRITIQUE_MAX_OUTPUT_TOKENS_DEFAULT = 16_000
CRITIQUE_MAX_OUTPUT_TOKENS_LIMIT = 16_000


def _optional_text(value: str | None, *, lower: bool = False) -> str | None:
    if value is None or not value.strip():
        return None
    return value.strip().lower() if lower else value.strip()


_LLM_PATHS: tuple[Literal["advisor", "critique"], ...] = ("advisor", "critique")


@dataclass(frozen=True, slots=True)
class LLMRoute:
    """Which provider, model and effort serve one LLM path (advisor/critique)."""

    provider: str
    model: str
    effort: str
    # Preflight input-token cap for this path; None means the pre-W-16 OpenAI
    # caps (16k daily, 10k weekly).
    max_input_tokens: int | None = None


def _route_problem(
    route: LLMRoute | None, path: Literal["advisor", "critique"], *, label: str
) -> str | None:
    """The first invalid value on one route, as a message naming the setting."""
    if route is None:
        return None
    name = f"{label}{path.upper()}"
    if not route.model:
        return f"{name}_MODEL must not be empty."
    if (route.provider == "anthropic") != route.model.startswith("claude-"):
        return f"{name}_MODEL {route.model!r} does not belong to provider {route.provider}."
    cap = route.max_input_tokens
    ceiling = ROUTE_INPUT_CEILINGS[path]
    if cap is not None and not 0 < cap <= ceiling:
        return f"{path.upper()}_MAX_INPUT_TOKENS must be 1 through {ceiling}."
    allowed = ANTHROPIC_EFFORTS if route.provider == "anthropic" else OPENAI_EFFORTS
    if route.effort not in allowed:
        return f"{name}_EFFORT must be one of: {', '.join(sorted(allowed))}."
    return None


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
    # OPENAI_ADVISOR_MAX_OUTPUT_TOKENS: alias for ADVISOR_MAX_OUTPUT_TOKENS on
    # LLM_PROVIDER=openai only (W-16), like the other OPENAI_ADVISOR_* aliases.
    openai_advisor_max_output_tokens: int = 8000
    # W-16 provider abstraction for the advisor and weekly-critique paths.
    # Unset models/efforts mean the provider default (LLM_PROVIDER_DEFAULTS).
    llm_provider: str = "openai"
    llm_canary_provider: str | None = None
    anthropic_api_key: str | None = None
    advisor_model: str | None = None
    critique_model: str | None = None
    advisor_effort: str | None = None
    critique_effort: str | None = None
    llm_canary_advisor_model: str | None = None
    llm_canary_critique_model: str | None = None
    llm_canary_advisor_effort: str | None = None
    llm_canary_critique_effort: str | None = None
    # Per-call Anthropic timeout (s); the SDK makes no retries (W-16 review).
    llm_request_timeout_seconds: int = 180
    advisor_max_output_tokens_setting: int | None = None  # ADVISOR_MAX_OUTPUT_TOKENS
    advisor_max_input_tokens: int | None = None  # ADVISOR_MAX_INPUT_TOKENS
    critique_max_input_tokens: int | None = None  # CRITIQUE_MAX_INPUT_TOKENS
    critique_max_output_tokens_setting: int | None = None  # CRITIQUE_MAX_OUTPUT_TOKENS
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
            advisor_max_output_tokens_setting=(
                _as_positive_int(source.get("ADVISOR_MAX_OUTPUT_TOKENS"), default=1,
                                 name="ADVISOR_MAX_OUTPUT_TOKENS")
                if _optional_text(source.get("ADVISOR_MAX_OUTPUT_TOKENS")) else None
            ),
            llm_provider=_optional_text(source.get("LLM_PROVIDER"), lower=True) or "openai",
            llm_canary_provider=_optional_text(source.get("LLM_CANARY_PROVIDER"), lower=True),
            anthropic_api_key=source.get("ANTHROPIC_API_KEY") or None,
            advisor_model=_optional_text(source.get("ADVISOR_MODEL")),
            critique_model=_optional_text(source.get("CRITIQUE_MODEL")),
            advisor_effort=_optional_text(source.get("ADVISOR_EFFORT"), lower=True),
            critique_effort=_optional_text(source.get("CRITIQUE_EFFORT"), lower=True),
            llm_canary_advisor_model=_optional_text(source.get("LLM_CANARY_ADVISOR_MODEL")),
            llm_canary_critique_model=_optional_text(source.get("LLM_CANARY_CRITIQUE_MODEL")),
            llm_canary_advisor_effort=_optional_text(
                source.get("LLM_CANARY_ADVISOR_EFFORT"), lower=True
            ),
            llm_canary_critique_effort=_optional_text(
                source.get("LLM_CANARY_CRITIQUE_EFFORT"), lower=True
            ),
            llm_request_timeout_seconds=_as_positive_int(
                _optional_text(source.get("LLM_REQUEST_TIMEOUT_SECONDS")),
                default=180, name="LLM_REQUEST_TIMEOUT_SECONDS",
            ),
            advisor_max_input_tokens=(
                _as_positive_int(source.get("ADVISOR_MAX_INPUT_TOKENS"), default=1,
                                 name="ADVISOR_MAX_INPUT_TOKENS")
                if _optional_text(source.get("ADVISOR_MAX_INPUT_TOKENS")) else None
            ),
            critique_max_input_tokens=(
                _as_positive_int(source.get("CRITIQUE_MAX_INPUT_TOKENS"), default=1,
                                 name="CRITIQUE_MAX_INPUT_TOKENS")
                if _optional_text(source.get("CRITIQUE_MAX_INPUT_TOKENS")) else None
            ),
            critique_max_output_tokens_setting=(
                _as_positive_int(source.get("CRITIQUE_MAX_OUTPUT_TOKENS"), default=1,
                                 name="CRITIQUE_MAX_OUTPUT_TOKENS")
                if _optional_text(source.get("CRITIQUE_MAX_OUTPUT_TOKENS")) else None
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
        canary_problem = settings.llm_canary_disabled_reason
        if canary_problem is not None:
            # Values only (provider/model/effort names), never a key.
            logging.getLogger(__name__).warning("CANARY_DISABLED: %s", canary_problem)
        return settings

    @property
    def notification_policy(self) -> NotificationPolicy:
        return NotificationPolicy.from_overrides(self.notification_policy_overrides)

    @property
    def model_price_table(self) -> dict[str, ModelPrice] | None:
        """Parsed MODEL_PRICE_TABLE_JSON plus built-in prices for models it lacks
        (model_usage.BUILTIN_MODEL_PRICES); None when unset (token cost UNKNOWN)."""
        try:
            return with_builtin_prices(parse_model_price_table(self.model_price_table_json))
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

    @property
    def advisor_max_output_tokens(self) -> int:
        """Output ceiling for the primary provider's advisor and critique calls."""
        return self.advisor_max_output_tokens_for(self.llm_provider)

    def advisor_max_output_tokens_for(self, provider: str) -> int:
        """ADVISOR_MAX_OUTPUT_TOKENS, else (openai only) the
        OPENAI_ADVISOR_MAX_OUTPUT_TOKENS alias, else 8000."""
        if self.advisor_max_output_tokens_setting is not None:
            return self.advisor_max_output_tokens_setting
        return self.openai_advisor_max_output_tokens if provider == "openai" else 8000

    def critique_max_output_tokens_for(self, provider: str) -> int:
        """CRITIQUE_MAX_OUTPUT_TOKENS, else 16000 on Anthropic, else (openai)
        the advisor output cap. Used only by the separate weekly critique call."""
        if self.critique_max_output_tokens_setting is not None:
            return self.critique_max_output_tokens_setting
        if provider == "anthropic":
            return CRITIQUE_MAX_OUTPUT_TOKENS_DEFAULT
        return self.advisor_max_output_tokens_for(provider)

    def llm_route(
        self, path: Literal["advisor", "critique"], *, canary: bool = False
    ) -> LLMRoute | None:
        """Provider, model and effort for ``path``; None for an unset or
        disabled (invalid) canary. See ``_raw_route``."""
        if canary and self.llm_canary_disabled_reason is not None:
            return None
        return self._raw_route(path, canary=canary)

    def _raw_route(
        self, path: Literal["advisor", "critique"], *, canary: bool = False
    ) -> LLMRoute | None:
        """Provider, model and effort for ``path``; None for an unset canary.

        Primary: ADVISOR_MODEL / ADVISOR_EFFORT / CRITIQUE_MODEL / CRITIQUE_EFFORT,
        else (LLM_PROVIDER=openai only) the legacy OPENAI_ADVISOR_MODEL and
        OPENAI_ADVISOR_REASONING_EFFORT / OPENAI_REASONING_EFFORT aliases, else
        the provider default. The critique model defaults to CRITIQUE_MODEL_DEFAULTS,
        else the advisor model;
        on OpenAI the critique effort defaults to the advisor effort (the weekly
        critique has always ridden the advisor call). Canary: the
        LLM_CANARY_* values, else the canary provider's defaults.

        Input caps: ADVISOR_MAX_INPUT_TOKENS / CRITIQUE_MAX_INPUT_TOKENS, else
        (openai, advisor path only) the OPENAI_STRATEGY_MAX_INPUT_TOKENS alias,
        else the provider default (LLM_INPUT_CAP_DEFAULTS). The canary always
        uses its provider's default caps.
        """
        provider = self.llm_canary_provider if canary else self.llm_provider
        if provider is None:
            return None
        default_model, default_effort, default_critique_effort = LLM_PROVIDER_DEFAULTS.get(
            provider, ("", "", "")
        )
        default_advisor_cap, default_critique_cap = LLM_INPUT_CAP_DEFAULTS.get(
            provider, LLM_INPUT_CAP_DEFAULTS["openai"]
        )
        if canary:
            advisor_cap, critique_cap = default_advisor_cap, default_critique_cap
            advisor_model = self.llm_canary_advisor_model or default_model
            advisor_effort = self.llm_canary_advisor_effort or default_effort
            critique_model = self.llm_canary_critique_model or CRITIQUE_MODEL_DEFAULTS.get(
                provider, advisor_model)
            critique_effort = self.llm_canary_critique_effort or (
                advisor_effort if provider == "openai" else default_critique_effort
            )
        else:
            legacy = provider == "openai"
            advisor_model = self.advisor_model or (
                self.openai_advisor_model if legacy else default_model
            )
            advisor_effort = self.advisor_effort or (
                self.effective_advisor_reasoning_effort if legacy else default_effort
            )
            critique_model = self.critique_model or CRITIQUE_MODEL_DEFAULTS.get(
                provider, advisor_model)
            critique_effort = self.critique_effort or (
                advisor_effort if legacy else default_critique_effort
            )
            advisor_cap = self.advisor_max_input_tokens or (
                self.openai_strategy_max_input_tokens if legacy else default_advisor_cap
            )
            critique_cap = self.critique_max_input_tokens or default_critique_cap
        if path == "advisor":
            return LLMRoute(provider, advisor_model, advisor_effort, advisor_cap)
        return LLMRoute(provider, critique_model, critique_effort, critique_cap)

    @property
    def llm_canary_disabled_reason(self) -> str | None:
        """Why a configured canary is switched off; None when it is off by choice
        (LLM_CANARY_PROVIDER empty) or valid. A bad canary value never stops the
        primary: it only disables the canary (W-16 review)."""
        provider = self.llm_canary_provider
        if provider is None:
            return None
        if provider not in LLM_PROVIDERS:
            return "LLM_CANARY_PROVIDER must be empty or one of: openai, anthropic."
        if provider == self.llm_provider:
            return "LLM_CANARY_PROVIDER must differ from LLM_PROVIDER."
        for path in _LLM_PATHS:
            problem = _route_problem(self._raw_route(path, canary=True), path,
                                     label="LLM_CANARY_")
            if problem is not None:
                return problem
        if self.openai_research_enabled:
            if provider == "openai" and not self.openai_api_key:
                return "OPENAI_API_KEY is missing for the canary."
            if provider == "anthropic" and not self.anthropic_api_key:
                return "ANTHROPIC_API_KEY is missing for the canary."
        return None

    def _validate_llm(self) -> None:
        """Primary route: strict. Canary: see ``llm_canary_disabled_reason``."""
        if not 0 < self.llm_request_timeout_seconds <= 600:
            raise ConfigurationError("LLM_REQUEST_TIMEOUT_SECONDS must be 1 through 600.")
        output_cap = self.critique_max_output_tokens_setting
        if output_cap is not None and not 0 < output_cap <= CRITIQUE_MAX_OUTPUT_TOKENS_LIMIT:
            raise ConfigurationError(
                f"CRITIQUE_MAX_OUTPUT_TOKENS must be 1 through {CRITIQUE_MAX_OUTPUT_TOKENS_LIMIT}.")
        if self.llm_provider not in LLM_PROVIDERS:
            raise ConfigurationError("LLM_PROVIDER must be one of: openai, anthropic.")
        for path in _LLM_PATHS:
            problem = _route_problem(self._raw_route(path), path, label="")
            if problem is not None:
                raise ConfigurationError(problem)
        if self.openai_research_enabled:
            if (
                self.llm_provider == "openai" or self.strategy_hypothesis_enabled
            ) and not self.openai_api_key:
                raise ConfigurationError(
                    "OpenAI calls are enabled but OPENAI_API_KEY is missing."
                )
            if self.llm_provider == "anthropic" and not self.anthropic_api_key:
                raise ConfigurationError(
                    "Anthropic calls are enabled but ANTHROPIC_API_KEY is missing."
                )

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
        self._validate_llm()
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
            "anthropic_api_key",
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
