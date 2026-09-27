"""Read-only inputs excluded by the installed C collector; no secret values."""
import hashlib
import json
import subprocess
from pathlib import Path

ROLES = ('worker', 'planner', 'advisor', 'governor', 'notifier', 'api', 'ui')
ROOT = Path('/opt/swing-trading-assistant')

def command(args):
    return subprocess.check_output(args, timeout=60)

def digest(data):
    return hashlib.sha256(data).hexdigest()

def name(role):
    return 'swing-notes-ssh-ui-web-1' if role == 'ui' else 'swing-trading-assistant-'+role+'-1'

def collect():
    result = {'host_inputs': {}, 'roles': {},
              'guard_path':str(Path('/opt/swing-release-tools/current').resolve()),
              'guard_files':{p.name:digest(p.read_bytes()) for p in Path('/opt/swing-release-tools/current').iterdir() if p.is_file()},
              'mutex_inode':Path('/var/lib/swing-release-guard/mutex').stat().st_ino}
    for relative in ['backend/alembic.ini','backend/Dockerfile','.dockerignore']:
        result['host_inputs'][relative] = digest((ROOT/relative).read_bytes())
    for role in ROLES:
        item=json.loads(command(['docker','inspect',name(role)]))[0]
        environment=dict(v.split('=',1) for v in item['Config']['Env'])
        assert environment.get('LIVE_EXECUTION_ENABLED','false').lower()=='false'
        result['roles'][role] = {
            'tag': item['Config']['Image'], 'image': item['Image'],
            'cmd': item['Config']['Cmd'],
            'environment_sha256':digest(json.dumps(sorted(environment.items())).encode()),
            'diagnostic_revision':environment.get('EXECUTION_DIAGNOSTICS_REVISION'),
            'live':environment.get('LIVE_EXECUTION_ENABLED','false'),
        }
    inventory_code = '''import hashlib,json,pathlib,importlib.metadata as m,swing_trading_assistant as p
def values(base):
 return {str(f.relative_to(base)):hashlib.sha256(f.read_bytes()).hexdigest() for f in base.rglob('*.py')}
print(json.dumps({'modules':values(pathlib.Path(p.__file__).parent),'source':values(pathlib.Path('/app/backend/src/swing_trading_assistant')),'scripts':values(pathlib.Path('/app/backend/scripts')),'migrations':values(pathlib.Path('/app/backend/migrations')),'dependencies':sorted((d.metadata['Name'],d.version) for d in m.distributions()),'static':{str(f.relative_to('/app/frontend/dist')):hashlib.sha256(f.read_bytes()).hexdigest() for f in pathlib.Path('/app/frontend/dist').rglob('*') if f.is_file()}}))'''
    result['ui_inventory']=json.loads(command(['docker','exec',name('ui'),'python','-B','-c',inventory_code]))
    result['markers'] = {p.name:p.read_text().strip() for p in ROOT.glob('.*revision')}
    return result

if __name__=='__main__':
    print(json.dumps(collect(),sort_keys=True,indent=2))
