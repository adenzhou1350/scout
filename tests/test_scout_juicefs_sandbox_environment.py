"""The SDK route is opt-in and cannot accept a looser broker receipt."""
import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from scout_agent_sandbox_environment import CPUSandboxEnvironment, SandboxFailure, cpu_isolation_matches

IMAGE = 'sha256:' + 'd' * 64
SID = 'c' * 24
HEALTH = dict(ready=True,backend='docker-cpu',network='none',image='sha256:'+'a'*64,
              limits=dict(memory_mib=512,pids=64,cpus=1))


def receipt():
    return dict(image=IMAGE,profile='cpu-juicefs',session_id=SID,run_id='b'*24,
                container_removed=True,status='completed',oom_killed=False,
                termination=None,workspace_persisted=True,exit_code=0,stdout='ready\n',stderr='',
                cpu_device_probe={'accelerator_device_paths':[]},
                isolation=dict(Runtime='runc',NetworkMode='none',ReadonlyRootfs=True,Privileged=False,
                               Binds=None,Devices=[],DeviceRequests=None,DeviceCgroupRules=None,
                               Memory=1024**3,MemorySwap=1024**3,NanoCpus=1000000000,PidsLimit=64,
                               CapDrop=['ALL'],SecurityOpt=['no-new-privileges:true'],
                               Ulimits=[dict(Name='fsize',Soft=1024**2,Hard=1024**2)],
                               Tmpfs={'/work':'rw,nosuid,nodev,noexec,size=64m,mode=1777',
                                      '/tmp':'rw,nosuid,nodev,noexec,size=32m,mode=1777'}))


class JuiceFSEnvironmentTests(unittest.TestCase):
    def make_env(self, raw, **kwargs):
        return CPUSandboxEnvironment(Mock(return_value=raw),session={'id':SID,'profile':'cpu-juicefs','image_id':IMAGE},
                                     health=HEALTH,record=Mock(),profile='cpu-juicefs',
                                     allowed_commands=['python3 /work/witness.py'],**kwargs)

    def test_matching_sdk_receipt_passes_through_existing_action_interface(self):
        raw = receipt()
        self.assertTrue(cpu_isolation_matches(raw,profile='cpu-juicefs'))
        env = self.make_env(raw,image=IMAGE)
        self.assertEqual(env.execute({'command':'python3 /work/witness.py'})['returncode'],0)
        self.assertEqual(env.attempts,1)

    def test_explicit_exact_image_required(self):
        for image in (None, 'latest','sha256:'+'a'*64):
            with self.subTest(image=image), self.assertRaises(ValueError):
                self.make_env(receipt(),image=image)

    def test_relaxed_resource_device_or_tmpfs_settings_rejected(self):
        for key,value in (('Memory',2*1024**3),('MemorySwap',0),('Runtime','nvidia'),
                          ('DeviceRequests',[{}]),('Binds',['/home:/home']),('Ulimits',[]),
                          ('Tmpfs',{'/tmp':'rw,exec,size=32m'})):
            raw=receipt()
            raw['isolation'][key]=value
            with self.subTest(key=key):
                self.assertFalse(cpu_isolation_matches(raw,profile='cpu-juicefs'))
                with self.assertRaises(SandboxFailure):
                    self.make_env(raw,image=IMAGE).execute({'command':'python3 /work/witness.py'})

    def test_wrong_session_run_or_cleanup_never_becomes_task_success(self):
        for change in ({'session_id':'a'*24},{'run_id':None},{'container_removed':False},
                       {'image':'sha256:'+'a'*64},{'cpu_device_probe':{'accelerator_device_paths':['/dev/nvidia0']}},
                       {'gpu_admission':{}},{'workspace_persisted':False}):
            raw=copy.deepcopy(receipt())
            raw.update(change)
            with self.subTest(change=change),self.assertRaises(SandboxFailure):
                self.make_env(raw,image=IMAGE).execute({'command':'python3 /work/witness.py'})


if __name__ == '__main__':
    unittest.main()
