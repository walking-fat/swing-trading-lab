"""Contract I guarded synchronous cutover; requires installed C lock and final GOs."""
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
SCHEMA='0035_exit_unsent_abandonment'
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


def validate_backup(h, backup, spec):
    # Reuse the existing atomic backup code in an owned directory: no retention
    # deletion of historical backups. Restore only into a bounded isolated fixture.
    result=runpy.run_path(str(ROOT/'backend/scripts/cloud_backup.py'))['create_backup'](
        directory=backup/'database')
    assert result['status']=='complete' and result['expired_removed']==0
    dump=backup/'database'/result['backup']
    result['sha256']=h.digest(dump)
    scratch='swing-contract-i-restore-'+uuid.uuid4().hex
    volume=scratch+'-data'
    assert shutil.disk_usage('/var/lib/docker').free>=3*1024**3,'Insufficient restore scratch disk'
    started=False;created=False
    try:
        # Task-owned disk storage avoids charging restored DB pages to tmpfs RAM.
        # Names are fresh UUIDs; only this fixture's volume is removed in finally.
        created=True
        h.run(['docker','volume','create','--label','swing.owner=contract-i',volume])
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
        assert SCHEMA in actual.splitlines()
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


def stop_advisor_idle(h, before):
    """Do not interrupt an old unaccounted model request during replacement."""
    end=time.monotonic()+330
    poll=int(h.env(before).get('ADVISOR_POLL_SECONDS','300'))
    assert poll>=30
    while time.monotonic()<end:
        raw=h.run(['docker','logs','--timestamps','--tail','1',before['Id']])
        try:
            timestamp,body=raw.split(' ',1)
            value=json.loads(body)
            report=value.get('report',value)
            at=datetime.fromisoformat(timestamp.replace('Z','+00:00'))
            age=(datetime.now(timezone.utc)-at).total_seconds()
            settled=report.get('status') in {'IDLE','COMPLETE','FAILED_CLOSED'}
            if settled and 0<=age<min(10,poll-10):
                assert h.inspect('swing-trading-assistant-advisor-1')['Id']==before['Id']
                h.run(['docker','stop','--signal','SIGINT','--timeout','-1',before['Id']],timeout=8)
                stopped=h.inspect('swing-trading-assistant-advisor-1')
                assert not stopped['State']['Running'] and stopped['State']['ExitCode'] in (0,130)
                return
        except (ValueError,KeyError,TypeError):pass
        time.sleep(1)
    raise RuntimeError('No bounded naturally completed advisor cycle; no cutover')


def run(bundle):
    assert os.geteuid()==0
    h=SimpleNamespace(**runpy.run_path(str(bundle/'safety_helpers.py')))
    extra=runpy.run_path(str(bundle/'extra_baseline.py'))
    spec=json.loads((bundle/'release.json').read_text())
    frozen=json.loads((bundle/'extra-baseline.json').read_text())
    assert extra['collect']()==frozen,'Extra consumed input/config/UI drift'
    assert schema(h)==SCHEMA
    before={role:h.inspect(extra['name'](role)) for role in ORDER}
    require_health(health(h))
    verify=runpy.run_path(str(bundle/'check_component_inventory.py'))['verify_overlay']
    baseline=json.loads((bundle/'baseline.json').read_text())
    for role,d in spec['roles'].items():
        assert before[role]['Image']==d['base_image']
        assert h.run(['docker','image','inspect','--format','{{.Id}}',frozen['roles'][role]['tag']])==d['base_image']
        expected=(dict(frozen['ui_inventory']) if role=='ui' else
                  baseline['containers'][extra['name'](role)]['installed'])
        expected.pop('static',None)
        verify(expected,h.inventory(d['image']),d['changes'])
        image=h.inspect(d['image'])
        resolved=json.loads(h.run([*(ui_compose() if role=='ui' else h.COMPOSE),
                                  'config','--format','json']))['services'][
                                      'ui-web' if role=='ui' else role]['environment']
        expected_env=h.env(before[role])
        if role=='worker':expected_env=dict(expected_env,EXECUTION_DIAGNOSTICS_REVISION=spec['revision'])
        assert dict(h.env(image),**resolved)==expected_env,'Effective configuration drift'
    backup=ROOT/'backups'/('contract-i-'+spec['revision'][:12]+'-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    backup.mkdir(mode=0o700)
    shutil.copytree(bundle,backup/'bundle')
    save(backup/'before-images.json',{r:v['Image'] for r,v in before.items()})
    for name in spec['host_payload']:
        original=ROOT/name
        if original.exists():
            target=backup/'original'/name;target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(original,target)
    for marker in ['.'+r+'-revision' for r in ORDER if r!='ui']:
        if (ROOT/marker).exists():shutil.copy2(ROOT/marker,backup/marker)
    shutil.copy2('/opt/swing-notes-ssh/.ui-reader-revision',backup/'original-ui-reader-revision')
    backup_receipt=validate_backup(h,backup,spec)
    proof=h.broker(bundle)
    assert proof['regular_session_closed'],'Closed-session release window required'
    guard=json.loads(h.run(['docker','exec','-i',h.WORKER,'python','-B','-',json.dumps(proof)],
                          stdin=(bundle/'exposure_check.py').read_text(),timeout=8))
    assert guard['status']=='PASS'
    changed=[]; paused=False; worker_stopped=False; advisor_stopped=False
    try:
        stop_advisor_idle(h,before['advisor']);advisor_stopped=True
        paused=True;h.stop_monitor()
        proof=h.stop_idle(bundle,before['worker']['Id'],frozen['roles']['worker']['diagnostic_revision'],backup,'prestop')
        worker_stopped=True
        # Only frozen individual host source inputs; preserve complete Compose/env files.
        for name,relative in spec['host_payload'].items():
            h.atomic(ROOT/name,(bundle/relative).read_bytes())
        for role in ORDER:
            d=spec['roles'][role]
            h.run(['docker','tag',d['image'],frozen['roles'][role]['tag']])
            changed.append(role) # recreation may succeed even when client reports failure
            h.run([*(ui_compose() if role=='ui' else h.COMPOSE),'up','-d','--no-deps',
                   '--no-build','--force-recreate','ui-web' if role=='ui' else role],timeout=90)
            current=h.inspect(extra['name'](role))
            assert current['State']['Running'] and current['Image']==d['image']
            expected_env=h.env(before[role])
            if role=='worker':expected_env=dict(expected_env,EXECUTION_DIAGNOSTICS_REVISION=spec['revision'])
            assert h.env(current)==expected_env
            assert h.runtime_config(current)==h.runtime_config(before[role])
            if role!='ui':h.atomic(ROOT/('.'+role+'-revision'),(spec['revision']+'\n').encode())
            else:h.atomic(Path('/opt/swing-notes-ssh/.ui-reader-revision'),(spec['revision']+'\n').encode())
            save(backup/'stages.json',{'changed':changed})
        report=h.wait_worker(h.inspect(h.WORKER)['Id'],spec['revision'])
        save(backup/'first-worker-report.json',report)
        # Restore native monitor promptly; the mutex remains held through acceptance.
        h.run(['systemctl','start','swing-healthcheck.timer']);paused=False
        healthy_window(h,backup)
        post=h.broker(bundle)
        assert h.protection_identity(proof)==h.protection_identity(post)
        guard=json.loads(h.run(['docker','exec','-i',h.WORKER,'python','-B','-',json.dumps(post)],
                              stdin=(bundle/'exposure_check.py').read_text(),timeout=8))
        assert guard['status']=='PASS'
        reconciliation=json.loads(h.run(['docker','exec','-i',h.WORKER,'python','-B','-',
                                         h.inspect(h.WORKER)['State']['StartedAt']],
                              stdin=(bundle/'reconciliation_check.py').read_text(),timeout=20))
        save(backup/'protection-reconciliation.json',{'guard':guard,'reconciliation':reconciliation,
                                                     'protection_identity_unchanged':True})
        # Explicit owner-approved request; WAITING is a successful durable registration,
        # not activation. No scheduler, force-flat or model call is invoked.
        execute=runpy.run_path(str(bundle/'contained_exec.py'))['run']
        supervision=execute(extra['name']('governor'),[
            'python','-B','scripts/supervise_conditional_hold.py',
            *spec['activation_arguments'],'--execute-owner-approved-paper-research'])
        save(backup/'activation-containment.json',supervision)
        activation=supervision['activation']
        assert not supervision['timed_out'] and supervision['returncode'] in (0,2)
        assert activation['status'] in {'WAITING_SAFE_WINDOW','COMPLETE','IDLE'}
        save(backup/'activation.json',activation)
        if activation['status']=='COMPLETE':
            healthy_window(h,backup,filename='post-activation-health.json')
        require_health(health(h))
        assert schema(h)==SCHEMA
        for role,d in spec['roles'].items():assert h.inspect(extra['name'](role))['Image']==d['image']
        for name,v in baseline['containers'].items():
            if name not in {extra['name'](r) for r in ORDER}:assert h.inspect(name)['Id']==v['id']
        assert all(h.digest(ROOT/n)==v for n,v in baseline['host_files'].items()
                   if n not in spec['host_payload'] and n not in {'.'+r+'-revision' for r in ORDER})
        assert all(h.run(['systemctl','is-active',t])=='active' for t in baseline['timers'])
        receipt={'status':'ACCEPTED','revision':spec['revision'],'schema':SCHEMA,
                 'images':{r:d['image'] for r,d in spec['roles'].items()},'backup':backup_receipt,
                 'activation':activation,'retained':str(backup),'closed_session_only':True,
                 'natural_ai_fit':'NOT_YET_OBSERVED','five_minute_natural_health':True}
        save(backup/'receipt.json',receipt)
        print(json.dumps(receipt),flush=True)
        return {'accepted':True}
    except BaseException:
        # No backward DB restoration or incompatible old-code rollback. Restore an
        # untouched stopped old worker only before any candidate recreation began.
        if not changed:
            for name in spec['host_payload']:
                source=backup/'original'/name
                if source.exists():h.atomic(ROOT/name,source.read_bytes())
            current=h.inspect(h.WORKER)
            if current['Id']==before['worker']['Id'] and not current['State']['Running']:
                h.run(['docker','start',current['Id']])
        if 'advisor' not in changed:
            current=h.inspect('swing-trading-assistant-advisor-1')
            if current['Id']==before['advisor']['Id'] and not current['State']['Running']:
                h.run(['docker','start',current['Id']])
        save(backup/'failure.json',{'changed':changed,'status':'UNRESOLVED',
              'recovery':'Retain compatible images and evidence; freshly reviewed guard recovery_of required. No old-code/DB downgrade.'})
        raise
    finally:
        if paused:h.run(['systemctl','start','swing-healthcheck.timer'],timeout=20)
        assert h.run(['systemctl','is-active','swing-healthcheck.timer'])=='active'
