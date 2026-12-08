"""Test dependencies grant neither an implicit image nor looser CPU isolation."""
import copy
import unittest

from tests import test_scout_cpu_cpp_environment as existing
from scout_agent_sandbox_environment import SandboxFailure


class CPU034TestAdapterTests(existing.CppEnvironmentTests):
    PROFILE = "cpu-vllm034-test"

    def test_previous_profiles_and_image_drift_do_not_supply_new_receipts(self):
        for change in (dict(profile="cpu-vllm034-cpp"), dict(profile="cpu-vllm214-cpp"),
                       dict(image="sha256:" + "e" * 64)):
            with self.subTest(change=change), self.assertRaises(SandboxFailure):
                self.environment(**change).execute({"command": "reviewed"})

    def test_test_tools_cannot_relax_compiler_boundaries(self):
        for key, value in (("Memory", 0), ("MemorySwap", -1), ("PidsLimit", 128),
                           ("NanoCpus", 2_000_000_000), ("NetworkMode", "host"),
                           ("ReadonlyRootfs", False), ("CapDrop", [])):
            isolation = copy.deepcopy(existing.ISOLATION)
            isolation[key] = value
            with self.subTest(key=key), self.assertRaises(SandboxFailure):
                self.environment(isolation=isolation).execute({"command": "reviewed"})


if __name__ == "__main__":
    unittest.main()
