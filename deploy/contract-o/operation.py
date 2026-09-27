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
BASE_SCHEMA='0035_exit_unsent_abandonment'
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
            expected='ready' if (kind=='base_image')==(revision==BASE_SCHEMA) else 'migration_required'
            code="from swing_trading_assistant.config import Settings; from swing_trading_assistant.readiness import check_database; import json; r=check_database(Settings.from_env()); print(json.dumps({'status':r.status,'revision':r.revision}))"
            value=json.loads(h.run(['docker','run','--rm','--network','container:'+scratch,
                '--read-only','--tmpfs','/tmp','--memory','256m',
                '-e','DATABASE_URL=postgresql+psycopg://swing@127.0.0.1:5432/swing',
                definition[kind],'python','-B','-c',code],timeout=30))
            assert value=={'status':expected,'revision':revision},(role,kind,value)
            result[role][kind]=value
    return result


def validate_backup(h, backup, spec):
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
        broker_proof=sidecar(h,spec,(backup/'bundle'/'recovery_broker_check.py').read_text(),anchor)
        result['aged_anchor_recovery_proof']=json.loads(h.run(['docker','run','--rm','-i',
            '--network','container:'+scratch,'--read-only','--tmpfs','/tmp','--memory','256m',
            '-e','DATABASE_URL=postgresql+psycopg://swing@127.0.0.1:5432/swing',
            spec['roles']['worker']['image'],'python','-B','-',broker_proof],
            stdin=(backup/'bundle'/'recovery_exposure_check.py').read_text(),timeout=30))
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


def stop_role_idle(h, before, role):
    """Do not interrupt an old unaccounted model request during replacement."""
    end=time.monotonic()+330
    poll=int(h.env(before).get('ADVISOR_POLL_SECONDS' if role=='advisor' else 'NOTIFICATION_POLL_SECONDS','60'))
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
                assert h.inspect('swing-trading-assistant-'+role+'-1')['Id']==before['Id']
                h.run(['docker','stop','--signal','SIGINT','--timeout','-1',before['Id']],timeout=8)
                stopped=h.inspect('swing-trading-assistant-'+role+'-1')
                assert not stopped['State']['Running'] and stopped['State']['ExitCode'] in (0,130)
                return
        except (ValueError,KeyError,TypeError):pass
        time.sleep(1)
    raise RuntimeError('No bounded naturally completed advisor cycle; no cutover')



def accept_readers(h,bundle):
    values={}
    for role in ORDER:
        name='swing-notes-ssh-ui-web-1' if role=='ui' else 'swing-trading-assistant-'+role+'-1'
        code="from swing_trading_assistant.config import Settings; from swing_trading_assistant.readiness import check_database; import json; r=check_database(Settings.from_env()); print(json.dumps({'status':r.status,'revision':r.revision})); assert r.status=='ready'"
        values[role]=json.loads(h.run(['docker','exec',name,'python','-B','-c',code]))
    values['ui_models']=h.run(['docker','exec','swing-notes-ssh-ui-web-1','python','-B',
                              'scripts/check_ui_read_models.py'],timeout=45)
    values['natural']=json.loads(h.run(['docker','exec','-i','swing-trading-assistant-notifier-1',
                                      'python','-B','-'],stdin=(bundle/'natural_evidence.py').read_text()))
    return values



def install_recovery_guard(bundle, frozen, revision, tools_root=None):
    # The original C main holds its permanent mutex while installing the tested
    # extension, before any role can be stopped. Old versions are immutable.
    root=Path('/opt/swing-release-tools') if tools_root is None else tools_root
    current=root/'current'
    assert str(current.resolve())==frozen['guard_path']
    destination=root/('o-recovery-'+revision)
    assert not destination.exists()
    shutil.copytree(bundle/'recovery-tools',destination)
    for p in destination.rglob('*'):
        os.chmod(p,0o755 if p.is_dir() else 0o644)
        if p.is_file():
            with p.open('rb') as f:os.fsync(f.fileno())
    descriptor=os.open(destination,os.O_RDONLY)
    try:os.fsync(descriptor)
    finally:os.close(descriptor)
    temporary=root/('.o-recovery-'+revision)
    temporary.symlink_to(destination.name)
    os.replace(temporary,current)
    descriptor=os.open(root,os.O_RDONLY)
    try:os.fsync(descriptor)
    finally:os.close(descriptor)
    return str(destination)


def run(bundle):
    assert os.geteuid()==0
    h=SimpleNamespace(**runpy.run_path(str(bundle/'safety_helpers.py')))
    extra=runpy.run_path(str(bundle/'extra_baseline.py'))
    spec=json.loads((bundle/'release.json').read_text())
    frozen=json.loads((bundle/'extra-baseline.json').read_text())
    assert extra['collect']()==frozen,'Extra consumed input/config/UI drift'
    assert schema(h)==BASE_SCHEMA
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
    backup=ROOT/'backups'/('contract-o-'+spec['revision'][:12]+'-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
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
    installed_guard=install_recovery_guard(bundle,frozen,spec['revision'])
    save(backup/'recovery-guard.json',{'previous':frozen['guard_path'],'installed':installed_guard})
    changed=[]; paused=False; migrated=False; stopped=[]
    try:
        paused=True;h.stop_monitor()
        stopped.append('advisor');stop_role_idle(h,before['advisor'],'advisor')
        stopped.append('notifier');stop_role_idle(h,before['notifier'],'notifier')
        stopped.append('worker')
        proof=h.stop_idle(bundle,before['worker']['Id'],frozen['roles']['worker']['diagnostic_revision'],backup,'prestop')
        h.run(['docker','exec','-i','swing-trading-assistant-postgres-1','psql','-X',
               '-v','ON_ERROR_STOP=1','-U','swing','-d','swing'],
              stdin=(bundle/'migration.sql').read_text(),timeout=60)
        migrated=True
        assert schema(h)==SCHEMA
        save(backup/'migration.json',{'before':BASE_SCHEMA,'after':SCHEMA,'forward_only':True})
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
        # Preserve I's deferred request; no activation, retry or model invocation.
        acceptance=accept_readers(h,bundle)
        save(backup/'readers-and-natural.json',acceptance)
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
                 'recovery_guard':installed_guard,
                 'acceptance':acceptance,'retained':str(backup),'closed_session_only':True,
                 'conditional_request':'WAITING_SAFE_WINDOW_NONTERMINAL_ENTRY_PRESERVED','five_minute_natural_health':True}
        save(backup/'receipt.json',receipt)
        print(json.dumps(receipt),flush=True)
        return {'accepted':True}
    except BaseException:
        # Before migration, originals are compatible. After migration, never restart
        # 0035 readers or downgrade: leave preserved broker protection and fail closed.
        if not migrated and schema(h)==BASE_SCHEMA and not changed:
            for role in stopped:
                current=h.inspect(extra['name'](role))
                if current['Id']==before[role]['Id'] and not current['State']['Running']:
                    h.run(['docker','start',current['Id']])
        save(backup/'failure.json',{'changed':changed,'migrated':migrated,'status':'UNRESOLVED',
              'recovery':'Retain compatible images and evidence; freshly reviewed guard recovery_of required. No old-code/DB downgrade.'})
        raise
    finally:
        if paused:h.run(['systemctl','start','swing-healthcheck.timer'],timeout=20)
        assert h.run(['systemctl','is-active','swing-healthcheck.timer'])=='active'
