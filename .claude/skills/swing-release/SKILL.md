---
name: swing-release
description: Check swing-trading-assistant Paper host health (read-only), or ship an authorized fix/change through the tiered release flow (classify, test, review by tier, freeze, deploy affected roles, 5-minute acceptance). Use for health checks, bug fixes and releases of this repo.
---

# Swing release (tiered)

Rules: [tools/release/authority.md](../../../tools/release/authority.md). Read it once; do not restate it.
Roles (only the coordinator releases; a task worker deploys only if its prompt says so), close-out and the read-only `make sync-check` before and after a release: [CLAUDE.md](../../../CLAUDE.md). Scripts live in `tools/release/` (stdlib, py3.9); outputs go to `.release/` (gitignored).

## Health-only requests
Read-only. `python3 tools/release/capture_baseline.py --cache` (markers, images, schema, timers, env hash, last health line). Report; do not repair or deploy unless separately authorized.

## Release flow
1. **Classify**: `python3 tools/release/classify_change.py <deployed-base> HEAD` (`make release-classify BASE=<rev>`).
   - T0: only docs/**, *.md, .claude/**, tools/release/** -> no review, no deploy.
   - T1: non-trading code -> 1 fresh reviewer.
   - T2: worker/execution/strategy/governor/planning/brokers/persistence/policy modules, migrations, compose*.yaml, deploy/** -> 2 sequential fresh reviewers.
   - Base = the deployed marker revision of each affected role (from the baseline), not main.
2. **Test**: run the affected suites (`make test-host` or `make test`; `make release-test` for tools/release), tee the summary to `.release/tests.txt`.
3. **Baseline**: `capture_baseline.py --cache` once; reuse while markers are unchanged. Do not re-measure.
4. **Freeze**: `python3 tools/release/freeze_release.py <base> HEAD --baseline .release/baseline.json --tests .release/tests.txt` (clean tree required). Never hand-write manifests or hashes. T0 docs/runbooks are listed but not hashed, so a later runbook fix does not invalidate the freeze.
5. **Review (T1/T2)**: `python3 tools/release/review_brief.py <base> HEAD --baseline .release/baseline.json --tests .release/tests.txt --manifest .release/manifest.json` (embeds the exact gate JSON with full revision and `manifest_sha256`).
   Give each fresh reviewer (subagent with no prior context) only the brief plus `git diff <base>..HEAD` of the changed files. Not the runbooks.
   Reviewer returns that JSON `{verdict, revision, manifest_sha256, reviewer_agent_id, evidence[], blocking_findings[]}`, saved under `.release/reviews/`.
   T2: second reviewer starts only after the first returns GO.
   NO-GO: fix, commit, re-freeze. If the fix touches only T0/T1 files, freeze with `--delta-from <old manifest>` and have one fresh reviewer check just the delta; earlier GO reviews carry over. A fix touching T2 files needs full re-review.
6. **Gate**: `python3 tools/release/check_release_gate.py .release/manifest.json <reviews...>` must print GO. Unrelated later commits do not invalidate it; re-freeze only if the release content changes.
   **Stage** (image roles): `python3 tools/release/stage_release.py .release/manifest.json` (tree tarball without `.env*`, `.git`, dumps, backups or caches; `--network none` build over the running dependency layer, import/alembic/host-script checks, `:stage-<rev12>` tags; touches nothing running).
7. **Deploy affected roles** only (the roles whose code the diff touches), outside market hours: backup first, then `docker compose -p swing-trading-assistant -f compose.yaml -f compose.cloud-paper.yaml up -d --no-deps <role>` per `backend/docs/setup/cloud-operations.md`. Reusable read-only broker/exposure/reconciliation checks and the host release guard are in `deploy/contract-o/` (past one-shot bundles are in git history). Update each role's `/opt/swing-trading-assistant/.<role>-revision` marker. There is no UI role.
   - Preserve the mode-600 cloud `.env` and `.env.notification`; never put them in a release archive or build context. When syncing the tree, exclude `/.env.example` (it changes the baseline env hash).
   - A one-shot Compose command run from a streamed script must detach stdin: `docker compose ... run --rm -T migrate </dev/null` (`-T` alone lets the container consume the rest of the script).
8. **Accept**: `python3 tools/release/accept_window.py --minutes 5` must exit 0 (continuous healthy samples; prints protection/reconciliation fields). On failure: roll back the role to the baseline image, report, stop. T1 stops here.
   T2 also needs the next session: `python3 tools/release/accept_window.py --minutes 5 --next-session --sessions-json .release/sessions.json --deployed-at <deploy UTC ISO>` must print `"outcome": "ACCEPTED"` (exit 0) after the first eligible regular session following the deploy. Build `sessions.json` read-only with `python3 tools/release/dump_sessions.py --deploy-date <UTC date>` (the stored Alpaca calendar rows `date`/`open`/`close`, deploy day through +10 days). The run re-reads the journal from `--deployed-at`, so it can be restarted or run after the close. PENDING (exit 2): re-run after the session; it is not a failure. FAILED (exit 1): report and diagnose; roll back to the baseline image only if the release notes say rollback is still safe (e.g. no new journal kinds written yet), otherwise fix forward.
9. Record: commit the manifest summary + gate output + accept result to `docs/` in one short status note, and add a one-line entry to `docs/upgrade/HISTORY.md`.
10. Sync the remote: tag `deployed/<date>-<task>` on the deployed commit, `git push origin main deployed/<date>-<task>` (never force; the pre-push guard must pass). See "Remote and backup" in docs/architecture-and-operations.md.
11. Close out per [CLAUDE.md](../../../CLAUDE.md); `make sync-check` must print `RESULT: IN SYNC`.

## Blocked
Missing authority, a safety incident, or market hours without an active incident -> stop with a precise blocked note; do not work around it.
