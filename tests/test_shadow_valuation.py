from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from test_shadow_runtime import (
    NOW,
    _Contexts,
    _HistoricalAlpaca,
    _HistoricalMassive,
    _Quotes,
    _Repository,
    _snapshot,
    _worker,
)

from swing_trading_assistant.providers.alpaca_market_data import AlpacaMarketDataError
from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowValuationMark,
    ShadowValuationRequest,
)
from swing_trading_assistant.strategy.shadow_runtime import (
    ProviderShadowIntervalSource,
    ShadowObservationRunner,
)


def _request(point=NOW):
    return ShadowValuationRequest(uuid4(), uuid4(), "XYZ", point)


def test_historical_mark_uses_price_at_point_even_when_queried_sixteen_minutes_later():
    alpaca = _HistoricalAlpaca()
    source = ProviderShadowIntervalSource(alpaca=alpaca, massive=_HistoricalMassive())
    request = _request()
    marks = source.valuation_marks(requests=(request,), queried_at=NOW + timedelta(minutes=16))
    assert len(marks) == 1
    mark = marks[0]
    assert mark.price == Decimal("99.5")
    assert mark.trade_at == NOW - timedelta(seconds=1)
    assert mark.point_at == NOW
    assert alpaca.trade_calls == [(NOW - timedelta(seconds=60), NOW)]
    assert alpaca.quote_calls == []
    assert len(mark.mark_hash) == 64
    assert replace(mark, price=Decimal("99.6")).mark_hash != mark.mark_hash


@pytest.mark.parametrize("age", [-1, 61])
def test_valuation_source_rejects_future_or_stale_trade(age):
    class BadTrades(_HistoricalAlpaca):
        def interval_trades(self, symbols, *, start, end):
            response = super().interval_trades(symbols, start=start, end=end)
            return replace(
                response,
                trades={
                    "XYZ": (
                        replace(response.trades["XYZ"][0], trade_at=end - timedelta(seconds=age)),
                    )
                },
            )

    source = ProviderShadowIntervalSource(alpaca=BadTrades(), massive=_HistoricalMassive())
    assert source.valuation_marks(requests=(_request(),), queried_at=NOW) == ()


def test_same_point_symbols_share_one_trade_query_and_choose_latest_trade():
    class BatchTrades(_HistoricalAlpaca):
        def interval_trades(self, symbols, *, start, end):
            base = super().interval_trades(("XYZ",), start=start, end=end)
            trade = base.trades["XYZ"][0]
            return replace(
                base,
                symbols=tuple(symbols),
                trades={
                    symbol: (
                        replace(trade, symbol=symbol),
                        replace(
                            trade, symbol=symbol, trade_id=2, trade_at=start, price=Decimal("80")
                        ),
                    )
                    for symbol in symbols
                },
            )

    alpaca = BatchTrades()
    source = ProviderShadowIntervalSource(alpaca=alpaca, massive=_HistoricalMassive())
    requests = (_request(), replace(_request(), symbol="ABC"))
    marks = source.valuation_marks(requests=requests, queried_at=NOW)
    assert {mark.symbol for mark in marks} == {"XYZ", "ABC"}
    assert all(
        mark.price == Decimal("99.5") and mark.trade_at == NOW - timedelta(seconds=1)
        for mark in marks
    )
    assert len(alpaca.trade_calls) == 1


@pytest.mark.parametrize("corruption", ["future", "stale", "window", "source", "naive", "price"])
def test_mark_validates_time_window_and_source_identity(corruption):
    source = ProviderShadowIntervalSource(alpaca=_HistoricalAlpaca(), massive=_HistoricalMassive())
    mark = source.valuation_marks(requests=(_request(),), queried_at=NOW)[0]
    changes = {
        "future": {"trade_at": NOW + timedelta(seconds=1)},
        "stale": {"trade_at": NOW - timedelta(seconds=61)},
        "window": {"requested_end": NOW + timedelta(seconds=1)},
        "source": {"source_hash": "bad"},
        "naive": {"queried_at": NOW.replace(tzinfo=None)},
        "price": {"price": Decimal("NaN")},
    }
    with pytest.raises(ValueError):
        replace(mark, **changes[corruption])


def test_idle_runner_drains_pending_marks_after_failure_and_keeps_execution_unchanged():
    request = _request()

    class Repository(_Repository):
        marks: list[ShadowValuationMark] = []

        def pending_valuation_requests(self, *, now):
            return () if self.marks else (request,)

        def append_valuation_mark(self, mark):
            self.marks.append(mark)
            return True

    class RetryTrades(_HistoricalAlpaca):
        failed = False

        def interval_trades(self, symbols, *, start, end):
            if not self.failed:
                self.failed = True
                raise AlpacaMarketDataError("retry")
            return super().interval_trades(symbols, start=start, end=end)

    repository = Repository(())
    quotes = _Quotes(_snapshot())
    runner = ShadowObservationRunner(
        repository=repository,
        contexts=_Contexts(None),
        quotes=quotes,
        intervals=ProviderShadowIntervalSource(alpaca=RetryTrades(), massive=_HistoricalMassive()),
        clock=lambda: NOW + timedelta(minutes=16),
    )
    assert runner.run(now=NOW, worker=_worker()).status == "IDLE"
    assert repository.marks == []
    assert runner.run(now=NOW, worker=_worker()).status == "IDLE"
    assert len(repository.marks) == 1
    assert repository.facts == [] and quotes.calls == 0


def test_valuation_batches_rotate_past_missing_earlier_points():
    requests = tuple(_request(NOW - timedelta(minutes=index)) for index in range(5))

    class Repository(_Repository):
        def pending_valuation_requests(self, *, now):
            return requests

    class NoTrades(_HistoricalAlpaca):
        def interval_trades(self, symbols, *, start, end):
            return replace(super().interval_trades(symbols, start=start, end=end), trades={})

    alpaca = NoTrades()
    runner = ShadowObservationRunner(
        repository=Repository(()),
        contexts=_Contexts(None),
        quotes=_Quotes(_snapshot()),
        intervals=ProviderShadowIntervalSource(alpaca=alpaca, massive=_HistoricalMassive()),
        clock=lambda: NOW,
    )
    for count in (2, 4, 6):
        runner.run(now=NOW, worker=_worker())
        assert len(alpaca.trade_calls) == count
    assert {end for _, end in alpaca.trade_calls} == {request.point_at for request in requests}
