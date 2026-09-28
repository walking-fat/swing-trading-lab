"""Bounded pre-review backup rehearsal and GET/DB-only candidate evidence."""
import json,runpy,shutil
from pathlib import Path
from types import SimpleNamespace
b=Path(__file__).resolve().parent
h=SimpleNamespace(**runpy.run_path(str(b/'safety_helpers.py')))
op=runpy.run_path(str(b/'release_helpers.py'))
s=json.loads((b/'release.json').read_text())
out=Path('/opt/swing-trading-assistant/backups/mixed-contract-preflight-'+s['revision'][:12]+'-r2')
out.mkdir(mode=0o700);shutil.copytree(b,out/'bundle')
op['require_health'](op['health'](h))
backup=op['validate_backup'](h,out,s)
proof,guard=h.checked_broker(b,out,'preflight')
assert proof['regular_session_closed'] and guard['status']=='PASS'
(out/'preflight.json').write_text(json.dumps({'status':'PASS','backup':backup,'guard':guard},sort_keys=True,indent=2))
print(json.dumps({'status':'PASS','retained':str(out)}))
