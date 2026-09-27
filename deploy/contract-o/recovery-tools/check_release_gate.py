#!/usr/bin/env python3
"""Verify two saved independent reviews bind to an intact release manifest."""
import argparse
import hashlib
import json
from pathlib import Path


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key: " + key)
        result[key] = value
    return result


def read_json(raw):
    value = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(value, dict):
        raise ValueError("JSON object required")
    return value


def check(manifest_path, review_paths):
    if manifest_path.is_symlink() or any(p.is_symlink() for p in manifest_path.parents):
        raise ValueError("Symlink in manifest path")
    raw = manifest_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    manifest = read_json(raw)
    revision = manifest["revision"]
    if not isinstance(revision, str) or len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
        raise ValueError("Invalid source revision")
    root = manifest_path.parent.resolve()
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("Nonempty release file inventory required")
    entries = list(root.rglob("*"))
    if any(p.is_symlink() or not (p.is_file() or p.is_dir()) for p in entries):
        raise ValueError("Non-regular entry in release inventory")
    actual = {str(p.relative_to(root)) for p in entries if p.is_file()}
    if actual != set(files) | {manifest_path.name}:
        raise ValueError("Release inventory differs from manifest")
    for name, expected in files.items():
        if (not isinstance(name, str) or Path(name).is_absolute()
                or str(Path(name)) != name or ".." in Path(name).parts
                or not isinstance(expected, str) or len(expected) != 64
                or any(c not in "0123456789abcdef" for c in expected)):
            raise ValueError("Invalid release file inventory")
        if any(p.is_symlink() for p in (root / name, *(root / name).parents)):
            raise ValueError("Symlink in release inventory")
        path = (root / name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("Invalid release file")
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("Release file changed: " + name)
    if any(p.resolve().is_relative_to(root) for p in review_paths):
        raise ValueError("Review records must be outside release bundle")
    reviews = [read_json(p.read_text()) for p in review_paths]
    if len(reviews) != 2:
        raise ValueError("Exactly two independent reviews required")
    ids = set()
    for review in reviews:
        if review.get("verdict") != "GO":
            raise ValueError("Review is not GO")
        if review.get("revision") != revision or review.get("manifest_sha256") != digest:
            raise ValueError("Review does not cover current release")
        reviewer = review.get("reviewer_agent_id")
        if not isinstance(reviewer, str) or not reviewer.strip() or reviewer == "/root":
            raise ValueError("Independent reviewer identity required")
        ids.add(reviewer)
        evidence = review.get("evidence")
        if (not isinstance(evidence, list) or not evidence
                or any(not isinstance(item, str) or not item.strip() for item in evidence)
                or review.get("blocking_findings") != []):
            raise ValueError("Review evidence missing or blocker unresolved")
    if len(ids) != 2:
        raise ValueError("Two distinct reviewers required")
    return {"verdict": "GO", "revision": revision, "manifest_sha256": digest,
            "reviewers": sorted(ids)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("reviews", type=Path, nargs=2)
    args = parser.parse_args()
    try:
        print(json.dumps(check(args.manifest, args.reviews)))
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SystemExit("NO-GO: " + str(error)) from None
