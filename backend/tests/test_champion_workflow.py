import unittest
import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from swing_trading_assistant.ingestion import MarketSession
from swing_trading_assistant.persistence import PersistedOutcome
from swing_trading_assistant.persistence.champion import _evaluation_snapshot
from swing_trading_assistant.planning import PortfolioSnapshot
from swing_trading_assistant.portfolio_policy import HoldingsPolicyDecision
from swing_trading_assistant.providers import MassiveDailyBarsResponse
from swing_trading_assistant.strategy.champion_v1 import Evaluation
from swing_trading_assistant.workflows import ChampionDailyWorkflow
from swing_trading_assistant.workflows.champion_daily import ChampionRunSummary

NEW_YORK = ZoneInfo("America/New_York")


def _sessions(count: int = 254) -> tuple[MarketSession, ...]:
    result = []
    start = date(2025, 1, 2)
    for index in range(count):
        session_date = start + timedelta(days=index)
        result.append(
            MarketSession(
                session_date,
                datetime.combine(session_date, time(9, 30), NEW_YORK).astimezone(UTC),
                datetime.combine(session_date, time(16, 0), NEW_YORK).astimezone(UTC),
            )
        )
    return tuple(result)


def _raw(
    session: MarketSession,
    open_: Decimal,
    high: Decimal,
    low: Decimal,
    close: Decimal,
    volume: Decimal = Decimal("10000000"),
) -> dict[str, object]:
    provider_time = datetime.combine(session.session_date, time(0), NEW_YORK).astimezone(UTC)
    return {
        "t": int(provider_time.timestamp() * 1000),
        "o": str(open_),
        "h": str(high),
        "l": str(low),
        "c": str(close),
        "v": str(volume),
    }


def _sensor_response(symbol: str, sessions: tuple[MarketSession, ...]) -> MassiveDailyBarsResponse:
    rows = []
    for index, session in enumerate(sessions):
        close = Decimal("100") + Decimal(index) * Decimal("0.5")
        rows.append(_raw(session, close - 1, close + 1, close - 2, close))
    return MassiveDailyBarsResponse(symbol, "OK", tuple(rows), {"status": "OK", "results": rows})


def _candidate_response(
    symbol: str, sessions: tuple[MarketSession, ...]
) -> MassiveDailyBarsResponse:
    rows = []
    for index, session in enumerate(sessions[:-6]):
        close = Decimal("100") + Decimal(index) * Decimal("0.5")
        rows.append(
            _raw(
                session,
                close - Decimal("0.4"),
                close + Decimal("0.8"),
                close - Decimal("0.8"),
                close,
            )
        )
    fixtures = (
        ("207", "220", "206", "216"),
        ("215", "218", "214", "216"),
        ("214", "216", "211", "213"),
        ("212", "214", "208", "212"),
        ("211", "215", "210", "213"),
        ("212", "217", "211", "216"),
    )
    for session, values in zip(sessions[-6:], fixtures, strict=True):
        rows.append(_raw(session, *(Decimal(value) for value in values)))
    return MassiveDailyBarsResponse(symbol, "OK", tuple(rows), {"status": "OK", "results": rows})


class FakeSource:
    def __init__(self, responses: dict[str, MassiveDailyBarsResponse]) -> None:
        self.responses = responses

    def daily_bars_response(self, symbol: str, start: date, end: date) -> MassiveDailyBarsResponse:
        return self.responses[symbol]


class FakeRepository:
    def __init__(self) -> None:
        self.outcomes: list[dict[str, object]] = []
        self.sensors: list[str] = []

    def persist_sensor_data(self, **values: object) -> bool:
        self.sensors.append(str(values["symbol"]))
        return True

    def persist_outcome(self, **values: object) -> PersistedOutcome:
        self.outcomes.append(values)
        return PersistedOutcome(uuid.uuid4(), None, None, True, values["plan"] is not None)

    def persist_matured_shadow_outcomes(self, **_: object) -> int:
        return 7


class ChampionWorkflowTest(unittest.TestCase):
    def test_vertical_slice_publishes_one_plan_without_submission(self) -> None:
        all_sessions = _sessions()
        history = all_sessions[:252]
        source = FakeSource(
            {
                "SPY": _sensor_response("SPY", history),
                "QQQ": _sensor_response("QQQ", history),
                "XLK": _sensor_response("XLK", history),
                "TEST": _candidate_response("TEST", history),
                "TWIN": _candidate_response("TWIN", history),
                "FLAT": MassiveDailyBarsResponse(
                    "FLAT",
                    "OK",
                    tuple(
                        _raw(session, Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"))
                        for session in history
                    ),
                    {"status": "OK"},
                ),
            }
        )
        repository = FakeRepository()
        summary = ChampionDailyWorkflow(source, repository).run(
            symbols=("TWIN", "TEST", "FLAT"),
            universe_version="core-test-v1",
            history_sessions=history,
            activation_sessions=(all_sessions[252], all_sessions[253]),
            portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            now=history[-1].close_at + timedelta(minutes=20),
        )
        self.assertEqual(summary.shadow_outcomes_matured, 7)
        self.assertEqual(repository.sensors, ["SPY", "QQQ", "XLK"])
        self.assertEqual(summary.evaluated, 3)
        self.assertEqual(summary.accepted, 2)
        self.assertEqual(summary.rejected, 1)
        self.assertEqual(summary.capacity_skipped, 1)
        self.assertEqual(summary.published_plan_symbol, "TEST")
        self.assertFalse(summary.submission_attempted)
        plans = [outcome["plan"] for outcome in repository.outcomes if outcome["plan"]]
        self.assertEqual(len(plans), 1)
        candidate_statuses = {
            str(outcome["symbol"]): str(outcome["evaluation_status"])
            for outcome in repository.outcomes
            if outcome["symbol"] != "FLAT"
        }
        self.assertEqual(
            candidate_statuses,
            {"TEST": "ACCEPTED", "TWIN": "CAPACITY_SKIPPED"},
        )
        for outcome in repository.outcomes:
            evaluation = outcome["evaluation"]
            self.assertIsInstance(evaluation, Evaluation)
            self.assertEqual(evaluation.decision_snapshot["universe"]["listing_sessions"], 252)
            self.assertEqual(evaluation.decision_snapshot["universe"]["version"], "core-test-v1")
            if evaluation.candidate is not None:
                persisted_snapshot = _evaluation_snapshot(
                    evaluation,
                    outcome["bars"],
                    outcome["regime"],
                    str(outcome["evaluation_status"]),
                )
                self.assertIn("portfolio_selection", persisted_snapshot)
                self.assertNotIn("portfolio_selection", persisted_snapshot["features"])

    def _run_with_held(
        self, held: frozenset[str]
    ) -> tuple[ChampionRunSummary, FakeRepository]:
        all_sessions = _sessions()
        history = all_sessions[:252]
        source = FakeSource(
            {
                "SPY": _sensor_response("SPY", history),
                "QQQ": _sensor_response("QQQ", history),
                "XLK": _sensor_response("XLK", history),
                "TEST": _candidate_response("TEST", history),
                "TWIN": _candidate_response("TWIN", history),
            }
        )
        repository = FakeRepository()
        summary = ChampionDailyWorkflow(source, repository).run(
            symbols=("TWIN", "TEST"),
            universe_version="core-test-v1",
            history_sessions=history,
            activation_sessions=(all_sessions[252], all_sessions[253]),
            portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            now=history[-1].close_at + timedelta(minutes=20),
            held_symbols=held,
        )
        return summary, repository

    def test_symbol_with_active_plan_is_not_published_again(self) -> None:
        summary, repository = self._run_with_held(frozenset({"TEST"}))

        self.assertIsNone(summary.published_plan_symbol)
        self.assertEqual(summary.published_plan_symbols, ())
        self.assertEqual([o for o in repository.outcomes if o["plan"] is not None], [])
        by_symbol = {str(o["symbol"]): o for o in repository.outcomes}
        # The evaluation record is kept; only the plan is withheld.
        self.assertEqual(by_symbol["TEST"]["evaluation_status"], "CAPACITY_SKIPPED")
        test_evaluation = by_symbol["TEST"]["evaluation"]
        assert isinstance(test_evaluation, Evaluation)
        selection = test_evaluation.decision_snapshot["portfolio_selection"]
        self.assertIs(selection["selected"], False)
        self.assertIsNone(selection["selection_rank"])
        self.assertEqual(selection["reason_codes"], ["SAME_SYMBOL_ACTIVE_PLAN"])
        # A non-held symbol's selection outcome is unchanged by the hold.
        twin_evaluation = by_symbol["TWIN"]["evaluation"]
        assert isinstance(twin_evaluation, Evaluation)
        twin = twin_evaluation.decision_snapshot["portfolio_selection"]
        self.assertEqual(by_symbol["TWIN"]["evaluation_status"], "CAPACITY_SKIPPED")
        self.assertNotIn("SAME_SYMBOL_ACTIVE_PLAN", twin["reason_codes"])
        self.assertEqual(summary.capacity_skipped, 2)

    def _run_with_gate(
        self, decision: HoldingsPolicyDecision, *, held: frozenset[str] = frozenset()
    ) -> tuple[ChampionRunSummary, FakeRepository, list[dict[str, object]]]:
        calls: list[dict[str, object]] = []

        class Gate:
            def holdings_policy_decision(self, **values: object) -> HoldingsPolicyDecision:
                calls.append(values)
                return decision

        all_sessions = _sessions()
        history = all_sessions[:252]
        source = FakeSource(
            {
                "SPY": _sensor_response("SPY", history),
                "QQQ": _sensor_response("QQQ", history),
                "XLK": _sensor_response("XLK", history),
                "TEST": _candidate_response("TEST", history),
                "TWIN": _candidate_response("TWIN", history),
            }
        )
        repository = FakeRepository()
        summary = ChampionDailyWorkflow(source, repository).run(
            symbols=("TWIN", "TEST"),
            universe_version="core-test-v1",
            history_sessions=history,
            activation_sessions=(all_sessions[252], all_sessions[253]),
            portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            now=history[-1].close_at + timedelta(minutes=20),
            held_symbols=held,
            holdings_policy=Gate(),
        )
        return summary, repository, calls

    def test_ps_081_plan_the_claim_would_block_is_not_published_and_recorded(self) -> None:
        baseline, _ = self._run_with_held(frozenset())
        summary, repository, calls = self._run_with_gate(
            HoldingsPolicyDecision(
                held_symbols=frozenset(),
                blocked={"TEST": ("PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",)},
            )
        )

        # The gate sees exactly the ranked selection, with the claim's evidence.
        self.assertEqual(len(calls), 1)
        candidates = calls[0]["candidates"]
        assert isinstance(candidates, tuple)
        self.assertEqual([plan.symbol for plan, _ in candidates], ["TEST"])
        self.assertEqual(candidates[0][0].decision_hash, baseline.published_plan_hash)
        self.assertEqual(candidates[0][1].symbol, "TEST")
        self.assertEqual(len(candidates[0][1].closes), 252)

        self.assertEqual(summary.published_plan_symbols, ())
        self.assertEqual([o for o in repository.outcomes if o["plan"] is not None], [])
        by_symbol = {str(o["symbol"]): o for o in repository.outcomes}
        self.assertEqual(by_symbol["TEST"]["evaluation_status"], "CAPACITY_SKIPPED")
        test_evaluation = by_symbol["TEST"]["evaluation"]
        assert isinstance(test_evaluation, Evaluation)
        selection = test_evaluation.decision_snapshot["portfolio_selection"]
        self.assertIs(selection["selected"], False)
        self.assertIsNone(selection["selection_rank"])
        self.assertEqual(
            selection["reason_codes"],
            ["PORTFOLIO_HOLDINGS_POLICY_BLOCKED", "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT"],
        )
        # No limit changes and no promotion: TWIN keeps its own selection outcome.
        twin_evaluation = by_symbol["TWIN"]["evaluation"]
        assert isinstance(twin_evaluation, Evaluation)
        twin = twin_evaluation.decision_snapshot["portfolio_selection"]
        self.assertEqual(by_symbol["TWIN"]["evaluation_status"], "CAPACITY_SKIPPED")
        self.assertNotIn("PORTFOLIO_HOLDINGS_POLICY_BLOCKED", twin["reason_codes"])

    def test_ps_081_unblocked_gate_publishes_exactly_as_before(self) -> None:
        baseline, base_repository = self._run_with_held(frozenset())
        summary, repository, _ = self._run_with_gate(
            HoldingsPolicyDecision(held_symbols=frozenset(), blocked={})
        )
        self.assertEqual(summary.published_plan_hashes, baseline.published_plan_hashes)
        for before, after in zip(base_repository.outcomes, repository.outcomes, strict=True):
            self.assertEqual(before["evaluation"], after["evaluation"])
            self.assertEqual(before["evaluation_status"], after["evaluation_status"])

    def test_ps_081_frozen_held_set_wins_over_current_holdings(self) -> None:
        # A recompute after the session's TEST plan was claimed (now ACTIVE) must
        # reproduce the first computation, where TEST was not yet held.
        baseline, base_repository = self._run_with_held(frozenset())
        summary, repository, calls = self._run_with_gate(
            HoldingsPolicyDecision(held_symbols=frozenset(), blocked={}),
            held=frozenset({"TEST"}),
        )
        self.assertEqual(calls[0]["held_symbols"], frozenset({"TEST"}))
        self.assertEqual(summary.published_plan_hashes, baseline.published_plan_hashes)
        self.assertEqual(
            [o["evaluation"] for o in repository.outcomes],
            [o["evaluation"] for o in base_repository.outcomes],
        )

    def test_non_held_symbol_is_still_published(self) -> None:
        baseline, _ = self._run_with_held(frozenset())
        summary, repository = self._run_with_held(frozenset({"TWIN", "OTHER"}))

        self.assertEqual(summary.published_plan_symbols, ("TEST",))
        self.assertEqual(summary.published_plan_hashes, baseline.published_plan_hashes)
        plans = [o["plan"] for o in repository.outcomes if o["plan"] is not None]
        self.assertEqual([getattr(plan, "symbol", None) for plan in plans], ["TEST"])

    def test_core_universe_price_and_liquidity_admission_fail_closed(self) -> None:
        all_sessions = _sessions()
        history = all_sessions[:252]

        def flat_response(symbol: str, close: Decimal, volume: Decimal) -> MassiveDailyBarsResponse:
            rows = tuple(_raw(session, close, close, close, close, volume) for session in history)
            return MassiveDailyBarsResponse(
                symbol,
                "OK",
                rows,
                {"status": "OK", "results": list(rows)},
            )

        source = FakeSource(
            {
                "SPY": _sensor_response("SPY", history),
                "QQQ": _sensor_response("QQQ", history),
                "XLK": _sensor_response("XLK", history),
                "LOW": flat_response("LOW", Decimal("5"), Decimal("10000000")),
                "THIN": flat_response("THIN", Decimal("100"), Decimal("100000")),
            }
        )
        repository = FakeRepository()

        summary = ChampionDailyWorkflow(source, repository).run(
            symbols=("LOW", "THIN"),
            universe_version="core-test-v1",
            history_sessions=history,
            activation_sessions=(all_sessions[252], all_sessions[253]),
            portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            now=history[-1].close_at + timedelta(minutes=20),
        )

        self.assertEqual(summary.rejected, 2)
        reasons = {
            str(outcome["symbol"]): outcome["evaluation"].rejection_reasons
            for outcome in repository.outcomes
        }
        self.assertEqual(reasons["LOW"], ("CORE_PRICE_BELOW_MINIMUM",))
        self.assertEqual(reasons["THIN"], ("CORE_LIQUIDITY_BELOW_MINIMUM",))


def _sessions_ending(last: date, count: int = 254) -> tuple[MarketSession, ...]:
    """Consecutive synthetic sessions whose 252nd (signal) session is ``last``."""
    start = last - timedelta(days=251)
    days = tuple(start + timedelta(days=index) for index in range(count))
    return tuple(
        MarketSession(
            day,
            datetime.combine(day, time(9, 30), NEW_YORK).astimezone(UTC),
            datetime.combine(day, time(16, 0), NEW_YORK).astimezone(UTC),
        )
        for day in days
    )


class BenchmarkSensorExclusionTest(unittest.TestCase):
    """PS-084: benchmark and regime-sensor symbols are never Champion candidates."""

    def _run(self, signal_session: date) -> tuple[ChampionRunSummary, FakeRepository]:
        all_sessions = _sessions_ending(signal_session)
        history = all_sessions[:252]
        source = FakeSource(
            {
                "SPY": _sensor_response("SPY", history),
                "QQQ": _sensor_response("QQQ", history),
                "XLK": _sensor_response("XLK", history),
                # IEF carries a valid pullback setup: only the exclusion rejects it.
                "IEF": _candidate_response("IEF", history),
                "TEST": _candidate_response("TEST", history),
            }
        )
        repository = FakeRepository()
        summary = ChampionDailyWorkflow(source, repository).run(
            symbols=("IEF", "QQQ", "TEST"),
            universe_version="core-test-v1",
            history_sessions=history,
            activation_sessions=(all_sessions[252], all_sessions[253]),
            portfolio=PortfolioSnapshot(Decimal("20000"), Decimal("20000")),
            now=history[-1].close_at + timedelta(minutes=20),
        )
        return summary, repository

    def test_excluded_symbols_are_rejected_at_admission_and_never_published(self) -> None:
        summary, repository = self._run(date(2026, 10, 5))
        by_symbol = {str(outcome["symbol"]): outcome for outcome in repository.outcomes}

        # Sensors are still fetched and persisted for the regime.
        self.assertEqual(repository.sensors, ["SPY", "QQQ", "XLK"])
        self.assertEqual(summary.evaluated, 3)
        self.assertEqual(summary.excluded_candidate_symbols, ("IEF", "QQQ"))
        self.assertEqual(summary.published_plan_symbols, ("TEST",))
        for symbol in ("IEF", "QQQ"):
            outcome = by_symbol[symbol]
            evaluation = outcome["evaluation"]
            assert isinstance(evaluation, Evaluation)
            self.assertEqual(outcome["evaluation_status"], "REJECTED")
            self.assertIsNone(outcome["plan"])
            self.assertIsNone(evaluation.candidate)
            self.assertEqual(
                evaluation.rejection_reasons, ("BENCHMARK_OR_SENSOR_SYMBOL_EXCLUDED",)
            )
            self.assertEqual(
                evaluation.decision_snapshot["candidate_exclusion"],
                {
                    "policy_version": "benchmark-sensor-exclusion-v1",
                    "reason_code": "BENCHMARK_OR_SENSOR_SYMBOL_EXCLUDED",
                    "effective_signal_session": "2026-10-05",
                },
            )
        test_evaluation = by_symbol["TEST"]["evaluation"]
        assert isinstance(test_evaluation, Evaluation)
        self.assertNotIn("candidate_exclusion", test_evaluation.decision_snapshot)

    def test_sessions_before_the_effective_session_replay_unchanged(self) -> None:
        # A partial Champion recompute or a Shadow replay of an earlier session
        # must reproduce the decisions recorded under the previous code.
        summary, repository = self._run(date(2026, 10, 2))
        by_symbol = {str(outcome["symbol"]): outcome for outcome in repository.outcomes}

        self.assertEqual(summary.excluded_candidate_symbols, ())
        ief = by_symbol["IEF"]["evaluation"]
        assert isinstance(ief, Evaluation)
        self.assertIsNotNone(ief.candidate)
        self.assertNotIn("candidate_exclusion", ief.decision_snapshot)
        self.assertIn(by_symbol["IEF"]["evaluation_status"], {"ACCEPTED", "CAPACITY_SKIPPED"})
