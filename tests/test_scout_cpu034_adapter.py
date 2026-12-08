"""A new application image must retain compiler isolation and explicit identity."""
import copy
import unittest

from tests import test_scout_cpu_cpp_environment as existing
from scout_agent_sandbox_environment import SandboxFailure


class CPU034AdapterTests(existing.CppEnvironmentTests):
    PROFILE = "cpu-vllm034-cpp"

    def test_previous_profiles_and_image_drift_cannot_supply_new_receipts(self):
        for change in (dict(profile="cpu-vllm214-cpp"), dict(profile="cpu-cpp"),
                       dict(image="sha256:" + "e" * 64)):
            with self.subTest(change=change), self.assertRaises(SandboxFailure):
                self.environment(**change).execute({"command": "reviewed"})

    def test_all_compiler_boundaries_remain_exact(self):
        for key, value in (("Memory", 0), ("MemorySwap", -1), ("PidsLimit", 128),
                           ("NanoCpus", 2_000_000_000), ("NetworkMode", "host"),
                           ("ReadonlyRootfs", False), ("CapDrop", [])):
            isolation = copy.deepcopy(existing.ISOLATION)
            isolation[key] = value
            with self.subTest(key=key), self.assertRaises(SandboxFailure):
                self.environment(isolation=isolation).execute({"command": "reviewed"})


if __name__ == "__main__":
    unittest.main()
