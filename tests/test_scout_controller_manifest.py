"""An admitted target does not establish that its controller can consume inputs."""
import copy
import hashlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_agent_sandbox_environment import (
    SandboxFailure,
    require_cpu_payload_preflight,
)
from test_scout_agent_sandbox_environment import IMAGE, RESULT


class ManifestTests(unittest.TestCase):
    def check(self, payload, *, required="protected.json"):
        result = copy.deepcopy(RESULT)
        result.update(
            session_id="b" * 24,
            run_id="c" * 24,
            command="python3 -B probe.py",
            workspace_sha256={n: hashlib.sha256(b).hexdigest() for n, b in payload.items()},
        )
        return require_cpu_payload_preflight(
            payload, result, image=IMAGE, command=result["command"], controller_manifest=required
        )

    def test_controller_contract_is_optional_for_existing_callers(self):
        self.check({"probe.py": b"print('hello')"}, required=None)
        with self.assertRaisesRegex(SandboxFailure, "manifest is missing"):
            self.check({"probe.py": b"print('hello')"})

    def test_exact_other_inputs_are_bound_without_mutating_payload(self):
        payload = {"probe.py": b"print('hello')", "source/mod.py": b"answer = 42\n"}
        hashes = {n: hashlib.sha256(b).hexdigest() for n, b in payload.items()}
        payload["protected.json"] = json.dumps(hashes).encode()
        before = copy.deepcopy(payload)
        result = self.check(payload)
        self.assertEqual(payload, before)
        self.assertEqual(set(result["payload_sha256"]), set(payload))

    def test_missing_extra_changed_or_self_reference_is_rejected(self):
        body = b"print('hello')"
        digest = hashlib.sha256(body).hexdigest()
        for wrong in (
            {},
            {"probe.py": "0" * 64},
            {"probe.py": digest, "extra.py": digest},
            {"probe.py": digest, "protected.json": digest},
            [],
        ):
            with self.subTest(wrong=wrong), self.assertRaises(SandboxFailure):
                self.check({"probe.py": body, "protected.json": json.dumps(wrong).encode()})
        for wrong in (b"not JSON", b"\xff"):
            with self.subTest(wrong=wrong), self.assertRaises(SandboxFailure):
                self.check({"probe.py": body, "protected.json": wrong})


if __name__ == "__main__":
    unittest.main()
