"""Start the isolated verifier before collecting short-lived broker evidence.

The child has only the restored DB network and no broker/provider credentials.
Freshness, protection and reconciliation assertions remain in the original proof.
"""
import json
import os
import select
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone

BOOTSTRAP = '''import ast,sys
code=sys.argv[1]
parsed=ast.parse(code)
imports=ast.Module(body=[n for n in parsed.body if isinstance(n,(ast.Import,ast.ImportFrom))],type_ignores=[])
exec(compile(imports,'proof-imports','exec'))
print('PROOF_READY',flush=True)
line=sys.stdin.readline(1048577)
assert line.endswith('\\n') and len(line)<=1048576
sys.argv=['recovery_exposure_check.py',line]
exec(compile(code,'recovery_exposure_check.py','exec'),{'__name__':'__main__'})
'''


def paired_proof(h, spec, scratch, bundle, anchor, backup, collect_broker):
    code=(bundle/'recovery_exposure_check.py').read_text()
    name='swing-o-paired-proof-'+uuid.uuid4().hex
    command=['docker','run','--rm','--name',name,'-i','--network','container:'+scratch,
             '--read-only','--tmpfs','/tmp','--memory','256m','--memory-swap','256m',
             '-e','DATABASE_URL=postgresql+psycopg://swing@127.0.0.1:5432/swing',
             spec['roles']['worker']['image'],'python','-B','-u','-c',BOOTSTRAP,code]
    started=time.monotonic(); process=None
    record={'stage':'paired-restore-proof','started_at':datetime.now(timezone.utc).isoformat(),
            'proof_sha256':h.digest(bundle/'recovery_exposure_check.py'),'status':'unresolved'}
    with tempfile.TemporaryFile() as errors:
        try:
            process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                     stderr=errors,cwd=h.ROOT)
            ready,_,_=select.select([process.stdout],[],[],30)
            if not ready or process.stdout.readline()!=b'PROOF_READY\n':
                raise RuntimeError('Isolated proof did not become ready')
            record['ready_seconds']=time.monotonic()-started
            # Docker creation and application imports complete before the GET evidence.
            broker=collect_broker(h,spec,(bundle/'recovery_broker_check.py').read_text(),anchor)
            record['broker_sha256']=__import__('hashlib').sha256(broker.encode()).hexdigest()
            record['broker_observed_at']=json.loads(broker)['observed_at']
            record['sent_at']=datetime.now(timezone.utc).isoformat()
            out,_=process.communicate((broker+'\n').encode(),timeout=30)
            record['exit_status']=process.returncode
            record['stdout']=h.safe_stream(out)
            if process.returncode!=0:
                raise RuntimeError('Paired restored exposure rejected')
            value=json.loads(out)
            assert value['status']=='PASS'
            record['status']='PASS';record['proof']=value
            return value
        except subprocess.TimeoutExpired:
            record['status']='TIMEOUT'
            raise RuntimeError('Paired proof timeout; sanitized diagnostic retained') from None
        except BaseException:
            record['status']='FAILED'
            raise
        finally:
            record['cleanup_ok']=False
            try:
                cleanup=subprocess.run(['docker','rm','-f',name],capture_output=True,timeout=20)
                record['cleanup_ok']=cleanup.returncode==0 or b'No such container' in cleanup.stderr
            finally:
                if process is not None:
                    if process.poll() is None:
                        process.kill();process.wait(timeout=5)
                    process.stdin.close();process.stdout.close()
                errors.seek(0);record['stderr']=h.safe_stream(errors.read())
                record['elapsed_seconds']=time.monotonic()-started
                path=backup/'paired-proof-diagnostic.json'
                path.write_text(json.dumps(record,sort_keys=True,indent=2));os.chmod(path,0o600)
            assert record['cleanup_ok'],'Paired proof container cleanup failed'
