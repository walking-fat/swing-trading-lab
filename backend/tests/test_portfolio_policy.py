from datetime import date, timedelta
from decimal import Decimal

import pytest

from swing_trading_assistant.portfolio_policy import (
    PortfolioCandidate,
    PortfolioPolicyEvidence,
    PortfolioSelectionSeed,
    incremental_portfolio_policy_reasons,
    portfolio_capacity_reasons,
    return_correlation,
    select_portfolio_candidates,
    select_ranked_portfolio_candidates,
)


def _capacity(**overrides: Decimal | int) -> tuple[str, ...]:
    values = {
        "committed_risk": Decimal("2750"),
        "committed_notional": Decimal("90000"),
        "candidate_risk": Decimal("250"),
        "candidate_notional": Decimal("10000"),
        "equity": Decimal("100000"),
        "cash": Decimal("10000"),
        "buying_power": Decimal("10000"),
    }
    count = overrides.pop("active_plan_count", 11)
    assert type(count) is int
    for key, value in overrides.items():
        assert isinstance(value, Decimal)
        values[key] = value
    return portfolio_capacity_reasons(active_plan_count=count, **values)


def test_shared_capacity_gate_accepts_exact_limits_and_released_capacity() -> None:
    assert _capacity() == ()
    assert _capacity(
        active_plan_count=0, committed_risk=Decimal("0"),
        committed_notional=Decimal("0"), cash=Decimal("100000"),
        buying_power=Decimal("100000"),
    ) == ()


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("active_plan_count", 15, "PORTFOLIO_SLOT_LIMIT"),
        ("committed_risk", Decimal("5750.01"), "PORTFOLIO_PLANNED_RISK_LIMIT"),
        ("committed_notional", Decimal("90000.01"), "PORTFOLIO_GROSS_NOTIONAL_LIMIT"),
        ("cash", Decimal("9999.99"), "PORTFOLIO_SETTLED_CASH_LIMIT"),
        ("buying_power", Decimal("9999.99"), "PORTFOLIO_BUYING_POWER_LIMIT"),
        ("equity", Decimal("NaN"), "PORTFOLIO_CAPACITY_FACTS_INVALID"),
        ("cash", Decimal("-1"), "PORTFOLIO_CAPACITY_FACTS_INVALID"),
        ("committed_risk", Decimal("Infinity"), "PORTFOLIO_CAPACITY_FACTS_INVALID"),
    ],
)
def test_shared_capacity_gate_rejects_excess_and_invalid_facts(
    field: str, value: Decimal | int, reason: str,
) -> None:
    assert _capacity(**{field: value}) == (reason,)


def _evidence(
    symbol: str,
    *,
    bucket: str = "core_technology",
    closes: tuple[Decimal, ...] | None = None,
) -> PortfolioPolicyEvidence:
    return PortfolioPolicyEvidence(
        symbol=symbol,
        bucket=bucket,
        sessions=tuple(f"2026-01-{index + 1:02d}" for index in range(31))
        + tuple(f"2026-02-{index + 1:02d}" for index in range(28))
        + ("2026-03-01", "2026-03-02"),
        closes=closes or _closes(),
        bar_content_hashes=tuple(f"{index + 1:064x}" for index in range(61)),
    )


def _closes(*, step: str = "1", reverse: bool = False) -> tuple[Decimal, ...]:
    values = tuple(Decimal("100") + Decimal(step) * index for index in range(61))
    return tuple(reversed(values)) if reverse else values


def _candidate(
    symbol: str,
    *,
    bucket: str = "core_technology",
    risk: str = "40",
    notional: str = "1500",
    closes: tuple[Decimal, ...] | None = None,
) -> PortfolioCandidate:
    return PortfolioCandidate(
        symbol=symbol,
        bucket=bucket,
        planned_risk=Decimal(risk),
        maximum_notional=Decimal(notional),
        closes=closes or _closes(),
    )


def test_fifteen_slot_policy_enforces_risk_notional_cash_and_concentration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Alternating return shapes keep candidates below the
    # pairwise correlation ceiling while exercising the aggregate limits.
    paths = (
        tuple(Decimal("100") + Decimal(index) + Decimal(index % 2) for index in range(61)),
        tuple(Decimal("100") + Decimal(index) + Decimal(index % 3) for index in range(61)),
        tuple(Decimal("100") + Decimal(index) + Decimal(index % 5) for index in range(61)),
        tuple(Decimal("100") + Decimal(index) + Decimal(index % 7) for index in range(61)),
    )
    candidates = tuple(
        _candidate(
            f"T{index}",
            bucket=("core_technology", "supply_chain", "adjacent_infrastructure")[
                index % 3
            ],
            risk="400",
            notional="6600",
            closes=paths[index % len(paths)],
        )
        for index in range(16)
    )
    monkeypatch.setattr(
        "swing_trading_assistant.portfolio_policy.MAX_PAIRWISE_CORRELATION",
        Decimal("1.01"),
    )
    result = select_portfolio_candidates(
        candidates,
        portfolio_equity=Decimal("100000"),
        settled_unreserved_cash=Decimal("100000"),
    )

    assert len(result.selected_symbols) == 15
    assert set(result.skipped_reasons["T15"]) == {
        "PORTFOLIO_SLOT_LIMIT",
        "PORTFOLIO_PLANNED_RISK_LIMIT",
        "PORTFOLIO_GROSS_NOTIONAL_LIMIT",
        "PORTFOLIO_SETTLED_CASH_LIMIT",
        "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",
    }


def test_policy_allows_two_etfs_then_blocks_a_third(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tuple(Decimal("100") + Decimal(index * index) / 100 for index in range(61))
    monkeypatch.setattr(
        "swing_trading_assistant.portfolio_policy.MAX_PAIRWISE_CORRELATION",
        Decimal("1.01"),
    )
    result = select_portfolio_candidates(
        (
            _candidate("QQQ", bucket="technology_etf", closes=path),
            _candidate("XLK", bucket="technology_etf", closes=path),
            _candidate("VGT", bucket="technology_etf", closes=path),
        ),
        portfolio_equity=Decimal("20000"),
        settled_unreserved_cash=Decimal("20000"),
    )

    assert result.selected_symbols == ("QQQ", "XLK")
    assert result.skipped_reasons["VGT"] == ("PORTFOLIO_ETF_OVERLAP_LIMIT",)


def test_correlation_requires_nonconstant_complete_history() -> None:
    correlation = return_correlation(_closes(), _closes())
    assert correlation is not None and correlation > Decimal("0.999999")
    constant = tuple(Decimal("100") for _ in range(61))
    assert return_correlation(constant, _closes()) is None


def test_policy_rejects_duplicate_symbols() -> None:
    with pytest.raises(ValueError, match="unique symbols"):
        select_portfolio_candidates(
            (_candidate("AAPL"), _candidate("AAPL")),
            portfolio_equity=Decimal("20000"),
            settled_unreserved_cash=Decimal("20000"),
        )


def test_incremental_policy_enforces_cross_session_bucket_and_etf_limits() -> None:
    bucket_existing = tuple(_evidence(f"T{index}") for index in range(5))
    assert "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT" in incremental_portfolio_policy_reasons(
        bucket_existing, _evidence("NEW")
    )

    etf_existing = (
        _evidence("QQQ", bucket="technology_etf"),
        _evidence("XLK", bucket="technology_etf"),
    )
    assert "PORTFOLIO_ETF_OVERLAP_LIMIT" in incremental_portfolio_policy_reasons(
        etf_existing, _evidence("VGT", bucket="technology_etf")
    )


def test_incremental_policy_fails_closed_for_correlated_or_unavailable_returns() -> None:
    candidate = _evidence("NEW")
    assert incremental_portfolio_policy_reasons((_evidence("SAME"),), candidate) == (
        "PORTFOLIO_PAIRWISE_CORRELATION_LIMIT",
    )
    constant = tuple(Decimal("100") for _ in range(61))
    assert incremental_portfolio_policy_reasons(
        (_evidence("FLAT", closes=constant),), candidate
    ) == ("PORTFOLIO_CORRELATION_UNAVAILABLE",)

    shifted_sessions = tuple(
        f"2025-{index // 28 + 1:02d}-{index % 28 + 1:02d}" for index in range(61)
    )
    misaligned = PortfolioPolicyEvidence(
        symbol="SHIFTED",
        bucket=candidate.bucket,
        sessions=shifted_sessions,
        closes=candidate.closes,
        bar_content_hashes=candidate.bar_content_hashes,
    )
    assert incremental_portfolio_policy_reasons((misaligned,), candidate) == (
        "PORTFOLIO_CORRELATION_UNAVAILABLE",
    )


def test_incremental_policy_aligns_cross_session_history_by_market_date() -> None:
    sessions = tuple(
        (date(2025, 1, 1) + timedelta(days=index)).isoformat() for index in range(70)
    )
    closes = tuple(Decimal("100") + index for index in range(70))
    hashes = tuple(f"{index + 1:064x}" for index in range(70))
    older = PortfolioPolicyEvidence(
        "OLDER",
        "core_technology",
        sessions[:-1],
        closes[:-1],
        hashes[:-1],
    )
    newer = PortfolioPolicyEvidence(
        "NEWER",
        "core_technology",
        sessions[1:],
        closes[1:],
        hashes[1:],
    )

    assert incremental_portfolio_policy_reasons((older,), newer) == (
        "PORTFOLIO_PAIRWISE_CORRELATION_LIMIT",
    )


def test_policy_evidence_rejects_incomplete_or_invalid_daily_bars() -> None:
    valid = _evidence("TEST")
    with pytest.raises(ValueError, match="between 61 and 252"):
        PortfolioPolicyEvidence(
            valid.symbol,
            valid.bucket,
            valid.sessions[:-1],
            valid.closes[:-1],
            valid.bar_content_hashes[:-1],
        )
    with pytest.raises(ValueError, match="bar hash"):
        PortfolioPolicyEvidence(
            valid.symbol,
            valid.bucket,
            valid.sessions,
            valid.closes,
            (*valid.bar_content_hashes[:-1], "not-a-hash"),
        )


def test_ranked_selection_uses_existing_ledger_once_without_losing_later_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "swing_trading_assistant.portfolio_policy.MAX_PAIRWISE_CORRELATION",
        Decimal("1.01"),
    )
    seed = PortfolioSelectionSeed(
        active_plan_count=1,
        committed_risk=Decimal("100"),
        committed_notional=Decimal("7000"),
        equity=Decimal("10000"),
        available_cash=Decimal("3000"),
        available_buying_power=Decimal("3000"),
        policy_evidence=(_evidence("HELD", bucket="held"),),
    )

    result = select_ranked_portfolio_candidates(
        (
            (
                _candidate("FIRST", bucket="first", notional="3500"),
                _evidence("FIRST", bucket="first"),
            ),
            (
                _candidate("SECOND", bucket="second", notional="2500"),
                _evidence("SECOND", bucket="second"),
            ),
        ),
        seed=seed,
    )

    assert result.selected_symbols == ("SECOND",)
    assert result.selection_ranks == {"SECOND": 1}
    assert result.skipped_reasons["FIRST"] == (
        "PORTFOLIO_GROSS_NOTIONAL_LIMIT",
        "PORTFOLIO_SETTLED_CASH_LIMIT",
        "PORTFOLIO_BUYING_POWER_LIMIT",
    )


def test_ranked_selection_rejects_candidate_evidence_identity_mismatch() -> None:
    seed = PortfolioSelectionSeed(
        active_plan_count=0,
        committed_risk=Decimal("0"),
        committed_notional=Decimal("0"),
        equity=Decimal("10000"),
        available_cash=Decimal("10000"),
        available_buying_power=Decimal("10000"),
    )
    with pytest.raises(ValueError, match="evidence identity"):
        select_ranked_portfolio_candidates(
            (
                (
                    _candidate("TEST", bucket="technology"),
                    _evidence("TEST", bucket="different"),
                ),
            ),
            seed=seed,
        )


def test_sizing_policies_are_versioned_and_legacy_is_unchanged() -> None:
    from swing_trading_assistant.portfolio_policy import (
        ACCEPTED_PLAN_POLICY_VERSIONS,
        CHAMPION_PORTFOLIO_POLICY_VERSION,
        LEGACY_12_SLOT_POLICY,
        sizing_policy,
    )

    assert CHAMPION_PORTFOLIO_POLICY_VERSION == "champion-paper-research-15-v2"
    current = sizing_policy(CHAMPION_PORTFOLIO_POLICY_VERSION)
    assert current.per_trade_risk_fraction == Decimal("0.005")
    assert current.single_plan_notional_fraction == Decimal("0.15")
    assert current.portfolio_planned_risk_fraction == Decimal("0.06")
    assert current.active_or_pending_positions == 15
    legacy = sizing_policy("champion-paper-research-12-v1")
    assert legacy is LEGACY_12_SLOT_POLICY
    assert legacy.per_trade_risk_fraction == Decimal("0.0025")
    assert legacy.single_plan_notional_fraction == Decimal("0.10")
    assert legacy.portfolio_planned_risk_fraction == Decimal("0.03")
    assert legacy.active_or_pending_positions == 12
    assert {current.version, legacy.version} == ACCEPTED_PLAN_POLICY_VERSIONS
    assert legacy.limits_snapshot()["active_or_pending_positions"] == 12
    with pytest.raises(ValueError):
        sizing_policy("champion-paper-3slot-v1")
