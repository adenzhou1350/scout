"""An installed newer CPU image remains an explicit, pinned offline route."""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from scout_agent_sandbox_environment import CPUSandboxEnvironment, SandboxFailure, cpu_isolation_matches
from test_scout_agent_sandbox_environment import HEALTH, IMAGE
from test_scout_py314_adapter import observation as py314_observation


def observation():
    result = py314_observation()
    result['profile'] = 'cpu-vllm214'
    return result


class CPU214AdapterTests(unittest.TestCase):
    def environment(self, result, *, image=IMAGE):
        return CPUSandboxEnvironment(lambda *args: copy.deepcopy(result),
            session=dict(id='b'*24, profile='cpu-vllm214', image_id=IMAGE),
            health=HEALTH, record=lambda *args: None, allowed_commands=['reviewed'],
            profile='cpu-vllm214', image=image)

    def test_actual_profile_and_exact_image_are_explicit(self):
        result = observation()
        self.assertTrue(cpu_isolation_matches(result, profile='cpu-vllm214'))
        self.assertEqual(self.environment(result).execute({'command': 'reviewed'})['returncode'], 0)
        for image in (None, 'mutable:latest', 'sha256:'+'d'*64):
            with self.subTest(image=image), self.assertRaises(ValueError):
                self.environment(result, image=image)

    def test_old_profile_or_weakened_cpu_boundary_is_not_a_new_profile_receipt(self):
        for change in (dict(profile='cpu-vllm'), dict(profile='gpu'),
                       dict(gpu_admission={}), dict(cpu_device_probe={'accelerator_device_paths': ['/dev/kfd']})):
            with self.subTest(change=change), self.assertRaises(SandboxFailure):
                self.environment(observation() | change).execute({'command': 'reviewed'})
        for key, value in (('Memory', 512*1024**2), ('MemorySwap', -1),
                           ('DeviceRequests', [{}]), ('Runtime', 'nvidia'), ('Ulimits', [])):
            bad=observation();bad['isolation'][key]=value
            with self.subTest(key=key), self.assertRaises(SandboxFailure):
                self.environment(bad).execute({'command': 'reviewed'})


if __name__ == '__main__':
    unittest.main()
