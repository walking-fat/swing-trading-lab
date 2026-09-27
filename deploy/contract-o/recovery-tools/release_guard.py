"""Single-host cooperative deployment exclusion; never an authorization boundary.

No automatic stale-run takeover. A failed/dead run requires a separately reviewed
recovery bundle. Keep the same lock inode forever, including tool rollback.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import socket
import stat
import sys
import tempfile
import time
from typing import Callable

UNIT = "swing-paper-and-private-ui"
STATE = Path("/var/lib/swing-release-guard")
TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}\Z")


class Refused(RuntimeError):
    pass


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_json(path: Path) -> dict:
    def unique(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise Refused("Duplicate JSON key")
            out[key] = value
        return out
    value = json.loads(path.read_bytes(), object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise Refused("JSON object required")
    return value


def atomic(path: Path, value: dict) -> None:
    fd, name = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write((json.dumps(value, sort_keys=True) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(name).unlink(missing_ok=True)


def trusted(path: Path, directory: bool = False) -> None:
    """Fail closed on redirected or group-writable control paths."""
    for part in (path, *path.parents):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise Refused("Symlink control path")
    info = path.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise Refused("Control path ownership/mode")
    if directory != stat.S_ISDIR(info.st_mode):
        raise Refused("Control path type")
    if not directory and not stat.S_ISREG(info.st_mode):
        raise Refused("Regular control file required")


def valid_record(record: dict) -> bool:
    """Reject corrupt state before interpreting it as accepted or recoverable."""
    fields = {"unit", "run_id", "status", "owner", "started_at", "binding", "recovery_of"}
    if record.get("status") == "accepted":
        fields.add("finished_at")
    if set(record) != fields or record.get("unit") != UNIT:
        return False
    if record["status"] not in {"accepted", "unresolved"}:
        return False
    if not isinstance(record["run_id"], str) or not TOKEN.fullmatch(record["run_id"]):
        return False
    predecessor = record["recovery_of"]
    if predecessor is not None and (not isinstance(predecessor, str) or
                                    not TOKEN.fullmatch(predecessor) or predecessor == record["run_id"]):
        return False
    owner = record["owner"]
    if not isinstance(owner, dict) or set(owner) != {"host", "pid", "uid"}:
        return False
    if not isinstance(owner["host"], str) or not owner["host"]:
        return False
    if type(owner["pid"]) is not int or owner["pid"] <= 0 or type(owner["uid"]) is not int or owner["uid"] < 0:
        return False
    if not isinstance(record["binding"], dict):
        return False
    for name in ("started_at", "finished_at"):
        if name in record and (type(record[name]) not in (int, float) or
                               not math.isfinite(record[name]) or record[name] < 0):
            return False
    return record.get("finished_at", record["started_at"]) >= record["started_at"]


def execute(state: Path, run_id: str, expected: dict, collect: Callable,
            operation: Callable, *, binding: dict, recovery_of: str | None = None):
    """Hold target flock through callback, acceptance and synchronous recovery.

    operation must return exactly {'accepted': True}; failures retain unresolved
    durable state. A recovery operation must also prove acceptance before clearing
    the predecessor. No child/background work may outlive the callback.
    """
    if not TOKEN.fullmatch(run_id) or (recovery_of and not TOKEN.fullmatch(recovery_of)):
        raise Refused("Invalid run identity")
    trusted(state, True)
    trusted(state / "runs", True)
    trusted(state / "mutex")
    # Never create/truncate/replace lock on acquisition: busy is zero writes.
    fd = os.open(state / "mutex", os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("BUSY: target deployment unit occupied") from None
        active_path = state / "active.json"
        active = read_json(active_path) if active_path.exists() else None
        if active is not None:
            if not valid_record(active):
                raise Refused("Unknown durable run state")
            if active["status"] == "unresolved":
                if recovery_of is None or recovery_of != active["run_id"]:
                    raise Refused("RECOVERY_REQUIRED: unresolved run; no age takeover")
            elif recovery_of:
                raise Refused("No unresolved predecessor")
        elif recovery_of:
            raise Refused("No predecessor")
        if (state / "runs" / (run_id + ".json")).exists():
            raise Refused("Run ID already used")
        # Includes schema, all components and effective config, after acquisition.
        if collect() != expected:
            raise Refused("BASELINE_DRIFT: no operation or state writes")
        record = dict(unit=UNIT, run_id=run_id, status="unresolved",
                      owner=dict(host=socket.gethostname(), pid=os.getpid(), uid=os.geteuid()),
                      started_at=time.time(), binding=binding, recovery_of=recovery_of)
        # Intent is durable BEFORE any callback can mutate. A crash even during
        # completion remains unresolved; no guessed success or timed eviction.
        atomic(state / "runs" / (run_id + ".json"), record)
        atomic(active_path, record)
        try:
            result = operation()
        except SystemExit as error:
            raise Refused("Operation exited without acceptance") from error
        if result != {"accepted": True}:
            raise Refused("Acceptance not explicitly completed")
        record = dict(record, status="accepted", finished_at=time.time())
        atomic(state / "runs" / (run_id + ".json"), record)
        atomic(active_path, record)
        return record
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("reviews", nargs=2, type=Path)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--expected-manifest", required=True)
    args = parser.parse_args()
    if os.geteuid() != 0 or sys.flags.dont_write_bytecode != 1 or not sys.flags.isolated:
        raise Refused("Use root python3 -I -B")
    installed = Path(__file__).resolve().parent
    check = runpy.run_path(str(installed / "check_release_gate.py"))["check"]
    collect = runpy.run_path(str(installed / "release_baseline.py"))["collect"]
    gate = check(args.manifest, args.reviews)
    if gate["manifest_sha256"] != args.expected_manifest:
        raise Refused("Unexpected manifest")
    bundle = args.manifest.parent
    # Production bundles must be root-owned and immutable to ordinary users.
    for path in (bundle, *bundle.rglob("*")):
        trusted(path, path.is_dir())
    expected = read_json(bundle / "baseline.json")
    contract = read_json(bundle / "operation.json")
    if set(contract) != {"unit", "recovery_of"} or contract["unit"] != UNIT:
        raise Refused("Invalid operation contract")
    def operation():
        # Recheck bundle under exclusion before loading executable code.
        if check(args.manifest, args.reviews) != gate:
            raise Refused("Artifact drift")
        # Callback owns all old protection/backup/image/config/freshness gates.
        # It must include acceptance and any recovery, not return after cutover.
        callback = runpy.run_path(str(bundle / "operation.py"))["run"]
        return callback(bundle)
    result = execute(STATE, args.run_id, expected,
                     lambda: collect(recovery=contract["recovery_of"] is not None), operation,
                     binding=gate, recovery_of=contract["recovery_of"])
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (Refused, OSError, ValueError, KeyError, TypeError) as error:
        raise SystemExit("NO-GO: " + str(error)) from None
