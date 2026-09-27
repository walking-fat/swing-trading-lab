"""Contract O guarded synchronous cutover; requires installed C lock and final GOs."""
import hashlib
import json
import os
import runpy
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT=Path('/opt/swing-trading-assistant')
BASE_SCHEMA='0036_owner_opportunities'
SCHEMA='0036_owner_opportunities'
ORDER=('api','ui','notifier','governor','advisor','planner','worker')


def health(h):
    result=runpy.run_path(str(ROOT/h.HOST))['collect_health']()
    return {k:result[k] for k in ('status','failed','warnings','checks',
                                'worker_execution_status','worker_failure_report_count')}


def require_health(value):
    assert value['status']=='healthy' and not value['failed']
    assert all(value['checks'].values())
    assert value['worker_execution_status']=='FULL' and value['worker_failure_report_count']==0


def healthy_window(h, backup, *, filename='natural-health.json'):
    end=time.monotonic()+660; healthy_since=None; samples=[]
    while time.monotonic()<end:
        current=health(h)
        samples.append({'at':datetime.now(timezone.utc).isoformat(),**current})
        save(backup/filename,samples)
        try:require_health(current)
        except AssertionError:healthy_since=None
        else:
            if healthy_since is None:healthy_since=time.monotonic()
            if time.monotonic()-healthy_since>=300:return
        time.sleep(30)
    raise RuntimeError('No five-minute continuous native healthy window')


def schema(h):
    return h.run(['docker','exec','swing-trading-assistant-postgres-1','psql','-X',
                  '-U','swing','-d','swing','-At','-c','SELECT version_num FROM alembic_version'])


def save(path,value):
    path.write_text(json.dumps(value,sort_keys=True,indent=2))


def ui_compose():
    root='/opt/swing-notes-ssh/'
    return ['docker','compose','-p','swing-notes-ssh','--env-file',root+'compose.env',
            '-f',root+'compose.ui-ssh.yaml']



def fixture_readiness(h,scratch,spec,revision):
    result={}
    for role,definition in spec['roles'].items():
        result[role]={}
        for kind in ('base_image','image'):
            expected='ready'
            code="from swing_trading_assistant.config import Settings; from swing_trading_assistant.readiness import check_database; import json; r=check_database(Settings.from_env()); print(json.dumps({'status':r.status,'revision':r.revision}))"
            value=json.loads(h.run(['docker','run','--rm','--network','container:'+scratch,
                '--read-only','--tmpfs','/tmp','--memory','256m',
                '-e','DATABASE_URL=postgresql+psycopg://swing@127.0.0.1:5432/swing',
                definition[kind],'python','-B','-c',code],timeout=30))
            assert value=={'status':expected,'revision':revision},(role,kind,value)
            result[role][kind]=value
    return result


def validate_backup(h, backup, spec):
    h.configure_diagnostics(backup/'command-diagnostics')
    # Reuse the existing atomic backup code in an owned directory: no retention
    # deletion of historical backups. Restore only into a bounded isolated fixture.
    result=runpy.run_path(str(ROOT/'backend/scripts/cloud_backup.py'))['create_backup'](
        directory=backup/'database')
    assert result['status']=='complete' and result['expired_removed']==0
    dump=backup/'database'/result['backup']
    result['sha256']=h.digest(dump)
    scratch='swing-contract-o-restore-'+uuid.uuid4().hex
    volume=scratch+'-data'
    assert shutil.disk_usage('/var/lib/docker').free>=3*1024**3,'Insufficient restore scratch disk'
    started=False;created=False
    try:
        # Task-owned disk storage avoids charging restored DB pages to tmpfs RAM.
        # Names are fresh UUIDs; only this fixture's volume is removed in finally.
        created=True
        h.run(['docker','volume','create','--label','swing.owner=contract-o',volume])
        started=True
        h.run(['docker','run','-d','--name',scratch,'--network','none','--memory','384m',
               '--memory-swap','384m','--cpus','0.5','--mount',
               'type=volume,source='+volume+',destination=/var/lib/postgresql/data',
               '-e','POSTGRES_HOST_AUTH_METHOD=trust','-e','POSTGRES_USER=swing',
               '-e','POSTGRES_DB=swing',spec['postgres_image'],'postgres',
               '-c','shared_buffers=32MB','-c','work_mem=4MB',
               '-c','maintenance_work_mem=32MB','-c','max_connections=10'],timeout=30)
        end=time.monotonic()+45
        while True:
            p=subprocess.run(['docker','exec',scratch,'pg_isready','-h','127.0.0.1',
                              '-U','swing','-d','swing'],
                             capture_output=True,timeout=5)
            if p.returncode==0:break
            if time.monotonic()>=end:raise RuntimeError('Isolated restore fixture not ready')
            time.sleep(1)
        with dump.open('rb') as source:
            p=subprocess.run(['docker','exec','-i',scratch,'pg_restore','-U','swing','-d','swing',
                              '--no-owner','--no-privileges','--exit-on-error'],stdin=source,
                             capture_output=True,timeout=300)
        (backup/'restore-stderr.txt').write_bytes(p.stderr)
        assert p.returncode==0,'Isolated restore failed; retained target-side diagnostics'
        actual=h.run(['docker','exec',scratch,'psql','-X','-U','swing','-d','swing','-At','-c',
                      'BEGIN READ ONLY; SELECT version_num FROM alembic_version; COMMIT;'])
        assert BASE_SCHEMA in actual.splitlines()
        result['readiness_before']=fixture_readiness(h,scratch,spec,BASE_SCHEMA)
        sql=(backup/'bundle'/'migration.sql').read_text()
        h.run(['docker','exec','-i',scratch,'psql','-X','-v','ON_ERROR_STOP=1',
               '-U','swing','-d','swing'],stdin=sql,timeout=60)
        assert h.run(['docker','exec',scratch,'psql','-X','-U','swing','-d','swing',
                      '-At','-c','SELECT version_num FROM alembic_version'])==SCHEMA
        result['readiness_after']=fixture_readiness(h,scratch,spec,SCHEMA)
        # Restore omits production credentials/ACLs; recreate the reviewed least-privilege reader.
        grants=(backup/'bundle'/'reader-grants.sql').read_text()
        h.run(['docker','exec','-i',scratch,'psql','-X','-v','ON_ERROR_STOP=1',
               '-U','swing','-d','swing'],stdin='CREATE ROLE swing_ui_reader LOGIN;\n'+grants)
        result['ui_read_models']=h.run(['docker','run','--rm','--network','container:'+scratch,
            '--read-only','--tmpfs','/tmp','--memory','256m',
            '-e','DATABASE_URL=postgresql+psycopg://swing_ui_reader@127.0.0.1:5432/swing',
            spec['roles']['ui']['image'],'python','-B','scripts/check_ui_read_models.py'],timeout=60)
        # Real restored historical anchor: obtain fresh GET-only broker evidence,
        # then exercise the recovery proof against the isolated database only.
        anchor=h.run(['docker','exec',scratch,'psql','-X','-U','swing','-d','swing',
            '-At','-c',"SELECT c.known_terminal_recent_orders_observed_after FROM paper_broker_checkpoints c JOIN portfolios p ON p.id=c.portfolio_id WHERE p.portfolio_key='CHAMPION_PAPER' ORDER BY c.recorded_at DESC,c.id DESC LIMIT 1"])
        sidecar=runpy.run_path(str(backup/'bundle'/'recover_operation.py'))['sidecar']
        paired=runpy.run_path(str(backup/'bundle'/'paired_restore_proof.py'))['paired_proof']
        result['aged_anchor_recovery_proof']=paired(
            h,spec,scratch,backup/'bundle',anchor,backup,sidecar)
        result['migration_rehearsal']='PASS' 
        result['isolated_restore']='PASS'
        save(backup/'backup-receipt.json',result)
    finally:
        if started:
            cleanup=subprocess.run(['docker','rm','-f',scratch],capture_output=True,timeout=30)
            assert cleanup.returncode==0 or b'No such container' in cleanup.stderr
        if created:
            cleanup=subprocess.run(['docker','volume','rm',volume],capture_output=True,timeout=30)
            assert cleanup.returncode==0 or b'no such volume' in cleanup.stderr.lower()
    return result


