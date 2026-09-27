"""Synchronously contain one activation child and its uniquely named DB backend."""
from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine


def drain_backend(engine: Engine, application_name: str) -> None:
    # Never report containment while PostgreSQL may still finish this request.
    # If infrastructure is unavailable, retain the supervising exec/target flock
    # until termination can be proven; do not turn uncertainty into a safe exit.
    while True:
        try:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                pids = connection.execute(text(
                    "SELECT pid FROM pg_stat_activity WHERE application_name=:name "
                    "AND pid<>pg_backend_pid()"
                ), {"name": application_name}).scalars().all()
                if not pids:
                    return
                for pid in pids:
                    connection.execute(text("SELECT pg_terminate_backend(:pid,5000)"), {"pid": pid})
        except Exception:
            # No diagnostics containing a database URL or server payload.
            pass
        time.sleep(1)


def validate_identity(application_name: str) -> str:
    if re.fullmatch(r"swing-i-activation-[0-9a-f]{32}", application_name) is None:
        raise ValueError("Invalid activation identity")
    return application_name


def fence_path(application_name: str) -> Path:
    return Path("/tmp") / (validate_identity(application_name) + ".fence")


def contain(application_name: str, *, database_url: str) -> dict[str, Any]:
    """Revoke future launch, then kill matching actors and drain their DB backend."""
    validate_identity(application_name)
    with fence_path(application_name).open("a+") as fence:
        fcntl.flock(fence, fcntl.LOCK_EX)
        fence.write("REVOKED\n")
        fence.flush()
        os.fsync(fence.fileno())
    marker = ("SWING_ACTIVATION_APPLICATION_NAME=" + application_name).encode()
    while True:
        active = False
        try:
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit() or int(entry.name) == os.getpid():
                    continue
                try:
                    # Read state first: zombie environ may deny access even
                    # to its former owner, but cannot execute or open a backend.
                    state = (entry / "stat").read_text().rsplit(")", 1)[1].split()[0]
                    if state == "Z":
                        continue
                    if marker not in (entry / "environ").read_bytes().split(b"\0"):
                        continue
                    active = True
                    os.kill(int(entry.name), signal.SIGKILL)
                except (FileNotFoundError, ProcessLookupError):
                    continue
            if not active:
                break
        except Exception:
            pass  # Inability to inspect/kill is not containment.
        time.sleep(0.1)
    engine = create_engine(database_url, connect_args={
        "connect_timeout": 5, "application_name": application_name + "-observer",
        "options": "-c statement_timeout=10000 -c lock_timeout=5000",
    })
    drain_backend(engine, application_name)
    engine.dispose()
    return {"contained": True, "child_exited": True, "backend_absent": True,
            "launch_revoked": True, "application_name": application_name}


def supervise(command: list[str], *, database_url: str, application_name: str,
              seconds: float = 20) -> dict[str, Any]:
    if not 0 < seconds <= 20:
        raise ValueError("Invalid activation deadline")
    validate_identity(application_name)
    engine = create_engine(database_url, connect_args={
        "connect_timeout": 5, "application_name": application_name + "-observer",
        "options": "-c statement_timeout=10000 -c lock_timeout=5000",
    })
    child: subprocess.Popen[str] | None = None
    timed_out = False
    output = ""
    try:
        # A fallback revocation and a delayed Docker start cannot cross this
        # launch boundary. The child does not inherit this lock descriptor.
        with fence_path(application_name).open("a+") as fence:
            fcntl.flock(fence, fcntl.LOCK_EX)
            fence.seek(0)
            if fence.read():
                raise RuntimeError("Activation launch revoked")
            child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, env={**os.environ,
                                     "SWING_ACTIVATION_APPLICATION_NAME": application_name})
        try:
            output, _ = child.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            child.kill()
            output, _ = child.communicate()
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.communicate()
        drain_backend(engine, application_name)
        engine.dispose()
    assert child is not None and child.poll() is not None
    try:
        activation = json.loads(output)
    except ValueError:
        activation = {"status": "FAILED_CLOSED", "reason": "ACTIVATION_OUTPUT_UNAVAILABLE"}
    return {"contained": True, "child_pid": child.pid, "child_exited": True,
            "application_name": application_name, "backend_absent": True,
            "timed_out": timed_out, "returncode": child.returncode,
            "activation": activation}


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--contain":
        result = contain(sys.argv[2], database_url=os.environ["DATABASE_URL"])
    else:
        result = supervise([sys.executable, "-B", str(Path(__file__).with_name(
            "activate_conditional_hold_research.py")), *sys.argv[1:]],
            database_url=os.environ["DATABASE_URL"],
            application_name=os.environ["SWING_ACTIVATION_APPLICATION_NAME"])
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
