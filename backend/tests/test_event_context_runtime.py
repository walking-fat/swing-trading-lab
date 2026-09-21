from dataclasses import replace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from test_plan_only_runtime import NOW, FakeRepository, _factory, _settings

from swing_trading_assistant.event_context_repository import (
    EventContextPlanner,
    PostgresEventContextRepository,
)


class _BrokenContext:
    def __init__(self):
        self.calls = 0
        self.closed = False

    def close(self):
        self.closed = True

    def collect(self, **kwargs):
        self.calls += 1
        raise RuntimeError("optional source unavailable")


def test_optional_event_failure_does_not_change_publication_or_health():
    factory, *_ = _factory()
    runner = factory.create_plan_only(_settings())
    context = _BrokenContext()
    runner._event_context = context
    runner._settings = replace(_settings(), event_context_enabled=True)
    result = runner.run_cycle(now=NOW)
    assert context.calls == 1
    assert context.closed
    assert not result.unresolved_failure and not result.submission_attempted


def test_already_processed_session_can_collect_optional_context_once_per_reservation():
    repository = FakeRepository(durable_processed=True)
    factory, *_ = _factory(repository=repository)
    runner = factory.create_plan_only(_settings())
    context = _BrokenContext()
    runner._event_context = context
    runner._settings = replace(_settings(), event_context_enabled=True)
    result = runner.run_cycle(now=NOW)
    assert result.already_processed
    assert context.calls == 1 and not result.unresolved_failure
    assert context.closed


def test_event_context_disposes_owned_engine():
    engine = create_engine("sqlite://")
    engine.dispose = Mock(wraps=engine.dispose)
    planner = EventContextPlanner(PostgresEventContextRepository(sessionmaker(engine)), Mock())
    planner.close()
    engine.dispose.assert_called_once_with()


def test_event_context_closes_even_if_other_cleanup_fails():
    factory, *_ = _factory(repository=FakeRepository(durable_processed=True))
    runner = factory.create_plan_only(_settings())
    context = _BrokenContext()
    runner._event_context = context
    runner._cancellation_study = Mock()
    runner._cancellation_study.close.side_effect = RuntimeError("cleanup failed")
    with pytest.raises(RuntimeError, match="cleanup failed"):
        runner.run_cycle(now=NOW)
    assert context.closed
