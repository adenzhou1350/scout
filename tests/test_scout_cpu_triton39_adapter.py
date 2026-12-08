"""Offline compilation remains an explicit no-device, bounded CPU action."""

import copy
import hashlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_agent_sandbox_environment import (
    CPUSandboxEnvironment,
    SandboxFailure,
    cpu_isolation_matches,
    require_cpu_payload_preflight,
)

from tests.test_scout_cpu_vllm_environment import HEALTH, IMAGE, RESULT, SESSION

PROFILE = "cpu-triton39"
ISOLATION = RESULT["isolation"] | {
    "Ulimits": [{"Name": "fsize", "Soft": 1048576, "Hard": 1048576}],
    "Tmpfs": {
        "/work": "rw,nosuid,nodev,noexec,size=64m,mode=1777",
        "/tmp": "rw,nosuid,nodev,noexec,size=32m,mode=1777",
    },
}


class Triton39AdapterTests(unittest.TestCase):
    def environment(self, **changes):
        self.calls = []
        result = copy.deepcopy(
            RESULT | {"profile": PROFILE, "isolation": ISOLATION} | changes
        )

        def call(action, arguments):
            self.calls.append((action, arguments))
            return result

        return CPUSandboxEnvironment(
            call,
            session=SESSION | {"profile": PROFILE},
            health=HEALTH,
            profile=PROFILE,
            image=IMAGE,
            record=lambda *args: None,
            allowed_commands=["reviewed"],
            max_actions=1,
        )

    def test_nonzero_compiler_observation_keeps_original_budget_and_literal_scope(self):
        env = self.environment(exit_code=1, stdout="compiler rejected input\n")
        with self.assertRaises(ValueError):
            env.execute({"command": "unreviewed"})
        self.assertEqual(self.calls, [])
        self.assertEqual(env.execute({"command": "reviewed"})["returncode"], 1)
        self.assertEqual(
            env.serialize()["info"]["config"]["environment"]["profile"], PROFILE
        )
        with self.assertRaises(SandboxFailure):
            env.execute({"command": "reviewed"})
        self.assertEqual(len(self.calls), 1)

    def test_device_access_executable_scratch_and_weakened_limits_stop_receipt_acceptance(
        self,
    ):
        for change in (
            {"profile": "gpu"},
            {"profile": "cpu-cpp"},
            {"run_id": None},
            {"session_id": "d" * 24},
            {"gpu_admission": {}},
            {"cpu_device_probe": {}},
            {"isolation": ISOLATION | {"DeviceRequests": [{}]}},
            {"isolation": ISOLATION | {"Runtime": "nvidia"}},
            {"isolation": ISOLATION | {"MemorySwap": -1}},
            {"isolation": ISOLATION | {"Ulimits": []}},
            {"isolation": ISOLATION | {"Tmpfs": {}}},
            {
                "isolation": ISOLATION
                | {
                    "Tmpfs": ISOLATION["Tmpfs"]
                    | {"/tmp": "rw,nosuid,nodev,exec,size=32m,mode=1777"}
                }
            },
        ):
            with self.subTest(change=change):
                env = self.environment(**change)
                with self.assertRaises(SandboxFailure):
                    env.execute({"command": "reviewed"})
                self.assertTrue(env.uncertain)
                self.assertEqual(len(self.calls), 1)

    def test_preflight_requires_exact_compiler_profile_and_original_payload(self):
        payload = {"probe.py": b"reviewed source"}
        receipt = RESULT | {
            "profile": PROFILE,
            "isolation": ISOLATION,
            "command": "reviewed",
            "workspace_sha256": {
                n: hashlib.sha256(b).hexdigest() for n, b in payload.items()
            },
        }
        accepted = require_cpu_payload_preflight(
            payload, receipt, image=IMAGE, command="reviewed", profile=PROFILE
        )
        self.assertEqual(accepted["payload_sha256"], receipt["workspace_sha256"])
        self.assertFalse(cpu_isolation_matches(receipt))
        for changed in (payload | {"other.py": b"extra"}, {"probe.py": b"changed"}):
            with self.subTest(changed=changed), self.assertRaises(SandboxFailure):
                require_cpu_payload_preflight(
                    changed, receipt, image=IMAGE, command="reviewed", profile=PROFILE
                )

    def test_optional_compiler_image_is_not_inferred_from_default_cpu_health(self):
        for pin in (None, "latest", "sha256:" + "f" * 64):
            with self.subTest(pin=pin), self.assertRaises(ValueError):
                CPUSandboxEnvironment(
                    lambda *args: self.fail("must not dispatch"),
                    session=SESSION | {"profile": PROFILE},
                    health=HEALTH,
                    profile=PROFILE,
                    image=pin,
                    record=lambda *args: None,
                    allowed_commands=["reviewed"],
                )


if __name__ == "__main__":
    unittest.main()
