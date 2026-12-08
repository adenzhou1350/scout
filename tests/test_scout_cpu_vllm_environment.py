"""Explicit CPU-vLLM admission, not a GPU or dynamic-command permission."""
import copy
import hashlib
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from scout_agent_sandbox_environment import (
    CPUSandboxEnvironment, SandboxFailure, cpu_isolation_matches, require_cpu_payload_preflight,
    cpu_preflight_observation,
)

BASE_IMAGE = 'sha256:' + 'a' * 64
IMAGE = 'sha256:' + 'd' * 64
HEALTH = dict(ready=True, backend='docker-cpu', network='none', image=BASE_IMAGE,
    limits=dict(memory_mib=512, pids=64, cpus=1))
SESSION = dict(id='b' * 24, profile='cpu-vllm', image_id=IMAGE)
RESULT = dict(session_id=SESSION['id'], run_id='c' * 24, image=IMAGE, profile='cpu-vllm',
    status='completed', container_removed=True, workspace_persisted=True, oom_killed=False,
    termination=None, exit_code=0, stdout='native CPU\n', stderr='',
    cpu_device_probe=dict(accelerator_device_paths=[]),
    isolation=dict(NetworkMode='none', ReadonlyRootfs=True, Privileged=False, Binds=None,
        Devices=[], DeviceRequests=None, DeviceCgroupRules=None, Runtime='runc', Memory=2048*1024**2,
        MemorySwap=2048*1024**2, NanoCpus=1_000_000_000, PidsLimit=64, CapDrop=['ALL'],
        SecurityOpt=['no-new-privileges:true']))


class CPUVllmEnvironmentTests(unittest.TestCase):
    def environment(self, result=None, **overrides):
        self.calls, self.records = [], []
        def call(action, args):
            self.calls.append((action, args))
            return copy.deepcopy(RESULT if result is None else result)
        kwargs = dict(session=SESSION, health=HEALTH, profile='cpu-vllm', image=IMAGE,
            allowed_commands=['reviewed'], record=lambda name, value: self.records.append((name, value)))
        return CPUSandboxEnvironment(call, **(kwargs | overrides))

    def test_explicit_profile_uses_selected_image_and_unchanged_action_budget(self):
        env = self.environment(max_actions=1)
        self.assertEqual(env.execute(dict(command='reviewed'))['returncode'], 0)
        self.assertEqual(self.calls[0], ('run', dict(session_id=SESSION['id'], command='reviewed', timeout=5)))
        serialized = env.serialize()['info']['config']['environment']
        self.assertEqual((serialized['profile'], serialized['image']), ('cpu-vllm', IMAGE))
        self.assertFalse(serialized['dynamic_commands'])
        with self.assertRaises(SandboxFailure):
            env.execute(dict(command='reviewed'))
        self.assertEqual(len(self.calls), 1)

    def test_no_implicit_upgrade_mutable_image_or_gpu_profile(self):
        for change in (dict(profile='cpu'), dict(image=None), dict(image='mutable:latest'),
                dict(profile='gpu'), dict(profile='other'), dict(session=SESSION | dict(image_id=BASE_IMAGE)),
                dict(session={k:v for k,v in SESSION.items() if k != 'image_id'})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.environment(**change)
            self.assertEqual(self.calls, [])

    def test_nondefault_isolation_requires_no_accelerator_devices_and_runc(self):
        changes = [dict(profile='cpu'), dict(image=BASE_IMAGE), dict(gpu_admission=None),
            dict(session_id='e'*24), dict(run_id=None), dict(run_id='unknown'),
            dict(cpu_device_probe={}), dict(cpu_device_probe=dict(accelerator_device_paths=['/dev/nvidia0']))]
        for field, value in [('Runtime', 'nvidia'), ('DeviceRequests', [dict(Count=1)]),
                ('Devices', [dict(PathInContainer='/dev/nvidia0')]), ('DeviceCgroupRules', ['c 195:* rw']),
                ('Binds', ['/host:/work']), ('Memory', 512*1024**2), ('MemorySwap', -1),
                ('PidsLimit', 128), ('NetworkMode', 'host')]:
            changes.append(dict(isolation=RESULT['isolation'] | {field:value}))
        changes.append(dict(isolation={k:v for k,v in RESULT['isolation'].items() if k != 'Runtime'}))
        for missing in ('Devices', 'Binds', 'DeviceRequests', 'DeviceCgroupRules'):
            changes.append(dict(isolation={k:v for k,v in RESULT['isolation'].items() if k != missing}))
        for change in changes:
            with self.subTest(change=change):
                env = self.environment(RESULT | change)
                with self.assertRaises(SandboxFailure):
                    env.execute(dict(command='reviewed'))
                self.assertTrue(env.uncertain)
                with self.assertRaises(SandboxFailure):
                    env.execute(dict(command='reviewed'))
                self.assertEqual(len(self.calls), 1)

    def test_preflight_requires_explicit_profile_and_exact_inputs(self):
        payload = {'probe.py':b'print(1)'}
        receipt = RESULT | dict(command='reviewed', workspace_sha256={
            name:hashlib.sha256(raw).hexdigest() for name,raw in payload.items()})
        with self.assertRaises(SandboxFailure):
            require_cpu_payload_preflight(payload, receipt, image=IMAGE, command='reviewed')
        accepted = require_cpu_payload_preflight(payload, receipt, image=IMAGE,
            command='reviewed', profile='cpu-vllm')
        self.assertEqual(accepted['profile'], 'cpu-vllm')
        with self.assertRaises(SandboxFailure):
            cpu_preflight_observation(payload, receipt, image=IMAGE, command='reviewed')
        observation = cpu_preflight_observation(payload, receipt, image=IMAGE,
            command='reviewed', profile='cpu-vllm')
        self.assertEqual(observation['role'], 'user')
        self.assertIn('cpu-vllm', observation['content'])
        for change in (dict(image=BASE_IMAGE), dict(profile='gpu'), dict(workspace_sha256={}),
                dict(cpu_device_probe=None), dict(gpu_admission={})):
            with self.subTest(change=change), self.assertRaises(SandboxFailure):
                require_cpu_payload_preflight(payload, receipt | change, image=IMAGE,
                    command='reviewed', profile='cpu-vllm')

    def test_default_cpu_does_not_silently_accept_larger_resource_receipt(self):
        self.assertFalse(cpu_isolation_matches(RESULT))
        self.assertTrue(cpu_isolation_matches(RESULT, profile='cpu-vllm'))
        with self.assertRaises(ValueError):
            self.environment(profile='cpu', session=dict(id='b'*24, profile='cpu'), image=IMAGE)

    def test_nonzero_output_is_preserved_not_promoted_to_a_bug(self):
        env = self.environment(RESULT | dict(exit_code=1, stderr='assertion control'))
        self.assertEqual(env.execute(dict(command='reviewed'))['returncode'], 1)
        self.assertEqual(dict(self.records)['action-1-review.json']['status'], 'NATIVE_NONZERO_NEEDS_INTERPRETATION')
        self.assertFalse(env.failed or env.uncertain)


if __name__ == '__main__':
    unittest.main()
