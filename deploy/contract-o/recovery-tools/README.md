# Single-Lightsail release guard — contract C

> 2026-09-28 (T4): the private UI is removed. `release_baseline.py` no longer
> collects the `swing-notes-ssh` UI project; the host copy under
> `/opt/swing-release-tools/current/` must be refreshed from this directory in T7
> after the UI container is removed. The contract-O one-shot cutover/recovery
> scripts (`operation.py`, `recover_operation.py`, `package*.py`) were deleted;
> see git history (tag `archive/ui-dashboard-e546ae0` or before T4) if needed. The
> unit id `swing-paper-and-private-ui` is kept unchanged as an opaque identifier.

The deployment unit is this host's Paper application, PostgreSQL schema and host
monitor. This is cooperative target-side `flock`, not distributed
fencing or protection against root running raw Docker/Python. It adds no service.

## Supported interface for contract I / O

Only future reviewed bundles through this entrypoint are supported:

```
sudo python3 -I -B /opt/swing-release-tools/current/release_guard.py \
  /root/reviewed-bundle/manifest.json /root/review-one.json /root/review-two.json \
  --run-id UNIQUE_RUN --expected-manifest EXACT_SHA256
```

Stage a root-owned bundle (no symlinks or group/other writable files), containing
`baseline.json`, `operation.json`, `operation.py` and every executable/helper/
configuration/acceptance artifact under its exact manifest. Review records remain
outside. `operation.json` is exactly `{"unit":"swing-paper-and-private-ui",
"recovery_of":null}`. `operation.py` exposes `run(bundle: Path)`, returning exactly
`{"accepted":true}` only after ALL acceptance and synchronous recovery finishes.
The JSON example's `true` corresponds to Python `True`. Do not return after merely
starting cutover. No detached jobs/background cutover children are supported.

Freeze `baseline.json` from the installed `release_baseline.py` output. It hashes
host source/scripts/migrations/config, frontend sources/manifests, deployment
files, revision markers, secret files (never their values), complete resolved
Compose configs, all running role container IDs/image IDs/config/mounts, installed
Python source/dependency inventories, actual schema and timers.
It also retains the known exited-successfully migration container. Unknown roles,
active/failed migrations, missing required components or collection failure refuse.
Recollect before review if configuration/schema/components drift. During run the
same collector executes after lock acquisition and before writing run intent or
calling the operation. Busy is immediate (nonblocking), no callback/baseline run,
no directory/file creation, truncation, write, lock-file replacement or age check.
Normal filesystem access times may be updated by the OS; bytes and mtimes are stable.

The copied `check_release_gate.py` is unchanged from the installed skill. It
checks two distinct GO records and hashes, NOT real reviewer identity/authenticity.
The executor still verifies two real sequential fresh sessions. It rechecks bundle
integrity under lock. Root `-I -B` avoids user module search and bytecode writes.

## Existing safety controls remain mandatory

The guard does not grant business cutover, strategy, Live, migration, email or
paid-service authority. Each I/O operation must adapt the previously inspected
helpers to its exact revision and retain validated fresh backup, precise reviewed
image ID (no cutover rebuild), complete effective configuration comparison,
worker bounded idle/exposure/protection/freshness and reconciliation checks,
compatibility-aware recovery, timer restoration in `finally`, and five consecutive
healthy minutes where business runtime changes. Keep the guard around migration,
cutover, acceptance AND recovery. Do not invoke the old fixed-revision helper
unchanged. No DB restore/downgrade as automatic rollback, no forced broker action.

## Failure and recovery

Permanent mutex: `/var/lib/swing-release-guard/mutex`; never unlink, rotate, replace
or delete it, including tool rollback. `active.json` and `runs/RUN.json` record
owner host/PID/UID, unit, run ID, manifest binding, predecessor and outcome. Intent
is fsynced before callback. Exceptions/signals/death release the kernel lock but
leave `unresolved` intent, blocking all ordinary subsequent runs regardless of
age. Unknown/corrupt state fails closed. Successful receipts remain for history.

After a crash, inspect actual processes/children, timer, components, schema and
runtime evidence; do not assume kernel-lock release means mutation stopped.
First ensure no old child still mutates. Design a separately authorized, reviewed
recovery bundle with fresh observed baseline and `recovery_of` equal to the exact
unresolved active run. It acquires the SAME mutex, verifies baseline and records
the link before any recovery. A failed recovery becomes the unresolved successor;
the next recovery must name that successor. Only accepted recovery permits new
normal work. No manual age eviction, clearing state, or detached cleanup.

## Tool installation and rollback

`install.py` is tool-only, two-GO bound, compares frozen business baseline under
this same mutex and compares exact tool destination inventory before copying.
First bootstrap creates a root-only state directory and permanent lock once;
a competing incomplete bootstrap refuses. Payload goes into
`/opt/swing-release-tools/REVISION/`, with an atomic `current` symlink. Installation
runs the isolated process tests from installed files, compares all installed
hashes and recollects unchanged business baseline before acceptance. No business
source/config, container, DB, timer or historical release file is modified.

Receipt: `/var/lib/swing-release-guard/installation-REVISION.json`, retaining old
inventory/current pointer and exact installed hashes. In-install failures restore
only the unchanged expected current pointer while still holding exclusion; failed
payload and unresolved state remain. Later rollback is a fresh reviewed recovery
(or normal maintenance) operation under the same guard: verify current installed
hashes and exact pointer, atomically restore the receipt's previous pointer, or
unlink `current` if it was absent. Preserve version directory, receipts and mutex.
For first-install rollback this deliberately disables the new entrypoint; it does
NOT reauthorize raw legacy deployment. No previous tools existed at first baseline.

## Entry inventory and limits

`entrypoints.json` lists target-discovered script paths/hashes. All historical
`/tmp/swing-unhealthy-release/deploy.py`, candidate, backup and rollback copies,
raw application Compose, private UI Compose up/down, host monitor replacement,
manual source/config edits and direct recovery helpers are **UNSUPPORTED for new
direct execution**. They are preserved as historical evidence; no claim is made
that they magically acquire this mutex. Port their relevant checks into a newly
reviewed operation. Root/Docker administrators can bypass this cooperative rule.
Source runbook examples are reference primitives only, not standalone entrypoints.
SSH tunnel start/stop and read-only diagnostics need no deployment lock.

Discovery examined named Python/shell release/recovery files under `/opt`, `/tmp`,
`/usr/local/bin`, `/usr/local/sbin`, repository scripts/docs, systemd timers and
root/ubuntu crontabs (none). No active deploy process or automatic deployment unit
was observed. Arbitrary renamed scripts/root commands and other hosts are not
proven covered. Application database/trading locks are unrelated.

The supplied tests use task-owned fixtures and fake callbacks only. They prove
competition, busy-zero-writes, post-acquisition drift, exception/death unresolved
state, explicit accepted recovery, failed recovery, missing acceptance, invalid
state and symlink refusal. Tool installation is not business release acceptance,
intraday readiness or profitability evidence.


## O recovery admission extension

Normal releases retain the original all-running baseline requirement. A manifest
whose operation.json names an existing unresolved recovery_of run selects the
recovery collector under the same permanent mutex. It binds actual running/stopped
state, PID, finish/exit/OOM status, stopped filesystem inventories via read-only
Docker copy streams, explicit missing application roles, and inactive timer state.
PostgreSQL must remain running and the deployment-unit set cannot gain unknown roles.
No old application is started to gather a baseline. O installs this version before
its first stop, while the original installed C process holds the unchanged mutex.

For recovery, inspect children/DB/protection and obtain the actual baseline with
release_baseline.collect(recovery=True). Use package_recovery.py with the retained
original O bundle, that baseline, unique run-id and exact unresolved predecessor.
It freezes recover_operation.py as the callback; it does not deploy or issue GO.
Get two new independent reviews for the recovery manifest, then use the same
installed root python3 -I -B release_guard.py entrypoint and expected manifest hash.
The callback uses exact candidate images to complete schema35→36 or partial36
forward, retains history, restores timers, and requires fresh five-minute FULL
health, protection/reconciliation and all readers. Missing PostgreSQL, unknown
images/config or failed gates remain blocked; no blind database downgrade exists.
