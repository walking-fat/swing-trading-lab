import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import Mock,patch
spec=importlib.util.spec_from_file_location('contained',Path(__file__).with_name('contained_exec.py'))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)


class ContainedExecTests(unittest.TestCase):
    def test_transport_timeout_waits_for_actual_exec_to_end(self):
        connection=Mock();connection.getresponse.side_effect=TimeoutError()
        responses=[{'Id':'fixture'}, {'Running':True}, {'Running':True}, {'Running':False,'ExitCode':0}]
        with patch.object(m,'DockerConnection',return_value=connection),\
             patch.object(m,'request',side_effect=responses) as requests,\
             patch.object(m.time,'sleep'),self.assertRaisesRegex(RuntimeError,'after exec ended'):
            m.attached('fixture',['python','supervisor'])
        self.assertEqual(requests.call_count,4)
        started=json.loads(connection.request.call_args.kwargs['body'])
        self.assertFalse(started['Detach'])

    def test_supervisor_death_and_failed_cleanup_retain_boundary_until_independent_proof(self):
        identity='swing-i-activation-'+'a'*32
        proof={'contained':True,'child_exited':True,'backend_absent':True,
               'launch_revoked':True,'application_name':identity}
        fake_uuid=Mock();fake_uuid.hex='a'*32
        responses=[RuntimeError('supervisor failed'),RuntimeError('cleanup also killed'),
                   {**proof,'backend_absent':False},proof]
        with patch.object(m.uuid,'uuid4',return_value=fake_uuid),\
             patch.object(m,'attached',side_effect=responses) as calls,\
             patch.object(m.time,'sleep') as sleep,\
             self.assertRaisesRegex(RuntimeError,'supervisor failed'):
            m.run('fixture',['python','supervisor'])
        self.assertEqual(calls.call_count,4)
        self.assertEqual(sleep.call_count,2)
        self.assertEqual(calls.call_args_list[0].args[2],
                         ['SWING_ACTIVATION_APPLICATION_NAME='+identity])
        self.assertEqual(calls.call_args_list[-1].args[1][-2:],['--contain',identity])

    def test_even_success_requires_independent_containment(self):
        identity='swing-i-activation-'+'b'*32
        proof={'contained':True,'child_exited':True,'backend_absent':True,
               'launch_revoked':True,'application_name':identity}
        fake_uuid=Mock();fake_uuid.hex='b'*32
        with patch.object(m.uuid,'uuid4',return_value=fake_uuid),\
             patch.object(m,'attached',side_effect=[proof,proof]) as calls:
            result=m.run('fixture',['python','supervisor'])
        self.assertEqual(calls.call_count,2)
        self.assertEqual(result['independent_containment'],proof)

    def test_frozen_identity_is_used_for_launch_and_containment(self):
        identity='swing-i-activation-'+'c'*32
        proof={'contained':True,'child_exited':True,'backend_absent':True,
               'launch_revoked':True,'application_name':identity}
        with patch.object(m,'attached',side_effect=[proof,proof]) as calls:
            result=m.run('fixture',['python','supervisor'],application_name=identity)
        self.assertEqual(calls.call_args_list[0].args[2],
                         ['SWING_ACTIVATION_APPLICATION_NAME='+identity])
        self.assertEqual(calls.call_args_list[-1].args[1][-1],identity)
        self.assertEqual(result['independent_containment'],proof)
        with self.assertRaises(ValueError):
            m.run('fixture',[],application_name='bad')


if __name__=='__main__':unittest.main()
