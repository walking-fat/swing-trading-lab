---
name: swing-release
description: Check swing-trading-assistant Paper host health (read-only), or ship an authorized fix/change through the tiered release flow (classify, test, review by tier, freeze, deploy affected roles, 5-minute acceptance). Use for health checks and for releasing a bug fix or change that is already built and merged to main.
---

# Swing release (tiered)

Rules: [tools/release/authority.md](../../../tools/release/authority.md). Read it once; do not restate it.
Roles (only the coordinator releases; a task worker deploys only if its prompt says so), close-out and the read-only `make sync-check` before and after a release: [CLAUDE.md](../../../CLAUDE.md). Scripts live in `tools/release/` (stdlib, py3.9); outputs go to `.release/` (gitignored).
Who does what: the coordinator runs every step below except the deploy itself, which the owner runs from a script the coordinator writes (step 7). The audit and workers send branches to the coordinator; they never start a release.

## Health-only requests
Read-only. `python3 tools/release/capture_baseline.py --cache` (markers, images, schema, timers, env hash, last health line). Report; do not repair or deploy unless separately authorized.

## Release flow
1. **Classify**: `python3 tools/release/classify_change.py <deployed-base> HEAD` (`make release-classify BASE=<rev>`).
   - T0: only docs/**, *.md, .claude/**, tools/release/** -> no review, no deploy.
   - T1: non-trading code -> 1 fresh reviewer.
   - T2: worker/execution/strategy/governor/planning/brokers/persistence/policy modules, migrations, compose*.yaml, deploy/**, dependency files (backend/pyproject.toml, backend/Dockerfile, backend/requirements*.lock) -> 2 sequential fresh reviewers.
   - Base = the deployed marker revision of each affected role (from the baseline), not main.
2. **Test**: all worktrees share one docker compose project, so do not run suites while a compose hold is granted to the audit. Run the affected suites (`make test-host` or `make test`; `make release-test` for tools/release), tee the summary to `.release/tests.txt`.
3. **Baseline**: `capture_baseline.py --cache` once; reuse while markers are unchanged. Do not re-measure.
4. **Freeze** (on main, after the merge; never from a worktree): `python3 tools/release/freeze_release.py <base> HEAD --baseline .release/baseline.json --tests .release/tests.txt` (clean tree required). Never hand-write manifests or hashes. T0 docs/runbooks are listed but not hashed, so a later runbook fix does not invalidate the freeze.
5. **Review (T1/T2)**: `python3 tools/release/review_brief.py <base> HEAD --baseline .release/baseline.json --tests .release/tests.txt --manifest .release/manifest.json` (embeds the exact gate JSON with full revision and `manifest_sha256`).
   Give each fresh reviewer (subagent with no prior context) only the brief plus `git diff <base>..HEAD` of the changed files. Not the runbooks.
   Reviewer returns that JSON `{verdict, revision, manifest_sha256, reviewer_agent_id, evidence[], blocking_findings[]}`, saved under `.release/reviews/`.
   T2: second reviewer starts only after the first returns GO.
   NO-GO: fix, commit, re-freeze. If the fix touches only T0/T1 files, freeze with `--delta-from <old manifest>` and have one fresh reviewer check just the delta; earlier GO reviews carry over. A fix touching T2 files needs full re-review.
6. **Gate**: `python3 tools/release/check_release_gate.py .release/manifest.json <reviews...>` must print GO. Unrelated later commits do not invalidate it; re-freeze only if the release content changes.
   **Stage** (image roles): `python3 tools/release/stage_release.py .release/manifest.json` (dependency changes: `--full-build`, see "Dependency changes"; tree tarball without `.env*`, `.git`, dumps, backups or caches; `--network none` build over the running dependency layer, import/alembic/host-script checks, `:stage-<rev12>` tags; touches nothing running).
7. **Deploy affected roles** only (the roles whose code the diff touches). One release at a time.
   - Window: not inside the authority.md no-deploy window (US market hours, 06:30-13:00 PT on trading days), and not while a planner cut runs (read-only check: latest `planner_runtime_state` row is not PROGRESS).
   - The coordinator writes `deploy-<w>.sh` to its scratchpad; the owner runs it in a normal Terminal tab as `ssh swing-paper 'bash -s' < <script>` (never `-i <key>`).
   - The script: backup first; stop `swing-healthcheck.timer` and on the next line `trap 'sudo systemctl start swing-healthcheck.timer' EXIT`; under `set -e`, end every display-only grep/status pipeline with `|| true`; `docker compose -p swing-trading-assistant -f compose.yaml -f compose.cloud-paper.yaml up -d --no-deps <role>` per `backend/docs/setup/cloud-operations.md`; write each role's `/opt/swing-trading-assistant/.<role>-revision` marker; a final `<w>check` line that proves the new code is live. There is no UI role.
   - Reusable read-only broker/exposure/reconciliation checks and the host release guard are in `deploy/contract-o/` (past one-shot bundles are in git history).
   - Preserve the mode-600 cloud `.env` and `.env.notification`; never put them in a release archive or build context. When syncing the tree, exclude `/.env.example` (it changes the baseline env hash).
   - A one-shot Compose command run from a streamed script must detach stdin: `docker compose ... run --rm -T migrate </dev/null` (`-T` alone lets the container consume the rest of the script).
8. **Accept**: wait ~330 s after the deploy (the planner's first cycle takes 5+ minutes), then `python3 tools/release/accept_window.py --minutes 5` must exit 0 (continuous healthy samples; prints protection/reconciliation fields). A first run that fails only on planner_heartbeat is rerun once before it counts as a failure. From the release that ships `maturation_pass_missing`: that degraded warning stays open for about a trading day and fails this window (every sample must be healthy), so check the health report before deploying and, if it is open, deploy after it clears. On failure: roll back the role to the baseline image, report, stop. After it passes, refresh the baseline with `capture_baseline.py` without `--cache` (the markers changed). T1 stops here.
   T2 also needs the next session: `python3 tools/release/accept_window.py --minutes 5 --next-session --sessions-json .release/sessions.json --deployed-at <UTC ISO start of the ACCEPTED 5-minute window>` (not the raw deploy time: phase 1 re-checks the 5 minutes after the anchor, which fail on the planner's first cycle) must print `"outcome": "ACCEPTED"` (exit 0) after the first eligible regular session following the deploy. Build `sessions.json` read-only with `python3 tools/release/dump_sessions.py --deploy-date <UTC date>` (the stored Alpaca calendar rows `date`/`open`/`close`, deploy day through +10 days). The run re-reads the journal from `--deployed-at`, so it can be restarted or run after the close. PENDING (exit 2): re-run after the session; it is not a failure. FAILED (exit 1): report and diagnose; roll back to the baseline image only if the release notes say rollback is still safe (e.g. no new journal kinds written yet), otherwise fix forward.
9. Record: move this release's `.release/` outputs into `.release/archive-<w>-deployed` (keep the last five plus the current rollback baseline; older ones go to ~/.Trash), commit the manifest summary + gate output + accept result to `docs/` in one short status note, and add a one-line entry to `docs/upgrade/HISTORY.md`.
10. Sync the remote: tag `deployed/<date>-<task>` on the deployed commit, `git push origin main deployed/<date>-<task>` (never force; the pre-push guard must pass). See "Remote and backup" in docs/architecture-and-operations.md.
11. Close out per [CLAUDE.md](../../../CLAUDE.md): update the board row (In progress, or HISTORY when closed); `make sync-check` must print `RESULT: IN SYNC`.

## Dependency changes (full build)
Images install only from the hash-locked `backend/requirements.lock` (runtime), `requirements-build.lock` (hatchling, throwaway) and `requirements-dev.lock` (test image); `pyproject.toml` ranges are only the lock's input. Default staging refuses any change to these files, pyproject.toml or the Dockerfile.
1. Change `pyproject.toml`, then `make lock` (pinned uv in a py3.12 container; existing pins are kept, only what the change needs is re-resolved). The first lock deployed must match the running image: save its freeze read-only (`sudo docker run --rm --network none --entrypoint python <worker image> -m pip freeze --all`, minus `pip` and the project line) to `backend/.running-freeze.txt` (do not commit it) and run `make lock LOCK_CONSTRAINTS=.running-freeze.txt`.
2. Commit pyproject + lock together; the lock diff is part of the frozen manifest and the review brief diff. Reviewers check every added, removed or changed lock entry:
   - name: expected (a direct dependency, or pulled in by one: the lock's `# via` comment), spelled exactly (typosquats), not a renamed or abandoned project;
   - version: exact `==` pin inside the pyproject range; for upgrades read the changelog for breaking changes, and reject yanked or days-old releases without a reason;
   - hashes: every entry has `--hash=sha256:`; for new or changed entries the hashes equal the files listed on `https://pypi.org/pypi/<name>/<version>/json` (`digests.sha256`); unchanged entries keep identical hashes;
   - source: PyPI only (no `--index-url`/`--extra-index-url`, `--find-links`, URL, VCS or path requirements); the Dockerfile still installs every lock with `--require-hashes --no-deps`;
   - license and footprint: permissive license, no unexpected native build or install-time code (sdist-only packages need a reason); markers (e.g. `sys_platform == 'win32'`) explained.
3. Stage with `python3 tools/release/stage_release.py .release/manifest.json --full-build`. It refuses unless the manifest's dependency change includes a lock change and the revision's Dockerfile installs only from the hashed locks; it builds the revision's Dockerfile on the host (network on, `--pull=false`), runs the usual import/alembic/host-script checks and tags, and touches nothing running. `stage.json` records `pip_freeze`, `base_image_digest`, `image_id` and `dependency_diff_vs_running`; it is NO-STAGE if the freeze differs from the lock or any package differs from the running image without being in the reviewed lock diff. The Dockerfile's FROM must be digest-pinned; it is also NO-STAGE if the candidate's PYTHON_VERSION or base RootFS layers differ from the running worker image's, unless the reviewed Dockerfile diff moves an already-pinned FROM (a reviewed base change). `stage.json` also records `base_image_ref`, `python_version` and `base_layers`. Every role whose image changes is then affected for deploy and acceptance.

## Blocked
Missing authority, a safety incident, or market hours without an active incident -> stop with a precise blocked note; do not work around it.
