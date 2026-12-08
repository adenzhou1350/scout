"""Compiler availability does not grant implicit profiles or unbounded actions."""
import copy
import hashlib
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_agent_sandbox_environment import (
    CPUSandboxEnvironment, SandboxFailure, cpu_isolation_matches,
    require_cpu_payload_preflight,
)
from tests.test_scout_cpu_vllm_environment import HEALTH, IMAGE, RESULT, SESSION

ISOLATION = RESULT["isolation"] | {
    "Ulimits": [dict(Name="fsize", Soft=16777216, Hard=16777216)],
    "Tmpfs": {"/work": "rw,nosuid,nodev,noexec,size=64m,mode=1777",
              "/tmp": "rw,nosuid,nodev,exec,size=128m,mode=1777"},
}


class CppEnvironmentTests(unittest.TestCase):
    PROFILE = "cpu-cpp"

    def environment(self, **changes):
        self.calls = []
        result = copy.deepcopy(RESULT | dict(profile=self.PROFILE, isolation=ISOLATION) | changes)

        def call(action, args):
            self.calls.append((action, args))
            return result

        return CPUSandboxEnvironment(call, session=SESSION | dict(profile=self.PROFILE),
            health=HEALTH, profile=self.PROFILE, image=IMAGE, record=lambda *args: None,
            allowed_commands=["reviewed"], max_actions=1)

    def test_explicit_profile_preserves_pin_and_budget_and_nonzero_result(self):
        env = self.environment(exit_code=7)
        self.assertEqual(env.execute({"command": "reviewed"})["returncode"], 7)
        saved = env.serialize()["info"]["config"]["environment"]
        self.assertEqual((saved["profile"], saved["image"]), (self.PROFILE, IMAGE))
        self.assertFalse(saved["dynamic_commands"])
        with self.assertRaises(SandboxFailure):
            env.execute({"command": "reviewed"})
        self.assertEqual(len(self.calls), 1)

    def test_other_profiles_missing_mounts_and_relaxed_limits_cannot_pass(self):
        for change in (dict(profile="cpu-vllm"), dict(profile="gpu"),
                dict(run_id=None), dict(session_id="d"*24), dict(cpu_device_probe={}),
                dict(isolation=None), dict(isolation={}),
                dict(gpu_admission={}), dict(isolation=ISOLATION | dict(Runtime="nvidia")),
                dict(isolation=ISOLATION | dict(DeviceRequests=[{}])),
                dict(isolation=ISOLATION | dict(Ulimits=[])),
                dict(isolation=ISOLATION | dict(Tmpfs={})),
                dict(isolation=ISOLATION | dict(Tmpfs=ISOLATION["Tmpfs"] | {"/work": "rw,exec"})),
                dict(isolation=ISOLATION | dict(Tmpfs=ISOLATION["Tmpfs"] | {"/tmp": "rw,noexec"}))):
            with self.subTest(change=change):
                env = self.environment(**change)
                with self.assertRaises(SandboxFailure):
                    env.execute({"command": "reviewed"})
                self.assertTrue(env.uncertain)
                self.assertEqual(len(self.calls), 1)

    def test_preflight_requires_explicit_profile_and_retains_input_identity(self):
        payload = {"probe.cpp": b"int main(){return 0;}"}
        receipt = RESULT | dict(profile=self.PROFILE, isolation=ISOLATION,
            command="reviewed", workspace_sha256={
                n: hashlib.sha256(b).hexdigest() for n, b in payload.items()})
        accepted = require_cpu_payload_preflight(payload, receipt, image=IMAGE,
            command="reviewed", profile=self.PROFILE)
        self.assertEqual(accepted["profile"], self.PROFILE)
        self.assertFalse(cpu_isolation_matches(receipt))
        with self.assertRaises(SandboxFailure):
            require_cpu_payload_preflight(payload, receipt, image=IMAGE, command="reviewed")

    def test_compiler_profile_does_not_admit_an_unreviewed_command(self):
        env = self.environment()
        with self.assertRaises(ValueError):
            env.execute({"command": "other"})
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
