"""Disposable Docker integration drill. Run from the repository with python -m scripts.agent_drill."""
import subprocess as sp
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import os
import uuid
import tempfile
name = 'dm112-' + uuid.uuid4().hex[:12]
vol = name + '-data'
label = 'dm.trial=' + name

def docker(*args):
    return sp.check_output(['docker', *args], text=True, timeout=45).strip()
os.environ['DM_AGENT_TOKEN'] = 'local-trial'
ns = {'__name__': 'trial'}
from multi_host import agent_script
exec(agent_script(), ns)
assert not docker('ps', '-aq', '--filter', 'name=^/' + name + '$')
assert vol not in docker('volume', 'ls', '-q').splitlines()
docker('volume', 'create', '--label', label, vol)
with tempfile.TemporaryDirectory() as tmp:
    tempfile.tempdir = tmp
    try:
        old = docker('run', '-d', '--name', name, '--network', 'none', '--label', label, '--restart', 'no', '-v', vol + ':/lab', 'nginx:alpine')
        docker('exec', old, 'sh', '-c', 'echo trial-data > /lab/proof')
        orig = ns['_checked']

        def checked(args, timeout=30):
            if args[0] == 'pull':
                assert args == ['pull', 'nginx:alpine']
                return orig(args, timeout)
            if args[0] == 'create':
                assert label in args and vol + ':/lab' in args and args[2].startswith('dm-candidate-')
            elif args[0] in ('stop', 'start', 'rename', 'rm'):
                cid = args[-1] if args[0] == 'rm' else args[1]
                assert len(cid) == 64 and cid in docker('ps', '-aq', '--no-trunc', '--filter', 'label=' + label).splitlines()
            else:
                raise ValueError()
            return orig(args, timeout)
        ns['_checked'] = checked
        ready = ns['_ready']
        for fail in (True, False):
            ns['_ready'] = lambda cid: False if fail and cid != old else ready(cid)
            code, res = ns['_execute_updates']([name])
            print(code, res['message'])
            cid = docker('inspect', '-f', '{{.Id}}', name)
            assert code == 409 and res['rolled_back'] and (cid == old) if fail else code == 200 and cid != old
            assert docker('exec', cid, 'cat', '/lab/proof') == 'trial-data'
            assert docker('inspect', '-f', '{{.HostConfig.NetworkMode}}', cid) == 'none'
            print('id, volume, network OK')
    finally:
        for cid in docker('ps', '-aq', '--no-trunc', '--filter', 'label=' + label).splitlines():
            docker('rm', '-f', cid)
        docker('volume', 'rm', vol)
        print('clean', name)
