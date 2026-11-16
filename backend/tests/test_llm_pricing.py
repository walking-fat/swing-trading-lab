"""W-16 Claude rows in the price table: cache-aware, never a guessed price."""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest

from swing_trading_assistant.config import ConfigurationError, Settings
from swing_trading_assistant.llm.pricing import priced_usage
from swing_trading_assistant.model_usage import (
    BUILTIN_MODEL_PRICES,
    ModelPrice,
    parse_model_price_table,
    price_model_usage,
    token_cost,
)

# The documented .env.example / operations example (list prices as of 2026-10-19).
EXAMPLE = json.dumps({
    "gpt-5.6-terra": {"input_usd_per_million": "<USD>", "output_usd_per_million": "<USD>",
                      "as_of": "2026-10-19"},
    "claude-opus-5-5": {"input_usd_per_million": "4.00", "output_usd_per_million": "20.00",
                        "cache_read_usd_per_million": "0.20",
                        "cache_write_usd_per_million": "5.00", "as_of": "2026-10-19"},
})
CLAUDE = ModelPrice(Decimal("4.00"), Decimal("20.00"), date(2026, 10, 19),
                    cache_read_usd_per_million=Decimal("0.20"),
                    cache_write_usd_per_million=Decimal("5.00"))


def test_claude_row_with_cache_rates_parses_exactly() -> None:
    raw = json.dumps({"claude-opus-5-5": json.loads(EXAMPLE)["claude-opus-5-5"]})
    table = Settings.from_env({"MODEL_PRICE_TABLE_JSON": raw}).model_price_table
    assert table == {**BUILTIN_MODEL_PRICES, "claude-opus-5-5": CLAUDE}


def test_placeholder_example_is_rejected_not_guessed() -> None:
    with pytest.raises(ConfigurationError, match="must be a decimal"):
        Settings.from_env({"MODEL_PRICE_TABLE_JSON": EXAMPLE})


def test_cache_fields_are_optional_and_unknown_fields_still_rejected() -> None:
    entry = {"input_usd_per_million": "4", "output_usd_per_million": "20",
             "as_of": "2026-10-19"}
    table = parse_model_price_table(json.dumps({"m": entry}))
    assert table is not None and table["m"].cache_read_usd_per_million is None
    with pytest.raises(ValueError, match="must have exactly"):
        parse_model_price_table(json.dumps({"m": {**entry, "cache_usd": "1"}}))
    with pytest.raises(ValueError, match="cache_read_usd_per_million must be"):
        parse_model_price_table(json.dumps({"m": {**entry, "cache_read_usd_per_million": -1}}))


def test_token_cost_prices_cache_reads_and_writes_at_their_rates() -> None:
    # 1M total input = 0.2M uncached + 0.7M cache reads + 0.1M cache writes; 0.1M output.
    cost = token_cost(CLAUDE, input_tokens=1_000_000, output_tokens=100_000,
                      cache_read_input_tokens=700_000, cache_creation_input_tokens=100_000)
    assert cost == Decimal("0.8") + Decimal("0.14") + Decimal("0.5") + Decimal("2")
    plain = ModelPrice(Decimal("4"), Decimal("20"), date(2026, 10, 19))
    # Without cache rates every input token is priced at the input rate.
    assert token_cost(plain, input_tokens=1_000_000, output_tokens=0,
                      cache_read_input_tokens=700_000) == Decimal("4")


def test_scorecard_rows_carry_cache_tokens_and_old_rows_still_price() -> None:
    rows = [
        {"model": "claude-opus-5-5", "provider": "anthropic", "attempts": 1, "completed": 1,
         "failed": 0, "incomplete": 0, "pending_or_unknown": 0, "unknown_usage_attempts": 0,
         "known_input_tokens": 1_000_000, "known_output_tokens": 100_000,
         "known_cache_read_input_tokens": 700_000,
         "known_cache_creation_input_tokens": 100_000},
        {"model": "gpt-old", "attempts": 1, "completed": 1, "failed": 0, "incomplete": 0,
         "pending_or_unknown": 0, "unknown_usage_attempts": 0,
         "known_input_tokens": 1_000_000, "known_output_tokens": 0},
    ]
    table = {"claude-opus-5-5": CLAUDE,
             "gpt-old": ModelPrice(Decimal("1"), Decimal("2"), date(2026, 10, 1))}
    priced = price_model_usage(rows, table)
    assert priced["cost_status"] == "KNOWN"
    assert Decimal(priced["cost_usd"]) == Decimal("3.44") + Decimal("1")


def test_priced_usage_is_unknown_without_table_model_or_counts() -> None:
    usage = {"input_tokens": 3120, "output_tokens": 60, "cache_read_input_tokens": 3000,
             "cache_creation_input_tokens": 0}
    table = {"claude-opus-5-5": CLAUDE}
    assert priced_usage("claude-opus-5-5", usage, None) == (None, "UNKNOWN")
    assert priced_usage("claude-opus-4-8", usage, table) == (None, "UNKNOWN")
    assert priced_usage("claude-opus-5-5", {"output_tokens": 1}, table) == (None, "UNKNOWN")
    cost, status = priced_usage("claude-opus-5-5", usage, table)
    assert status == "KNOWN"
    assert Decimal(cost or "") == (Decimal(120) * 4 + Decimal(3000) * Decimal("0.2")
                                   + Decimal(60) * 20) / Decimal(1_000_000)


def test_ledger_sql_keys_rows_by_the_served_model() -> None:
    from swing_trading_assistant.model_usage import MODEL_USAGE_BY_MODEL_SQL

    head = MODEL_USAGE_BY_MODEL_SQL.split("AS model", 1)[0]
    assert "coalesce(f.event_data->>'served_model', r.event_data->>'model')" in head
    # A fallback-served row (as the SQL returns it) is priced at the served
    # model's own rate, never at the requested model's.
    row = {"model": "claude-opus-4-8", "provider": "anthropic", "attempts": 1,
           "completed": 1, "failed": 0, "incomplete": 0, "pending_or_unknown": 0,
           "unknown_usage_attempts": 0, "known_input_tokens": 1_000_000,
           "known_output_tokens": 100_000}
    opus_48 = ModelPrice(Decimal("5"), Decimal("25"), date(2026, 10, 19))
    priced = price_model_usage([row], {"claude-opus-5-5": CLAUDE, "claude-opus-4-8": opus_48})
    assert Decimal(priced["cost_usd"]) == Decimal("7.5")
    assert price_model_usage([row], {"claude-opus-5-5": CLAUDE})["cost_status"] == "UNKNOWN"
