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
             patch.object(m.time,'sleep'),self.assertRaisesRegex(RuntimeError,'contained exec ended'):
            m.run('fixture',['python','supervisor'])
        self.assertEqual(requests.call_count,4)
        started=json.loads(connection.request.call_args.kwargs['body'])
        self.assertFalse(started['Detach'])

    def test_completed_exec_still_requires_backend_and_child_proof(self):
        result={'contained':True,'child_exited':True,'backend_absent':False}
        body=json.dumps(result).encode();frame=b'\x01\x00\x00\x00'+len(body).to_bytes(4,'big')+body
        connection=Mock();connection.getresponse.return_value.status=200
        connection.getresponse.return_value.read.return_value=frame
        with patch.object(m,'DockerConnection',return_value=connection),\
             patch.object(m,'request',side_effect=[{'Id':'fixture'},{'Running':False,'ExitCode':0}]),\
             self.assertRaises(AssertionError):m.run('fixture',['python','supervisor'])


if __name__=='__main__':unittest.main()
