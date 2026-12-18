"""Read-only ingestion to audited, non-executable Champion Paper plans."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from statistics import median
from typing import Protocol

from swing_trading_assistant.evaluation_only import ENTRY_AUTHORITY_DISABLED
from swing_trading_assistant.ingestion import (
    MarketSession,
    NormalizedDailyBar,
    normalize_massive_daily_bars,
)
from swing_trading_assistant.paper_universe import (
    CHAMPION_CANDIDATE_EXCLUSION_EFFECTIVE_SESSION,
    CHAMPION_CANDIDATE_EXCLUSION_POLICY,
    CHAMPION_EXCLUDED_SYMBOL_REASON,
    UniverseOrigins,
    champion_candidate_excluded,
    classified_universe_members,
    sector_policy_effective,
)
from swing_trading_assistant.persistence import PersistedOutcome
from swing_trading_assistant.planning import (
    PaperTradePlan,
    PortfolioSnapshot,
    build_paper_trade_plan,
)
from swing_trading_assistant.portfolio_policy import (
    MAX_POSITIONS_PER_SECTOR,
    HoldingsPolicyDecision,
    PaperSizingPolicy,
    PortfolioCandidate,
    PortfolioPolicyEvidence,
    PortfolioSelectionSeed,
    SectorPolicyAdmissionDelta,
    champion_sizing_policy,
    sector_policy_admission_delta,
    select_ranked_portfolio_candidates,
)
from swing_trading_assistant.providers import MassiveDailyBarsResponse
from swing_trading_assistant.sector_classification import (
    SECTOR_CLASSIFICATION_POLICY,
    SectorClassification,
)
from swing_trading_assistant.strategy.champion_v1 import (
    Evaluation,
    Regime,
    effective_regime,
    evaluate,
    priority_sort_key,
    priority_values,
    regime_observations,
)
from swing_trading_assistant.strategy.release import BASELINE_RELEASE, StrategyRelease

SENSORS = ("SPY", "QQQ", "XLK")
MIN_LISTING_SESSIONS = 252
STRATEGY_INPUT_SESSIONS = 210
MIN_PRICE = Decimal("10")
MIN_MEDIAN_DOLLAR_VOLUME_20 = Decimal("50000000")
# Selected, but the symbol already has an ACTIVE Champion Paper plan: no new plan.
SAME_SYMBOL_ACTIVE_PLAN = "SAME_SYMBOL_ACTIVE_PLAN"
# Selected, but the ENTRY claim's portfolio rules (entry_portfolio_policy_reasons)
# would reject it against the ACTIVE holdings: no new plan; the rule codes follow.
PORTFOLIO_HOLDINGS_POLICY_BLOCKED = "PORTFOLIO_HOLDINGS_POLICY_BLOCKED"


class HoldingsPolicyGate(Protocol):
    def holdings_policy_decision(
        self,
        *,
        signal_session: date,
        held_symbols: frozenset[str],
        candidates: tuple[tuple[PaperTradePlan, PortfolioPolicyEvidence], ...],
        recorded_at: datetime,
        candidate_sectors: Mapping[str, str | None] | None = None,
    ) -> HoldingsPolicyDecision: ...


class DailyBarsSource(Protocol):
    def daily_bars_response(
        self, symbol: str, start: date, end: date
    ) -> MassiveDailyBarsResponse: ...


class ChampionRepository(Protocol):
    def has_processed_signal_session(
        self, *, signal_session: date, symbols: tuple[str, ...]
    ) -> bool: ...

    def persist_sensor_data(
        self,
        *,
        symbol: str,
        sessions: tuple[MarketSession, ...],
        bars: tuple[NormalizedDailyBar, ...],
        provider_response: MassiveDailyBarsResponse,
        recorded_at: datetime,
    ) -> bool: ...

    def persist_outcome(
        self,
        *,
        symbol: str,
        sessions: tuple[MarketSession, ...],
        bars: tuple[NormalizedDailyBar, ...],
        provider_response: MassiveDailyBarsResponse,
        evaluation: Evaluation,
        regime: Regime,
        evaluation_status: str,
        plan: PaperTradePlan | None,
        recorded_at: datetime,
    ) -> PersistedOutcome: ...

    def persist_matured_shadow_outcomes(self, *, recorded_at: datetime) -> int: ...


@dataclass(frozen=True, slots=True)
class ChampionRunSummary:
    signal_session: date
    effective_regime: Regime
    evaluated: int
    accepted: int
    rejected: int
    capacity_skipped: int
    quarantined: int
    published_plan_symbol: str | None
    published_plan_hash: str | None
    submission_attempted: bool = False
    shadow_outcomes_matured: int = 0
    published_plan_symbols: tuple[str, ...] = ()
    published_plan_hashes: tuple[str, ...] = ()
    # Published plans whose stored instrument type the Paper worker never executes.
    non_executable_plan_symbols: tuple[str, ...] = ()
    # Benchmark/sensor universe members rejected at admission (never candidates).
    excluded_candidate_symbols: tuple[str, ...] = ()
    # The canonical-sector policy decided this session's selection and gate.
    sector_policy_active: bool = False
    # Legacy-vs-sector selection of this session's ranked candidates (dry run);
    # None when no frozen classification was supplied.
    sector_policy_delta: SectorPolicyAdmissionDelta | None = None


class ChampionDailyWorkflow:
    """Orchestrates external reads before atomic persistence calls."""

    def __init__(
        self,
        source: DailyBarsSource,
        repository: ChampionRepository,
        *,
        release: StrategyRelease = BASELINE_RELEASE,
        sizing_policy: PaperSizingPolicy | None = None,
    ) -> None:
        """``sizing_policy`` pins one policy (Shadow/replay pass the research
        policy); None, the Champion default, uses ``champion_sizing_policy`` of
        each run's signal session (W-24)."""
        self._source = source
        self._repository = repository
        self._release = release
        self._sizing_policy = sizing_policy

    def run(
        self,
        *,
        symbols: tuple[str, ...],
        universe_version: str = "environment-legacy",
        universe_buckets: Mapping[str, str] | None = None,
        history_sessions: tuple[MarketSession, ...],
        activation_sessions: tuple[MarketSession, MarketSession],
        portfolio: PortfolioSnapshot,
        now: datetime,
        portfolio_selection_seed: PortfolioSelectionSeed | None = None,
        held_symbols: frozenset[str] = frozenset(),
        holdings_policy: HoldingsPolicyGate | None = None,
        universe_sectors: Mapping[str, SectorClassification] | None = None,
        universe_origins: UniverseOrigins | None = None,
        publish: bool = True,
    ) -> ChampionRunSummary:
        """Evaluate and publish plans; ``held_symbols`` already have an ACTIVE plan.

        ``publish=False`` (W-47 Part B, B-2 step 3, Q9): the evaluation-only cut while the
        Champion is FROZEN. Ranking, capacity, holdings and same-symbol checks run exactly
        as for publication; every setup-qualified candidate is stored as
        ``ENTRY_AUTHORITY_DISABLED`` with ``selected: false``, its ordinary selection rank
        (null wherever the active process gives null) and every reason the active process
        records plus ``ENTRY_AUTHORITY_DISABLED``. No plan is passed to persistence.

        A held symbol is evaluated and ranked exactly as before (so no other
        symbol's selection changes), but no new plan is published for it. With
        ``holdings_policy``, the same applies to a selected symbol whose plan the
        ENTRY claim would reject against the ACTIVE holdings; that decision (and
        the held set) is frozen once per signal session so a recompute after
        holdings changed reproduces identical evaluations.

        ``universe_origins`` (W-34 wide releases only) freezes each member's
        origin tier and the release identity into its evaluation snapshot
        (``universe.origin``); without it every snapshot is unchanged.
        """
        if len(history_sessions) < MIN_LISTING_SESSIONS:
            raise ValueError(
                "Champion workflow requires at least 252 complete market sessions."
            )
        if not universe_version.strip():
            raise ValueError("A non-empty Core Universe version is required.")
        sessions = history_sessions[-MIN_LISTING_SESSIONS:]
        signal_session = sessions[-1].session_date
        normalized_symbols = tuple(dict.fromkeys(symbol.strip().upper() for symbol in symbols))
        if not normalized_symbols or any(not symbol for symbol in normalized_symbols):
            raise ValueError("At least one non-empty Core Universe symbol is required.")
        buckets = (
            {symbol: "legacy_unclassified" for symbol in normalized_symbols}
            if universe_buckets is None
            else dict(universe_buckets)
        )
        if set(buckets) != set(normalized_symbols) or any(
            symbol != symbol.strip().upper()
            or not bucket
            or bucket != bucket.strip().lower()
            for symbol, bucket in buckets.items()
        ):
            raise ValueError("Core Universe buckets must exactly cover normalized symbols.")
        if universe_origins is not None and (
            set(universe_origins.tiers) != set(normalized_symbols)
            or universe_version
            != f"{universe_origins.policy_version}:{universe_origins.decision_hash[:12]}"
        ):
            raise ValueError("Universe origin tiers must match the released universe.")
        # The session's frozen canonical sectors (N-05). Before the effective
        # session they only feed the dry-run delta; nothing else changes.
        sectors: dict[str, str | None] = {}
        if universe_sectors is not None:
            members = classified_universe_members(
                tuple((symbol, buckets[symbol]) for symbol in normalized_symbols),
                universe_sectors,
            )
            sectors = {member.symbol: member.canonical_sector for member in members}
        sector_policy = universe_sectors is not None and sector_policy_effective(
            signal_session
        )
        # W-24: new plans, selection limits and the recorded selection evidence
        # all use one policy per session; published plans keep their own.
        sizing = (
            champion_sizing_policy(signal_session)
            if self._sizing_policy is None
            else self._sizing_policy
        )
        if activation_sessions[0].session_date <= signal_session:
            raise ValueError("Activation sessions must follow the signal session.")
        if activation_sessions[1].session_date <= activation_sessions[0].session_date:
            raise ValueError("Two ordered activation sessions are required.")

        responses: dict[str, MassiveDailyBarsResponse] = {}
        bars_by_symbol: dict[str, tuple[NormalizedDailyBar, ...]] = {}
        for symbol in tuple(dict.fromkeys((*SENSORS, *normalized_symbols))):
            response = self._source.daily_bars_response(
                symbol, sessions[0].session_date, signal_session
            )
            if response.symbol != symbol:
                raise ValueError("Provider response symbol does not match the request.")
            responses[symbol] = response
            bars_by_symbol[symbol] = normalize_massive_daily_bars(
                response,
                expected_sessions=sessions,
                ingested_at=now,
            )

        sensor_ok = all(
            self._repository.persist_sensor_data(
                symbol=symbol,
                sessions=sessions,
                bars=bars_by_symbol[symbol],
                provider_response=responses[symbol],
                recorded_at=now,
            )
            for symbol in SENSORS
        )
        if not sensor_ok:
            raise ValueError("A market-sensor conflict quarantined this Champion run.")
        spy = [value.bar for value in bars_by_symbol["SPY"]][-STRATEGY_INPUT_SESSIONS:]
        qqq = [value.bar for value in bars_by_symbol["QQQ"]][-STRATEGY_INPUT_SESSIONS:]
        xlk = [value.bar for value in bars_by_symbol["XLK"]][-STRATEGY_INPUT_SESSIONS:]
        observations = regime_observations(spy, qqq, xlk)
        regime = effective_regime(spy, qqq, xlk)
        if regime is None:
            raise ValueError(
                "Market regime is unavailable after the required confirmation history."
            )

        evaluated: dict[str, Evaluation] = {}
        ranked: list[tuple[tuple[object, ...], str]] = []
        regime_history = [
            {
                "session": observation.session.isoformat(),
                "predicates": list(observation.predicates),
                "score": observation.score,
                "raw_regime": observation.raw_regime.value,
            }
            for observation in observations
        ]
        excluded_symbols: list[str] = []
        for symbol in normalized_symbols:
            symbol_bars = [value.bar for value in bars_by_symbol[symbol]]
            latest_close = symbol_bars[-1].close
            median_dollar_volume_20 = Decimal(
                median(bar.close * bar.volume for bar in symbol_bars[-20:])
            )
            excluded = champion_candidate_excluded(symbol, signal_session=signal_session)
            if excluded:
                excluded_symbols.append(symbol)
            admission_reasons = tuple(
                reason
                for condition, reason in (
                    (excluded, CHAMPION_EXCLUDED_SYMBOL_REASON),
                    (latest_close < MIN_PRICE, "CORE_PRICE_BELOW_MINIMUM"),
                    (
                        median_dollar_volume_20 < MIN_MEDIAN_DOLLAR_VOLUME_20,
                        "CORE_LIQUIDITY_BELOW_MINIMUM",
                    ),
                )
                if condition
            )
            result = (
                Evaluation(None, admission_reasons, {})
                if admission_reasons
                else evaluate(
                    symbol_bars[-STRATEGY_INPUT_SESSIONS:],
                    regime,
                    parameters=self._release.parameters,
                )
            )
            universe_snapshot: dict[str, object] = {
                "version": universe_version,
                "bucket": buckets[symbol],
                "listing_sessions": len(symbol_bars),
                "minimum_listing_sessions": MIN_LISTING_SESSIONS,
                "latest_close": str(latest_close),
                "minimum_price": str(MIN_PRICE),
                "median_dollar_volume_20": str(median_dollar_volume_20),
                "minimum_median_dollar_volume_20": str(MIN_MEDIAN_DOLLAR_VOLUME_20),
            }
            if sector_policy and universe_sectors is not None:
                # Only sector-policy sessions carry this key (earlier decision
                # hashes are unchanged). Frozen per plan: the claim gate reads
                # exactly this hash-bound record for the plan's whole life.
                universe_snapshot["sector"] = universe_sectors[symbol].snapshot()
            if universe_origins is not None:
                # W-34 wide sessions only (earlier decision hashes unchanged):
                # tier and release identity frozen with the plan's evaluation.
                universe_snapshot["origin"] = universe_origins.member_snapshot(symbol)
            snapshot = {
                **result.decision_snapshot,
                "universe": universe_snapshot,
                "regime_history": regime_history,
            }
            if excluded:
                # Only excluded symbols carry this key, so every other decision
                # snapshot (and hash) is unchanged by the exclusion policy.
                snapshot["candidate_exclusion"] = {
                    "policy_version": CHAMPION_CANDIDATE_EXCLUSION_POLICY,
                    "reason_code": CHAMPION_EXCLUDED_SYMBOL_REASON,
                    "effective_signal_session": (
                        CHAMPION_CANDIDATE_EXCLUSION_EFFECTIVE_SESSION.isoformat()
                    ),
                }
            if result.candidate is not None:
                values = priority_values(
                    symbol=symbol,
                    bars=symbol_bars,
                    qqq_bars=qqq,
                    candidate=result.candidate,
                )
                snapshot["priority"] = {
                    "excess_return_vs_qqq_20": str(values[0]),
                    "confirmation_count": values[1],
                    "stop_distance_fraction": str(values[2]),
                    "median_dollar_volume_20": str(values[3]),
                    "symbol": values[4],
                }
                ranked.append((priority_sort_key(values), symbol))
            evaluated[symbol] = Evaluation(
                result.candidate,
                result.rejection_reasons,
                snapshot,
            )
        ranked.sort(key=lambda item: item[0])

        candidate_plans: list[tuple[PortfolioCandidate, PortfolioPolicyEvidence]] = []
        plans_by_symbol: dict[str, PaperTradePlan] = {}
        for _, symbol in ranked:
            candidate = evaluated[symbol].candidate
            assert candidate is not None
            plan = build_paper_trade_plan(
                symbol=symbol,
                candidate=candidate,
                regime=regime,
                portfolio=portfolio,
                activation_sessions=activation_sessions,
                release=self._release,
                policy=sizing,
            )
            if plan is not None:
                plans_by_symbol[symbol] = plan
                candidate_plans.append(
                    (
                        PortfolioCandidate(
                        symbol=symbol,
                        bucket=buckets[symbol],
                        planned_risk=plan.planned_risk,
                        maximum_notional=plan.maximum_notional,
                        closes=tuple(value.bar.close for value in bars_by_symbol[symbol]),
                        ),
                        PortfolioPolicyEvidence(
                            symbol=symbol,
                            bucket=buckets[symbol],
                            sessions=tuple(
                                value.bar.session.isoformat()
                                for value in bars_by_symbol[symbol]
                            ),
                            closes=tuple(
                                value.bar.close for value in bars_by_symbol[symbol]
                            ),
                            bar_content_hashes=tuple(
                                value.raw_content_hash for value in bars_by_symbol[symbol]
                            ),
                        ),
                    )
                )
        seed = (
            portfolio_selection_seed
            if portfolio_selection_seed is not None
            else PortfolioSelectionSeed(
                active_plan_count=0,
                committed_risk=Decimal("0"),
                committed_notional=Decimal("0"),
                equity=portfolio.equity,
                available_cash=portfolio.settled_unreserved_cash,
                available_buying_power=portfolio.settled_unreserved_cash,
            )
        )
        # A seed's committed plans predate this session's classification, so
        # they carry no frozen sector here (legacy-dynamic seeds count as unknown).
        selection = select_ranked_portfolio_candidates(
            tuple(candidate_plans),
            seed=seed,
            candidate_sectors=sectors if sector_policy else None,
            policy=sizing,
        )
        sector_delta = (
            sector_policy_admission_delta(
                tuple(candidate_plans), seed=seed, candidate_sectors=sectors,
                policy=sizing,
            )
            if universe_sectors is not None
            else None
        )
        held = frozenset(symbol.strip().upper() for symbol in held_symbols)
        holdings_blocked: Mapping[str, tuple[str, ...]] = {}
        if holdings_policy is not None:
            evidence_by_symbol = {evidence.symbol: evidence for _, evidence in candidate_plans}
            gate_candidates = tuple(
                (plans_by_symbol[symbol], evidence_by_symbol[symbol])
                for symbol in selection.selected_symbols
            )
            # The publication gate applies the claim's exact sector rule with
            # each candidate's to-be-frozen sector (claimgate principle).
            decision = (
                holdings_policy.holdings_policy_decision(
                    signal_session=signal_session,
                    held_symbols=held,
                    candidates=gate_candidates,
                    recorded_at=now,
                    candidate_sectors={
                        symbol: sectors[symbol] for symbol in selection.selected_symbols
                    },
                )
                if sector_policy
                else holdings_policy.holdings_policy_decision(
                    signal_session=signal_session,
                    held_symbols=held,
                    candidates=gate_candidates,
                    recorded_at=now,
                )
            )
            held = decision.held_symbols
            holdings_blocked = {
                symbol: reasons
                for symbol, reasons in decision.blocked.items()
                if symbol in selection.selection_ranks and symbol not in held and reasons
            }
        published_symbols = tuple(
            symbol
            for symbol in selection.selected_symbols
            if symbol not in held and symbol not in holdings_blocked
        )
        selected_plans = {symbol: plans_by_symbol[symbol] for symbol in published_symbols}

        for symbol, result in tuple(evaluated.items()):
            if result.candidate is None:
                continue
            snapshot = dict(result.decision_snapshot)
            held_skip = symbol in held and symbol in selection.selection_ranks
            policy_skip = holdings_blocked.get(symbol, ())
            selection_snapshot: dict[str, object] = {
                "policy_version": sizing.version,
                "bucket": buckets[symbol],
                "selected": symbol in selected_plans,
                "selection_rank": (
                    None
                    if held_skip or policy_skip
                    else selection.selection_ranks.get(symbol)
                ),
                "reason_codes": (
                    [SAME_SYMBOL_ACTIVE_PLAN]
                    if held_skip
                    else [PORTFOLIO_HOLDINGS_POLICY_BLOCKED, *policy_skip]
                    if policy_skip
                    else list(selection.skipped_reasons.get(symbol, ()))
                ),
                "pairwise_correlations": selection.pairwise_correlations.get(symbol, {}),
                "limits": sizing.limits_snapshot(),
            }
            if sector_policy:
                # Sector-policy sessions only (earlier decision hashes unchanged).
                selection_snapshot["canonical_sector"] = sectors[symbol]
                selection_snapshot["sector_policy_version"] = SECTOR_CLASSIFICATION_POLICY
                selection_snapshot["positions_per_sector"] = MAX_POSITIONS_PER_SECTOR
            if not publish:
                selection_snapshot["selected"] = False
                codes = selection_snapshot["reason_codes"]
                assert isinstance(codes, list)
                selection_snapshot["reason_codes"] = [*codes, ENTRY_AUTHORITY_DISABLED]
            snapshot["portfolio_selection"] = selection_snapshot
            evaluated[symbol] = Evaluation(
                result.candidate,
                result.rejection_reasons,
                snapshot,
            )

        accepted = rejected = capacity_skipped = quarantined = 0
        non_executable: list[str] = []
        for symbol in normalized_symbols:
            result = evaluated[symbol]
            plan = selected_plans.get(symbol) if publish else None
            if result.candidate is None:
                status = "REJECTED"
                rejected += 1
            elif not publish:
                status = ENTRY_AUTHORITY_DISABLED
                accepted += 1
            else:
                accepted += 1
                if plan is None:
                    status = "CAPACITY_SKIPPED"
                    capacity_skipped += 1
                else:
                    status = "ACCEPTED"
            persisted = self._repository.persist_outcome(
                symbol=symbol,
                sessions=sessions,
                bars=bars_by_symbol[symbol],
                provider_response=responses[symbol],
                evaluation=result,
                regime=regime,
                evaluation_status=status,
                plan=plan,
                recorded_at=now,
            )
            if persisted.quarantined:
                quarantined += 1
            if persisted.plan_not_executable:
                non_executable.append(symbol)

        shadow_outcomes_matured = self._repository.persist_matured_shadow_outcomes(
            recorded_at=now
        )
        if not publish:
            published_symbols = ()
        return ChampionRunSummary(
            signal_session=signal_session,
            effective_regime=regime,
            evaluated=len(normalized_symbols),
            accepted=accepted,
            rejected=rejected,
            capacity_skipped=capacity_skipped,
            quarantined=quarantined,
            published_plan_symbol=(published_symbols[0] if published_symbols else None),
            published_plan_hash=(
                selected_plans[published_symbols[0]].decision_hash
                if published_symbols
                else None
            ),
            shadow_outcomes_matured=shadow_outcomes_matured,
            published_plan_symbols=published_symbols,
            published_plan_hashes=tuple(
                selected_plans[symbol].decision_hash for symbol in published_symbols
            ),
            non_executable_plan_symbols=tuple(non_executable),
            excluded_candidate_symbols=tuple(excluded_symbols),
            sector_policy_active=sector_policy,
            sector_policy_delta=sector_delta,
        )
