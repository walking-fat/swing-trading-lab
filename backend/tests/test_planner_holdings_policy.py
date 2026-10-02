"""PS-081: the planner applies the ENTRY claim's portfolio rules to ACTIVE holdings.

Production 2026-10-02: the 10-01 cut published AMD, NET and PLTR while
``core_technology`` already held five ACTIVE plans, so the claim gate blocked
all three with PORTFOLIO_BUCKET_CONCENTRATION_LIMIT. The planner now evaluates
the same shared function against the same hash-verified commitment.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest
from test_entry_portfolio_policy_gate import AMD, _evidence, _prod_commitment, _prod_plan

from swing_trading_assistant.persistence import PersistenceConflict
from swing_trading_assistant.persistence import champion as champion_persistence
from swing_trading_assistant.persistence.paper_execution import entry_portfolio_policy_reasons

NET = _prod_plan("NET", "e1" * 32, "300.00", "6000.00")
DYN = _prod_plan("DYN", "f1" * 32, "100.00", "2000.00")
SESSION = date(2026, 10, 1)


class _Result:
    def __init__(self, value: object) -> None:
        self.value = value

    def scalar_one_or_none(self) -> object:
        return self.value


class _Session:
    def execute(self, *_: object, **__: object) -> _Result:
        return _Result("portfolio-id")


def _candidates():
    return (
        (AMD, _evidence("AMD", "core_technology")),
        (NET, _evidence("NET", "core_technology")),
        (DYN, _evidence("DYN", "dynamic_candidate")),
    )


def test_ps_081_record_blocks_exactly_what_the_claim_gate_would(monkeypatch) -> None:
    commitment = _prod_commitment()
    monkeypatch.setattr(
        champion_persistence, "_portfolio_commitment_from_session",
        lambda session, *, portfolio_id: commitment,
    )

    record = champion_persistence._holdings_policy_record(
        _Session(), signal_session=SESSION, held_symbols=frozenset(commitment.symbols),
        candidates=_candidates(),
    )

    assert record["commitment_complete"] is True
    assert record["assessed_symbols"] == ["AMD", "DYN", "NET"]
    for plan, evidence in _candidates():
        expected = list(
            entry_portfolio_policy_reasons(
                plan=plan, commitment=commitment, candidate_policy_evidence=evidence,
            )
        )
        assert record["blocked"].get(plan.symbol, []) == expected
    assert "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT" in record["blocked"]["AMD"]
    assert "PORTFOLIO_BUCKET_CONCENTRATION_LIMIT" in record["blocked"]["NET"]
    assert "DYN" not in record["blocked"]


@pytest.mark.parametrize("failure", ("incomplete", "raises", "no-portfolio"))
def test_ps_081_unverifiable_holdings_block_nothing(monkeypatch, failure) -> None:
    def commitment(session, *, portfolio_id):
        if failure == "raises":
            raise PersistenceConflict("tampered exit chain")
        return replace(_prod_commitment(), complete=False)

    monkeypatch.setattr(champion_persistence, "_portfolio_commitment_from_session", commitment)

    class NoPortfolio(_Session):
        def execute(self, *_: object, **__: object) -> _Result:
            return _Result(None)

    record = champion_persistence._holdings_policy_record(
        NoPortfolio() if failure == "no-portfolio" else _Session(),
        signal_session=SESSION, held_symbols=frozenset(), candidates=_candidates(),
    )

    # The claim gate still decides at entry time, exactly as before.
    assert record["commitment_complete"] is False
    assert record["blocked"] == {}


def test_ps_081_frozen_record_reproduces_the_first_decision() -> None:
    record = {
        "held_symbols": ["PANW"],
        "assessed_symbols": ["AMD", "DYN", "NET"],
        "blocked": {"AMD": ["PORTFOLIO_BUCKET_CONCENTRATION_LIMIT"]},
    }
    # Holdings changed since: NET is now ACTIVE (claimed), AMD's bucket freed.
    decision = champion_persistence._holdings_policy_decision_from_record(
        record, held_symbols=frozenset({"NET", "NEW"}),
        candidates=(*_candidates(), (_prod_plan("NEW", "a1" * 32, "1", "1"), None)),
    )
    assert decision.blocked == {"AMD": ("PORTFOLIO_BUCKET_CONCENTRATION_LIMIT",)}
    # Assessed symbols keep the frozen held set; an unassessed one uses current.
    assert decision.held_symbols == frozenset({"NEW"})


@pytest.mark.parametrize(
    "record",
    (
        None,
        {"held_symbols": [], "assessed_symbols": [], "blocked": {"AMD": ["X"]}},
        {"held_symbols": [], "assessed_symbols": ["AMD"], "blocked": {"AMD": []}},
        {"held_symbols": "AMD", "assessed_symbols": ["AMD"], "blocked": {}},
    ),
)
def test_ps_081_malformed_frozen_record_fails_closed(record) -> None:
    with pytest.raises(ValueError):
        champion_persistence._holdings_policy_decision_from_record(
            record, held_symbols=frozenset(), candidates=_candidates(),
        )
