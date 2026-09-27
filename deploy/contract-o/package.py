"""Prepare minimal image overlays from measured I inventories; no runtime mutation."""
import hashlib,json,pathlib,shutil,subprocess,tarfile
root=pathlib.Path.cwd();ev=root/'backups/contract-o';bundle=ev/'bundle-v2';bundle.mkdir(exist_ok=True)
rev=subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()
b=json.loads((ev/'baseline-intake.json').read_text());extra=json.loads((ev/'extra-baseline.json').read_text())
for p in (root/'deploy/contract-o').glob('*.py'):shutil.copy2(p,bundle/p.name)
shutil.copytree(root/'deploy/contract-o/recovery-tools',bundle/'recovery-tools',dirs_exist_ok=True)
for name in ('Dockerfile','alembic.ini'):
 p=root/'backend'/name;dest=bundle/'consumed-inputs'/name;dest.parent.mkdir(exist_ok=True);shutil.copy2(p,dest)
shutil.copy2(root/'backend/scripts/check_component_inventory.py',bundle/'check_component_inventory.py')
shutil.copy2(ev/'baseline-intake.json',bundle/'baseline.json');shutil.copy2(ev/'extra-baseline.json',bundle/'extra-baseline.json')
shutil.copy2(ev/'migration.sql',bundle/'migration.sql')
shutil.copy2(root/'deploy/ui/reader-grants.sql',bundle/'reader-grants.sql')
spec={'revision':rev,'schema':'0036_owner_opportunities','roles':{},'host_payload':{},'postgres_image':b['containers']['swing-trading-assistant-postgres-1']['image']}
modules=['notifier.py','opportunities.py','owner_opportunities.py','readiness.py']
scripts=['export_owner_feedback.py','import_owner_feedback.py']
migration='versions/0036_owner_opportunities.py'
for role in extra['roles']:
 context=bundle/'images'/role;context.mkdir(parents=True,exist_ok=True)
 changes={'modules':{},'source':{},'scripts':{},'migrations':{}}
 for name in modules:
  p=root/'backend/src/swing_trading_assistant'/name
  digest=hashlib.sha256(p.read_bytes()).hexdigest()
  dest=context/'modules'/name;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(p,dest)
  changes['modules'][name]=digest;changes['source'][name]=digest
 for name in scripts:
  p=root/'backend/scripts'/name;dest=context/'scripts'/name;dest.parent.mkdir(exist_ok=True);shutil.copy2(p,dest)
  changes['scripts'][name]=hashlib.sha256(p.read_bytes()).hexdigest()
 p=root/'backend/migrations'/migration;dest=context/'migrations'/migration;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(p,dest)
 changes['migrations'][migration]=hashlib.sha256(p.read_bytes()).hexdigest()
 lines=['FROM swing-contract-o-base-'+role+':'+rev[:12],
 'COPY modules/ /usr/local/lib/python3.12/site-packages/swing_trading_assistant/',
 'COPY modules/ /app/backend/src/swing_trading_assistant/',
 'COPY scripts/ /app/backend/scripts/', 'COPY migrations/ /app/backend/migrations/']
 if role=='worker':lines.append('ENV EXECUTION_DIAGNOSTICS_REVISION='+rev)
 (context/'Dockerfile').write_text('\n'.join(lines)+'\n')
 spec['roles'][role]={'base_image':extra['roles'][role]['image'],'changes':changes}
for name in ['backend/src/swing_trading_assistant/'+x for x in modules]+['backend/scripts/'+x for x in scripts]+['backend/migrations/'+migration]:
 p=root/name;dest=bundle/'host'/name;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(p,dest);spec['host_payload'][name]='host/'+name
(bundle/'release.json').write_text(json.dumps(spec,sort_keys=True,indent=2))
(bundle/'operation.json').write_text(json.dumps({'unit':'swing-paper-and-private-ui','recovery_of':None}))
with tarfile.open(ev/'preparation.tar','w') as archive:
 for p in sorted(bundle.rglob('*')):
  if p.is_file():archive.add(p,arcname=str(p.relative_to(bundle)),recursive=False)
print(rev,'host files',len(spec['host_payload']))
