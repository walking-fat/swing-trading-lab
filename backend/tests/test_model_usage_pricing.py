"""W-01f token cost: priced from the owner's dated table, never a guessed price."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from swing_trading_assistant.model_usage import (
    MODEL_USAGE_BY_MODEL_SQL,
    RESERVED,
    ModelPrice,
    ModelPriceTableError,
    parse_model_price_table,
    price_model_usage,
    summarize_model_usage,
)

TABLE = {
    "model-a": ModelPrice(Decimal("2"), Decimal("8"), date(2026, 10, 1)),
    "model-b": ModelPrice(Decimal("0.5"), Decimal("4"), date(2026, 9, 15)),
}


def _row(model: str, *, attempts: int = 1, unknown: int = 0, input_tokens: int = 0,
         output_tokens: int = 0) -> dict[str, Any]:
    return {"model": model, "attempts": attempts, "completed": attempts - unknown,
            "failed": 0, "incomplete": 0, "pending_or_unknown": unknown,
            "unknown_usage_attempts": unknown, "known_input_tokens": input_tokens,
            "known_output_tokens": output_tokens}


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _Result:
        return self

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class _Session:
    """Stands in for a SQLAlchemy session; records the bound parameters."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, statement: Any, params: dict[str, Any]) -> _Result:
        self.calls.append((str(statement), params))
        return _Result(self.rows)


SINCE = datetime(2026, 10, 1, tzinfo=UTC)
AS_OF = datetime(2026, 10, 5, tzinfo=UTC)
ROWS = [_row("model-a", attempts=2, input_tokens=1_000_000, output_tokens=250_000),
        _row("model-b", attempts=1, input_tokens=200_000, output_tokens=10_000)]


def test_without_price_table_cost_stays_unknown() -> None:
    session = _Session(ROWS)
    summary = summarize_model_usage(session, since=SINCE, as_of=AS_OF)  # type: ignore[arg-type]
    assert summary["cost_usd"] is None and summary["cost_status"] == "UNKNOWN"
    assert summary["attempts"] == 3
    assert summary["known_input_tokens"] == 1_200_000
    assert summary["known_output_tokens"] == 260_000
    assert summary["token_totals_are_lower_bounds"] is True
    sql, params = session.calls[0]
    assert sql == MODEL_USAGE_BY_MODEL_SQL
    assert params == {"action": RESERVED, "since": SINCE, "as_of": AS_OF}


def test_with_price_table_and_complete_usage_cost_is_known_and_exact() -> None:
    summary = summarize_model_usage(_Session(ROWS), since=SINCE, as_of=AS_OF,  # type: ignore[arg-type]
                                    price_table=TABLE)
    # a: 1.0M x 2 + 0.25M x 8 = 4.00; b: 0.2M x 0.5 + 0.01M x 4 = 0.14
    assert Decimal(summary["cost_usd"]) == Decimal("4.14")
    assert summary["cost_status"] == "KNOWN"
    assert summary["price_as_of"] == {"model-a": "2026-10-01", "model-b": "2026-09-15"}
    assert summary["unpriced_models"] == []


def test_unknown_usage_makes_cost_a_partial_lower_bound() -> None:
    rows = [_row("model-a", attempts=3, unknown=1, input_tokens=500_000, output_tokens=0)]
    summary = summarize_model_usage(_Session(rows), since=SINCE, as_of=AS_OF,  # type: ignore[arg-type]
                                    price_table=TABLE)
    assert Decimal(summary["cost_usd"]) == Decimal("1")
    assert summary["cost_status"] == "PARTIAL"
    assert summary["unknown_usage_attempts"] == 1


def test_model_missing_from_the_table_is_unknown_not_guessed() -> None:
    rows = [*ROWS, _row("model-c", input_tokens=10)]
    priced = price_model_usage(rows, TABLE)
    assert priced["cost_usd"] is None and priced["cost_status"] == "UNKNOWN"
    assert priced["unpriced_models"] == ["model-c"]


def test_no_attempts_with_a_price_table_is_a_known_zero() -> None:
    summary = summarize_model_usage(_Session([]), since=SINCE, as_of=AS_OF,  # type: ignore[arg-type]
                                    price_table=TABLE)
    assert summary["attempts"] == 0
    assert summary["cost_usd"] == "0" and summary["cost_status"] == "KNOWN"
    # an unused, unpriced model in the window does not block pricing
    assert price_model_usage([_row("model-z", attempts=0)], TABLE)["cost_status"] == "KNOWN"


def test_rows_from_a_text_runner_are_coerced() -> None:
    rows = [{key: str(value) for key, value in ROWS[0].items()}]
    assert Decimal(price_model_usage(rows, TABLE)["cost_usd"]) == Decimal("4")


def test_parse_model_price_table_absent_and_error_type() -> None:
    assert parse_model_price_table(None) is None
    assert parse_model_price_table("  ") is None
    with pytest.raises(ModelPriceTableError, match="not valid JSON"):
        parse_model_price_table("{")
