"""W-03: the Champion planner freezes canonical sectors and gates with the claim's rule."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from test_champion_workflow import (
    FakeRepository,
    FakeSource,
    _candidate_response,
    _sensor_response,
    _sessions_ending,
)

from swing_trading_assistant.paper_universe import SECTOR_POLICY_EFFECTIVE_SESSION
from swing_trading_assistant.persistence.champion import _evaluation_snapshot
from swing_trading_assistant.planning import PortfolioSnapshot
from swing_trading_assistant.portfolio_policy import HoldingsPolicyDecision
from swing_trading_assistant.sector_classification import (
    CLASSIFIED,
    SectorClassification,
)
from swing_trading_assistant.workflows import ChampionDailyWorkflow
from swing_trading_assistant.workflows.champion_daily import ChampionRunSummary

SHA = "ab" * 32
SECTORS = {
    "TEST": SectorClassification(
        "TEST", "core_technology", "xlk", CLASSIFIED, source_sha256=SHA,
        fetch_date=date(2026, 10, 12), classified_session=date(2026, 10, 12),
    ),
    "TWIN": SectorClassification("TWIN", "dynamic_candidate", "unknown", "UNKNOWN"),
}
BUCKETS = {"TEST": "core_technology", "TWIN": "dynamic_candidate"}


def _run(
    signal_session: date, *, sectors: bool = True
) -> tuple[ChampionRunSummary, FakeRepository, list[dict[str, object]]]:
    calls: list[dict[str, object]] = []

    class Gate:
        def holdings_policy_decision(self, **values: object) -> HoldingsPolicyDecision:
            calls.append(values)
            return HoldingsPolicyDecision(held_symbols=frozenset(), blocked={})

    all_sessions = _sessions_ending(signal_session)
    history = all_sessions[:252]
    source = FakeSource({
        **{symbol: _sensor_response(symbol, history) for symbol in ("SPY", "QQQ", "XLK")},
        "TEST": _candidate_response("TEST", history),
        "TWIN": _candidate_response("TWIN", history),
    })
    repository = FakeRepository()
    summary = ChampionDailyWorkflow(source, repository).run(
        symbols=("TWIN", "TEST"),
        universe_version="core-test-v1",
        universe_buckets=BUCKETS,
        history_sessions=history,
        activation_sessions=(all_sessions[252], all_sessions[253]),
        portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
        now=history[-1].close_at + timedelta(minutes=20),
        holdings_policy=Gate(),
        **({"universe_sectors": SECTORS} if sectors else {}),
    )
    return summary, repository, calls


def _snapshots(repository: FakeRepository) -> dict[str, dict[str, object]]:
    return {
        str(outcome["symbol"]): _evaluation_snapshot(
            outcome["evaluation"], outcome["bars"], outcome["regime"],  # type: ignore[arg-type]
            str(outcome["evaluation_status"]),
        )
        for outcome in repository.outcomes
    }


def test_sector_policy_session_freezes_the_sector_in_each_evaluation() -> None:
    summary, repository, calls = _run(SECTOR_POLICY_EFFECTIVE_SESSION)
    assert summary.sector_policy_active
    snapshot = _snapshots(repository)["TEST"]
    selection = snapshot["portfolio_selection"]
    universe = snapshot["features"]["universe"]  # type: ignore[index]
    assert selection["canonical_sector"] == "xlk"  # type: ignore[index]
    assert selection["positions_per_sector"] == 5  # type: ignore[index]
    assert universe["sector"]["source_sha256"] == SHA
    assert universe["sector"]["fetch_date"] == "2026-10-12"
    # The publication gate gets the to-be-frozen sectors (claimgate principle).
    assert calls[0]["candidate_sectors"] == {"TEST": "xlk"}
    assert summary.sector_policy_delta is not None


def test_effective_session_follows_five_recorded_delta_sessions() -> None:
    assert date(2026, 10, 13) == SECTOR_POLICY_EFFECTIVE_SESSION


def test_sessions_before_the_effective_session_keep_identical_decisions() -> None:
    before = SECTOR_POLICY_EFFECTIVE_SESSION - timedelta(days=1)
    with_sectors, repository, calls = _run(before)
    without_sectors, legacy_repository, _ = _run(before, sectors=False)
    assert not with_sectors.sector_policy_active
    assert _snapshots(repository) == _snapshots(legacy_repository)
    assert with_sectors.published_plan_hashes == without_sectors.published_plan_hashes
    assert "candidate_sectors" not in calls[0]
    # ...but the dry-run delta is still measured for the session.
    assert with_sectors.sector_policy_delta is not None
    assert with_sectors.sector_policy_delta.legacy_selected == (
        with_sectors.sector_policy_delta.sector_selected
    )
    assert without_sectors.sector_policy_delta is None
