"""Preload a DB-only verifier before entering the unchanged bounded idle window."""
from contextlib import contextmanager
from datetime import datetime,timezone
import json,os,runpy,select,subprocess,tempfile,time,uuid

@contextmanager
def prepared(h,stage,backup,label):
    worker=h.inspect(h.WORKER);environment=h.env(worker)
    assert environment.get('LIVE_EXECUTION_ENABLED','false').lower()=='false'
    code=(stage/'exposure_check.py').read_text()
    bootstrap=runpy.run_path(str(stage/'paired_restore_proof.py'))['BOOTSTRAP']
    name='swing-o-live-proof-'+uuid.uuid4().hex
    fd,path=tempfile.mkstemp(prefix='swing-o-proof-db-',dir='/run')
    process=None;record={'stage':label,'proof_sha256':h.digest(stage/'exposure_check.py'),
                         'started_at':datetime.now(timezone.utc).isoformat(),'status':'unresolved'}
    with tempfile.TemporaryFile() as errors:
        try:
            with os.fdopen(fd,'w') as f:
                database=environment['DATABASE_URL'];assert '\n' not in database and '\r' not in database
                f.write('DATABASE_URL='+database+'\n')
            command=['docker','run','--rm','--name',name,'-i','--network',worker['HostConfig']['NetworkMode'],
                     '--read-only','--tmpfs','/tmp','--memory','256m','--memory-swap','256m','--cpus','1',
                     '--env-file',path,worker['Image'],'python','-B','-u','-c',bootstrap,code]
            t=time.monotonic()
            process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=errors,cwd=h.ROOT)
            ready,_,_=select.select([process.stdout],[],[],30)
            if not ready or process.stdout.readline()!=b'PROOF_READY\n':raise RuntimeError('Exposure verifier startup failed')
            record['ready_seconds']=time.monotonic()-t
            called=False
            def verify(proof):
                nonlocal called
                assert not called;called=True
                t=time.monotonic();record['sent_at']=datetime.now(timezone.utc).isoformat()
                record['broker_observed_at']=proof['observed_at']
                try:out,_=process.communicate((json.dumps(proof)+'\n').encode(),timeout=8)
                except subprocess.TimeoutExpired:
                    record['status']='TIMEOUT'
                    raise RuntimeError('Exposure verification exceeded unchanged8s') from None
                record['verification_seconds']=time.monotonic()-t
                record['exit_status']=process.returncode;record['stdout']=h.safe_stream(out)
                assert record['verification_seconds']<8 and process.returncode==0,'Exposure verification failed'
                result=json.loads(out);assert result['status']=='PASS'
                record['status']='PASS'
                return result
            yield verify
        except BaseException:
            if record['status']!='TIMEOUT':record['status']='FAILED'
            raise
        finally:
            os.unlink(path);record['cleanup_ok']=False
            try:
                cleanup=subprocess.run(['docker','rm','-f',name],capture_output=True,timeout=20)
                record['cleanup_ok']=cleanup.returncode==0 or b'No such container' in cleanup.stderr
            finally:
                if process is not None:
                    if process.poll() is None:process.kill();process.wait(timeout=5)
                    process.stdin.close();process.stdout.close()
                errors.seek(0);record['stderr']=h.safe_stream(errors.read())
                dest=backup/(label+'-prepared-proof.json');dest.write_text(json.dumps(record,sort_keys=True,indent=2));os.chmod(dest,0o600)
            assert record['cleanup_ok'],'Exposure verifier cleanup failed'
