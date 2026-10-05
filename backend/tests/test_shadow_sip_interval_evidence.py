"""PS-090: Shadow interval evidence on the consolidated SIP feed.

Production shape (2026-10-05, ``ALPACA_MARKET_DATA_FEED=sip``): the first frozen
Shadow program's ENTRY_PENDING plans (AAPL, ANET, ABBV) and the OPEN XOM position
never received interval evidence again, because the SIP historical interval
contains (a) trades from different exchanges with the same trade id, (b)
same-timestamp trades whose ids are not ascending and (c) locked or crossed
quotes (ask <= bid).  Each raised and the whole interval failed; the interval
start is anchored at the last evidence cutoff, so the plan stayed poisoned for
the rest of the session and every worker cycle wrote the hourly
``SHADOW_EVIDENCE_FAILED_CLOSED`` audit row.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from test_shadow_runtime import (
    NOW,
    _Contexts,
    _plan,
    _Quotes,
    _Repository,
    _snapshot,
    _worker,
)

from scripts.cloud_healthcheck import sanitize_execution_diagnostic
from swing_trading_assistant import execution_diagnostics
from swing_trading_assistant.paper_worker_runtime import PostgresShadowObservationAdapter
from swing_trading_assistant.providers import AlpacaMarketDataClient, AlpacaMarketDataError
from swing_trading_assistant.strategy.shadow_challenger import (
    ShadowCycleCursor,
    ShadowLifecycle,
    ShadowPlanState,
)
from swing_trading_assistant.strategy.shadow_runtime import (
    ProviderShadowIntervalSource,
    ShadowObservationCycleResult,
    ShadowObservationFailedClosed,
    ShadowObservationRunner,
    ShadowPlanCycleContext,
)
from swing_trading_assistant.worker import _observe_shadow

LAST_CUTOFF = NOW - timedelta(seconds=30)


def _z(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _trade(*, trade_id: int, exchange: str, seconds_before: float, price: str) -> dict[str, Any]:
    return {
        "i": trade_id,
        "x": exchange,
        "p": float(price),
        "s": 100,
        "t": _z(NOW - timedelta(seconds=seconds_before)),
        "c": ["@"],
        "z": "C",
    }


def _quote(*, seconds_before: float, bid: str, ask: str, ax: str = "K") -> dict[str, Any]:
    return {
        "ax": ax,
        "ap": float(ask),
        "as": 100,
        "bx": "Q",
        "bp": float(bid),
        "bs": 100,
        "t": _z(NOW - timedelta(seconds=seconds_before)),
        "c": ["R"],
        "z": "C",
    }


# Shapes copied from the 2026-10-05 SIP responses (AAPL 13:46:28Z locked at
# 335.93 on K/Z vs Q; ANET/ABBV same-timestamp trades with unordered ids).
SIP_TRADES = [
    _trade(trade_id=52983, exchange="K", seconds_before=20, price="100.03"),
    _trade(trade_id=1201, exchange="V", seconds_before=20, price="100.02"),
    _trade(trade_id=1201, exchange="Z", seconds_before=10, price="100.04"),
]
SIP_QUOTES = [
    _quote(seconds_before=25, bid="100.00", ask="100.05"),
    _quote(seconds_before=15, bid="100.02", ask="100.02"),  # locked
    _quote(seconds_before=12, bid="100.04", ask="100.03"),  # crossed
    _quote(seconds_before=5, bid="100.01", ask="100.04"),
]


def _sip_client(
    *,
    trades: list[list[dict[str, Any]]],
    quotes: list[list[dict[str, Any]]],
) -> AlpacaMarketDataClient:
    def pages(kind: str, values: list[list[dict[str, Any]]]) -> Callable[[httpx.Request], Any]:
        def respond(request: httpx.Request) -> httpx.Response:
            token = request.url.params.get("page_token")
            index = 0 if token is None else int(token)
            next_token = str(index + 1) if index + 1 < len(values) else None
            return httpx.Response(
                200, json={kind: {"XYZ": values[index]}, "next_page_token": next_token}
            )

        return respond

    trade_pages = pages("trades", trades)
    quote_pages = pages("quotes", quotes)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["feed"] == "sip"
        if request.url.path == "/v2/stocks/trades":
            return trade_pages(request)
        assert request.url.path == "/v2/stocks/quotes"
        return quote_pages(request)

    return AlpacaMarketDataClient(
        "unused", "unused", feed="sip", transport=httpx.MockTransport(handler)
    )


def _context() -> ShadowPlanCycleContext:
    return ShadowPlanCycleContext(
        market_session=NOW.date(),
        regular_window_started_at=NOW - timedelta(minutes=30),
        regular_window_ended_at=NOW + timedelta(hours=6),
        data_eligible=True,
        event_eligible=True,
        research_eligible=True,
        cash_eligible=True,
        exposure_eligible=True,
        event_snapshot_current=True,
        mandatory_event_exit_due=False,
    )


def _entry_pending() -> ShadowLifecycle:
    return ShadowLifecycle(
        state=ShadowPlanState.ENTRY_PENDING,
        last_sequence=1,
        last_observation_hash="a" * 64,
        last_received_at=LAST_CUTOFF,
        last_evidence_cutoff_at=LAST_CUTOFF,
        last_provider_trade_at=LAST_CUTOFF,
        entry_decided_at=LAST_CUTOFF,
        source_observation_hashes=("a" * 64,),
    )


def _run(client: AlpacaMarketDataClient) -> tuple[Any, _Repository]:
    repository = _Repository((_plan(),), lifecycle=_entry_pending())
    runner = ShadowObservationRunner(
        repository=repository,
        contexts=_Contexts(_context()),
        quotes=_Quotes(_snapshot()),
        intervals=ProviderShadowIntervalSource(  # type: ignore[arg-type]
            alpaca=client,
            massive=object(),  # never read for an ENTRY_PENDING interval
        ),
        clock=lambda: NOW + timedelta(seconds=2),
    )
    try:
        return runner.run(now=NOW, worker=_worker()), repository
    finally:
        client.close()


def test_ps_090_sip_entry_pending_interval_produces_evidence_and_completes() -> None:
    result, repository = _run(_sip_client(trades=[SIP_TRADES], quotes=[SIP_QUOTES]))

    assert result.status == "COMPLETE"
    assert result.observed == 1
    assert len(repository.facts) == 1
    facts = repository.facts[0]
    assert facts.interval_complete is True
    assert facts.interval_started_at == LAST_CUTOFF
    assert facts.interval_ended_at == NOW
    assert facts.interval_market_coverage == "CONSOLIDATED"
    assert facts.interval_feed == "sip"
    # The locked and crossed quotes are never fill evidence: the minimum ask
    # comes from a two-sided quote only (the crossed 100.03 would be lower).
    assert facts.interval_min_ask == Decimal("100.04")
    assert facts.interval_low_trade == Decimal("100.02")
    assert facts.activation.ask == Decimal("100.04")
    assert facts.activation.last_trade == Decimal("100.04")
    # Two valid quotes plus three trades.
    assert facts.interval_event_count == 5


def test_ps_090_only_locked_or_crossed_quotes_fail_closed_without_evidence() -> None:
    locked_only = [SIP_QUOTES[1], SIP_QUOTES[2]]
    result, repository = _run(_sip_client(trades=[SIP_TRADES], quotes=[locked_only]))

    assert result.status == "FAILED_CLOSED"
    assert result.observed == 0
    assert repository.facts == []


def test_ps_090_true_trade_pagination_overlap_still_fails_closed() -> None:
    repeated = [SIP_TRADES[:2], [SIP_TRADES[1], SIP_TRADES[2]]]
    result, repository = _run(_sip_client(trades=repeated, quotes=[SIP_QUOTES]))

    assert result.status == "FAILED_CLOSED"
    assert repository.facts == []


def test_ps_090_provider_accepts_sip_trade_ids_and_rejects_real_disorder() -> None:
    start, end = LAST_CUTOFF, NOW
    client = _sip_client(trades=[SIP_TRADES], quotes=[SIP_QUOTES])
    try:
        trades = client.interval_trades(("XYZ",), start=start, end=end)
        quotes = client.interval_quotes(("XYZ",), start=start, end=end)
    finally:
        client.close()
    assert [(item.exchange, item.trade_id) for item in trades.trades["XYZ"]] == [
        ("K", 52983),
        ("V", 1201),
        ("Z", 1201),
    ]
    assert [item.ask for item in quotes.quotes["XYZ"]] == [Decimal("100.05"), Decimal("100.04")]
    assert quotes.skipped_non_positive_spread == 2

    backwards = [list(reversed(SIP_TRADES))]
    client = _sip_client(trades=backwards, quotes=[SIP_QUOTES])
    try:
        with pytest.raises(AlpacaMarketDataError, match="not ordered"):
            client.interval_trades(("XYZ",), start=start, end=end)
    finally:
        client.close()


def test_ps_090_skipped_quotes_are_bound_into_the_source_hash() -> None:
    start, end = LAST_CUTOFF, NOW
    valid_only = [SIP_QUOTES[0], SIP_QUOTES[3]]
    hashes = []
    for values in (SIP_QUOTES, valid_only):
        client = _sip_client(trades=[SIP_TRADES], quotes=[values])
        try:
            result = client.interval_quotes(("XYZ",), start=start, end=end)
        finally:
            client.close()
        hashes.append((result.source_hash, result.skipped_non_positive_spread))
    assert hashes[0][1] == 2
    assert hashes[1][1] == 0
    assert hashes[0][0] != hashes[1][0]


def test_ps_090_quote_identity_is_still_validated() -> None:
    bad = dict(SIP_QUOTES[1])
    bad["as"] = 0
    client = _sip_client(trades=[SIP_TRADES], quotes=[[SIP_QUOTES[0], bad]])
    try:
        with pytest.raises(ValueError, match="identity"):
            client.interval_quotes(("XYZ",), start=LAST_CUTOFF, end=NOW)
    finally:
        client.close()


def test_ps_090_interval_source_reads_sip_open_position_realtime() -> None:
    lifecycle = ShadowLifecycle(
        state=ShadowPlanState.OPEN,
        last_sequence=2,
        last_observation_hash="b" * 64,
        last_received_at=LAST_CUTOFF,
        last_evidence_cutoff_at=NOW - timedelta(minutes=1),
        last_provider_trade_at=LAST_CUTOFF,
        entry_decided_at=LAST_CUTOFF,
        entry_at=LAST_CUTOFF,
        entry_price=Decimal("100"),
        quantity=10,
        remaining_quantity=10,
        synthetic_position_quantity=10,
        confirmed_stop=Decimal("95"),
    )
    client = _sip_client(trades=[SIP_TRADES], quotes=[SIP_QUOTES])
    try:
        evidence = ProviderShadowIntervalSource(  # type: ignore[arg-type]
            alpaca=client, massive=object()
        ).realtime_evidence(
            cursor=ShadowCycleCursor(plan=_plan(), lifecycle=lifecycle),
            context=_context(),
            observed_until=NOW + timedelta(seconds=7),
        )
    finally:
        client.close()
    assert evidence is not None
    assert evidence.cutoff_at == NOW
    assert evidence.min_ask == Decimal("100.04")


# --- Sanitized fail-closed reasons (coordinator follow-up to PS-090) ---------


def test_ps_090_runner_names_fixed_failure_reasons() -> None:
    backwards = [list(reversed(SIP_TRADES))]
    result, _ = _run(_sip_client(trades=backwards, quotes=[SIP_QUOTES]))
    assert result.status == "FAILED_CLOSED"
    assert result.failure_reasons == ("SHADOW_NO_OBSERVATION", "SIP_TRADES_UNORDERED")

    locked_only = [SIP_QUOTES[1], SIP_QUOTES[2]]
    result, _ = _run(_sip_client(trades=[SIP_TRADES], quotes=[locked_only]))
    assert result.failure_reasons == ("SHADOW_INTERVAL_EVIDENCE_EMPTY", "SHADOW_NO_OBSERVATION")

    bad = dict(SIP_QUOTES[0])
    bad["as"] = 0
    result, _ = _run(_sip_client(trades=[SIP_TRADES], quotes=[[bad]]))
    assert result.failure_reasons == ("SHADOW_NO_OBSERVATION", "SIP_QUOTE_IDENTITY_INVALID")

    result, _ = _run(_sip_client(trades=[SIP_TRADES], quotes=[SIP_QUOTES]))
    assert result.status == "COMPLETE"
    assert result.failure_reasons == ()


class _FailingObserver:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.failures: list[datetime] = []

    def observe(self, *, preflight: object, now: datetime) -> None:
        del preflight, now
        raise self.error

    def record_failure(self, *, observed_at: datetime) -> None:
        self.failures.append(observed_at)


def _observe_and_capture(error: Exception) -> tuple[list[dict[str, Any]], _FailingObserver]:
    lines: list[str] = []
    observer = _FailingObserver(error)
    with execution_diagnostics.cycle(lines.append):
        _observe_shadow(
            runtime=SimpleNamespace(shadow_observer=observer),  # type: ignore[arg-type]
            preflight=object(),  # type: ignore[arg-type]
            now=NOW,
        )
    records = [json.loads(line) for line in lines]
    return (
        [item for item in records if item.get("stage") == "cycle_research_observation"],
        observer,
    )


def test_ps_090_worker_logs_sanitized_shadow_failure_and_still_records_audit() -> None:
    error = ShadowObservationFailedClosed(("SIP_TRADES_UNORDERED", "SHADOW_NO_OBSERVATION"))
    records, observer = _observe_and_capture(error)

    assert observer.failures == [NOW]
    assert len(records) == 1
    record = records[0]
    assert record["event_type"] == "execution_diagnostic"
    assert record["reason"] == "VALIDATION_FAILED"
    assert record["shadow_failure_codes"] == ["SHADOW_NO_OBSERVATION", "SIP_TRADES_UNORDERED"]
    assert record["exception_type"].endswith("ShadowObservationFailedClosed")
    assert "failed closed" not in json.dumps(record)
    # Health tooling parses it as an ordinary diagnostic, never as a cycle report.
    assert sanitize_execution_diagnostic(record) is not None


def test_ps_090_untyped_shadow_exception_never_leaks_its_message() -> None:
    secret = "https://data.alpaca.markets/v2?apikey=SECRET-123 payload={'ap': 1}"
    records, observer = _observe_and_capture(RuntimeError(secret))

    assert observer.failures == [NOW]
    assert len(records) == 1
    assert records[0]["shadow_failure_codes"] == ["SHADOW_OBSERVER_EXCEPTION"]
    assert records[0]["exception_type"] == "builtins.RuntimeError"
    assert "SECRET" not in json.dumps(records[0])


def test_ps_090_forged_reason_codes_are_dropped() -> None:
    class _Forged(Exception):
        reason_codes = ("ok_lower", "SIP_TRADES_UNORDERED apikey=1", "X" * 80, 7)

    records, _ = _observe_and_capture(_Forged())
    assert records[0]["shadow_failure_codes"] == ["SHADOW_OBSERVER_EXCEPTION"]


def test_ps_090_shadow_failure_logging_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    original = execution_diagnostics._write

    def broken(record: dict[str, object]) -> None:
        if record.get("stage") == "cycle_research_observation":
            raise OSError("log sink down")
        original(record)

    monkeypatch.setattr(execution_diagnostics, "_write", broken)
    records, observer = _observe_and_capture(RuntimeError("x"))
    assert records == []
    assert observer.failures == [NOW]

    # Outside a worker cycle there is no context: a no-op, never an error.
    execution_diagnostics.shadow_evidence_failed(RuntimeError("x"))


def test_ps_090_adapter_raises_typed_failure_with_runner_reasons() -> None:
    class _Runner:
        def __init__(self, result: ShadowObservationCycleResult) -> None:
            self.result = result

        def run(self, *, now: datetime, worker: object) -> ShadowObservationCycleResult:
            del now, worker
            return self.result

    class _Preflight:
        def __getattr__(self, name: str) -> object:
            return "c" * 64 if name == "checkpoint_hash" else True

    for result, expected in (
        (
            ShadowObservationCycleResult(
                status="FAILED_CLOSED", failure_reasons=("SIP_QUOTES_UNORDERED",)
            ),
            ("SIP_QUOTES_UNORDERED",),
        ),
        (
            ShadowObservationCycleResult(status="FAILED_CLOSED"),
            ("SHADOW_FAILED_CLOSED_UNCLASSIFIED",),
        ),
    ):
        adapter = PostgresShadowObservationAdapter(
            runner=_Runner(result),  # type: ignore[arg-type]
            failure_sink=object(),  # type: ignore[arg-type]
        )
        with pytest.raises(ShadowObservationFailedClosed) as raised:
            adapter.observe(preflight=_Preflight(), now=NOW)  # type: ignore[arg-type]
        assert raised.value.reason_codes == expected
