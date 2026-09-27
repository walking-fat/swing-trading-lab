"""Build inert task-owned overlays; never recreate services, change tags or invoke apps."""
import hashlib
import json
import runpy
import subprocess
from pathlib import Path


def run(args, **kwargs):
    value=subprocess.run(args,capture_output=True,timeout=300,**kwargs)
    if value.returncode:
        raise RuntimeError('Image preparation failed: '+args[0])
    return value.stdout.decode().strip()


def prepare(bundle):
    spec=json.loads((bundle/'release.json').read_text())
    extras=json.loads((bundle/'extra-baseline.json').read_text())
    baseline=json.loads((bundle/'baseline.json').read_text())
    helper=runpy.run_path(str(bundle/'safety_helpers.py'))
    verify=runpy.run_path(str(bundle/'check_component_inventory.py'))['verify_overlay']
    results={}
    for role, definition in spec['roles'].items():
        base=definition['base_image']
        assert run(['docker','image','inspect','--format','{{.Id}}',base])==base
        # A unique owned tag is only a Dockerfile base reference; verify exact ID.
        tag='swing-contract-o-base-'+role+':'+spec['revision'][:12]
        run(['docker','tag',base,tag])
        assert run(['docker','image','inspect','--format','{{.Id}}',tag])==base
        context=bundle/'images'/role
        candidate_tag='swing-contract-o-'+role+':'+spec['revision'][:12]
        run(['docker','build','--network','none','--pull=false','-t',candidate_tag,str(context)])
        candidate=run(['docker','image','inspect','--format','{{.Id}}',candidate_tag])
        before=(dict(extras['ui_inventory']) if role=='ui' else
                baseline['containers']['swing-trading-assistant-'+role+'-1']['installed'])
        before.pop('static',None)
        after=helper['inventory'](candidate)
        verify(before,after,definition['changes'])
        old=json.loads(run(['docker','image','inspect',base]))[0]['Config']
        new=json.loads(run(['docker','image','inspect',candidate]))[0]['Config']
        old_env=old.pop('Env');new_env=new.pop('Env')
        assert old==new
        expected=dict(x.split('=',1) for x in old_env)
        if role=='worker':expected['EXECUTION_DIAGNOSTICS_REVISION']=spec['revision']
        assert dict(x.split('=',1) for x in new_env)==expected
        # Import the true entrypoint without running a daemon/provider cycle.
        module={'ui':'ui_api.app','api':'api','planner':'worker'}.get(role,role)
        run(['docker','run','--rm','--network','none','--read-only','--tmpfs','/tmp',
             candidate,'python','-B','-c','import swing_trading_assistant.'+module])
        container=helper['inspect']('swing-notes-ssh-ui-web-1' if role=='ui' else 'swing-trading-assistant-'+role+'-1')
        runtime_env=helper['env'](container)
        if role=='worker':runtime_env['EXECUTION_DIAGNOSTICS_REVISION']=spec['revision']
        results[role]={'image':candidate,'inventory':after,'base':base,
          'environment_sha256':hashlib.sha256(json.dumps(sorted(runtime_env.items())).encode()).hexdigest(),
          'runtime_sha256':hashlib.sha256(json.dumps(helper['runtime_config'](container),sort_keys=True).encode()).hexdigest()}
        print(json.dumps({'role':role,'image':candidate,'inventory':'PASS'}),flush=True)
    (bundle.parent/'candidate-images.json').write_text(json.dumps(results,sort_keys=True,indent=2))

if __name__=='__main__':
    prepare(Path(__file__).resolve().parent)
