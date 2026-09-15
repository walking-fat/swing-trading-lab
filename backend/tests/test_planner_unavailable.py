from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from swing_trading_assistant.providers import (
    MassiveDailyBarsResponse,
    MassiveError,
    MassiveTickerProfileUnavailable,
    MassiveTickerProfileUnavailableEvidence,
    MassiveTickerReferenceResponse,
)
from swing_trading_assistant.universe_enrichment import (
    UniverseEnrichmentWorkItem,
    UniverseNominationProfileUnavailable,
)
from swing_trading_assistant.worker import run_worker_cycle
from tests.test_plan_only_runtime import (
    NOW,
    FakeAlpacaCalendar,
    FakeMassive,
    FakeRepository,
    FakeShadowCloseCoordinator,
    _calendar,
    _factory,
    _settings,
)

SESSION = NOW.date() - timedelta(days=1)


class NominationRepository(FakeRepository):
    """In-memory durable boundary; real conflict/session contracts have PG tests."""

    def __init__(self, symbols: tuple[str, ...], *, persistence_failure: str = "") -> None:
        super().__init__()
        self.symbols = symbols
        self.persistence_failure = persistence_failure
        self.work: dict[date, tuple[UniverseEnrichmentWorkItem, ...]] = {}
        self.dispositions: dict[tuple[date, str], UniverseNominationProfileUnavailable] = {}
        self.assessments: dict[tuple[date, str], Any] = {}
        self.events: list[tuple[str, str]] = []

    def has_processed_discovery(self, **values: object) -> bool:
        return True

    def _pending(self, session: date) -> tuple[UniverseEnrichmentWorkItem, ...]:
        if session not in self.work:
            self.work[session] = tuple(
                UniverseEnrichmentWorkItem(uuid4(), symbol, session) for symbol in self.symbols
            )
        return tuple(
            item for item in self.work[session]
            if (session, item.symbol) not in self.dispositions
            and (session, item.symbol) not in self.assessments
        )

    def pending_universe_enrichments(self, **values: Any) -> tuple[UniverseEnrichmentWorkItem, ...]:
        return self._pending(values["signal_session"])[:values["limit"]]

    def count_pending_universe_enrichments(self, **values: Any) -> int:
        return len(self._pending(values["signal_session"]))

    def persist_universe_unavailability(self, **values: Any) -> bool:
        disposition = values["disposition"]
        self.events.append(("persist-unavailable", disposition.symbol))
        if self.persistence_failure == "false":
            return False
        if self.persistence_failure == "exception":
            raise RuntimeError("Unavailable evidence persistence failed")
        self.dispositions[(disposition.signal_session, disposition.symbol)] = disposition
        return True

    def persist_universe_assessment(self, **values: Any) -> bool:
        assessment = values["assessment"]
        assert assessment.eligible and not assessment.executable
        self.events.append(("persist-assessment", assessment.symbol))
        self.assessments[(assessment.signal_session, assessment.symbol)] = assessment
        return True

    def resolve_paper_research_universe(self, **values: Any):  # type: ignore[no-untyped-def]
        base = super().resolve_paper_research_universe(**values)
        # Keep the existing two-symbol fake workflow; production selection is tested in PG.
        unavailable = tuple(
            {"symbol": symbol, "status": item.status}
            for (session, symbol), item in self.dispositions.items()
            if session == values["signal_session"]
        )
        return replace(base, unavailable_nominations=unavailable)


class NominationMassive(FakeMassive):
    def __init__(self, repository: NominationRepository, *, unavailable: frozenset[str],
                 other_error: bool = False) -> None:
        super().__init__()
        self.repository = repository
        self.unavailable = unavailable
        self.other_error = other_error

    def ticker_reference_response(
        self, symbol: str, *, as_of: date,
    ) -> MassiveTickerReferenceResponse:
        self.repository.events.append(("profile", symbol))
        if symbol in self.unavailable:
            if self.other_error:
                raise MassiveError("Massive ticker-profile request failed with HTTP 429.")
            raise MassiveTickerProfileUnavailable(
                MassiveTickerProfileUnavailableEvidence(symbol, as_of, NOW)
            )
        result = {
            "ticker": symbol, "type": "CS", "active": True,
            "market": "stocks", "locale": "us", "currency_name": "USD",
        }
        return MassiveTickerReferenceResponse(symbol, "OK", result, {"results": result})

    def daily_bars_response(self, symbol: str, start: date, end: date) -> MassiveDailyBarsResponse:
        self.repository.events.append(("bars", symbol))
        assert symbol not in self.unavailable, "A failed profile must never fabricate/read history"
        rows = tuple(
            {
                "t": int(datetime.combine(start + timedelta(days=index), datetime.min.time(),
                                          tzinfo=UTC).replace(hour=20).timestamp() * 1000),
                "o": 100, "h": 102, "l": 99, "c": 101, "v": 600_000,
            }
            for index in range((end - start).days + 1)
        )
        return MassiveDailyBarsResponse(symbol, "OK", rows, {"status": "OK", "results": list(rows)})


def _harness(monkeypatch: pytest.MonkeyPatch, repository: NominationRepository,
             *, other_error: bool = False, day_offset: int = 0):  # type: ignore[no-untyped-def]
    shadow = FakeShadowCloseCoordinator()
    factory, _, _, arms, workflow = _factory(repository=repository, shadow=shadow)
    clients: list[NominationMassive] = []

    def build_massive(*args: object) -> NominationMassive:
        client = NominationMassive(repository, unavailable=frozenset({"ZZZTS"}),
                                   other_error=other_error)
        clients.append(client)
        return client

    monkeypatch.setattr(factory, "_massive_builder", build_massive)
    if day_offset:
        class ShiftedCalendar(FakeAlpacaCalendar):
            def calendar(self, start: date, end: date) -> list[dict[str, Any]]:
                return [{**row, "date": (date.fromisoformat(row["date"])
                                         + timedelta(days=day_offset)).isoformat()}
                        for row in _calendar()]

        monkeypatch.setattr(factory, "_alpaca_builder", lambda *args, **kwargs: ShiftedCalendar())
    return factory, workflow, shadow, clients, arms


@pytest.mark.parametrize("symbols", [("ZZZTS", "IREN", "AGG"), ("IREN", "ZZZTS", "AGG")])
def test_first_or_middle_profile_404_does_not_starve_later_work(
    monkeypatch: pytest.MonkeyPatch, symbols: tuple[str, ...],
) -> None:
    repository = NominationRepository(symbols)
    factory, workflow, shadow, clients, arms = _harness(monkeypatch, repository)
    report = run_worker_cycle(settings=replace(_settings(), universe_discovery_enabled=True),
                              factory=factory, now=NOW)

    assert report.status == "PLAN_ONLY_COMPLETE"
    assert report.discovery_assessed == 2
    assert report.discovery_pending == 0
    assert report.planner_nomination_coverage_complete is False
    assert report.submission_attempted is False and arms == [False]
    assert list(repository.assessments) == [
        (SESSION, symbol) for symbol in symbols if symbol != "ZZZTS"
    ]
    assert (repository.events.index(("persist-unavailable", "ZZZTS"))
            < repository.events.index(("profile", "AGG")))
    assert ("bars", "ZZZTS") not in repository.events
    unavailable = repository.dispositions[(SESSION, "ZZZTS")]
    assert unavailable.evidence_complete is False and unavailable.processing_complete is True
    assert unavailable.eligible is False and unavailable.executable is False
    assert workflow.run_count == 1 and shadow.calls == []
    assert all(client.closed for client in clients)


@pytest.mark.parametrize("persistence_failure", ["false", "exception"])
def test_unavailable_persistence_failure_blocks_before_next_nomination(
    monkeypatch: pytest.MonkeyPatch, persistence_failure: str,
) -> None:
    repository = NominationRepository(("ZZZTS", "IREN"), persistence_failure=persistence_failure)
    factory, workflow, shadow, clients, _ = _harness(monkeypatch, repository)
    report = run_worker_cycle(settings=replace(_settings(), universe_discovery_enabled=True),
                              factory=factory, now=NOW)
    assert report.status == "FAILED_CLOSED"
    assert repository.events == [("profile", "ZZZTS"), ("persist-unavailable", "ZZZTS")]
    assert not repository.dispositions and not repository.assessments
    assert repository.runtime_state.outcome == "FAILURE"
    assert workflow.run_count == 0 and shadow.calls == []
    assert all(client.closed for client in clients)


def test_non404_provider_failure_is_not_swallowed_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = NominationRepository(("ZZZTS", "IREN"))
    factory, workflow, shadow, _, _ = _harness(monkeypatch, repository, other_error=True)
    report = run_worker_cycle(settings=replace(_settings(), universe_discovery_enabled=True),
                              factory=factory, now=NOW)
    assert report.status == "FAILED_CLOSED"
    assert repository.events == [("profile", "ZZZTS")]
    assert not repository.dispositions and not repository.assessments
    assert repository.runtime_state.outcome == "FAILURE"
    assert workflow.run_count == 0 and shadow.calls == []


def test_mixed_bounded_batch_survives_restart_without_refetching_terminal_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = NominationRepository(("ZZZTS", *(f"D{index:03d}" for index in range(11))))
    settings = replace(_settings(), universe_discovery_enabled=True)
    factory, workflow, shadow, _, _ = _harness(monkeypatch, repository)
    first = run_worker_cycle(settings=settings, factory=factory, now=NOW)
    assert first.discovery_assessed == 9 and first.discovery_pending == 2
    assert workflow.run_count == 0 and shadow.calls == []
    assert len([event for event in repository.events if event[0] == "profile"]) == 10

    restarted, workflow, shadow, _, _ = _harness(monkeypatch, repository)
    second = run_worker_cycle(settings=settings, factory=restarted, now=NOW + timedelta(minutes=1))
    assert second.status == "PLAN_ONLY_COMPLETE"
    assert second.discovery_assessed == 2 and second.discovery_pending == 0
    assert second.planner_nomination_coverage_complete is False
    assert repository.events.count(("profile", "ZZZTS")) == 1
    assert len(repository.assessments) == 11 and len(repository.dispositions) == 1
    assert workflow.run_count == 1 and shadow.calls == []

    repository.durable_processed = True
    cold, workflow, shadow, _, _ = _harness(monkeypatch, repository)
    third = run_worker_cycle(settings=settings, factory=cold, now=NOW + timedelta(minutes=2))
    assert third.planner_nomination_coverage_complete is False
    assert third.discovery_assessed == 0
    assert repository.events.count(("profile", "ZZZTS")) == 1
    assert workflow.run_count == 0 and shadow.calls == []


def test_next_signal_session_can_assess_previously_unavailable_symbol_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = NominationRepository(("ZZZTS", "IREN"))
    settings = replace(_settings(), universe_discovery_enabled=True)
    factory, _, _, _, _ = _harness(monkeypatch, repository)
    run_worker_cycle(settings=settings, factory=factory, now=NOW)
    original = repository.dispositions[(SESSION, "ZZZTS")]
    tomorrow, _, _, _, _ = _harness(monkeypatch, repository, day_offset=1)
    report = run_worker_cycle(settings=settings, factory=tomorrow, now=NOW + timedelta(days=1))
    assert report.status == "PLAN_ONLY_COMPLETE"
    assert report.discovery_assessed == 1
    assert repository.events.count(("profile", "ZZZTS")) == 2
    assert repository.dispositions[(SESSION, "ZZZTS")] is original
    assert (SESSION + timedelta(days=1), "ZZZTS") in repository.dispositions
