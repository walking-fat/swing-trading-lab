#!/usr/bin/env python3
"""Generate the reviewer brief: tier, diff stat, test summary tail, deployed-vs-head markers.

Usage: review_brief.py <base> [<head>] [--baseline B.json] [--tests T.txt] [--out brief.md]
Reviewers get this brief plus the diff itself, not the runbooks.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import REPO, git  # noqa: E402
from classify_change import changed_files, classify  # noqa: E402

AUTHORITY = "tools/release/authority.md"


def build(base: str, head: str, baseline: Path | None, tests: Path | None) -> str:
    result = classify(changed_files(base, head))
    revision = git("rev-parse", head).strip()
    lines = [f"# Review brief {base}..{revision[:12]}", "",
             f"Tier: **{result['tier']}** (required reviewers: {result['required_reviewers']}). "
             f"Standing rules: {AUTHORITY}.", "",
             "Verdict JSON: {verdict: GO|NO-GO, revision, manifest_sha256, reviewer_agent_id, "
             "evidence: [...], blocking_findings: [...]}", "", "## Files by tier"]
    for tier, files in result["files_by_tier"].items():
        if files:
            shown = ", ".join(files[:30]) + (f", ... (+{len(files) - 30})" if len(files) > 30 else "")
            lines.append(f"- {tier} ({len(files)}): {shown}")
    lines += ["", "## Diff stat", "```", git("diff", "--stat=120", "--stat-count=40", f"{base}..{head}").rstrip(), "```"]
    if tests and tests.exists():
        tail = tests.read_text().splitlines()[-15:]
        lines += ["", f"## Test summary ({tests})", "```", *tail, "```"]
    if baseline and baseline.exists():
        snap = json.loads(baseline.read_text())
        lines += ["", f"## Deployed baseline ({snap.get('captured_at')})",
                  f"schema={snap.get('schema_revision')} health={snap.get('health', {}).get('status')}",
                  "", "| role | deployed | changed vs head |", "|---|---|---|"]
        for role, rev in snap.get("markers", {}).items():
            if len(rev) != 40:
                continue
            try:
                count = len(changed_files(rev, head))
                note = f"{count} files" if count else "same"
            except Exception:  # unknown locally
                note = "revision not in local repo"
            lines.append(f"| {role} | {rev[:12]} | {note} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("head", nargs="?", default="HEAD")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--tests", type=Path)
    parser.add_argument("--out", type=Path, default=REPO / ".release/brief.md")
    args = parser.parse_args(argv)
    text = build(args.base, args.head, args.baseline, args.tests)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text)
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
