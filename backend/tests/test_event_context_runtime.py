from dataclasses import replace

from test_plan_only_runtime import NOW, FakeRepository, _factory, _settings


class _BrokenContext:
    def __init__(self):
        self.calls = 0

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
