"""Verify a role-specific image overlay against its frozen inventory and file changes.

This is a source/dependency gate, not an independent review or deployment authority.
Inputs use the inventory shape of the guarded production release helper. Only
explicit Python file additions/replacements are permitted; dependency changes and
file removal require a separately designed release, never an implicit overlay.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any

SECTIONS = frozenset({"modules", "source", "scripts", "migrations"})
SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def file_map(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("File inventory must be an object")
    for name, digest in value.items():
        path = PurePosixPath(name)
        if (
            not isinstance(name, str)
            or path.is_absolute()
            or ".." in path.parts
            or str(path) != name
            or path.suffix != ".py"
            or not isinstance(digest, str)
            or not SHA256.fullmatch(digest)
        ):
            raise ValueError("Invalid inventory path or SHA256")
    return value


def verify_overlay(
    baseline: dict[str, Any], candidate: dict[str, Any], changes: dict[str, Any]
) -> dict[str, int]:
    expected_keys = SECTIONS | {"dependencies"}
    if set(baseline) != expected_keys or set(candidate) != expected_keys:
        raise ValueError("Incomplete or unknown inventory sections")
    if set(changes) != SECTIONS:
        raise ValueError("Changes must explicitly specify every file section")
    dependencies = baseline["dependencies"]
    if not isinstance(dependencies, list) or not dependencies:
        raise ValueError("Missing dependency inventory")
    if candidate["dependencies"] != dependencies:
        raise ValueError("Unreviewed dependency drift")
    counts = {}
    for section in sorted(SECTIONS):
        before = file_map(baseline[section])
        after = file_map(candidate[section])
        updates = file_map(changes[section])
        if section in {"modules", "source"} and not before:
            raise ValueError("Empty application inventory")
        if any(before.get(name) == digest for name, digest in updates.items()):
            raise ValueError("Change list includes unchanged files")
        if after != before | updates:
            raise ValueError(f"Unreviewed {section} drift or missing reviewed update")
        counts[section] = len(updates)
    if candidate["modules"] != candidate["source"]:
        raise ValueError("Installed application differs from reviewed source")
    return counts


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("changes", type=Path)
    args = parser.parse_args()
    try:
        inputs = [
            json.loads(path.read_text(), object_pairs_hook=unique_object)
            for path in (args.baseline, args.candidate, args.changes)
        ]
        counts = verify_overlay(*inputs)
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise SystemExit(f"NO-GO inventory: {error}") from None
    print(json.dumps({"inventory": "PASS", "reviewed_file_changes": counts}))


if __name__ == "__main__":
    main()
