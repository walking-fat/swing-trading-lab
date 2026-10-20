"""Per-call cost from the owner's dated price table; unknown is never zero."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from swing_trading_assistant.model_usage import (
    COST_KNOWN,
    COST_UNKNOWN,
    ModelPrice,
    known_usage,
    token_cost,
)


def priced_usage(model: str, usage: Mapping[str, Any],
                 price_table: Mapping[str, ModelPrice] | None) -> tuple[str | None, str]:
    """``(cost_usd, cost_status)`` for one response's usage.

    UNKNOWN (cost None) when there is no table, the served model is not in it,
    or input/output counts are missing. Cache counts that are missing count as
    zero cached tokens (all input priced at the plain rate).
    """
    tokens = known_usage(usage)
    price = None if price_table is None else price_table.get(model)
    if price is None or tokens["input_tokens"] is None or tokens["output_tokens"] is None:
        return None, COST_UNKNOWN
    cost = token_cost(
        price,
        input_tokens=tokens["input_tokens"],
        output_tokens=tokens["output_tokens"],
        cache_read_input_tokens=tokens["cache_read_input_tokens"] or 0,
        cache_creation_input_tokens=tokens["cache_creation_input_tokens"] or 0,
    )
    return str(cost), COST_KNOWN
