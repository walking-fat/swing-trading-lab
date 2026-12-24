#!/usr/bin/env bash
# Push the built public copy. This is the only way the public repository is updated.
# When and how to publish: .claude/skills/swing-public/SKILL.md.
#
#   tools/public/push_public.sh             show what would be pushed; pushes nothing
#   tools/public/push_public.sh <copy-id>   push. <copy-id> is the copy id from the summary
#                                           the owner approved (at least 7 characters).
#   FORCE=1 tools/public/push_public.sh <copy-id>
#                                           replace the public history after a rule change.
#                                           Needs the owner's yes for that push.
#
# It refuses unless all of this holds:
#   - it runs in the main checkout, and main there is pushed to origin;
#   - the copy was built from main by export_public.sh, from exactly that main, and has not
#     been touched since (same commit and deployed/* tags as the build stamp, nothing
#     uncommitted);
#   - the copy's remote is the one in tools/public/checks/public-remote.txt, and is not the
#     private repository;
#   - the push only adds commits and tags to the public repository (unless FORCE=1).
# The copy's pre-push hook refuses every push that does not come from this script.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
src="$(git -C "$here" rev-parse --show-toplevel)"
main_checkout="$(dirname "$(git -C "$here" rev-parse --path-format=absolute --git-common-dir)")"
out="$(dirname "$main_checkout")/swing-trading-lab"
confirm="${1:-}"
force="${FORCE:-0}"
tags='refs/tags/deployed/*'

stop() { echo "push: REFUSED. $*" >&2; exit 1; }

[ "$src" = "$main_checkout" ] || stop "Run this in the main checkout ($main_checkout), not a worktree."
[ -f "$out/.git/public-export" ] || stop "$out was not built by export_public.sh."
[ "$(cat "$out/.git/public-export")" = main ] || stop "$out is a preview, not a build from main."
stamp="$out/.git/public-export-stamp"
[ -s "$stamp" ] || stop "No build stamp. Run make public-export."
built_from="$(sed -n 's/^source=//p' "$stamp")"
built_copy="$(sed -n 's/^copy=//p' "$stamp")"

git -C "$main_checkout" fetch --quiet origin main || stop "Cannot fetch the private origin."
main_id="$(git -C "$main_checkout" rev-parse main)"
[ "$main_id" = "$(git -C "$main_checkout" rev-parse origin/main)" ] \
  || stop "main and origin/main differ in the private repository. Push or pull first."
[ "$main_id" = "$built_from" ] \
  || stop "The copy was built from ${built_from:0:7}, main is ${main_id:0:7}. Run make public-export."

[ "$(git -C "$out" branch --show-current)" = main ] || stop "The copy is not on main."
[ -z "$(git -C "$out" status --porcelain)" ] || stop "The copy has uncommitted changes."
copy_id="$(git -C "$out" rev-parse main)"
[ "$copy_id" = "$built_copy" ] || stop "The copy changed after the build. Run make public-export."

expected="$(grep -v '^[[:space:]]*#' "$here/checks/public-remote.txt" | grep -m1 . || true)"
[ -n "$expected" ] || stop "tools/public/checks/public-remote.txt names no remote."
actual="$(git -C "$out" remote get-url origin 2>/dev/null || true)"
[ -n "$actual" ] || stop "The copy has no remote. See 'First push only' in the swing-public skill."
[ "$actual" = "$expected" ] || stop "The copy's remote is $actual, expected $expected."
[ "$(git -C "$out" remote get-url --push origin)" = "$expected" ] || stop "The copy's push URL is not $expected."
[ "$(git -C "$main_checkout" remote get-url origin)" != "$expected" ] \
  || stop "The public remote is the private repository's origin."

git -C "$out" fetch --quiet origin || stop "Cannot fetch the public remote."
remote_id="$(git -C "$out" rev-parse --verify --quiet refs/remotes/origin/main || true)"
range="main"
if [ -n "$remote_id" ]; then
  if git -C "$out" merge-base --is-ancestor "$remote_id" main; then
    range="$remote_id..main"
  elif [ "$force" != 1 ]; then
    stop "The copy does not extend the public repository (a rule or old history changed). A force push needs the owner's yes: FORCE=1."
  fi
fi

local_tags="$(git -C "$out" for-each-ref --format='%(refname) %(objectname)' "$tags" | sort)"
[ "$local_tags" = "$(sed -n 's/^tag=//p' "$stamp" | sort)" ] \
  || stop "The deployed/* tags of the copy changed after the build. Run make public-export."
remote_tags="$(git -C "$out" ls-remote origin "$tags" | { grep -v '\^{}$' || true; } | awk '{print $2" "$1}' | sort)"
new_tag_names="$(comm -23 <(printf '%s\n' "$local_tags") <(printf '%s\n' "$remote_tags") | awk '{print $1}')"
new_tags="$(printf '%s\n' "$new_tag_names" | grep -c . || true)"
moved_tags="$(awk 'NR==FNR {public[$1]; next} $1 in public {print $1}' \
  <(printf '%s\n' "$remote_tags") <(printf '%s\n' "$new_tag_names" | grep . || true))"
[ -z "$moved_tags" ] || [ "$force" = 1 ] \
  || stop "Published tag(s) moved: $moved_tags. Replacing them needs the owner's yes: FORCE=1."
new_commits="$(git -C "$out" rev-list --count "$range")"

echo "push: copy ${copy_id:0:7}, built from private main ${main_id:0:7}, to $expected"
if [ -n "$remote_id" ] && [ "$range" = main ]; then
  echo "push: FORCE. This replaces the public history (public main is ${remote_id:0:7})."
fi
echo "push: $new_commits new commit(s), $new_tags new or moved deployed/* tag(s)"
[ -z "$new_tag_names" ] || printf '%s\n' "$new_tag_names" | sed 's|^refs/tags/|  |'
if [ "$new_commits" != 0 ]; then
  git -C "$out" --no-pager log --oneline -n 40 "$range"
  [ "$new_commits" -le 40 ] || echo "... $((new_commits - 40)) more"
  if [ "$range" != main ]; then
    git -C "$out" --no-pager diff --stat "$remote_id" main | tail -1
    docs="$(python3 "$here/check_public.py" "$out" --new-since "$remote_id")"
    if [ -n "$docs" ]; then
      echo "push: documents new to the public copy:"
      printf '%s\n' "$docs" | sed 's/^/  /'
    else
      echo "push: no document is new to the public copy"
    fi
  fi
fi

if [ "$new_commits" = 0 ] && [ "$new_tags" = 0 ] && [ "$remote_id" = "$copy_id" ]; then
  echo "push: the public repository is already up to date. Nothing to push."
  exit 0
fi
if [ -z "$confirm" ]; then
  echo "push: nothing was pushed. After the owner's yes: make public-push CONFIRM=${copy_id:0:7}"
  exit 0
fi
[ "${#confirm}" -ge 7 ] && [ "${copy_id#"$confirm"}" != "$copy_id" ] \
  || stop "CONFIRM=$confirm is not this copy (${copy_id:0:7}). The owner's yes was for another build."

export PUBLIC_PUSH_GUARD=1
if [ "$range" = main ] && [ -n "$remote_id" ]; then
  git -C "$out" push --no-follow-tags --force-with-lease="main:$remote_id" origin main
  [ -z "$local_tags" ] || git -C "$out" push --force origin "$tags:$tags"
else
  git -C "$out" push --no-follow-tags origin main
  [ -z "$local_tags" ] || git -C "$out" push ${moved_tags:+--force} origin "$tags:$tags"
fi

git -C "$out" fetch --quiet origin
[ "$(git -C "$out" rev-parse refs/remotes/origin/main)" = "$copy_id" ] \
  || stop "After the push the public main is not ${copy_id:0:7}. Check the remote."
remote_tags="$(git -C "$out" ls-remote origin "$tags" | { grep -v '\^{}$' || true; } | awk '{print $2" "$1}' | sort)"
[ "$remote_tags" = "$local_tags" ] || stop "After the push the deployed/* tags differ. Check the remote."
echo "push: OK. Public main is ${copy_id:0:7}; $(printf '%s\n' "$local_tags" | grep -c . || true) deployed/* tag(s) match."
