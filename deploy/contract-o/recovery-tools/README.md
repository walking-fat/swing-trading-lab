# Single-Lightsail release guard and baseline collector

Host copies live in `/opt/swing-release-tools/current/` (an atomic symlink to a revision directory; refreshed in T7 after UI removal). The normal release flow is `.claude/skills/swing-release/SKILL.md`, and `tools/release/capture_baseline.py` uses the installed `release_baseline.py` collector. Removed one-shot scripts (`operation.py`, `recover_operation.py`, `package*.py`, `install.py`) are in git history.

| File | Role |
|---|---|
| `release_baseline.py` | Read-only collector. It hashes host source, scripts, migrations and config, deployment files, revision markers, secret files (hashes only, never values), resolved Compose configs, running role containers, images, mounts, installed Python inventories, schema and timers. Unknown roles, active or failed migrations, missing components or collection failure refuse. |
| `release_guard.py` | Cooperative `flock` mutex around a reviewed bundle operation (`sudo python3 -I -B .../release_guard.py manifest.json review-1.json review-2.json --run-id ID --expected-manifest SHA256`). It recollects the baseline under the lock before calling `operation.py:run(bundle)`, which must return `{"accepted": true}` only after all acceptance finishes. The unit id `swing-paper-and-private-ui` is kept as an opaque identifier. |
| `check_release_gate.py` | Copy of the gate check: two distinct GO records bound to the manifest hash. It does not verify reviewer identity. |
| `entrypoints.json` | Discovered script paths and hashes. Historical `/tmp` deploy scripts, raw Compose and direct recovery helpers are unsupported for new direct execution. |
| `test_release_guard.py` | Fixture-only tests: competition, busy with zero writes, drift after acquisition, unresolved state after death, accepted and failed recovery, invalid state, symlink refusal. |

## Rules
- Permanent mutex `/var/lib/swing-release-guard/mutex`: never unlink, rotate or replace it. `active.json` and `runs/RUN.json` record owner, run, manifest and outcome.
- An exception or process death leaves `unresolved` intent, which blocks all later ordinary runs regardless of age.
  - Recovery is a separately reviewed bundle whose `operation.json` sets `recovery_of` to the exact unresolved run.
  - It runs under the same mutex, after confirming no old child still mutates.
  - There is no manual eviction or state clearing.
- The guard grants no cutover, strategy, Live, migration, email or paid-service authority. Operations still need a fresh backup, exact reviewed image IDs, an effective-config comparison, protection/reconciliation checks, timer restore in `finally`, and a 5-minute healthy acceptance.
- There is no DB restore or downgrade as automatic rollback, and no forced broker action. Root or Docker administrators can bypass this cooperative lock.
