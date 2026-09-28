"""Attached Docker exec with actual ExecID completion proof, never a client timeout exit."""
import http.client
import json
import re
import socket
import time
import uuid


class DockerConnection(http.client.HTTPConnection):
    def __init__(self):
        super().__init__('localhost',timeout=45)
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect('/var/run/docker.sock')


def request(method,path,value=None):
    connection=DockerConnection()
    try:
        body=None if value is None else json.dumps(value)
        connection.request(method,path,body=body,headers={'Content-Type':'application/json'})
        response=connection.getresponse()
        data=response.read()
        if response.status>=300:raise RuntimeError('Docker exec control failed')
        return json.loads(data) if data else {}
    finally:connection.close()


def stdout(data):
    result=b''
    while data:
        if len(data)<8:raise RuntimeError('Incomplete Docker exec frame')
        size=int.from_bytes(data[4:8],'big')
        if len(data)<8+size:raise RuntimeError('Incomplete Docker exec output')
        if data[0]==1:result+=data[8:8+size]
        data=data[8+size:]
    return result.decode()


def attached(container,command,environment=None):
    identity=request('POST','/containers/'+container+'/exec',{
        'AttachStdout':True,'AttachStderr':True,'Tty':False,'Cmd':command,'Env':environment or []})['Id']
    connection=DockerConnection();data=b'';transport_failed=False
    try:
        connection.request('POST','/exec/'+identity+'/start',
                           body=json.dumps({'Detach':False,'Tty':False}),
                           headers={'Content-Type':'application/json'})
        response=connection.getresponse()
        if response.status>=300:raise RuntimeError('Docker exec start failed')
        data=response.read()
    except Exception:
        transport_failed=True
    finally:
        connection.close()
        # Wait for this exec; the outer controller independently contains actors.
        # Transport loss is not process completion. Retain the caller's flock
        # until the actual exec is observed stopped, even during Docker outages.
        while True:
            try:
                state=request('GET','/exec/'+identity+'/json')
                if state['Running'] is False:break
            except Exception:pass
            time.sleep(1)
    if transport_failed:raise RuntimeError('Activation transport failed after exec ended')
    if state['ExitCode']!=0:raise RuntimeError('Activation supervisor failed')
    return json.loads(stdout(data))


def run(container,command,*,application_name=None):
    # Retain identity outside the potentially killed supervisor.
    if application_name is None:
        application_name='swing-i-activation-'+uuid.uuid4().hex
    if re.fullmatch(r'swing-i-activation-[0-9a-f]{32}',application_name) is None:
        raise ValueError('Invalid frozen activation identity')
    try:
        result=attached(container,command,[
            'SWING_ACTIVATION_APPLICATION_NAME='+application_name])
        assert result['application_name']==application_name
        assert result['contained'] and result['child_exited'] and result['backend_absent']
    finally:
        # ExecID completion alone is insufficient. Independently revoke delayed
        # launches, kill orphaned children, and prove their backend is absent.
        # An unavailable/killed cleanup process cannot release the target flock.
        while True:
            try:
                proof=attached(container,['python','-B','scripts/supervise_conditional_hold.py',
                                          '--contain',application_name])
                if (proof.get('application_name')==application_name and
                    all(proof.get(key) is True for key in
                        ('contained','child_exited','backend_absent','launch_revoked'))):
                    break
            except Exception:pass
            time.sleep(1)
    result['independent_containment']=proof
    return result
