"""Server-side configuration with explicit execution safety gates."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from typing import Mapping


class ConfigurationError(ValueError):
    """Raised when configuration could permit an unsafe or invalid runtime."""


def _as_bool(value: str | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ConfigurationError(f"Invalid boolean value: {value!r}")


@dataclass(frozen=True, slots=True)
class Settings:
    app_env: str = "development"
    log_level: str = "INFO"
    database_url: str = "postgresql+psycopg://swing:swing@localhost:5432/swing"
    massive_api_key: str | None = None
    massive_base_url: str = "https://api.massive.com"
    alpaca_paper_api_key: str | None = None
    alpaca_paper_api_secret: str | None = None
    alpaca_trading_base_url: str = "https://paper-api.alpaca.markets"
    alpaca_market_data_base_url: str = "https://data.alpaca.markets"
    openai_api_key: str | None = None
    openai_model: str = "gpt-5.6-sol"
    openai_reasoning_effort: str = "medium"
    provider_connectivity_enabled: bool = False
    paper_order_submission_enabled: bool = False
    live_execution_enabled: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        source = os.environ if env is None else env
        settings = cls(
            app_env=source.get("APP_ENV", "development"),
            log_level=source.get("LOG_LEVEL", "INFO"),
            database_url=source.get(
                "DATABASE_URL",
                "postgresql+psycopg://swing:swing@localhost:5432/swing",
            ),
            massive_api_key=source.get("MASSIVE_API_KEY") or None,
            massive_base_url=source.get("MASSIVE_BASE_URL", "https://api.massive.com"),
            alpaca_paper_api_key=source.get("ALPACA_PAPER_API_KEY") or None,
            alpaca_paper_api_secret=source.get("ALPACA_PAPER_API_SECRET") or None,
            alpaca_trading_base_url=source.get(
                "ALPACA_TRADING_BASE_URL", "https://paper-api.alpaca.markets"
            ),
            alpaca_market_data_base_url=source.get(
                "ALPACA_MARKET_DATA_BASE_URL", "https://data.alpaca.markets"
            ),
            openai_api_key=source.get("OPENAI_API_KEY") or None,
            openai_model=source.get("OPENAI_MODEL", "gpt-5.6-sol"),
            openai_reasoning_effort=source.get("OPENAI_REASONING_EFFORT", "medium"),
            provider_connectivity_enabled=_as_bool(
                source.get("PROVIDER_CONNECTIVITY_ENABLED")
            ),
            paper_order_submission_enabled=_as_bool(
                source.get("PAPER_ORDER_SUBMISSION_ENABLED")
            ),
            live_execution_enabled=_as_bool(source.get("LIVE_EXECUTION_ENABLED")),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if not self.openai_model.strip():
            raise ConfigurationError("OPENAI_MODEL must not be empty.")
        if self.openai_reasoning_effort not in {"low", "medium", "high"}:
            raise ConfigurationError(
                "OPENAI_REASONING_EFFORT must be one of: low, medium, high."
            )
        if self.live_execution_enabled:
            raise ConfigurationError("Live execution is not implemented and must remain disabled.")

        if self.alpaca_trading_base_url.rstrip("/") != "https://paper-api.alpaca.markets":
            raise ConfigurationError("V1 Alpaca trading endpoint must be the Paper endpoint.")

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

        if self.paper_order_submission_enabled and not self.provider_connectivity_enabled:
            raise ConfigurationError(
                "Paper order submission requires provider connectivity to be enabled."
            )

    def safe_summary(self) -> dict[str, object]:
        values = asdict(self)
        for key in ("massive_api_key", "alpaca_paper_api_key", "alpaca_paper_api_secret", "openai_api_key"):
            values[key] = "configured" if values[key] else "missing"
        values["database_url"] = "configured"
        return values


def main() -> None:
    print(json.dumps(Settings.from_env().safe_summary(), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
