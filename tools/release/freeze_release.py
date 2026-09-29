#!/usr/bin/env python3
"""Freeze a release candidate into a manifest the gate and reviewers bind to.

Usage: freeze_release.py <base> [<head>] --baseline B.json --tests T.txt [--out M.json]
                         [--delta-from PREV_MANIFEST.json] [--allow-dirty]
The manifest records the head revision, tier, sha256 of every released file at head
(null when deleted), the baseline sha256 and the test summary path/sha256.
Released files exclude T0 docs/runbooks (listed under "unreleased_t0_files", unhashed),
so a later runbook fix does not invalidate the freeze. A T0-only range hashes all files.
--delta-from records that this candidate is a fix on top of a reviewed manifest; it is
refused when the fix itself touches T2 files (then a full re-review is required).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import REPO, canonical, git, sha256_bytes, sha256_file, write_json  # noqa: E402
from classify_change import changed_files, classify, tier_of  # noqa: E402


def blob_hash(revision: str, path: str) -> str | None:
    result = subprocess.run(["git", "show", f"{revision}:{path}"], cwd=REPO,
                            capture_output=True, check=False)
    return sha256_bytes(result.stdout) if result.returncode == 0 else None


def build(base: str, head: str, baseline: Path, tests: Path,
          delta_from: Path | None = None) -> dict:
    revision = git("rev-parse", head).strip()
    base_rev = git("rev-parse", base).strip()
    files = changed_files(base_rev, revision)
    result = classify(files)
    released = [f for f in files if tier_of(f) != "T0"] or list(files)
    unreleased = sorted(set(files) - set(released))
    manifest = {
        "schema": 1,
        "revision": revision,
        "base": base_rev,
        "tier": result["tier"],
        "required_reviewers": result["required_reviewers"],
        "files_by_tier": result["files_by_tier"],
        "files": {f: blob_hash(revision, f) for f in sorted(released)},
        "unreleased_t0_files": unreleased,
        "baseline": {"path": str(baseline), "sha256": sha256_file(baseline)},
        "tests": {"path": str(tests), "sha256": sha256_file(tests)},
        "frozen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if delta_from is not None:
        previous = json.loads(delta_from.read_text())
        delta = classify(changed_files(previous["revision"], revision))
        if delta["tier"] == "T2":
            raise ValueError("delta touches T2 files; full re-review required: "
                             + ", ".join(delta["files_by_tier"]["T2"]))
        manifest["delta_from"] = {"manifest_sha256": sha256_file(delta_from),
                                  "revision": previous["revision"], "tier": delta["tier"],
                                  "files": sorted(sum(delta["files_by_tier"].values(), []))}
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("base")
    parser.add_argument("head", nargs="?", default="HEAD")
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--tests", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=REPO / ".release/manifest.json")
    parser.add_argument("--delta-from", type=Path)
    parser.add_argument("--allow-dirty", action="store_true")
    args = parser.parse_args(argv)
    if not args.allow_dirty and git("status", "--porcelain", "--untracked-files=no").strip():
        raise SystemExit("NO-FREEZE: tracked changes are uncommitted (commit or --allow-dirty)")
    try:
        manifest = build(args.base, args.head, args.baseline, args.tests, args.delta_from)
    except ValueError as error:
        raise SystemExit("NO-FREEZE: " + str(error)) from None
    write_json(args.out, manifest)
    print(f"frozen {args.out} tier={manifest['tier']} revision={manifest['revision'][:12]} "
          f"manifest_sha256={sha256_bytes(canonical(manifest).encode())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
