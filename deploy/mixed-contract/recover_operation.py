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


