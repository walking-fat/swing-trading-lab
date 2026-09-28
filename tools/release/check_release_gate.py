#!/usr/bin/env python3
"""Check that saved independent reviews cover the frozen manifest, by tier.

Usage: check_release_gate.py <manifest.json> [review.json ...]
T0 needs 0 reviews, T1 1, T2 2 distinct reviewers. Each review is JSON:
  {"verdict": "GO", "revision": <40-hex>, "manifest_sha256": <64-hex>,
   "reviewer_agent_id": "...", "evidence": ["..."], "blocking_findings": []}
A short "revision" (>= 7 hex) is accepted when it uniquely resolves to the frozen one.
A review of the manifest named in the current manifest's "delta_from" still counts,
provided at least one GO review covers the current manifest (delta re-review).
Also verifies the frozen revision is an ancestor of HEAD and every released file is
unchanged at both the frozen revision and HEAD (unrelated later commits are allowed).
Prints JSON and exits 0 on GO; exits non-zero with "NO-GO: reason" otherwise.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import git, sha256_bytes  # noqa: E402
from freeze_release import blob_hash  # noqa: E402

REQUIRED = {"T0": 0, "T1": 1, "T2": 2}
HEX = set("0123456789abcdef")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key: " + key)
        result[key] = value
    return result


def read_json(raw) -> dict:
    value = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(value, dict):
        raise ValueError("JSON object required")
    return value


def is_hex(value, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and set(value) <= HEX


def same_revision(value, revision: str, verify_repo: bool) -> bool:
    """Full match, or a unique short sha (>= 7 hex) of the frozen revision."""
    if value == revision:
        return True
    if not (isinstance(value, str) and 7 <= len(value) < 40 and set(value) <= HEX
            and revision.startswith(value)):
        return False
    if not verify_repo:
        return True
    try:  # git refuses an ambiguous prefix
        return git("rev-parse", "--verify", "--quiet", value + "^{commit}").strip() == revision
    except subprocess.CalledProcessError:
        return False


def check(manifest_path: Path, review_paths: list[Path], verify_repo: bool = True) -> dict:
    raw = manifest_path.read_bytes()
    digest = sha256_bytes(raw)
    manifest = read_json(raw)
    revision = manifest.get("revision")
    if not is_hex(revision, 40):
        raise ValueError("invalid manifest revision")
    tier = manifest.get("tier")
    if tier not in REQUIRED:
        raise ValueError("invalid tier")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("manifest has no files")
    if verify_repo:
        # Later commits are fine unless they change a released file (then re-freeze).
        git("merge-base", "--is-ancestor", revision, "HEAD")
        for name, expected in files.items():
            if blob_hash(revision, name) != expected:
                raise ValueError("file hash mismatch at frozen revision: " + name)
            if blob_hash("HEAD", name) != expected:
                raise ValueError("released file changed since freeze (re-freeze): " + name)
    delta = manifest.get("delta_from") or {}
    delta_sha = delta.get("manifest_sha256")
    if delta and delta.get("tier") not in ("T0", "T1"):
        raise ValueError("delta re-review only allowed for T0/T1 fixes")

    reviewers: set[str] = set()
    current = 0
    for path in review_paths:
        review = read_json(path.read_text())
        who = review.get("reviewer_agent_id")
        if not isinstance(who, str) or not who.strip() or who == "/root":
            raise ValueError(f"{path.name}: independent reviewer identity required")
        if review.get("verdict") != "GO":
            raise ValueError(f"{path.name}: verdict is not GO")
        evidence = review.get("evidence")
        if (not isinstance(evidence, list) or not evidence
                or any(not isinstance(e, str) or not e.strip() for e in evidence)):
            raise ValueError(f"{path.name}: evidence missing")
        if review.get("blocking_findings") != []:
            raise ValueError(f"{path.name}: unresolved blocking findings")
        covered = review.get("manifest_sha256")
        if covered == digest and same_revision(review.get("revision"), revision, verify_repo):
            current += 1
        elif delta_sha and covered == delta_sha and same_revision(
                review.get("revision"), delta.get("revision") or "", verify_repo):
            pass  # earlier full review, carried by delta re-review
        else:
            raise ValueError(f"{path.name}: review does not cover this manifest")
        if who in reviewers:
            raise ValueError(f"{path.name}: duplicate reviewer {who}")
        reviewers.add(who)

    need = REQUIRED[tier]
    if len(reviewers) < need:
        raise ValueError(f"{tier} needs {need} distinct GO reviewers, got {len(reviewers)}")
    if need and current < 1:
        raise ValueError("at least one GO review must cover the current manifest")
    return {"verdict": "GO", "tier": tier, "revision": revision, "manifest_sha256": digest,
            "reviewers": sorted(reviewers), "delta": bool(delta)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("reviews", type=Path, nargs="*")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(check(args.manifest, args.reviews)))
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        raise SystemExit("NO-GO: " + str(error)) from None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
