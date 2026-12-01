"""Keep usable selected-member evidence separate from discovery completeness."""

from collections.abc import Mapping
from typing import Any

from swing_trading_assistant.paper_universe import (
    LEGACY_PAPER_UNIVERSE_POLICY,
    SUPPORTED_PAPER_UNIVERSE_VERSIONS,
    WIDE_PAPER_UNIVERSE_POLICY,
    PaperUniversePolicy,
    universe_policy_for_version,
    verified_origin_tiers,
    wide_research_population_complete,
)

LEGACY_UNIVERSE_POLICY = LEGACY_PAPER_UNIVERSE_POLICY.complete_version
COVERAGE_UNIVERSE_POLICY = LEGACY_PAPER_UNIVERSE_POLICY.coverage_version
WIDE_UNIVERSE_POLICY = WIDE_PAPER_UNIVERSE_POLICY.complete_version
WIDE_COVERAGE_UNIVERSE_POLICY = WIDE_PAPER_UNIVERSE_POLICY.coverage_version
SUPPORTED_UNIVERSE_POLICIES = SUPPORTED_PAPER_UNIVERSE_VERSIONS
# SQL list of every supported release policy version (readers that select a
# session's release by policy; each still validates the row it selects).
SUPPORTED_UNIVERSE_POLICIES_SQL = ", ".join(
    f"'{version}'" for version in SUPPORTED_UNIVERSE_POLICIES
)


def research_population_sql(alias: str) -> str:
    """SQL predicate: ``alias`` is a complete, full research population.

    Legacy releases: complete 100-v1 with all 100 members (unchanged). Wide
    releases: complete 300-v1 whose hash-bound snapshot records the
    complete-release rule (``research_population_complete``); Python readers
    re-derive that flag from the snapshot (``research_population_complete``).
    """
    return f"""(
      {alias}.complete = true
      AND (
        ({alias}.policy_version = '{LEGACY_UNIVERSE_POLICY}'
         AND {alias}.target_size = {LEGACY_PAPER_UNIVERSE_POLICY.target_size}
         AND {alias}.core_count + {alias}.dynamic_count = {alias}.target_size)
        OR ({alias}.policy_version = '{WIDE_UNIVERSE_POLICY}'
            AND {alias}.target_size = {WIDE_PAPER_UNIVERSE_POLICY.target_size}
            AND {alias}.operational_usable = true
            AND {alias}.selection_snapshot->'research_population_complete' = 'true'::jsonb
            AND {alias}.selection_snapshot->'nomination_coverage_complete' = 'true'::jsonb
            AND {alias}.core_count + {alias}.dynamic_count <= {alias}.target_size)
      )
    )"""


def _release_policy(release: Mapping[Any, Any]) -> PaperUniversePolicy | None:
    snapshot = release.get("selection_snapshot")
    policy = release.get(
        "policy_version", snapshot.get("policy_version") if isinstance(snapshot, dict) else None
    )
    try:
        return universe_policy_for_version(policy)
    except ValueError:
        return None


def operational_release_usable(release: Mapping[Any, Any]) -> bool:
    """Coverage contract only; callers still validate hashes, authority and population."""
    snapshot = release.get("selection_snapshot")
    if not isinstance(snapshot, dict):
        return False
    policy = release.get("policy_version", snapshot.get("policy_version"))
    if policy == LEGACY_UNIVERSE_POLICY or policy is None:
        # Missing policy is retained for legacy projections; their callers validate identity.
        return release.get("complete") is True
    family = _release_policy(release)
    if family is None:
        return False
    target = family.target_size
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
        or (family.origin_tiers and covered != (policy == family.complete_version))
        or release.get("target_size") != target
        or snapshot.get("target_size") != target
        or not isinstance(core, list)
        or not isinstance(dynamic, list)
    ):
        return False
    members = core + [item.get("symbol") for item in dynamic if isinstance(item, dict)]
    if (
        not 1 <= len(core) <= len(members) <= target
        or len(members) != len(core) + len(dynamic)
        or len(core) != release.get("core_count")
        or len(dynamic) != release.get("dynamic_count")
        or any(not isinstance(symbol, str) or not symbol or symbol != symbol.strip().upper()
               for symbol in members)
        or len(set(members)) != len(members)
    ):
        return False
    if family.origin_tiers:
        try:
            verified_origin_tiers(snapshot)
        except (KeyError, TypeError, ValueError):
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


def research_population_complete(release: Mapping[Any, Any]) -> bool:
    """A complete release that is also a full research population.

    Legacy: all 100 members (core + dynamic = target). Wide: the complete-
    release rule (``paper_universe.wide_research_population_complete``),
    re-derived from the snapshot and equal to the flag the snapshot records,
    so a short wide pool still counts when the rule holds.
    """
    if not research_release_complete(release):
        return False
    family = _release_policy(release)
    if family is None:
        return False
    core_count = release.get("core_count")
    dynamic_count = release.get("dynamic_count")
    target = release.get("target_size")
    if (
        type(core_count) is not int
        or type(dynamic_count) is not int
        or target != family.target_size
    ):
        return False
    if not family.origin_tiers:
        return core_count + dynamic_count == target
    snapshot = release["selection_snapshot"]
    qualified = snapshot.get("qualified_dynamic_count")
    legacy_count = snapshot.get("legacy_dynamic_count")
    recorded = snapshot.get("research_population_complete")
    if type(qualified) is not int or type(legacy_count) is not int or type(recorded) is not bool:
        return False
    derived = wide_research_population_complete(
        core_count=core_count,
        dynamic_count=dynamic_count,
        qualified_dynamic_count=qualified,
        legacy_dynamic_count=legacy_count,
        coverage_complete=snapshot.get("nomination_coverage_complete") is True,
    )
    return derived and recorded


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
        "qualification_coverage_complete": research_population_complete(release),
    }
