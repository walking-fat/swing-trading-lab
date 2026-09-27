"""Isolated negative tests for the release acceptance state machine."""
import importlib.util
import hashlib
import json
import subprocess
from types import SimpleNamespace
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('contract_i_operation',Path(__file__).with_name('operation.py'))
op=importlib.util.module_from_spec(spec);spec.loader.exec_module(op)


def good():
    return {'status':'healthy','failed':[],'warnings':[],'checks':{'worker':True},
            'worker_execution_status':'FULL','worker_failure_report_count':0}


class AcceptanceTests(unittest.TestCase):
    def test_green_process_is_not_full_execution_acceptance(self):
        for changes in ({'status':'degraded'}, {'failed':['protection']},
                        {'checks':{'timer':False}}, {'worker_execution_status':'PROTECTED_DATA_LIMITED'},
                        {'worker_failure_report_count':1}):
            with self.subTest(changes=changes),self.assertRaises(AssertionError):
                op.require_health(good()|changes)

    def window(self,bad_times):
        clock=[0]
        def observe(_):
            return good()|({'failed':['native-gate']} if clock[0] in bad_times else {})
        def sleep(seconds):clock[0]+=seconds
        with tempfile.TemporaryDirectory() as directory,\
             patch.object(op,'health',side_effect=observe),\
             patch.object(op.time,'monotonic',side_effect=lambda:clock[0]),\
             patch.object(op.time,'sleep',side_effect=sleep):
            op.healthy_window(None,Path(directory))
        return clock[0]

    def test_acceptance_requires_full_five_minutes(self):
        self.assertEqual(self.window(set()),300)

    def test_failure_resets_the_whole_window(self):
        self.assertEqual(self.window({150}),480)

    def test_repeated_native_failure_has_bounded_exit(self):
        with self.assertRaisesRegex(RuntimeError,'five-minute'):
            self.window(set(range(0,660,150)))


class BackupReceiptTests(unittest.TestCase):
    def test_actual_restore_cleanup_returns_a_serializable_validated_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            backup=Path(directory)
            def create_backup(*,directory):
                directory.mkdir()
                (directory/'fixture.dump').write_bytes(b'isolated archive fixture')
                return {'status':'complete','expired_removed':0,'backup':'fixture.dump'}
            commands=[]
            def run(args,**kwargs):
                commands.append(args)
                return op.SCHEMA if 'psql' in args else ''
            helper=SimpleNamespace(run=run,digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest())
            with patch.object(op.runpy,'run_path',return_value={'create_backup':create_backup}),\
                 patch.object(op.shutil,'disk_usage',return_value=SimpleNamespace(free=4*1024**3)),\
                 patch.object(op.subprocess,'run',side_effect=lambda args,**kw:
                     subprocess.CompletedProcess(args,0,stdout=b'',stderr=b'')) as processes:
                receipt=op.validate_backup(helper,backup,{'revision':'fixture','postgres_image':'fixture'})
            self.assertIsInstance(receipt,dict)
            self.assertEqual(receipt,json.loads((backup/'backup-receipt.json').read_text()))
            self.assertEqual(json.loads(json.dumps({'backup':receipt}))['backup']['isolated_restore'],'PASS')
            cleanup=[call.args[0] for call in processes.call_args_list if call.args[0][1] in ('rm','volume')]
            self.assertEqual(len(cleanup),2)
            self.assertEqual(cleanup[0][:3],['docker','rm','-f'])
            self.assertEqual(cleanup[1][:3],['docker','volume','rm'])
            self.assertEqual(cleanup[1][-1],cleanup[0][-1]+'-data')


if __name__=='__main__':unittest.main()
