from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from swing_trading_assistant.providers import MassiveFullMarketSnapshotResponse
from swing_trading_assistant.universe_discovery import (
    UniverseDiscoveryError,
    nominate_from_full_market_snapshot,
)

SESSION = date(2026, 9, 3)
SESSION_TIMESTAMP_NS = int(datetime(2026, 9, 3, 20, tzinfo=UTC).timestamp() * 1_000_000_000)


def _item(symbol: object, close: object, volume: object, *, timestamp: object = None) -> dict:
    return {
        "ticker": symbol,
        "updated": SESSION_TIMESTAMP_NS if timestamp is None else timestamp,
        "day": {
            "c": close,
            "v": volume,
        },
    }


def _response(*items: dict) -> MassiveFullMarketSnapshotResponse:
    payload = {"status": "OK", "count": len(items), "tickers": list(items)}
    return MassiveFullMarketSnapshotResponse("OK", items, payload)


def test_discovery_is_bounded_ranked_and_explicitly_non_executable() -> None:
    response = _response(
        _item("AAPL", "250", "1000000"),
        _item("JPM", "200", "1000000"),
        _item("XOM", "100", "3000000"),
        _item("LOW", "9", "10000000"),
        _item("THIN", "100", "1000"),
    )

    result = nominate_from_full_market_snapshot(
        response,
        signal_session=SESSION,
        core_symbols=("AAPL",),
        minimum_source_count=4,
        maximum_nominations=1,
    )

    assert result.executable is False
    assert result.eligible_before_limit == 2
    assert [item.symbol for item in result.nominations] == ["XOM"]
    assert result.nominations[0].liquidity_rank == 1
    assert result.nominations[0].dollar_volume == Decimal("300000000")
    assert result.nominations[0].status == "NOMINATED_PROFILE_AND_HISTORY_PENDING"
    assert result.exclusion_counts == {
        "ALREADY_CORE": 1,
        "DAILY_DOLLAR_VOLUME_BELOW_PREFILTER": 1,
        "PRICE_BELOW_MINIMUM": 1,
    }
    assert len(result.source_content_hash) == 64


def test_discovery_excludes_missing_invalid_and_wrong_session_days() -> None:
    prior = int(datetime(2026, 9, 2, 20, tzinfo=UTC).timestamp() * 1_000_000_000)
    response = _response(
        {"ticker": "MISSING"},
        _item("INVALID", "NaN", 1000000),
        _item("PRIOR", 100, 1000000, timestamp=prior),
        _item(123, 100, 1000000),
        _item("VALID", 100, 1000000),
    )

    result = nominate_from_full_market_snapshot(
        response,
        signal_session=SESSION,
        core_symbols=(),
        minimum_source_count=1,
    )

    assert [item.symbol for item in result.nominations] == ["VALID"]
    assert result.exclusion_counts == {
        "COMPLETE_DAY_INVALID": 1,
        "COMPLETE_DAY_MISSING": 1,
        "INVALID_SYMBOL": 1,
        "SESSION_MISMATCH": 1,
    }


def test_discovery_fails_closed_for_incomplete_or_duplicate_source_identity() -> None:
    with pytest.raises(UniverseDiscoveryError, match="record count"):
        nominate_from_full_market_snapshot(
            _response(_item("JPM", 200, 1000000)),
            signal_session=SESSION,
            core_symbols=(),
            minimum_source_count=2,
        )

    with pytest.raises(UniverseDiscoveryError, match="duplicate"):
        nominate_from_full_market_snapshot(
            _response(_item("JPM", 200, 1000000), _item("JPM", 201, 1000000)),
            signal_session=SESSION,
            core_symbols=(),
            minimum_source_count=2,
        )


def test_discovery_quarantines_case_collisions_without_merging_tickers() -> None:
    result = nominate_from_full_market_snapshot(
        _response(
            _item("BCPC", 100, 1000000),
            _item("BCpC", 101, 1000000),
            _item("JPM", 200, 1000000),
        ),
        signal_session=SESSION,
        core_symbols=(),
        minimum_source_count=1,
    )

    assert [item.symbol for item in result.nominations] == ["JPM"]
    assert result.exclusion_counts == {"AMBIGUOUS_NORMALIZED_SYMBOL": 2}


def _full_market(rows: int, **day_overrides: object) -> MassiveFullMarketSnapshotResponse:
    return _response(*(
        {**_item(f"D{index:04d}", 100, 1_000_000), **day_overrides} for index in range(rows)
    ))


def test_holiday_zeroed_day_snapshot_cannot_complete_discovery() -> None:
    # 2026-11-26 incident: a catch-up cut on Thanksgiving for 2026-11-25 saw an
    # OK 12k-row snapshot whose per-ticker day objects were reset to zero.
    holiday = int(datetime(2026, 9, 4, 22, tzinfo=UTC).timestamp() * 1_000_000_000)
    response = _full_market(1200, updated=holiday, day={"c": 0, "v": 0})

    with pytest.raises(UniverseDiscoveryError, match="does not describe the signal session"):
        nominate_from_full_market_snapshot(response, signal_session=SESSION, core_symbols=())


def test_snapshot_of_a_later_session_cannot_complete_an_earlier_discovery() -> None:
    later = int(datetime(2026, 9, 4, 13, tzinfo=UTC).timestamp() * 1_000_000_000)
    response = _full_market(1200, updated=later)

    with pytest.raises(UniverseDiscoveryError, match="does not describe the signal session"):
        nominate_from_full_market_snapshot(response, signal_session=SESSION, core_symbols=())


def test_session_rows_below_full_market_bound_cannot_complete_discovery() -> None:
    later = int(datetime(2026, 9, 4, 13, tzinfo=UTC).timestamp() * 1_000_000_000)
    stale = [_item(f"S{index:04d}", 100, 1_000_000, timestamp=later) for index in range(1100)]
    attested = [_item(f"A{index:04d}", 100, 1_000_000) for index in range(999)]
    response = _response(*stale, *attested)

    with pytest.raises(UniverseDiscoveryError, match="does not describe the signal session"):
        nominate_from_full_market_snapshot(response, signal_session=SESSION, core_symbols=())

    enough = _response(*stale, *attested, _item("A9999", 100, 1_000_000))
    result = nominate_from_full_market_snapshot(enough, signal_session=SESSION, core_symbols=())
    assert result.exclusion_counts == {"SESSION_MISMATCH": 1100}
    assert len(result.nominations) == 100


def test_session_snapshot_without_eligible_rows_cannot_complete_discovery() -> None:
    response = _full_market(1000, day={"c": 5, "v": 1_000_000})

    with pytest.raises(UniverseDiscoveryError, match="no eligible"):
        nominate_from_full_market_snapshot(response, signal_session=SESSION, core_symbols=())
