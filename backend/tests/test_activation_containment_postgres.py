"""Real process/PG-lock failures cannot mutate after the release flock is released."""
from __future__ import annotations

import fcntl
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from scripts.supervise_conditional_hold import contain, supervise
from swing_trading_assistant.strategy.promotion import RESEARCH_PARAMETERS

pytestmark = pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1",
                               reason="requires isolated PostgreSQL")


def test_real_activation_lock_timeout_is_contained_beyond_old_client_deadline() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as held, engine.connect() as observer, tempfile.TemporaryFile() as lock:
        transaction = held.begin()
        held.execute(text("SELECT pg_advisory_xact_lock(hashtextextended("
                          "'paper-strategy-activation',0))"))
        before = observer.execute(text("SELECT count(*) FROM audit_events")).scalar_one()
        started = time.monotonic()
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            result = supervise([
                sys.executable, str(Path(__file__).parents[1] / "scripts" /
                                    "activate_conditional_hold_research.py"),
                "--approval-reference", "owner-conditional-hold-v1:containment-fixture",
                "--expected-base-version", "research-shallow-pullback-v1",
                "--expected-base-parameter-hash", RESEARCH_PARAMETERS.parameter_hash,
                "--execute-owner-approved-paper-research",
            ], database_url=os.environ["DATABASE_URL"],
                application_name="swing-i-activation-" + uuid.uuid4().hex)
            assert result["returncode"] == 1 and not result["timed_out"]
            assert result["contained"] and result["child_exited"] and result["backend_absent"]
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
        # The strategy lock stays occupied beyond the former Docker-client deadline.
        time.sleep(max(0, 31 - (time.monotonic() - started)))
        transaction.rollback()
        time.sleep(0.1)
        assert observer.execute(text("SELECT count(*) FROM audit_events")).scalar_one() == before
        assert observer.execute(text("SELECT count(*) FROM pg_stat_activity "
                                     "WHERE application_name=:name"),
                                {"name": result["application_name"]}).scalar_one() == 0
    engine.dispose()


def test_supervisor_kills_and_waits_for_child_then_terminates_its_blocked_backend() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    table = "containment_" + uuid.uuid4().hex
    with engine.begin() as connection:
        connection.execute(text(f'CREATE TABLE "{table}" (value integer)'))
    code = f'''
import os
from sqlalchemy import create_engine,text
engine=create_engine(os.environ['DATABASE_URL'],connect_args={{
 'application_name':os.environ['SWING_ACTIVATION_APPLICATION_NAME']}})
with engine.begin() as connection:
 connection.execute(text("SELECT pg_advisory_xact_lock(8234451)"))
 connection.execute(text('INSERT INTO "{table}" VALUES (1)'))
engine.dispose()
'''
    try:
        with engine.connect() as held, tempfile.TemporaryFile() as lock:
            transaction = held.begin()
            held.execute(text("SELECT pg_advisory_xact_lock(8234451)"))
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                result = supervise([sys.executable, "-c", code],
                                   database_url=os.environ["DATABASE_URL"], seconds=1,
                                   application_name="swing-i-activation-" + uuid.uuid4().hex)
                assert result["timed_out"] and result["returncode"] < 0
                assert result["child_exited"] and result["backend_absent"]
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
            transaction.rollback()
        time.sleep(0.1)
        with engine.begin() as connection:
            assert connection.execute(text(f'SELECT count(*) FROM "{table}"')).scalar_one() == 0
            assert connection.execute(text("SELECT count(*) FROM pg_stat_activity "
                                           "WHERE application_name=:name"),
                                      {"name": result["application_name"]}).scalar_one() == 0
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP TABLE "{table}"'))
        engine.dispose()


def test_supervisor_sigkill_requires_independent_containment_before_flock_release() -> None:
    import subprocess

    engine = create_engine(os.environ["DATABASE_URL"])
    table = "containment_" + uuid.uuid4().hex
    identity = "swing-i-activation-" + uuid.uuid4().hex
    with engine.begin() as connection:
        connection.execute(text(f'CREATE TABLE "{table}" (value integer)'))
    child_code = f'''
import os
from sqlalchemy import create_engine,text
engine=create_engine(os.environ['DATABASE_URL'],connect_args={{
 'application_name':os.environ['SWING_ACTIVATION_APPLICATION_NAME']}})
with engine.begin() as connection:
 connection.execute(text("SELECT pg_advisory_xact_lock(8234452)"))
 connection.execute(text('INSERT INTO "{table}" VALUES (1)'))
'''
    supervisor_code = (
        "import os,sys;from scripts.supervise_conditional_hold import supervise;"
        f"supervise([sys.executable,'-c',{child_code!r}],"
        "database_url=os.environ['DATABASE_URL'],"
        "application_name=os.environ['SWING_ACTIVATION_APPLICATION_NAME'])"
    )
    process = None
    try:
        with (engine.connect() as held, engine.connect() as observer,
              tempfile.TemporaryFile() as lock):
            transaction = held.begin()
            held.execute(text("SELECT pg_advisory_xact_lock(8234452)"))
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                process = subprocess.Popen([sys.executable, "-c", supervisor_code],
                    env={**os.environ, "SWING_ACTIVATION_APPLICATION_NAME": identity})
                deadline = time.monotonic() + 10
                while True:
                    blocked = observer.execute(text("SELECT count(*) FROM pg_stat_activity "
                        "WHERE application_name=:name AND wait_event='advisory'"),
                        {"name": identity}).scalar_one()
                    observer.commit()  # Refresh PostgreSQL stats snapshot.
                    if blocked == 1:
                        break
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
                process.kill()
                process.wait(timeout=5)
                # Supervisor death alone demonstrably leaves the DB actor alive.
                assert observer.execute(text("SELECT count(*) FROM pg_stat_activity "
                    "WHERE application_name=:name"), {"name": identity}).scalar_one() == 1
                observer.commit()
                proof = contain(identity, database_url=os.environ["DATABASE_URL"])
                assert proof["launch_revoked"] and proof["backend_absent"]
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
            transaction.rollback()
        time.sleep(0.1)
        with engine.begin() as connection:
            assert connection.execute(text(f'SELECT count(*) FROM "{table}"')).scalar_one() == 0
            assert connection.execute(text("SELECT count(*) FROM pg_stat_activity "
                "WHERE application_name=:name"), {"name": identity}).scalar_one() == 0
        # A delayed start after fallback cleanup cannot resurrect the activation.
        with pytest.raises(RuntimeError, match="launch revoked"):
            supervise([sys.executable, "-c", child_code], database_url=os.environ["DATABASE_URL"],
                      application_name=identity)
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        contain(identity, database_url=os.environ["DATABASE_URL"])
        with engine.begin() as connection:
            connection.execute(text(f'DROP TABLE "{table}"'))
        engine.dispose()
