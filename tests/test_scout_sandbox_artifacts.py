"""Owner artifact recovery must not execute, retry or relabel a stopped agent."""
import base64
import copy
import hashlib
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_agent_sandbox_environment import read_persisted_files, SandboxFailure


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.body = b"def answer():\n    return 42\n"
        self.path = "project/source.py"
        self.result = dict(status="completed", workspace_persisted=True,
            container_removed=True, oom_killed=False, exit_code=1,
            session_id="a" * 24, run_id="b" * 24,
            persisted_workspace_sha256={self.path: hashlib.sha256(self.body).hexdigest()})
        self.call = Mock(return_value={"path": self.path,
            "content_base64": base64.b64encode(self.body).decode()})

    def test_recovers_failed_test_workspace_as_bytes_without_execution_or_verdict(self):
        before = copy.deepcopy(self.result)
        self.assertEqual(read_persisted_files(self.call, self.result, [self.path]), {self.path: self.body})
        self.call.assert_called_once_with("files", {"session_id": "a" * 24, "path": self.path})
        self.assertEqual(self.result, before)
        self.assertNotIn("Submitted", self.result.values())

    def test_rejects_unknown_unpersisted_live_or_oom_result_before_read(self):
        for change in ({"status": "started"}, {"container_removed": False},
                       {"workspace_persisted": False}, {"oom_killed": True},
                       {"session_id": "other-host"}, {"run_id": ""}):
            with self.subTest(change=change), self.assertRaises(SandboxFailure):
                read_persisted_files(self.call, {**self.result, **change}, [self.path])
        self.call.assert_not_called()

    def test_rejects_unrecorded_and_escaping_paths_before_read(self):
        for name in ("missing.py", "../secret", "/etc/passwd", "a\\b", "a//b"):
            result = {**self.result, "persisted_workspace_sha256": {name: "a" * 64}}
            if name == "missing.py":
                result = self.result
            with self.subTest(name=name), self.assertRaises((ValueError, SandboxFailure)):
                read_persisted_files(self.call, result, [name])
        self.call.assert_not_called()

    def test_rejects_missing_hashes_without_trusting_stdout_or_old_input_hashes(self):
        result = {k: v for k, v in self.result.items() if k != "persisted_workspace_sha256"}
        result.update(stdout=self.body.decode(), workspace_sha256=self.result["persisted_workspace_sha256"])
        with self.assertRaises(SandboxFailure):
            read_persisted_files(self.call, result, [self.path])
        self.call.assert_not_called()

    def test_rejects_changed_content_and_wrong_response_path(self):
        for change in ({"content_base64": base64.b64encode(b"changed").decode()},
                       {"path": "another/source.py"}):
            self.call.return_value.update(change)
            with self.subTest(change=change), self.assertRaises(SandboxFailure):
                read_persisted_files(self.call, self.result, [self.path])

    def test_rejects_malformed_or_oversized_base64(self):
        for encoded in ("!not-base64!", "中", "A" * 1398105):
            self.call.return_value["content_base64"] = encoded
            with self.subTest(size=len(encoded)), self.assertRaises(SandboxFailure):
                read_persisted_files(self.call, self.result, [self.path])

    def test_rejects_duplicate_empty_or_excessive_selections(self):
        for paths in ([], [self.path, self.path], self.path, [None], [str(n) for n in range(65)]):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                read_persisted_files(self.call, self.result, paths)
        self.call.assert_not_called()

    def test_transport_failure_is_not_retried_or_filled_from_logs(self):
        self.call.side_effect = TimeoutError("inspect same session")
        with self.assertRaises(TimeoutError):
            read_persisted_files(self.call, self.result, [self.path])
        self.assertEqual(self.call.call_count, 1)

    def test_empty_regular_file_can_be_exported(self):
        self.result["persisted_workspace_sha256"][self.path] = hashlib.sha256(b"").hexdigest()
        self.call.return_value["content_base64"] = ""
        self.assertEqual(read_persisted_files(self.call, self.result, [self.path]), {self.path: b""})


if __name__ == "__main__":
    unittest.main()
