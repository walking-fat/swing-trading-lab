"""Keep usable selected-member evidence separate from discovery completeness."""

from collections.abc import Mapping
from typing import Any

LEGACY_UNIVERSE_POLICY = "paper-research-dynamic-100-v1"
COVERAGE_UNIVERSE_POLICY = "paper-research-dynamic-100-v2"
SUPPORTED_UNIVERSE_POLICIES = (LEGACY_UNIVERSE_POLICY, COVERAGE_UNIVERSE_POLICY)


def operational_release_usable(release: Mapping[Any, Any]) -> bool:
    """Coverage contract only; callers still validate hashes, authority and population."""
    snapshot = release.get("selection_snapshot")
    if not isinstance(snapshot, dict):
        return False
    policy = release.get("policy_version", snapshot.get("policy_version"))
    if policy != COVERAGE_UNIVERSE_POLICY:
        # Missing policy is retained for legacy projections; their callers validate identity.
        return policy in (None, LEGACY_UNIVERSE_POLICY) and release.get("complete") is True
    unavailable = snapshot.get("unavailable_nominations")
    covered = snapshot.get("nomination_coverage_complete")
    core = snapshot.get("core_symbols")
    dynamic = snapshot.get("dynamic_members")
    if (
        snapshot.get("policy_version") != policy
        or release.get("operational_usable") is not True
        or snapshot.get("selection_processing_complete") is not True
        or type(covered) is not bool
        or release.get("complete") is not covered
        or not isinstance(unavailable, list)
        or covered != (not unavailable)
        or release.get("target_size") != 100
        or snapshot.get("target_size") != 100
        or not isinstance(core, list)
        or not isinstance(dynamic, list)
    ):
        return False
    members = core + [item.get("symbol") for item in dynamic if isinstance(item, dict)]
    if (
        not 1 <= len(core) <= len(members) <= 100
        or len(members) != len(core) + len(dynamic)
        or len(core) != release.get("core_count")
        or len(dynamic) != release.get("dynamic_count")
        or any(not isinstance(symbol, str) or not symbol or symbol != symbol.strip().upper()
               for symbol in members)
        or len(set(members)) != len(members)
    ):
        return False
    unavailable_symbols: set[str] = set()
    for item in unavailable:
        if (
            not isinstance(item, dict)
            or item.get("reason") != "PROFILE_UNAVAILABLE"
            or type(item.get("http_status")) is not int
            or item.get("http_status") != 404
            or not isinstance(item.get("symbol"), str)
            or not item.get("nomination_id")
            or item["symbol"] in members
            or item["symbol"] in unavailable_symbols
        ):
            return False
        unavailable_symbols.add(item["symbol"])
    return True


def research_release_complete(release: Mapping[Any, Any]) -> bool:
    """Operational fallback is never full-coverage research qualification evidence."""
    return release.get("complete") is True and operational_release_usable(release)


def release_coverage_facts(release: Mapping[Any, Any]) -> dict[str, Any]:
    snapshot = release["selection_snapshot"]
    unavailable = snapshot.get("unavailable_nominations", [])
    selected_count = len(snapshot.get("core_symbols", [])) + len(
        snapshot.get("dynamic_members", [])
    )
    return {
        "policy_version": release.get("policy_version", snapshot.get("policy_version")),
        "selection_processing_complete": operational_release_usable(release),
        "nomination_coverage_complete": research_release_complete(release),
        "unavailable_nomination_count": len(unavailable),
        "unavailable_nominations": unavailable,
        "selected_member_count": selected_count,
        "target_member_capacity": release.get("target_size"),
        "qualification_coverage_complete": (
            research_release_complete(release) and selected_count == 100
        ),
    }
