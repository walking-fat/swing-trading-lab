"""Synchronously contain one activation child and its uniquely named DB backend."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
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


def supervise(command: list[str], *, database_url: str, seconds: float = 20) -> dict[str, Any]:
    if not 0 < seconds <= 20:
        raise ValueError("Invalid activation deadline")
    application_name = "swing-i-activation-" + uuid.uuid4().hex
    engine = create_engine(database_url, connect_args={
        "connect_timeout": 5, "application_name": application_name + "-observer",
        "options": "-c statement_timeout=10000 -c lock_timeout=5000",
    })
    child: subprocess.Popen[str] | None = None
    timed_out = False
    output = ""
    try:
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, env={**os.environ,
                                 "SWING_ACTIVATION_APPLICATION_NAME": application_name})
        try:
            output, _ = child.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            child.kill()
            output, _ = child.communicate()  # Wait for the actual child, not a Docker client.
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
    result = supervise([sys.executable, "-B", str(Path(__file__).with_name(
        "activate_conditional_hold_research.py")), *sys.argv[1:]],
        database_url=os.environ["DATABASE_URL"])
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
