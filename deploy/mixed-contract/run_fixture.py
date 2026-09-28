import json,subprocess,time
from pathlib import Path
b=Path(__file__).resolve().parent
spec=json.loads((b/'release.json').read_text());name='swing-mixed-contract-fixture'
def run(a,**kw):return subprocess.run(a,check=True,text=True,capture_output=True,timeout=90,**kw).stdout
assert not run(['docker','ps','-aq','--filter','name=^/'+name+'$']).strip()
try:
 run(['docker','run','-d','--name',name,'--memory','512m','-e','POSTGRES_USER=swing','-e','POSTGRES_DB=swing','-e','POSTGRES_HOST_AUTH_METHOD=trust',spec['postgres_image']])
 for i in range(30):
  if subprocess.run(['docker','exec',name,'pg_isready','-U','swing'],capture_output=True).returncode==0:break
  time.sleep(1)
 dump=list(Path('/opt/swing-trading-assistant/backups/switch-lifecycle-95147c9097fd-20260927T235711Z/database').glob('*.dump'));assert len(dump)==1
 with dump[0].open('rb') as f:
  subprocess.run(['docker','exec','-i',name,'pg_restore','-U','swing','-d','swing','--no-owner','--no-acl'],stdin=f,check=True,capture_output=True,timeout=180)
 result=run(['docker','run','--rm','--network','container:'+name,'--read-only','--tmpfs','/tmp','--memory','512m','-e','DATABASE_URL=postgresql+psycopg://swing@127.0.0.1:5432/swing','-v',str(b/'fixture_test.py')+':/fixture.py:ro',spec['roles']['governor']['image'],'python','-B','/fixture.py'])
 (b/'fixture-result.json').write_text(result);print(result)
finally:
 subprocess.run(['docker','rm','-fv',name],check=True,capture_output=True)
