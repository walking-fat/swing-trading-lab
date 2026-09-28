"""Inert exact-base overlay build and sanitized inventory verification."""
import hashlib,json,runpy
from pathlib import Path
from types import SimpleNamespace
b=Path(__file__).resolve().parent
h=SimpleNamespace(**runpy.run_path(str(b/'safety_helpers.py')))
s=json.loads((b/'release.json').read_text());baseline=json.loads((b/'baseline.json').read_text())
extra=runpy.run_path(str(b/'extra_baseline.py'))['collect']()
(b/'extra-baseline.json').write_text(json.dumps(extra,sort_keys=True,indent=2))
for role in ('worker','governor','planner'):
 d=s['roles'][role];base=d['base_image'];context=b/'images'/role
 tag='swing-mixed-contract-'+role+':'+s['revision'][:12]
 base_tag='swing-mixed-contract-base-'+role+':'+s['revision'][:12]
 h.run(['docker','tag',base,base_tag])
 assert h.run(['docker','image','inspect','--format','{{.Id}}',base_tag])==base
 # Build FROM a pinned immutable local image; network disabled.
 h.run(['docker','build','--network','none','--pull=false','-t',tag,str(context)],timeout=180)
 d['image']=h.run(['docker','image','inspect','--format','{{.Id}}',tag])
 before=baseline['containers']['swing-trading-assistant-'+role+'-1']['installed']
 after=h.inventory(d['image']);expected=json.loads(json.dumps(before))
 for module in ('strategy/promotion.py', 'strategy/switch_safety.py', 'strategy/mixed_contract_switch.py', 'strategy/conditional_hold_activation.py', 'persistence/champion.py'):
  digest=h.digest(context/module)
  for section in ('source','modules'):expected[section][module]=digest
 expected['scripts']['activate_conditional_hold_research.py']=h.digest(context/'activate_conditional_hold_research.py')
 assert after==expected,(role,'inventory mismatch')
 old=h.inspect(base);new=h.inspect(d['image'])
 a=dict(old['Config']);c=dict(new['Config']);a.pop('Env');c.pop('Env');assert a==c
 environment=h.env(old)
 if role=='worker':environment['EXECUTION_DIAGNOSTICS_REVISION']=s['revision']
 assert h.env(new)==environment
 d['inventory']=after
 resolved=json.loads(h.run([*h.COMPOSE,'config','--format','json']))['services'][role]['environment']
 expected_env=h.env(h.inspect('swing-trading-assistant-'+role+'-1'))
 if role=='worker':expected_env['EXECUTION_DIAGNOSTICS_REVISION']=s['revision']
 assert dict(environment,**resolved)==expected_env
 d['environment_sha256']=hashlib.sha256(json.dumps(sorted(expected_env.items())).encode()).hexdigest()
 h.run(['docker','run','--rm','--network','none','--read-only','--tmpfs','/tmp',d['image'],
        'python','-B','-c','import swing_trading_assistant.strategy.mixed_contract_switch'])
(b/'release.json').write_text(json.dumps(s,sort_keys=True,indent=2))
print(json.dumps({'status':'PREPARED','images':{r:s['roles'][r]['image'] for r in ('worker','governor','planner')}}))
