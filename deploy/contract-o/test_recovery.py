"""Failure-injection tests for C recovery admission and O forward completion."""
import importlib.util,json,tempfile,hashlib,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT=Path(__file__).parent

def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module

collector=load('o_collector',ROOT/'recovery-tools/release_baseline.py')
guard=load('o_guard',ROOT/'recovery-tools/release_guard.py')
recovery=load('o_recovery',ROOT/'recover_operation.py')
operation=load('o_operation',ROOT/'operation.py')
ROLES=operation.ORDER

def name(role):return 'swing-notes-ssh-ui-web-1' if role=='ui' else 'swing-trading-assistant-'+role+'-1'
def container(role,image='base',running=True):
    return {'Id':role+'-id','Image':image,'Name':'/'+name(role),
      'Config':{'Labels':{'com.docker.compose.project':'swing-notes-ssh' if role=='ui' else 'swing-trading-assistant','com.docker.compose.service':'ui-web' if role=='ui' else role},'Env':['TEST_ONLY=1']},
      'HostConfig':{},'Mounts':[],
      'State':{'Running':running,'StartedAt':'start','Pid':1 if running else 0,'ExitCode':0,'OOMKilled':False,'FinishedAt':'finish'}}

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.items={name(r):container(r) for r in (*ROLES,'postgres')}
        self.schema='0035_exit_unsent_abandonment'
        self.inventory={'modules':{'a.py':'a'},'source':{'a.py':'a'},'scripts':{},'migrations':{},'dependencies':[['test','1']]}
    def command(self,args,cwd=None):
        if args[:3]==['docker','ps','-aq']:return b'ids'
        if args[:2]==['docker','inspect']:return json.dumps(list(self.items.values())).encode()
        if args[:2]==['docker','exec']:
            return self.schema.encode() if 'psql' in args else json.dumps(self.inventory).encode()
        if args[0]=='systemctl':return b'active'
        return b'{}'
    def collect(self,recovery_mode):
        with patch.object(collector,'command',side_effect=self.command),patch.object(collector,'files',return_value={}),patch.object(collector,'stopped_inventory',return_value=self.inventory),patch.object(Path,'read_bytes',return_value=b'host'),patch.object(collector.subprocess,'run',return_value=SimpleNamespace(stdout=b'active')):
            return collector.collect(recovery=recovery_mode)
    def test_normal_release_stays_strict_and_recovery_binds_stopped_missing(self):
        self.items[name('worker')]['State'].update(Running=False,Pid=0)
        with self.assertRaisesRegex(RuntimeError,'container stopped'):self.collect(False)
        observed=self.collect(True)
        self.assertFalse(observed['containers'][name('worker')]['observed_state']['Running'])
        self.assertEqual(observed['containers'][name('worker')]['installed'],self.inventory)
        del self.items[name('ui')]
        self.assertEqual(self.collect(True)['containers'][name('ui')],{'missing':True})
        del self.items[name('postgres')]
        with self.assertRaisesRegex(RuntimeError,'Database unavailable'):self.collect(True)
    def simulate(self,partial):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();state=root/'state';state.mkdir();(state/'runs').mkdir();(state/'mutex').touch()
            original=root/'original';original.mkdir();(original/'recovery_broker_check.py').write_text('broker');(original/'recovery_exposure_check.py').write_text('exposure')
            def failed_cutover():
                self.schema='0036_owner_opportunities'
                for role in ('worker','advisor','notifier'):self.items[name(role)]['State'].update(Running=False,Pid=0)
                if partial:
                    self.items[name('api')]['Image']='candidate'
                    del self.items[name('ui')]
                raise RuntimeError('injected after migration / partial Compose')
            with self.assertRaisesRegex(RuntimeError,'injected'):
                guard.execute(state,'original',self.collect(False),lambda:self.collect(False),failed_cutover,binding={'test':'original'})
            self.assertEqual(json.loads((state/'active.json').read_text())['status'],'unresolved')
            expected=self.collect(True)
            candidate_env={'TEST_ONLY':'1'}
            envhash=hashlib.sha256(json.dumps(sorted(candidate_env.items())).encode()).hexdigest()
            runtimehash=hashlib.sha256(json.dumps({},sort_keys=True).encode()).hexdigest()
            spec={'revision':'new','roles':{r:{'image':'candidate','base_image':'base'} for r in ROLES},'host_payload':{},'expected_candidate_env':{r:envhash for r in ROLES},'expected_runtime':{r:runtimehash for r in ROLES}}
            frozen={'roles':{r:{'tag':r+'-tag'} for r in ROLES}}
            commands=[]
            def run(args,**kw):
                commands.append(args)
                if 'up' in args:
                    role='ui' if args[-1]=='ui-web' else args[-1]
                    self.items[name(role)]=container(role,'candidate',True)
                return ''
            helper=SimpleNamespace(ROOT=root,WORKER=name('worker'),COMPOSE=['compose'],run=run,inspect=lambda n:self.items[n],env=lambda _:candidate_env,runtime_config=lambda _: {},atomic=lambda p,b:None)
            proof={'regular_session_closed':True}
            op={'ORDER':ROLES,'SCHEMA':'0036_owner_opportunities','BASE_SCHEMA':'0035_exit_unsent_abandonment','schema':lambda _:self.schema,'ui_compose':lambda:['ui-compose']}
            def forward():
                with patch.object(recovery,'sidecar',side_effect=[json.dumps(proof),json.dumps({'status':'PASS'})]):
                    recovery.ensure_forward(helper,op,original,spec,frozen,expected,root)
                self.assertTrue(all(self.items[name(r)]['State']['Running'] and self.items[name(r)]['Image']=='candidate' for r in ROLES))
                return {'accepted':True}
            result=guard.execute(state,'recover',expected,lambda:self.collect(True),forward,binding={'test':'recovery'},recovery_of='original')
            self.assertEqual(result['status'],'accepted');self.assertEqual(result['recovery_of'],'original')
            self.assertFalse(any(args[:2]==['docker','start'] for args in commands))
    def test_failure_after_migration_recovers_through_same_guard(self):self.simulate(False)
    def test_partial_replacement_and_missing_ui_forward_complete(self):self.simulate(True)

class InstallationTests(unittest.TestCase):
    def fixture(self,root):
        old=root/'old';old.mkdir();(old/'guard.py').write_text('old')
        (root/'current').symlink_to('old')
        bundle=root/'bundle';(bundle/'recovery-tools').mkdir(parents=True)
        (bundle/'recovery-tools/guard.py').write_text('new')
        return bundle,{'guard_path':str(old.resolve())}
    def test_durable_pointer_install_retains_old_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();bundle,frozen=self.fixture(root)
            installed=operation.install_recovery_guard(bundle,frozen,'revision',root)
            self.assertEqual(str((root/'current').resolve()),installed)
            self.assertEqual((root/'old/guard.py').read_text(),'old')
            self.assertEqual((root/'current/guard.py').read_text(),'new')
    def test_pointer_failure_preserves_original_no_business_callback(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();bundle,frozen=self.fixture(root)
            with patch.object(operation.os,'replace',side_effect=OSError('injected')):
                with self.assertRaises(OSError):operation.install_recovery_guard(bundle,frozen,'revision',root)
            self.assertEqual(str((root/'current').resolve()),frozen['guard_path'])

if __name__=='__main__':unittest.main()
