"""Optional GCS software does not grant network, GPU or arbitrary actions."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_agent_sandbox_environment import CPUSandboxEnvironment, SandboxFailure
from test_scout_cpu_vllm_environment import HEALTH, IMAGE, RESULT, SESSION

GCS_ISOLATION = RESULT["isolation"] | {"Ulimits": [dict(Name="fsize", Soft=33554432, Hard=33554432)]}


class GCSAdapterTests(unittest.TestCase):
    def environment(self, **changes):
        self.calls = []
        result = copy.deepcopy(RESULT | dict(profile="cpu-gcs", isolation=GCS_ISOLATION) | changes)
        def call(action, args):
            self.calls.append((action, args))
            return result
        return CPUSandboxEnvironment(call, session=SESSION | dict(profile="cpu-gcs"),
            health=HEALTH, profile="cpu-gcs", image=IMAGE, record=lambda *args: None,
            allowed_commands=["reviewed"], max_actions=1)

    def test_explicit_gcs_profile_keeps_image_and_action_limit(self):
        env = self.environment()
        self.assertEqual(env.execute({"command": "reviewed"})["returncode"], 0)
        saved = env.serialize()["info"]["config"]["environment"]
        self.assertEqual((saved["profile"], saved["image"]), ("cpu-gcs", IMAGE))
        self.assertFalse(saved["dynamic_commands"])
        with self.assertRaises(SandboxFailure):
            env.execute({"command": "reviewed"})
        self.assertEqual(len(self.calls), 1)

    def test_gcs_cannot_accept_other_profile_or_unguarded_device_receipt(self):
        for change in (dict(profile="cpu-vllm"), dict(profile="gpu"), dict(run_id=None),
                       dict(session_id="d" * 24), dict(cpu_device_probe={}),
                       dict(isolation=GCS_ISOLATION | dict(DeviceRequests=[{}])),
                       dict(isolation=GCS_ISOLATION | dict(Runtime="nvidia")),
                       dict(isolation=GCS_ISOLATION | dict(NetworkMode="host")),
                       dict(isolation=GCS_ISOLATION | dict(Ulimits=[])),
                       dict(isolation=GCS_ISOLATION | dict(Ulimits=[dict(Name="fsize", Soft=1048576, Hard=1048576)]))):
            with self.subTest(change=change):
                env = self.environment(**change)
                with self.assertRaises(SandboxFailure):
                    env.execute({"command": "reviewed"})
                self.assertTrue(env.uncertain)

    def test_unreviewed_command_is_not_admitted_by_gcs_software(self):
        env = self.environment()
        with self.assertRaises(ValueError):
            env.execute({"command": "unreviewed"})
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
