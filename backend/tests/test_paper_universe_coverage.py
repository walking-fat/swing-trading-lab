from copy import deepcopy
from datetime import date

import pytest

from swing_trading_assistant.advisor import _verified_release_symbols
from swing_trading_assistant.opportunities import OpportunityError, _members, _validate_evaluations
from swing_trading_assistant.paper_universe_coverage import (
    operational_release_usable,
    release_coverage_facts,
    research_release_complete,
)
from swing_trading_assistant.persistence.champion import _hash_json


def _release():
    snapshot = {
        "schema_version": "1.0", "policy_version": "paper-research-dynamic-100-v2",
        "signal_session": "2026-09-14", "base_universe_version": "test",
        "target_size": 100, "core_symbols": [f"T{i:03}" for i in range(100)],
        "dynamic_members": [], "paper_authority": True, "live_authority": False,
        "selection_processing_complete": True, "nomination_coverage_complete": False,
        "unavailable_nominations": [{
            "nomination_id": "91acbc47-6268-4749-8233-7e2e5b73f565", "symbol": "MISSING",
            "reason": "PROFILE_UNAVAILABLE", "http_status": 404,
        }],
    }
    return {
        **snapshot, "signal_session": date(2026, 9, 14), "core_count": 100,
        "dynamic_count": 0, "complete": False, "operational_usable": True,
        "selection_snapshot": snapshot, "decision_hash": _hash_json(snapshot),
    }


def test_usable_member_evidence_never_becomes_discovery_qualification():
    release = _release()
    assert operational_release_usable(release)
    assert not research_release_complete(release)
    assert len(_members(release)) == 100
    assert len(_verified_release_symbols(release)) == 100
    facts = release_coverage_facts(release)
    assert facts["unavailable_nomination_count"] == 1
    assert facts["nomination_coverage_complete"] is False
    assert facts["qualification_coverage_complete"] is False


@pytest.mark.parametrize("damage", [
    "complete", "covered", "missing", "unusable", "pending", "member", "status", "duplicate",
])
def test_inconsistent_coverage_cannot_become_usable_or_qualified(damage):
    release = deepcopy(_release())
    snapshot = release["selection_snapshot"]
    if damage == "complete":
        release["complete"] = True
    elif damage == "covered":
        snapshot["nomination_coverage_complete"] = True
    elif damage == "missing":
        snapshot.pop("unavailable_nominations")
    elif damage == "unusable":
        release["operational_usable"] = False
    elif damage == "pending":
        snapshot["selection_processing_complete"] = False
    elif damage == "member":
        snapshot["unavailable_nominations"][0]["symbol"] = "T000"
    elif damage == "status":
        snapshot["unavailable_nominations"][0]["http_status"] = 429
    else:
        snapshot["unavailable_nominations"] *= 2
    release["decision_hash"] = _hash_json(snapshot)
    assert not operational_release_usable(release)
    assert not research_release_complete(release)
    assert _verified_release_symbols(release) is None
    with pytest.raises(OpportunityError):
        _members(release)


def test_operational_selection_does_not_add_a_new_minimum_100_gate():
    release = _release()
    release["selection_snapshot"]["core_symbols"] = ["SPY"]
    release["core_count"] = 1
    assert operational_release_usable(release)
    assert not research_release_complete(release)


def test_legacy_complete_release_meaning_is_unchanged():
    release = _release()
    release["policy_version"] = "paper-research-dynamic-100-v1"
    release["selection_snapshot"] = {
        "policy_version": release["policy_version"], "core_symbols": ["SPY"],
    }
    release["complete"] = True
    release.pop("operational_usable")
    assert operational_release_usable(release)
    assert research_release_complete(release)


@pytest.mark.parametrize("unavailable", [False, True])
def test_short_operational_population_retains_members_without_research_credit(unavailable):
    from test_opportunities import NOW, _cohort

    release, authority, rows = _cohort()
    snapshot = release["selection_snapshot"]
    symbols = snapshot["core_symbols"][:74]
    snapshot["core_symbols"] = symbols[:54]
    snapshot["dynamic_members"] = [{"symbol": symbol} for symbol in symbols[54:]]
    release.update({"core_count": 54, "dynamic_count": 20})
    if unavailable:
        snapshot.update({
            key: value for key, value in _release()["selection_snapshot"].items()
            if key in {"policy_version", "selection_processing_complete",
                       "nomination_coverage_complete", "unavailable_nominations"}
        })
        release.update({"policy_version": snapshot["policy_version"], "complete": False,
                        "operational_usable": True})
    release["decision_hash"] = _hash_json(snapshot)
    rows = rows[:74]
    for row in rows:
        decision = row["decision_snapshot"]
        decision["features"]["universe"] = {
            "version": f"{release['policy_version']}:{release['decision_hash'][:12]}",
            "bucket": "core_test" if row["symbol"] in symbols[:54] else "dynamic_candidate",
        }
        row["decision_hash"] = _hash_json(decision)
    assert _members(release) == tuple(symbols)
    assert _verified_release_symbols(release) == tuple(symbols)
    _validate_evaluations(release, authority, rows, NOW)
    facts = release_coverage_facts(release)
    assert facts["selected_member_count"] == 74
    assert facts["target_member_capacity"] == 100
    assert facts["nomination_coverage_complete"] is not unavailable
    assert facts["qualification_coverage_complete"] is False
    for missing_index in (0, 73):
        with pytest.raises(OpportunityError, match="population is incomplete"):
            _validate_evaluations(release, authority,
                                  rows[:missing_index] + rows[missing_index + 1:], NOW)
    # The immutable core cannot be omitted from an otherwise apparently complete read.
    snapshot["core_symbols"].pop()
    release["decision_hash"] = _hash_json(snapshot)
    assert _verified_release_symbols(release) is None
    with pytest.raises(OpportunityError):
        _members(release)
