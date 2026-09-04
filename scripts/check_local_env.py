"""Validate local configuration without printing credential values."""

from __future__ import annotations

import json
from pathlib import Path

from swing_trading_assistant.config import Settings


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(path.read_text().splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"Invalid .env entry on line {line_number}")
        name, value = line.split("=", 1)
        values[name.strip()] = value.strip().strip("\"").strip("'")
    return values


def main() -> None:
    settings = Settings.from_env(load_env(Path(".env")))
    summary = settings.safe_summary()
    print(
        json.dumps(
            {
                "massive_api_key": summary["massive_api_key"],
                "alpaca_paper_api_key": summary["alpaca_paper_api_key"],
                "alpaca_paper_api_secret": summary["alpaca_paper_api_secret"],
                "openai_api_key": summary["openai_api_key"],
                "openai_model": summary["openai_model"],
                "openai_advisor_model": summary["openai_advisor_model"],
                "openai_strategy_model": summary["openai_strategy_model"],
                "openai_reasoning_effort": summary["openai_reasoning_effort"],
                "openai_research_enabled": summary["openai_research_enabled"],
                "alpaca_paper_endpoint": summary["alpaca_trading_base_url"],
                "provider_connectivity_enabled": summary["provider_connectivity_enabled"],
                "paper_order_submission_enabled": summary["paper_order_submission_enabled"],
                "live_execution_enabled": summary["live_execution_enabled"],
            },
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
