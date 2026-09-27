"""Construct a new review bundle; never executes recovery or fabricates GOs."""
import argparse,hashlib,json,shutil
from pathlib import Path
p=argparse.ArgumentParser()
p.add_argument('--original',type=Path,required=True)
p.add_argument('--baseline',type=Path,required=True)
p.add_argument('--destination',type=Path,required=True)
p.add_argument('--run-id',required=True)
p.add_argument('--recovery-of',required=True)
a=p.parse_args()
a.destination.mkdir()
shutil.copytree(a.original,a.destination/'original')
shutil.copy2(a.original/'recover_operation.py',a.destination/'operation.py')
shutil.copy2(a.baseline,a.destination/'baseline.json')
(a.destination/'operation.json').write_text(json.dumps({'unit':'swing-paper-and-private-ui','recovery_of':a.recovery_of}))
(a.destination/'recovery.json').write_text(json.dumps({'run_id':a.run_id,'original_manifest_sha256':hashlib.sha256((a.original/'manifest.json').read_bytes()).hexdigest()}))
revision=json.loads((a.original/'manifest.json').read_text())['revision']
files={str(f.relative_to(a.destination)):hashlib.sha256(f.read_bytes()).hexdigest() for f in a.destination.rglob('*') if f.is_file()}
(a.destination/'manifest.json').write_text(json.dumps({'revision':revision,'files':files},sort_keys=True,indent=2))
print('Frozen recovery bundle; requires two new independent GO reviews and installed C guard.')
