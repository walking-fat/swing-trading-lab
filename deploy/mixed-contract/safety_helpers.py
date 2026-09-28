"""Paper capability reporting worker rollout; validation only unless explicitly executed.

Host parser first, worker second; rollback worker before restoring old parser.
Preserve bounded typed incident logs. Never restore DB, relax gates or submit orders.
"""
import argparse
import ast
import hashlib
import json
import os
import runpy
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path('/opt/swing-trading-assistant')
WORKER = 'swing-trading-assistant-worker-1'
TAG = 'swing-trading-assistant-worker'
BASE = '54626a8953a1fb880a8e90e08e3e8192a4463487'
COMPOSE = ['docker', 'compose', '-p', 'swing-trading-assistant', '-f', 'compose.yaml',
           '-f', 'compose.cloud-paper.yaml']
PREFIX = 'backend/src/swing_trading_assistant/'
MODULES = {'config.py', 'exit_capabilities.py', 'paper_worker_runtime.py', 'paper_exit_observation.py', 'execution_diagnostics.py', 'worker.py'}
HOST = 'backend/scripts/cloud_healthcheck.py'
HOSTS = {HOST}
PAYLOAD = {PREFIX+n for n in MODULES} | HOSTS
MARKERS = {'.worker-revision', '.host-monitor-revision'}
ARTIFACTS = {'deploy_reliability.py','broker_check.py','known_open_check.py',
             'candidate_canary.py','reconciliation_check.py','Dockerfile','baseline.json',
             'exposure_check.py', HOST}


DIAGNOSTIC_DIR = None


def configure_diagnostics(directory):
    global DIAGNOSTIC_DIR
    DIAGNOSTIC_DIR = directory
    if directory is not None:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)


def safe_stream(value):
    # Default-deny: never retain arbitrary command output, exception messages,
    # source lines, SQL parameters, argv or environment. Hash the full bytes.
    import re
    raw = value if isinstance(value, bytes) else (value or '').encode()
    tail = raw[-16384:].decode('utf-8', errors='replace')
    frames = [{'line': int(n)} for n in re.findall(r'File "[^"\n]+", line ([0-9]{1,9}), in ', tail)][-12:]
    kinds = [k for k in ('AssertionError','RuntimeError','OperationalError',
             'MemoryError','TimeoutError','ImportError','ModuleNotFoundError')
             if re.search(r'^'+k+r'(?::|$)', tail, re.M)]
    codes = [c for c in ('O_BROKER_FRESHNESS','O_CLOCK_FRESHNESS') if c in tail]
    return {'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest(),
            'frames': frames, 'exception_types': kinds, 'codes': codes,
            'content': '[REDACTED]'}


def run(args, *, stdin=None, timeout=120, stage='command'):
    import re
    import uuid
    assert re.fullmatch(r'[a-z0-9_-]{1,64}',stage)
    started=time.monotonic()
    at=datetime.now(timezone.utc).isoformat()
    try:
        p = subprocess.run(args, input=stdin, capture_output=True, text=True,
                           timeout=timeout, cwd=ROOT)
        status='success' if p.returncode==0 else 'failed'
        code=p.returncode; stdout=p.stdout; stderr=p.stderr
    except subprocess.TimeoutExpired as error:
        status='timeout'; code=None; stdout=error.stdout; stderr=error.stderr
    record={'stage':stage,'started_at':at,'elapsed_seconds':time.monotonic()-started,
            'timeout_seconds':timeout,'status':status,'exit_status':code,
            'stdout':safe_stream(stdout),'stderr':safe_stream(stderr)}
    if DIAGNOSTIC_DIR is not None:
        path=DIAGNOSTIC_DIR/(str(time.time_ns())+'-'+uuid.uuid4().hex+'.json')
        path.write_text(json.dumps(record,sort_keys=True))
        os.chmod(path,0o600)
    if status!='success':
        raise RuntimeError('Command diagnostic: '+json.dumps(record,sort_keys=True)) from None
    return stdout.strip()

def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def inspect(name):
    return json.loads(run(['docker', 'inspect', '--format', '{{json .}}', name]))

def env(item):
    values = item['Config']['Env']
    result = dict(v.split('=', 1) for v in values)
    assert len(result) == len(values), 'Duplicate environment keys'
    return result

def runtime_config(item):
    """Compare immutable runtime semantics without retaining credential values."""
    config_keys = ('Cmd', 'Entrypoint', 'User', 'WorkingDir', 'Volumes')
    host_keys = ('Binds', 'RestartPolicy', 'NetworkMode', 'ReadonlyRootfs',
                 'PortBindings', 'Memory', 'NanoCpus', 'CapAdd', 'CapDrop',
                 'SecurityOpt', 'Tmpfs')
    config = {key: item['Config'].get(key) for key in config_keys}
    host = {key: item['HostConfig'].get(key) for key in host_keys}
    for key in ('Binds', 'CapAdd', 'CapDrop', 'SecurityOpt'):
        if isinstance(host[key], list):
            host[key] = sorted(host[key])
    mounts = sorted(item['Mounts'], key=lambda m: json.dumps(m, sort_keys=True))
    return {'config': config, 'host': host, 'mounts': mounts}

def same_image_config(base, candidate, revision):
    original, updated = dict(base['Config']), dict(candidate['Config'])
    original.pop('Env', None)
    updated.pop('Env', None)
    assert original == updated, 'Candidate image config changed'
    assert env(candidate) == dict(env(base), EXECUTION_DIAGNOSTICS_REVISION=revision)

def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.study-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)

def broker(stage):
    return json.loads(run(['docker', 'exec', '-i', 'swing-trading-assistant-worker-1',
                           'python', '-B', '-'], stdin=(stage / 'broker_check.py').read_text(),
                          timeout=45))

def known_open(stage):
    return json.loads(run(['docker', 'exec', '-i', 'swing-trading-assistant-worker-1',
                           'python', '-B', '-'], stdin=(stage / 'known_open_check.py').read_text()))

def protection_identity(proof):
    return sorted((p['symbol'], p['quantity'], p['stop'], p['protective_order_id'])
                  for p in proof['positions'])

def latest_idle(container_id, revision, max_age):
    item=inspect(WORKER)
    assert item['Id']==container_id and item['State']['Running']
    assert item['Config']['Cmd']==['python','-m','swing_trading_assistant.worker']
    assert item['Config']['Entrypoint'] in (None, [])
    assert env(item).get('PYTHONUNBUFFERED')=='1'
    processes=run(['docker','top',container_id,'-eo','pid,args']).splitlines()
    assert len(processes)==2 and processes[0].split()==['PID','COMMAND']
    pid,command=processes[1].strip().split(None,1)
    assert pid.isdecimal() and int(pid)>0
    assert command=='python -m swing_trading_assistant.worker'
    values=[]
    for line in run(['docker','logs','--tail','600',container_id]).splitlines():
        try:
            value=json.loads(line)
        except ValueError:
            continue
        if isinstance(value,dict):
            values.append(value)
    starts=[v for v in values if v.get('event_type')=='worker_cycle_started']
    assert starts and starts[-1]['revision']==revision
    cycle=starts[-1]['cycle_id']
    matching=[v for v in values if v.get('cycle_id')==cycle and v.get('revision')==revision]
    completed=[v for v in matching if v.get('reason')=='CYCLE_COMPLETE']
    reports=[v for v in matching if v.get('mode')=='PAPER' and 'submission_attempted' in v]
    assert len(completed)==len(reports)==1
    report=reports[0]
    assert not report['claimed_new_intent'] and not report['submission_attempted']
    assert report['exit_broker_calls']==0 and not report['required_exit_actions']
    assert report['status'] in {'BLOCKED','IDLE','PAPER_CYCLE_COMPLETE','RECOVERY_COMPLETE'}
    assert set(report['reason_codes']) <= {'PROTECTED_DATA_LIMITED','PROTECTED_EXIT_TRADE_STALE',
                                         'MARKET_SESSION_CLOSED','NO_TRIGGERED_PLAN','NO_PENDING_PLAN',
                                         'PLAN_CONTEXT_UNAVAILABLE'}
    assert set(report['exit_application_statuses']) <= {'APPLIED','DEGRADED','DATA_LIMITED'}
    at=datetime.fromisoformat(completed[0]['observed_at'].replace('Z','+00:00'))
    assert at.tzinfo is not None
    age=(datetime.now(timezone.utc)-at).total_seconds()
    assert 0 <= age <= max_age
    return cycle,at

def wait_idle(container_id, revision):
    end=time.monotonic()+45
    while time.monotonic()<end:
        try:
            cycle,at=latest_idle(container_id,revision,2)
            return cycle,at,datetime.now(timezone.utc),time.monotonic()
        except (AssertionError,KeyError):
            time.sleep(.2)
    raise RuntimeError('No safe completed idle cycle; worker unchanged')

def prepared_context(stage, backup, label):
    from types import SimpleNamespace
    return runpy.run_path(str(stage/'prepared_exposure.py'))['prepared'](
        SimpleNamespace(**globals()),stage,backup,label)


def checked_broker(stage, backup, label):
    with prepared_context(stage,backup,label) as verify:
        proof=broker(stage)
        return proof,verify(proof)


def stop_idle(stage, container_id, revision, backup, label):
    with prepared_context(stage,backup,label) as verify:
        return _stop_idle(stage,container_id,revision,backup,label,verify)


def _stop_idle(stage, container_id, revision, backup, label, verify):
    # Exact frozen source/main uses30s sleep; Python handles SIGINT, not PID1 SIGTERM.
    assert run(['docker','exec',container_id,'python','-B','-c',
                'from swing_trading_assistant.worker import DEFAULT_POLL_SECONDS,run_worker_loop;'
                'assert DEFAULT_POLL_SECONDS==30;'
                'assert run_worker_loop.__kwdefaults__["poll_seconds"]==30;'
                'import signal;assert signal.getsignal(signal.SIGINT)==signal.default_int_handler'])==''
    # Fetch GET evidence before the narrow completed-cycle window. Database
    # verification still runs afterward and enforces the unchanged5s freshness.
    # No stop can occur unless this same cycle and all original bounds pass.
    end=time.monotonic()+90
    while True:
        proof=broker(stage)
        try:
            cycle,at=latest_idle(container_id,revision,1)
            wall=datetime.now(timezone.utc);mono=time.monotonic()
            break
        except (AssertionError,KeyError):
            if time.monotonic()>=end:
                raise RuntimeError('No fresh idle cycle; worker unchanged') from None
            time.sleep(.2)
    guard=verify(proof)
    assert guard['status']=='PASS'
    # Recheck exact container/cycle after GET and database evidence, before SIGINT.
    assert latest_idle(container_id,revision,10)==(cycle,at)
    now=datetime.now(timezone.utc)
    elapsed=time.monotonic()-mono
    assert 0 <= elapsed < 10 and abs((now-wall).total_seconds()-elapsed) <= .1
    assert 0 <= (now-at).total_seconds() < 10
    (backup/(label+'-proof.json')).write_text(json.dumps({'broker':proof,'guard':guard,
                                                      'cycle_id':cycle,'at':at.isoformat()}))
    assert 0 <= (datetime.now(timezone.utc)-at).total_seconds() < 8
    assert 0 <= time.monotonic()-mono < 8
    # Negative timeout explicitly disables Docker's automatic SIGKILL fallback.
    # A client timeout must never trigger removal/recreation of a still-running worker.
    run(['docker','stop','--signal','SIGINT','--timeout','-1',container_id],timeout=8)
    stopped=inspect(WORKER)
    assert stopped['Id']==container_id and not stopped['State']['Running']
    assert not stopped['State'].get('OOMKilled',False)
    assert stopped['State']['ExitCode'] in (0,130)
    finished=datetime.fromisoformat(stopped['State']['FinishedAt'].replace('Z','+00:00'))
    assert 0 <= (finished-at).total_seconds() < 10
    return proof

def wait_worker(container_id, revision, seconds=90):
    """Wait for a completed typed worker report, not a start marker or old container."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        item = inspect('swing-trading-assistant-worker-1')
        if item['Id'] != container_id or not item['State']['Running']:
            raise RuntimeError('Worker changed or stopped during startup')
        for line in run(['docker', 'logs', '--tail', '100', container_id]).splitlines():
            try:
                report = json.loads(line)
            except ValueError:
                continue
            if report.get('revision') == revision and report.get('status') == 'FAILED_CLOSED':
                raise RuntimeError('Candidate worker failed closed')
            if (report.get('revision') == revision and report.get('mode') == 'PAPER'
                    and isinstance(report.get('submission_attempted'), bool)
                    and isinstance(report.get('exit_application_statuses'), list)
                    and report.get('status') not in (None, 'FAILED_CLOSED')):
                return report
        time.sleep(1)
    raise RuntimeError('First completed worker report timeout')

def stop_monitor():
    run(['systemctl', 'stop', 'swing-healthcheck.timer'], timeout=20)
    end = time.monotonic() + 30
    while True:
        p = subprocess.run(['systemctl', 'is-active', 'swing-healthcheck.service'],
                           capture_output=True, text=True, timeout=5)
        if p.stdout.strip() not in ('active', 'activating'):
            return
        if time.monotonic() >= end:
            raise RuntimeError('Monitor did not settle')
        time.sleep(1)


def inventory(image):
    code = """
import hashlib,json,pathlib,importlib.metadata as m,swing_trading_assistant as p
def values(base):
 return {str(f.relative_to(base)):hashlib.sha256(f.read_bytes()).hexdigest() for f in base.rglob('*.py')}
print(json.dumps({'modules':values(pathlib.Path(p.__file__).parent),
 'source':values(pathlib.Path('/app/backend/src/swing_trading_assistant')),
 'scripts':values(pathlib.Path('/app/backend/scripts')),
 'migrations':values(pathlib.Path('/app/backend/migrations')),
 'dependencies':sorted((d.metadata['Name'],d.version) for d in m.distributions())}))
"""
    return json.loads(run(['docker','run','--rm','--network','none','--read-only',
                          image,'python','-B','-c',code]))


def retain_worker_logs(backup, container_id, stage, filename="worker-before.json"):
    raw = run(['docker','logs','--timestamps','--since','2h','--tail','2000',container_id])
    parser = runpy.run_path(str(stage/HOST))
    records = []
    for line in raw.splitlines():
        timestamp, _, body = line.partition(' ')
        try:
            value = json.loads(body)
        except ValueError:
            continue
        if not isinstance(value, dict):
            continue
        record = None
        if isinstance(value.get('mode'),str) and value['mode'] in {'PAPER','DISABLED','PLAN_ONLY'}:
            record = dict(parser['_worker_failure_summary'](value), mode=value['mode'])
        elif value.get('event_type') == 'execution_diagnostic':
            record = parser['sanitize_execution_diagnostic'](value)
        if record is not None:
            records.append({'timestamp':timestamp,'record':record})
    assert any('mode' in r['record'] for r in records), 'Missing typed worker logs'
    (backup / filename).write_text(json.dumps(records))


def retain_failed_candidate(backup, stage, candidate):
    filename = 'worker-failed-candidate.json'
    try:
        item = inspect(WORKER)
        if item['Image'] != candidate:
            raise RuntimeError('No candidate container')
        retain_worker_logs(backup, item['Id'], stage, filename)
    except Exception:
        # Evidence failure must never prevent necessary rollback; never log exception text.
        try:
            (backup / filename).write_text(json.dumps({'capture_status':'CAPTURE_UNAVAILABLE'}))
        except Exception:
            pass

