"""New interpreter remains an explicit CPU profile, not a default upgrade."""

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_agent_sandbox_environment import (
    CPUSandboxEnvironment,
    SandboxFailure,
    cpu_isolation_matches,
)
from test_scout_agent_sandbox_environment import HEALTH, IMAGE, RESULT


def observation():
    result = copy.deepcopy(RESULT)
    result.update(
        profile="cpu-py314",
        session_id="b" * 24,
        run_id="c" * 24,
        cpu_device_probe={"accelerator_device_paths": []},
    )
    result["isolation"].update(
        Memory=2048 * 1024**2,
        MemorySwap=2048 * 1024**2,
        Runtime="runc",
        DeviceRequests=None,
        DeviceCgroupRules=None,
        Ulimits=[{"Name": "fsize", "Soft": 1048576, "Hard": 1048576}],
    )
    return result


class Python314AdapterTests(unittest.TestCase):
    def environment(self, result, *, image=IMAGE):
        return CPUSandboxEnvironment(
            lambda *args: copy.deepcopy(result),
            session={"id": "b" * 24, "profile": "cpu-py314", "image_id": IMAGE},
            health=HEALTH,
            record=lambda *args: None,
            allowed_commands=["echo hello"],
            profile="cpu-py314",
            image=image,
        )

    def test_exact_cpu_receipt_works_with_explicit_pin(self):
        result = observation()
        self.assertTrue(cpu_isolation_matches(result, profile="cpu-py314"))
        self.assertEqual(
            self.environment(result).execute({"command": "echo hello"})["returncode"], 0
        )
        for image in (None, "mutable:latest", "sha256:" + "d" * 64):
            with self.subTest(image=image), self.assertRaises(ValueError):
                self.environment(result, image=image)

    def test_weakened_isolation_or_wrong_session_is_not_accepted(self):
        for key, value in [
            ("Runtime", "nvidia"),
            ("Memory", 512 * 1024**2),
            ("MemorySwap", -1),
            ("DeviceRequests", [{}]),
            ("Ulimits", []),
            ("Ulimits", [{"Name": "fsize", "Soft": 1048576, "Hard": -1}]),
        ]:
            bad = observation()
            bad["isolation"][key] = value
            with self.subTest(key=key), self.assertRaises(SandboxFailure):
                self.environment(bad).execute({"command": "echo hello"})
        for key, value in [
            ("session_id", "d" * 24),
            ("run_id", None),
            ("cpu_device_probe", {"accelerator_device_paths": ["/dev/nvidia0"]}),
        ]:
            bad = observation()
            bad[key] = value
            with self.subTest(key=key), self.assertRaises(SandboxFailure):
                self.environment(bad).execute({"command": "echo hello"})


if __name__ == "__main__":
    unittest.main()
