"""Two-role schema-preserving Paper release under the installed O guard.

No direct CLI entrypoint. The guard owns exclusion through this callback's
acceptance or synchronous compatible rollback; its unresolved record is retained
if either acceptance fails. No activation is performed by this callback.
"""
import hashlib,json,runpy,shutil,subprocess,time
from datetime import datetime,timezone
from pathlib import Path
from types import SimpleNamespace

ROOT=Path('/opt/swing-trading-assistant')
ROLES=('governor','worker')


def save(path,value):
    path.write_text(json.dumps(value,sort_keys=True,indent=2))


def stop_governor(h, before):
    deadline=time.monotonic()+330
    poll=int(h.env(before)['STRATEGY_TRIAL_POLL_SECONDS'])
    assert poll>=30
    assert before['Config']['Cmd']==['python','-m','swing_trading_assistant.governor']
    assert h.run(['docker','exec',before['Id'],'python','-B','-c',
        'from swing_trading_assistant.config import Settings;import signal;'
        'assert Settings.from_env().strategy_trial_poll_seconds=='+str(poll)+';'
        'assert signal.getsignal(signal.SIGINT)==signal.default_int_handler'])==''
    while time.monotonic()<deadline:
        raw=h.run(['docker','logs','--timestamps','--tail','1',before['Id']])
        try:
            stamp,body=raw.split(' ',1);report=json.loads(body)
            age=(datetime.now(timezone.utc)-datetime.fromisoformat(stamp.replace('Z','+00:00'))).total_seconds()
            if report['status'] in {'IDLE','COMPLETE','DEFERRED'} and 0<=age<poll-10:
                assert h.inspect('swing-trading-assistant-governor-1')['Id']==before['Id']
                assert h.run(['docker','logs','--timestamps','--tail','1',before['Id']])==raw
                age=(datetime.now(timezone.utc)-datetime.fromisoformat(stamp.replace('Z','+00:00'))).total_seconds()
                assert 0<=age<poll-10
                h.run(['docker','stop','--signal','SIGINT','--timeout','-1',before['Id']],timeout=8)
                stopped=h.inspect('swing-trading-assistant-governor-1')
                assert not stopped['State']['Running'] and stopped['State']['ExitCode'] in (0,130)
                return
        except (ValueError,KeyError,TypeError):pass
        time.sleep(.5)
    raise RuntimeError('No completed governor idle window')


def run(bundle):
    h=SimpleNamespace(**runpy.run_path(str(bundle/'safety_helpers.py')))
    op=runpy.run_path(str(bundle/'release_helpers.py'))
    extra=runpy.run_path(str(bundle/'extra_baseline.py'))
    spec=json.loads((bundle/'release.json').read_text())
    baseline=json.loads((bundle/'baseline.json').read_text())
    frozen=json.loads((bundle/'extra-baseline.json').read_text())
    assert extra['collect']()==frozen,'Extra baseline drift'
    assert frozen['mutex_inode']==304405
    assert op['schema'](h)=='0036_owner_opportunities'
    before={role:h.inspect(extra['name'](role)) for role in ROLES}
    for role in ROLES:
        d=spec['roles'][role]
        assert before[role]['Image']==d['base_image']
        assert h.run(['docker','image','inspect','--format','{{.Id}}',frozen['roles'][role]['tag']])==d['base_image']
        assert h.inventory(d['image'])==d['inventory']
        old=h.inspect(d['base_image']);new=h.inspect(d['image'])
        a=dict(old['Config']);b=dict(new['Config']);a.pop('Env');b.pop('Env');assert a==b
        resolved=json.loads(h.run([*h.COMPOSE,'config','--format','json']))['services'][role]['environment']
        expected=dict(h.env(before[role]))
        if role=='worker':expected['EXECUTION_DIAGNOSTICS_REVISION']=spec['revision']
        assert dict(h.env(new),**resolved)==expected
        assert hashlib.sha256(json.dumps(sorted(expected.items())).encode()).hexdigest()==d['environment_sha256']
    op['require_health'](op['health'](h))
    backup=ROOT/'backups'/('switch-lifecycle-'+spec['revision'][:12]+'-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    backup.mkdir(mode=0o700);shutil.copytree(bundle,backup/'bundle')
    save(backup/'before.json',{'images':{r:before[r]['Image'] for r in ROLES},'schema':'0036_owner_opportunities'})
    for path in [*spec['host_payload'],*('.'+r+'-revision' for r in ROLES)]:
        old=ROOT/path
        if old.exists():
            dest=backup/'original'/path;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(old,dest)
    backup_receipt=op['validate_backup'](h,backup,spec)
    proof,guard=h.checked_broker(bundle,backup,'pre-release')
    assert proof['regular_session_closed'] and guard['status']=='PASS'
    changed=[];paused=False
    try:
        paused=True;h.stop_monitor()
        stop_governor(h,before['governor'])
        proof=h.stop_idle(bundle,before['worker']['Id'],frozen['roles']['worker']['diagnostic_revision'],backup,'prestop')
        for path,relative in spec['host_payload'].items():h.atomic(ROOT/path,(bundle/relative).read_bytes())
        for role in ROLES:
            d=spec['roles'][role];changed.append(role)
            h.run(['docker','tag',d['image'],frozen['roles'][role]['tag']])
            h.run([*h.COMPOSE,'up','-d','--no-deps','--no-build','--force-recreate',role],timeout=90)
            current=h.inspect(extra['name'](role))
            assert current['State']['Running'] and current['Image']==d['image']
            expected=dict(h.env(before[role]))
            if role=='worker':expected['EXECUTION_DIAGNOSTICS_REVISION']=spec['revision']
            assert h.env(current)==expected and h.runtime_config(current)==h.runtime_config(before[role])
            h.atomic(ROOT/('.'+role+'-revision'),(spec['revision']+'\n').encode())
        save(backup/'first-worker-report.json',h.wait_worker(h.inspect(h.WORKER)['Id'],spec['revision']))
        h.run(['systemctl','start','swing-healthcheck.timer']);paused=False
        op['healthy_window'](h,backup)
        post,guard=h.checked_broker(bundle,backup,'post-release')
        assert h.protection_identity(post)==h.protection_identity(proof) and guard['status']=='PASS'
        reconciliation=json.loads(h.run(['docker','exec','-i',h.WORKER,'python','-B','-',h.inspect(h.WORKER)['State']['StartedAt']],stdin=(bundle/'reconciliation_check.py').read_text(),timeout=20))
        save(backup/'protection-reconciliation.json',{'guard':guard,'reconciliation':reconciliation,'protection_identity_unchanged':True})
        assert op['schema'](h)=='0036_owner_opportunities'
        for name,value in baseline['containers'].items():
            if name not in {extra['name'](r) for r in ROLES}:assert h.inspect(name)['Id']==value['id']
        for path,digest in baseline['host_files'].items():
            if path not in spec['host_payload'] and path not in {'.'+r+'-revision' for r in ROLES}:assert h.digest(ROOT/path)==digest
        assert all(h.run(['systemctl','is-active',timer])=='active' for timer in baseline['timers'])
        actual_extra=extra['collect']()
        for key in ('guard_path','guard_files','mutex_inode','host_inputs','ui_inventory'):assert actual_extra[key]==frozen[key]
        op['require_health'](op['health'](h))
        save(backup/'receipt.json',{'status':'ACCEPTED','application_revision':spec['revision'],'roles':{r:spec['roles'][r]['image'] for r in ROLES},'schema':'0036_owner_opportunities','backup':backup_receipt,'retained':str(backup),'closed_session_only':True,'conditional_activation':'NOT_ATTEMPTED','healthy_window_seconds':300})
        print(json.dumps({'status':'ACCEPTED','retained':str(backup)}),flush=True)
        return {'accepted':True}
    except BaseException:
        # Same-schema/source-only rollback retains O's schema0036 recovery chain.
        # Stop a running candidate worker only at the same bounded protection gate.
        save(backup/'failure.json',{'changed':changed,'recovery':'compatible_O_rollback_attempt'})
        current=h.inspect(h.WORKER)
        if current['State']['Running'] and current['Image']!=before['worker']['Image']:
            h.stop_idle(bundle,current['Id'],spec['revision'],backup,'rollback-prestop')
        current=h.inspect(extra['name']('governor'))
        if current['State']['Running'] and current['Image']!=before['governor']['Image']:stop_governor(h,current)
        for path in [*spec['host_payload'],*('.'+r+'-revision' for r in ROLES)]:
            retained=backup/'original'/path
            if retained.exists():h.atomic(ROOT/path,retained.read_bytes())
            elif path in spec['host_payload']:(ROOT/path).unlink(missing_ok=True)
        for role in ROLES:
            current=h.inspect(extra['name'](role))
            if current['Image']!=before[role]['Image'] or not current['State']['Running']:
                h.run(['docker','tag',before[role]['Image'],frozen['roles'][role]['tag']])
                h.run([*h.COMPOSE,'up','-d','--no-deps','--no-build','--force-recreate',role],timeout=90)
            assert h.inspect(extra['name'](role))['Image']==before[role]['Image']
        h.run(['systemctl','start','swing-healthcheck.timer']);paused=False
        op['healthy_window'](h,backup,filename='rollback-health.json')
        post,guard=h.checked_broker(bundle,backup,'rollback')
        assert h.protection_identity(post)==h.protection_identity(proof) and guard['status']=='PASS'
        save(backup/'rollback.json',{'status':'O_RESTORED','retained':str(backup)})
        # Do not label an uninstalled fix accepted; guard preserves unresolved run.
        raise
    finally:
        if paused:h.run(['systemctl','start','swing-healthcheck.timer'])
