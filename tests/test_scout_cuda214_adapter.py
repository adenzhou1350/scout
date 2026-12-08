"""CUDA-wheel software stays CPU-only unless a separate GPU route is chosen."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from scout_agent_sandbox_environment import (
    CPUSandboxEnvironment, SandboxFailure, cpu_isolation_matches,
)
import test_scout_cpu214_adapter as cpu214

PROFILE = 'cpu-vllm214-cuda'


class CUDA214AdapterTests(unittest.TestCase):
    def observation(self):
        result = cpu214.observation()
        result['profile'] = PROFILE
        return result

    def environment(self, result, *, image=cpu214.IMAGE, profile=PROFILE):
        return CPUSandboxEnvironment(
            lambda *args: copy.deepcopy(result),
            session=dict(id='b' * 24, profile=profile, image_id=cpu214.IMAGE),
            health=cpu214.HEALTH, record=lambda *args: None,
            allowed_commands=['reviewed'], profile=profile, image=image,
        )

    def test_explicit_cpu_alias_and_exact_image_required(self):
        result = self.observation()
        self.assertTrue(cpu_isolation_matches(result, profile=PROFILE))
        self.assertEqual(self.environment(result).execute({'command': 'reviewed'})['returncode'], 0)
        for image in (None, 'mutable:latest', 'sha256:' + 'd' * 64):
            with self.subTest(image=image), self.assertRaises(ValueError):
                self.environment(result, image=image)

    def test_gpu_alias_never_becomes_a_cpu_adapter(self):
        with self.assertRaises(ValueError):
            self.environment(self.observation(), profile='gpu-vllm214')

    def test_old_or_gpu_receipts_and_weakened_boundaries_rejected(self):
        for changes in (
            dict(profile='cpu-vllm214'), dict(profile='gpu-vllm214'),
            dict(gpu_admission={}),
            dict(cpu_device_probe={'accelerator_device_paths': ['/dev/nvidia0']}),
        ):
            with self.subTest(changes=changes), self.assertRaises(SandboxFailure):
                self.environment(self.observation() | changes).execute({'command': 'reviewed'})
        for key, value in (
            ('Memory', 512 * 1024**2), ('MemorySwap', -1),
            ('DeviceRequests', [{}]), ('Runtime', 'nvidia'), ('Ulimits', []),
        ):
            bad = self.observation()
            bad['isolation'][key] = value
            with self.subTest(key=key), self.assertRaises(SandboxFailure):
                self.environment(bad).execute({'command': 'reviewed'})


if __name__ == '__main__':
    unittest.main()
