#!/usr/bin/env bash
# Build the public copy of this repository. It never pushes and never changes this repo.
# When and how to publish: .claude/skills/swing-public/SKILL.md.
#
#   tools/public/export_public.sh              build from main into ../swing-trading-lab
#   tools/public/export_public.sh <other-ref>  preview build into ../swing-trading-lab-preview
#
# Only a build from main may be pushed. A preview is rebuilt from scratch every time.
# Needs git-filter-repo and gitleaks (brew install git-filter-repo gitleaks).
#
# What it does, on a fresh clone of that one ref (no other branches):
#   1. removes the owner's private records from every commit
#      (tools/public/rules/private-paths.txt: decisions, work board, review notes,
#      strategy specs and studies);
#   2. replaces host identifiers, local paths and a few account details in every file and
#      commit message
#      (tools/public/rules/replacements.txt, "old==>new" per line);
#   3. maps the author email to the GitHub noreply address (tools/public/rules/mailmap);
#   4. leaves tools/public/rules/ out of the copy, because it lists the removed values;
#   5. fails unless gitleaks is clean and nothing from steps 1 and 2 is left anywhere.
# Commit dates, messages and co-author lines are kept.
#
# The same main and the same rules always give the same commit ids, so a later run
# fast-forwards the copy and a normal push updates the public remote. Changing a file in
# tools/public/rules/ rewrites the ids: the script then stops and says so, and the public
# remote needs a force push (owner decision).
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
src="$(git -C "$here" rev-parse --show-toplevel)"
main_checkout="$(dirname "$(git -C "$here" rev-parse --path-format=absolute --git-common-dir)")"
ref="${1:-main}"
rules="$here/rules/replacements.txt"
mailmap="$here/rules/mailmap"
private="$here/rules/private-paths.txt"
gitleaks_config="$here/gitleaks.toml"

if [ "$ref" = main ]; then
  out="$(dirname "$main_checkout")/swing-trading-lab"
else
  out="$(dirname "$main_checkout")/swing-trading-lab-preview"
  echo "export: PREVIEW of $ref. Never push a preview."
fi

for tool in git-filter-repo gitleaks python3; do
  command -v "$tool" >/dev/null || { echo "export: $tool is not installed" >&2; exit 2; }
done
for f in "$rules" "$mailmap" "$private"; do
  [ -s "$f" ] || { echo "export: rules file is missing: $f" >&2; exit 2; }
done
if [ -e "$out" ] && [ ! -f "$out/.git/public-export" ]; then
  echo "export: $out exists and was not made by this script; refusing to touch it" >&2
  exit 2
fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

git clone --quiet --no-local --single-branch --branch "$ref" "$src" "$work/repo"
cd "$work/repo"
git filter-repo --quiet \
  --paths-from-file "$private" --invert-paths \
  --replace-text "$rules" \
  --replace-message "$rules" \
  --mailmap "$mailmap"
[ "$(git branch --show-current)" = main ] || git branch -m main

echo "export: checking the copy"
fail=0
gitleaks git --no-banner --redact --config "$gitleaks_config" --log-level warn . || fail=1

history="$work/history.txt"
{ git log --all --format='%H%n%an <%ae>%n%cn <%ce>%n%B' -p --no-color
  git for-each-ref --format='%(refname) %(taggername) %(taggeremail)%0a%(contents)' refs/tags
} > "$history"
while IFS= read -r line; do
  old="${line%%==>*}"
  [ -n "$old" ] || continue
  if grep -qF -- "$old" "$history"; then
    echo "export: a replaced value is still present (rule ${old:0:4}...)" >&2
    fail=1
  fi
done < "$rules"
# Written in two parts so this file does not match its own check.
local_names="(^|[^A-Za-z])walking""_fat([^A-Za-z]|$)|Mac""Book"
if grep -qE "$local_names" "$history"; then
  echo "export: a local user or machine name is still present" >&2
  fail=1
fi
git log --all --name-only --format= | sort -u > "$work/paths.txt"
if ! python3 - "$private" "$work/paths.txt" <<'PY'
import re
import sys

rules = [line.strip() for line in open(sys.argv[1]) if line.strip()]
paths = [line.rstrip("\n") for line in open(sys.argv[2]) if line.strip()]
left = set()
for rule in rules:
    if rule.startswith("regex:"):
        pattern = re.compile(rule[len("regex:"):])
        left.update(p for p in paths if pattern.match(p))
    else:
        left.update(p for p in paths if p == rule or p.startswith(rule.rstrip("/") + "/"))
if left:
    print(f"export: {len(left)} private path(s) still in the copy", file=sys.stderr)
sys.exit(1 if left else 0)
PY
then
  fail=1
fi
if grep -E '(^|/)(\.env(\.[^/]+)?|[^/]+\.(pem|key|p12|pfx|dump|bundle))$' "$work/paths.txt" \
   | grep -qv '^\.env\.example$'; then
  echo "export: a secret-type file is in the copy" >&2
  fail=1
fi
[ "$fail" = 0 ] || { echo "export: FAILED, nothing was written to $out" >&2; exit 1; }

commits="$(git rev-list --count main)"
head_id="$(git rev-parse --short main)"
if [ "$ref" != main ]; then
  rm -rf "$out"
fi
if [ -d "$out/.git" ]; then
  git -C "$out" fetch --quiet "$work/repo" '+refs/heads/main:refs/remotes/export/main'
  if ! git -C "$out" merge-base --is-ancestor main refs/remotes/export/main; then
    echo "export: the new copy does not extend $out (a rule or old history changed)." >&2
    echo "export: move $out aside and run again; the public remote then needs a force push." >&2
    exit 1
  fi
  git -C "$out" fetch --quiet --tags "$work/repo"
  git -C "$out" checkout --quiet main
  git -C "$out" merge --quiet --ff-only refs/remotes/export/main
else
  mkdir -p "$(dirname "$out")"
  mv "$work/repo" "$out"
  echo "$ref" > "$out/.git/public-export"
fi
echo "export: OK $out is at $head_id ($commits commits). Nothing was pushed."
