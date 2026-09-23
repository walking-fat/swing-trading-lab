"""Bounded proactive renewal; never extend old evidence or hard deadlines."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from test_paper_exit_observation import NOW, Broker, Events, Market, _plan, _source

from scripts.cloud_healthcheck import sanitize_execution_diagnostic
from swing_trading_assistant import execution_diagnostics as diagnostics
from swing_trading_assistant.exit_capabilities import _deadline_sources
from swing_trading_assistant.paper_exit_observation import (
    PaperExitSlowFactsCache,
    _slow_facts_expiry,
    _slow_facts_expiry_sources,
    _SlowFacts,
    _SlowFactsKey,
)


def prepared():
    cache = PaperExitSlowFactsCache()
    source = _source(Broker(_plan()), Market(), Events(), slow_cache=cache)
    args = dict(symbol="AAPL", calendar_start=NOW.date(), calendar_end=NOW.date(), entry_fills=())
    key = _SlowFactsKey("AAPL", NOW.date(), NOW.date(), None)
    original = _SlowFacts((), None, None, False, NOW, NOW + timedelta(minutes=5))
    cache.replace(key, original)
    return source, cache, key, original, args


@pytest.mark.parametrize("elapsed,expected", [(254, 0), (255, 1), (299, 1)])
def test_one_early_refresh_at_headroom_boundary(elapsed, expected):
    source, cache, key, original, args = prepared()
    calls = []

    def read(**kwargs):
        calls.append(kwargs["now"])
        return replace(original, refreshed_at=kwargs["now"],
                       expires_at=kwargs["now"] + timedelta(minutes=5))

    source._read_slow_facts = read
    now = NOW + timedelta(seconds=elapsed)
    result = source._slow_facts(**args, now=now)
    assert len(calls) == expected
    assert source._slow_facts(**args, now=now) is result
    assert len(calls) == expected
    assert result.expires_at == (now if expected else NOW) + timedelta(minutes=5)


def test_failed_early_refresh_retains_original_and_does_not_loop():
    source, cache, key, original, args = prepared()
    calls = []

    def fail(**kwargs):
        calls.append(kwargs["now"])
        return None

    source._read_slow_facts = fail
    for elapsed in (255, 270, 299):
        assert source._slow_facts(**args, now=NOW + timedelta(seconds=elapsed)) is original
    assert len(calls) == 1
    assert source._slow_facts(**args, now=original.expires_at) is None
    assert len(calls) == 2
    assert key not in cache._values and key not in cache._early_attempts
    assert original.expires_at == NOW + timedelta(minutes=5)


def test_expired_keys_cannot_leak_early_attempt_registry():
    _, cache, key, original, _ = prepared()
    for i in range(cache.MAX_ENTRIES * 2):
        item = replace(key, symbol=f"S{i}")
        cache.replace(item, original)
        assert cache.reserve_early_refresh(item, original)
        assert cache.current(item, original.expires_at) is None
    assert not cache._early_attempts
    assert cache.current(key, NOW - timedelta(seconds=1)) is None


def test_hard_event_boundary_cannot_be_refreshed_away():
    source, cache, key, original, args = prepared()
    before = NOW.replace(hour=19, minute=44, second=30)
    original = replace(original, refreshed_at=before,
                       expires_at=_slow_facts_expiry((), before))
    cache.replace(key, original)
    calls = []
    source._read_slow_facts = lambda **kwargs: calls.append(kwargs)
    assert source._slow_facts(**args, now=before + timedelta(seconds=1)) is original
    assert not calls
    assert _slow_facts_expiry_sources((), before) == ("BOUND_EVENT_CUTOFF",)


def test_nominal_refresh_count_is_bounded():
    source, _, _, original, args = prepared()
    calls = []

    def read(**kwargs):
        calls.append(kwargs["now"])
        return replace(original, refreshed_at=kwargs["now"],
                       expires_at=kwargs["now"] + timedelta(minutes=5))

    source._read_slow_facts = read
    for elapsed in range(0, 3600, 30):
        source._slow_facts(**args, now=NOW + timedelta(seconds=elapsed))
    assert len(calls) == 13  # 270-second polling cadence; no per-tick provider loop.


def test_deadline_ties_and_source_clocks_survive_host_sanitizing():
    lines = []
    until = NOW + timedelta(seconds=120)
    sources = _deadline_sources(until, until, until, NOW, 1)
    assert set(sources) == {"BOUND_EVENT_CONTEXT", "BOUND_SESSION_CLOSE", "BOUND_BROKER_AGE"}
    with diagnostics.cycle(lines.append):
        diagnostics.slow_facts_evidence("AAPL", NOW, until, NOW,
                                       timedelta(seconds=45), "SLOW_REFRESH_SUCCESS")
        for source in (*sources, "BOUND_SLOW_TTL", "BOUND_EVENT_CUTOFF", "BOUND_POST_CLOSE"):
            diagnostics.capability_deadline("AAPL", source, until, NOW)
    raw = [json.loads(line) for line in lines
           if json.loads(line).get("event_type") == "execution_diagnostic"
           and json.loads(line).get("reason", "").startswith(("SLOW_", "BOUND_"))]
    clean = [sanitize_execution_diagnostic(item) for item in raw]
    assert len(clean) == 7 and all(item is not None for item in clean)
    assert clean[0]["source_refreshed_at"] == NOW.isoformat()
    assert clean[0]["source_expires_at"] == until.isoformat()
    assert clean[0]["headroom_ms"] == 45000
    assert all(item["remaining_ms"] == 120000 for item in clean)
