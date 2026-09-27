"""Exercise exact bounded idle gates, intercepting the first stop before execution."""
import json,runpy
from pathlib import Path
from types import SimpleNamespace
b=Path(__file__).resolve().parent
h=SimpleNamespace(**runpy.run_path(str(b/'safety_helpers.py')))
op=runpy.run_path(str(b/'operation.py'))
s=json.loads((b/'release.json').read_text())
out=Path('/opt/swing-trading-assistant/backups/switch-lifecycle-idle-'+s['revision'][:12]);out.mkdir(mode=0o700)
class Intercepted(Exception):pass
original=h.run
stops=[]
def intercept(args,**kwargs):
 if args[:2]==['docker','stop']:
  stops.append(args[:6]);raise Intercepted()
 return original(args,**kwargs)
h.run=intercept
h.stop_idle.__globals__['run']=intercept
for role in ('governor','worker'):
 before=h.inspect('swing-trading-assistant-'+role+'-1')
 try:
  if role=='governor':op['stop_governor'](h,before)
  else:h.stop_idle(b,before['Id'],h.env(before)['EXECUTION_DIAGNOSTICS_REVISION'],out,'idle')
 except Intercepted:pass
 else:raise AssertionError('Stop was not reached')
 after=h.inspect('swing-trading-assistant-'+role+'-1')
 assert after['Id']==before['Id'] and after['State']['Running']
assert len(stops)==2
(out/'receipt.json').write_text(json.dumps({'status':'PASS','intercepted_stops':len(stops),'services_unchanged':True}))
print(json.dumps({'status':'PASS','retained':str(out)}))
