"""Forward completion under the same installed C recovery mutex.

Only a freshly frozen recovery_of bundle may invoke this callback. The original
approved O bundle remains in original/ and supplies immutable candidates/config.
Recovery baseline records actual stopped/missing roles; never restart old readers.
"""
import hashlib,json,runpy,subprocess,tempfile,os,uuid
from pathlib import Path
from types import SimpleNamespace


def sidecar(h, spec, code, *arguments):
    # Resolve only frozen host Compose; no inherited credentials leave the target.
    resolved=json.loads(h.run([*h.COMPOSE,'config','--format','json']))
    service=resolved['services']['worker']
    networks=service['networks']
    assert len(networks)==1
    network=resolved['networks'][next(iter(networks))]['name']
    container='swing-o-recovery-read-'+uuid.uuid4().hex
    descriptor,path=tempfile.mkstemp(prefix='swing-o-recovery-env-',dir='/run')
    try:
        with os.fdopen(descriptor,'w') as stream:
            for key,value in service['environment'].items():
                value=str(value)
                assert '\n' not in value and '\r' not in value
                stream.write(key+'='+value+'\n')
        return h.run(['docker','run','--rm','--name',container,'-i','--network',network,'--read-only',
                      '--tmpfs','/tmp','--memory','384m','--cpus','0.5','--env-file',path,
                      '--entrypoint','python',spec['roles']['worker']['image'],
                      '-B','-',*arguments],stdin=code,timeout=60)
    finally:
        os.unlink(path)
        cleanup=subprocess.run(['docker','rm','-f',container],capture_output=True,timeout=20)
        assert cleanup.returncode==0 or b'No such container' in cleanup.stderr


def ensure_forward(h, op, original, spec, frozen, observed, backup):
    # Existing worker must finish a native safe cycle before recreation. A stopped
    # worker has no live PID; a missing role is bound as missing by the C collector.
    worker=observed['containers'].get(h.WORKER,{'missing':True})
    if not worker.get('missing'):
        current=h.inspect(h.WORKER)
        if current['State']['Running']:
            h.stop_idle(original,current['Id'],h.env(current)['EXECUTION_DIAGNOSTICS_REVISION'],backup,'recovery-prestop')
        else:assert current['State']['Pid']==0
    proof=json.loads(sidecar(h,spec,(original/'recovery_broker_check.py').read_text()))
    assert proof['regular_session_closed']
    guard=json.loads(sidecar(h,spec,(original/'recovery_exposure_check.py').read_text(),json.dumps(proof)))
    assert guard['status']=='PASS'
    for role in ('advisor','notifier'):
        record=observed['containers'].get('swing-trading-assistant-'+role+'-1',{'missing':True})
        if not record.get('missing'):
            item=h.inspect('swing-trading-assistant-'+role+'-1')
            if item['State']['Running']:op['stop_role_idle'](h,item,role)
            else:assert item['State']['Pid']==0
    if op['schema'](h)==op['BASE_SCHEMA']:
        h.run(['docker','exec','-i','swing-trading-assistant-postgres-1','psql','-X',
               '-v','ON_ERROR_STOP=1','-U','swing','-d','swing'],stdin=(original/'migration.sql').read_text(),timeout=60)
    assert op['schema'](h)==op['SCHEMA']
    for name,relative in spec['host_payload'].items():h.atomic(h.ROOT/name,(original/relative).read_bytes())
    for role in op['ORDER']:
        definition=spec['roles'][role]
        h.run(['docker','tag',definition['image'],frozen['roles'][role]['tag']])
        h.run([*(op['ui_compose']() if role=='ui' else h.COMPOSE),'up','-d',
               '--no-deps','--no-build','--force-recreate','ui-web' if role=='ui' else role],timeout=90)
        name='swing-notes-ssh-ui-web-1' if role=='ui' else 'swing-trading-assistant-'+role+'-1'
        current=h.inspect(name)
        assert current['State']['Running'] and current['Image']==definition['image']
        envhash=hashlib.sha256(json.dumps(sorted(h.env(current).items())).encode()).hexdigest()
        assert envhash==spec['expected_candidate_env'][role]
        assert hashlib.sha256(json.dumps(h.runtime_config(current),sort_keys=True).encode()).hexdigest()==spec['expected_runtime'][role]
        marker=Path('/opt/swing-notes-ssh/.ui-reader-revision') if role=='ui' else h.ROOT/('.'+role+'-revision')
        h.atomic(marker,(spec['revision']+'\n').encode())
    return proof


def run(bundle):
    original=bundle/'original'
    recovery=json.loads((bundle/'recovery.json').read_text())
    manifest=json.loads((original/'manifest.json').read_text())
    assert hashlib.sha256((original/'manifest.json').read_bytes()).hexdigest()==recovery['original_manifest_sha256']
    for name,digest in manifest['files'].items():
        assert hashlib.sha256((original/name).read_bytes()).hexdigest()==digest
    for path in (original/'recovery-tools').iterdir():
        if path.is_file():
            installed=Path('/opt/swing-release-tools/current')/path.name
            assert hashlib.sha256(installed.read_bytes()).hexdigest()==hashlib.sha256(path.read_bytes()).hexdigest()
    spec=json.loads((original/'release.json').read_text())
    frozen=json.loads((original/'extra-baseline.json').read_text())
    baseline=json.loads((bundle/'baseline.json').read_text())
    h=SimpleNamespace(**runpy.run_path(str(original/'safety_helpers.py')))
    op=runpy.run_path(str(original/'operation.py'))
    assert op['schema'](h) in (op['BASE_SCHEMA'],op['SCHEMA']),'Unknown schema; no downgrade'
    # Require exact unchanged secrets/Compose/DB identity; allow only reviewed O payload/markers.
    old=json.loads((original/'baseline.json').read_text())
    for key in ('host','resolved_compose','resolved_ui_compose','systemd_files'):
        assert baseline[key]==old[key]
    assert baseline['containers']['swing-trading-assistant-postgres-1']['id']==old['containers']['swing-trading-assistant-postgres-1']['id']
    for name,digest in old['ui_files'].items():
        if name!='.ui-reader-revision':assert baseline['ui_files'][name]==digest
    allowed=set(spec['host_payload'])|{'.'+r+'-revision' for r in op['ORDER']}
    for name,digest in old['host_files'].items():
        if name not in allowed:assert baseline['host_files'][name]==digest
    for role,definition in spec['roles'].items():
        name='swing-notes-ssh-ui-web-1' if role=='ui' else 'swing-trading-assistant-'+role+'-1'
        item=baseline['containers'][name]
        if not item.get('missing'):assert item['image'] in (definition['image'],definition['base_image'])
        assert h.run(['docker','image','inspect','--format','{{.Id}}',definition['image']])==definition['image']
    backup=h.ROOT/'backups'/('contract-o-forward-'+recovery['run_id'])
    backup.mkdir(mode=0o700)
    if op['schema'](h)==op['BASE_SCHEMA']:
        import shutil
        shutil.copytree(original,backup/'bundle')
        op['validate_backup'](h,backup,spec)
    paused=False
    try:
        paused=True;h.stop_monitor()
        proof=ensure_forward(h,op,original,spec,frozen,baseline,backup)
        h.wait_worker(h.inspect(h.WORKER)['Id'],spec['revision'])
        h.run(['systemctl','start','swing-healthcheck.timer']);paused=False
        op['healthy_window'](h,backup)
        post=h.broker(original)
        assert h.protection_identity(proof)==h.protection_identity(post)
        guard=json.loads(sidecar(h,spec,(original/'exposure_check.py').read_text(),json.dumps(post)))
        assert guard['status']=='PASS'
        reconciliation=json.loads(h.run(['docker','exec','-i',h.WORKER,'python','-B','-',h.inspect(h.WORKER)['State']['StartedAt']],stdin=(original/'reconciliation_check.py').read_text()))
        op['save'](backup/'receipt.json',{'status':'FORWARD_RECOVERED','schema':op['SCHEMA'],'revision':spec['revision'],'readers':op['accept_readers'](h,original),'reconciliation':reconciliation})
        assert h.run(['systemctl','is-active','swing-backup.timer'])=='active'
        return {'accepted':True}
    finally:
        if paused:h.run(['systemctl','start','swing-healthcheck.timer'])
