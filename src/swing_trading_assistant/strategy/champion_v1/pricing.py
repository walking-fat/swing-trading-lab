"""Normative V1 price rounding helpers."""

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

CENT = Decimal("0.01")


def round_up_cent(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_CEILING)


def round_down_cent(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_FLOOR)
