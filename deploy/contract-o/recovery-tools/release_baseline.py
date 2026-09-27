"""Read-only frozen single-Lightsail component/schema/config inventory.

Only hashes of configuration are returned. Never invokes health alert delivery,
Docker run/build, migration, broker APIs or business entrypoints.
"""
from __future__ import annotations
import hashlib
import io
import tarfile
from email.parser import BytesParser
import json
from pathlib import Path
import subprocess

ROOT = Path('/opt/swing-trading-assistant')
UI = Path('/opt/swing-notes-ssh')
PROJECTS = {'swing-trading-assistant', 'swing-notes-ssh'}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return sha(json.dumps(value, sort_keys=True, separators=(',', ':')).encode())


def command(args, cwd=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, timeout=60)
    if result.returncode:
        raise RuntimeError('Baseline command failed: ' + args[0])
    return result.stdout


def files(root, paths):
    found = {}
    for relative in paths:
        base = root / relative
        if not base.exists():
            raise RuntimeError('Missing baseline path: ' + str(base))
        for path in ([base] if base.is_file() else sorted(base.rglob('*'))):
            if any(p in {'__pycache__', '.pytest_cache', '.ruff_cache', '.mypy_cache', 'node_modules'} for p in path.parts):
                continue
            if path.is_symlink():
                raise RuntimeError('Symlink baseline path')
            if path.is_file():
                found[str(path.relative_to(root))] = sha(path.read_bytes())
    return found


PYTHON_INVENTORY = '''
import hashlib,json,pathlib,importlib.metadata as m,swing_trading_assistant as p
def values(base):
 return {str(f.relative_to(base)):hashlib.sha256(f.read_bytes()).hexdigest() for f in base.rglob('*.py')}
print(json.dumps({'modules':values(pathlib.Path(p.__file__).parent),
 'source':values(pathlib.Path('/app/backend/src/swing_trading_assistant')),
 'scripts':values(pathlib.Path('/app/backend/scripts')),
 'migrations':values(pathlib.Path('/app/backend/migrations')),
 'dependencies':sorted((d.metadata['Name'],d.version) for d in m.distributions())}))
'''


def stopped_inventory(container):
    """Read actual stopped filesystem without starting its application or a sidecar."""
    result={'modules':{},'source':{},'scripts':{},'migrations':{},'dependencies':[]}
    roots={'modules':'/usr/local/lib/python3.12/site-packages',
           'source':'/app/backend/src/swing_trading_assistant',
           'scripts':'/app/backend/scripts','migrations':'/app/backend/migrations'}
    for section,path in roots.items():
        raw=command(['docker','cp',container+':'+path+'/.','-'])
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            for member in archive:
                name=member.name.removeprefix('./')
                if not member.isfile():continue
                if section=='modules':
                    if name.endswith('.dist-info/METADATA') and name.count('/')==1:
                        value=BytesParser().parsebytes(archive.extractfile(member).read())
                        result['dependencies'].append([value['Name'],value['Version']])
                    if not name.startswith('swing_trading_assistant/'):continue
                    name=name.removeprefix('swing_trading_assistant/')
                if name.endswith('.py'):
                    result[section][name]=sha(archive.extractfile(member).read())
    result['dependencies'].sort()
    if not result['modules'] or not result['dependencies']:raise RuntimeError('Incomplete stopped inventory')
    return result


def collect(*, recovery=False):
    host_paths = ['backend/src', 'backend/scripts', 'backend/migrations', 'backend/config',
                  'frontend/src', 'frontend/package.json', 'frontend/package-lock.json', 'deploy',
                  'backend/pyproject.toml', 'compose.yaml', 'compose.cloud-paper.yaml',
                  '.env', '.env.notification']
    host_paths += [p.name for p in ROOT.glob('.*revision')]
    containers = {}
    ids = command(['docker', 'ps', '-aq']).decode().split()
    if not ids:
        raise RuntimeError('No containers')
    for item in json.loads(command(['docker', 'inspect', *ids])):
        project = (item['Config'].get('Labels') or {}).get('com.docker.compose.project')
        if project not in PROJECTS:
            continue
        name = item['Name'].lstrip('/')
        role = item['Config']['Labels'].get('com.docker.compose.service')
        if not item['State']['Running'] and role != 'migrate' and (not recovery or role=='postgres'):
            raise RuntimeError('Deployment-unit container stopped: ' + name)
        if role == 'migrate' and (item['State']['Running'] or item['State']['ExitCode'] != 0):
            raise RuntimeError('Migration container is active or failed')
        record = {'id': item['Id'], 'image': item['Image'],
                  'config': canonical(item['Config']), 'host_config': canonical(item['HostConfig']),
                  'mounts': canonical(item['Mounts']), 'started_at': item['State']['StartedAt']}
        if recovery:
            record['observed_state']={key:item['State'][key] for key in
                ('Running','Pid','ExitCode','OOMKilled','FinishedAt')}
        role = item['Config']['Labels'].get('com.docker.compose.service')
        if project == 'swing-trading-assistant' and role not in {'postgres', 'migrate'}:
            record['installed'] = (json.loads(command(['docker', 'exec', item['Id'], 'python', '-B', '-c', PYTHON_INVENTORY]))
                if item['State']['Running'] else stopped_inventory(item['Id']))
        containers[name] = record
    required = {'swing-trading-assistant-' + role + '-1' for role in
                ('planner', 'worker', 'advisor', 'governor', 'notifier', 'api', 'postgres')}
    required.add('swing-notes-ssh-ui-web-1')
    if recovery:
        for name in required-set(containers):
            if name=='swing-trading-assistant-postgres-1':raise RuntimeError('Database unavailable')
            containers[name]={'missing':True}
    if not required <= set(containers) or set(containers) - required - {'swing-trading-assistant-migrate-1'}:
        raise RuntimeError('Unexpected deployment-unit container set')
    schema = command(['docker', 'exec', 'swing-trading-assistant-postgres-1',
                      'psql', '-X', '-U', 'swing', '-d', 'swing', '-At', '-c',
                      'SELECT version_num FROM alembic_version']).decode().strip()
    if not schema:
        raise RuntimeError('Missing schema')
    compose = command(['docker', 'compose', '-p', 'swing-trading-assistant',
                       '-f', 'compose.yaml', '-f', 'compose.cloud-paper.yaml', 'config', '--format', 'json'], ROOT)
    ui_compose = command(['docker', 'compose', '-p', 'swing-notes-ssh', '--env-file', str(UI/'compose.env'),
                          '-f', str(UI/'compose.ui-ssh.yaml'), 'config', '--format', 'json'])
    timers={}
    for name in ('swing-healthcheck.timer','swing-backup.timer'):
        if recovery:
            value=subprocess.run(['systemctl','is-active',name],capture_output=True,timeout=15)
            timers[name]=value.stdout.decode().strip()
            if timers[name] not in ('active','inactive','failed'):raise RuntimeError('Unknown timer state')
        else:timers[name]=command(['systemctl','is-active',name]).decode().strip()
    return {'version': 1, 'unit': 'swing-paper-and-private-ui',
            'host': sha(Path('/etc/machine-id').read_bytes()), 'schema': schema,
            'host_files': files(ROOT, host_paths),
            'ui_files': files(UI, ['compose.env', 'compose.ui-ssh.yaml', 'database.env', '.ui-reader-revision']),
            'systemd_files': files(Path('/etc/systemd/system'),
                                  ['swing-healthcheck.service', 'swing-healthcheck.timer',
                                   'swing-backup.service', 'swing-backup.timer']),
            'containers': containers, 'resolved_compose': canonical(json.loads(compose)),
            'resolved_ui_compose': canonical(json.loads(ui_compose)), 'timers': timers}


if __name__ == '__main__':
    print(json.dumps(collect(), sort_keys=True, indent=2))
