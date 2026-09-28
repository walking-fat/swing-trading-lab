"""Worker-only schema-preserving Paper recovery under the installed O guard.

No direct CLI entrypoint. The guard owns exclusion through this callback's
acceptance or explicit forward-repair failure; its unresolved record is retained
if either acceptance fails. Existing activation is retained; no strategy mutation or broker orders are submitted.
"""
import hashlib,json,runpy,shutil,subprocess,time
from datetime import datetime,timezone
from pathlib import Path
from types import SimpleNamespace

ROOT=Path('/opt/swing-trading-assistant')
ROLES=('worker',)


def save(path,value):
    path.write_text(json.dumps(value,sort_keys=True,indent=2))


def contracts(h,bundle):
    return json.loads(h.run(['docker','exec','-i',h.WORKER,'python','-B','-'],
                           stdin=(bundle/'contracts_probe.py').read_text(),timeout=30))


def activated_contracts(h,bundle):
    value=contracts(h,bundle)
    assert value['version']=='research-conditional-hold-v1'
    assert value['exit_policy']=='conditional-hold-v1' and value['activation']=='EXPERIMENTAL'
    return value


def retained_backup(h,backup):
    # Schema and persisted formats are unchanged; reuse the prior successful
    # isolated restore/reader proof instead of repeating it for a context check.
    retained=ROOT/'backups/mixed-contract-e95d0924e044-20260928T005916Z'
    receipt=json.loads((retained/'backup-receipt.json').read_text())
    assert receipt['isolated_restore']=='PASS' and receipt['migration_rehearsal']=='PASS'
    assert h.digest(retained/'database'/receipt['backup'])==receipt['sha256']
    fresh=runpy.run_path(str(ROOT/'backend/scripts/cloud_backup.py'))['create_backup'](
        directory=backup/'database')
    assert fresh['status']=='complete' and fresh['expired_removed']==0
    fresh['sha256']=h.digest(backup/'database'/fresh['backup'])
    value={'fresh_snapshot':fresh,'validated_restore':receipt,'retained_restore':str(retained)}
    save(backup/'backup-receipt.json',value)
    return value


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
    health=op['health'](h)
    assert set(health['failed']) <= {'worker_execution_health'},health
    before_contracts=activated_contracts(h,bundle)
    backup=ROOT/'backups'/('mixed-contract-'+spec['revision'][:12]+'-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    backup.mkdir(mode=0o700);shutil.copytree(bundle,backup/'bundle')
    save(backup/'before.json',{'images':{r:before[r]['Image'] for r in ROLES},'schema':'0036_owner_opportunities'})
    for path in [*spec['host_payload'],*('.'+r+'-revision' for r in ROLES)]:
        old=ROOT/path
        if old.exists():
            dest=backup/'original'/path;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(old,dest)
    backup_receipt=retained_backup(h,backup)
    save(backup/'pre-repair-contracts.json',before_contracts)
    proof,guard=h.checked_broker(bundle,backup,'pre-release')
    assert proof['regular_session_closed'] and guard['status']=='PASS'
    changed=[];paused=False
    try:
        paused=True;h.stop_monitor()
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
        activation=activated_contracts(h,bundle)
        old={p['decision_hash']:p for p in before_contracts['plans']}
        new={p['decision_hash']:p for p in activation['plans']}
        assert all(new[k]==v for k,v in old.items())
        assert all(activation[k]==before_contracts[k] for k in ('commitment_hash','active_plan_count','planned_risk','maximum_notional'))
        save(backup/'post-repair-contracts.json',activation)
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
        save(backup/'receipt.json',{'status':'ACCEPTED','application_revision':spec['revision'],'roles':{r:spec['roles'][r]['image'] for r in ROLES},'schema':'0036_owner_opportunities','backup':backup_receipt,'retained':str(backup),'closed_session_only':True,'conditional_activation':activation,'healthy_window_seconds':300})
        print(json.dumps({'status':'ACCEPTED','retained':str(backup)}),flush=True)
        return {'accepted':True}
    except BaseException:
        # Activation is durable. Keep the verified mixed-contract writer fencing
        # and protected worker in place; removing them cannot repair context.
        # The installed guard records unresolved and retains all recovery assets.
        save(backup/'failure.json',{'changed':changed,'recovery':'FORWARD_REPAIR_REQUIRED',
             'strategy_and_contracts_unchanged':True})
        raise
    finally:
        if paused:h.run(['systemctl','start','swing-healthcheck.timer'])
