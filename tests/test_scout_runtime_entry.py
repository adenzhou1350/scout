"""Real subprocess startup controls; no provider or production process."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ENTRY = Path(__file__).resolve().parents[1] / "scripts/scout_runtime_entry.py"


class RuntimeEntryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.library = self.root / "library"
        self.library.mkdir()
        body = ("import json,os\nfrom pathlib import Path\n"
                "def main(argv):\n"
                " Path(argv[0]).write_text(json.dumps({'argv':argv,'token_present':'GH_TOKEN' in os.environ}))\n"
                " return 7\n")
        (self.library / "kimi_scout.py").write_text(body)
        (self.library / "kimi_scout_research.py").write_text("VALUE=1\n")
        self.plan = dict(library=str(self.library), proof=str(self.root / "proof.json"),
                         source_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                        for p in self.library.glob("*.py")},
                         argv=[str(self.root / "main.json"), "--unicode", "中文 with spaces", ""],
                         github_token_file=str(self.root / "missing-token"))

    def run_entry(self, preflight=False, proof_directory=None):
        config = self.root / "plan.json"
        config.write_text(json.dumps(self.plan), encoding="utf8")
        return subprocess.run([sys.executable, "-I", "-B", str(ENTRY), "--plan", str(config)]
                              + (["--preflight"] if preflight else [])
                              + (["--proof-directory", str(proof_directory)]
                                 if proof_directory is not None else []),
                              capture_output=True, text=True, timeout=10)

    def require_knowledge(self):
        helper = self.library / "knowledge_notes.py"
        helper.write_bytes((ENTRY.parent / helper.name).read_bytes())
        self.plan["source_sha256"][helper.name] = hashlib.sha256(helper.read_bytes()).hexdigest()
        self.plan["require_knowledge_library"] = True
        return self.root / "knowledge" / "lessons"

    def add_card(self, directory, lesson="Reviewed scope, not a readiness verdict"):
        directory.mkdir(parents=True, exist_ok=True)
        card = dict(id="sample-card", title="Sample lesson", applies_when="A test fixture",
                    lesson=lesson, avoid_when="Outside the fixture", status="hypothesis",
                    evidence=[dict(url="https://github.com/owner/project/issues/1",
                                   note="Synthetic public citation")])
        (directory / "sample-card.json").write_text(json.dumps(card))

    def test_required_knowledge_is_checked_before_run_and_proof(self):
        self.require_knowledge()
        for preflight in (True, False):
            with self.subTest(preflight=preflight):
                self.plan["proof"] = str(self.root / f"proof-{preflight}.json")
                result = self.run_entry(preflight=preflight)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("required knowledge library unavailable", result.stderr)
                self.assertNotIn("missing-token", result.stderr)
                self.assertFalse(Path(self.plan["proof"]).exists())
                self.assertFalse((self.root / "main.json").exists())

    def test_required_library_rejects_empty_or_invalid_cards(self):
        directory = self.require_knowledge()
        directory.mkdir(parents=True)
        result = self.run_entry(preflight=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("required knowledge library is empty", result.stderr)
        (directory / "broken.json").write_text("{broken")
        result = self.run_entry(preflight=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("required knowledge library unavailable", result.stderr)
        self.assertFalse(Path(self.plan["proof"]).exists())

    def test_required_library_observes_the_real_default_reader(self):
        directory = self.require_knowledge()
        self.add_card(directory)
        result = self.run_entry(preflight=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        observed = json.loads(Path(self.plan["proof"]).read_text())["knowledge_library"]
        self.assertEqual(Path(observed["directory"]), directory.resolve())
        self.assertEqual(observed["count"], 1)
        self.assertEqual(len(observed["content_sha256"]), 64)
        self.assertFalse((self.root / "main.json").exists())

    def test_reviewed_card_updates_need_no_new_startup_plan_hash(self):
        directory = self.require_knowledge()
        self.add_card(directory)
        first = self.run_entry(preflight=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        before = json.loads(Path(self.plan["proof"]).read_text())["knowledge_library"]
        self.add_card(directory, lesson="A later reviewed evidence update")
        self.plan["proof"] = str(self.root / "updated-proof.json")
        token = self.root / "token"
        token.write_text("synthetic-private-fixture-token")
        self.plan["github_token_file"] = str(token)
        second = self.run_entry()
        self.assertEqual(second.returncode, 7, second.stderr)
        after = json.loads(Path(self.plan["proof"]).read_text())["knowledge_library"]
        self.assertNotEqual(before["content_sha256"], after["content_sha256"])
        self.assertEqual(after["count"], 1)
        self.assertTrue((self.root / "main.json").exists())

    def test_library_observation_ignores_json_formatting(self):
        directory = self.require_knowledge()
        self.add_card(directory)
        first = self.run_entry(preflight=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        before = json.loads(Path(self.plan["proof"]).read_text())["knowledge_library"]
        card = directory / "sample-card.json"
        card.write_text(json.dumps(json.loads(card.read_text()), indent=4, sort_keys=True))
        self.plan["proof"] = str(self.root / "reformatted-proof.json")
        second = self.run_entry(preflight=True)
        self.assertEqual(second.returncode, 0, second.stderr)
        after = json.loads(Path(self.plan["proof"]).read_text())["knowledge_library"]
        self.assertEqual(before["content_sha256"], after["content_sha256"])

    def test_required_library_needs_its_reviewed_reader_hash(self):
        self.plan["require_knowledge_library"] = True
        result = self.run_entry(preflight=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("knowledge library requires its reviewed reader hash", result.stderr)
        self.assertFalse(Path(self.plan["proof"]).exists())

    def test_knowledge_requirement_is_boolean(self):
        for value in ("true", 1, None):
            with self.subTest(value=value):
                self.plan["require_knowledge_library"] = value
                result = self.run_entry(preflight=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("require_knowledge_library must be a boolean", result.stderr)
                self.assertFalse(Path(self.plan["proof"]).exists())

    def test_preflight_writes_only_fresh_proof_and_does_not_read_credentials_or_run(self):
        result = self.run_entry(preflight=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        proof = json.loads(Path(self.plan["proof"]).read_text())
        self.assertTrue(proof["preflight"])
        self.assertFalse(proof["cli_arguments_checked"])
        self.assertEqual(proof["argv"], self.plan["argv"])
        self.assertFalse((self.root / "main.json").exists())
        self.assertFalse((self.root / "missing-token").exists())

    def use_real_cli_library(self):
        for source in ENTRY.parent.glob("*.py"):
            shutil.copyfile(source, self.library / source.name)
        self.plan["source_sha256"] = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in self.library.glob("*.py")
        }
        self.plan["argv"] = [
            "--root", str(self.root / "never-created-queue"), "run",
            "--kimi-python", sys.executable,
            "--openai-backend-config", str(self.root / "unreadable-config.json"),
            "--concurrency", "17", "--max-jobs", "17", "--token-budget", "0",
            "--output-tokens", "8192", "--poll-seconds", "300", "--once",
        ]

    def test_real_cli_preflight_checks_bounded_batch_without_reading_private_inputs(self):
        self.use_real_cli_library()
        result = self.run_entry(preflight=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        proof = json.loads(Path(self.plan["proof"]).read_text())
        self.assertTrue(proof["cli_arguments_checked"])
        self.assertFalse((self.root / "never-created-queue").exists())
        self.assertFalse((self.root / "unreadable-config.json").exists())
        self.assertFalse((self.root / "missing-token").exists())

    def test_real_cli_preflight_rejects_invalid_budget_and_mode_before_proof(self):
        self.use_real_cli_library()
        valid = list(self.plan["argv"])
        invalid_poll = list(valid)
        invalid_poll[invalid_poll.index("--poll-seconds") + 1] = "1"
        for args, error in (
            (invalid_poll, "invalid budget; keep trials bounded"),
            (valid + ["--research", str(self.root / "unreadable-research.json")],
             "research is continuous; use --hours or stop, not --once"),
        ):
            with self.subTest(error=error):
                self.plan["argv"] = args
                result = self.run_entry(preflight=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertFalse(Path(self.plan["proof"]).exists())
                self.assertFalse((self.root / "never-created-queue").exists())
                self.assertFalse((self.root / "unreadable-config.json").exists())

    def test_existing_proof_is_never_overwritten_or_used_to_start(self):
        Path(self.plan["proof"]).write_bytes(b"old live provenance")
        result = self.run_entry(preflight=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(Path(self.plan["proof"]).read_bytes(), b"old live provenance")
        self.assertFalse((self.root / "main.json").exists())

    def test_repeated_preflight_keeps_history_and_never_starts_or_reads_token(self):
        previous = Path(self.plan["proof"])
        previous.write_bytes(b"old live provenance")
        directory = self.root / "startup-proofs"
        directory.mkdir()
        original = json.dumps(self.plan, sort_keys=True)
        for _ in range(2):
            result = self.run_entry(preflight=True, proof_directory=directory)
            self.assertEqual(result.returncode, 0, result.stderr)
        proofs = list(directory.glob("startup-*.json"))
        self.assertEqual(len(proofs), 2)
        for path in proofs:
            observed = json.loads(path.read_text())
            self.assertTrue(observed["preflight"])
            self.assertEqual(observed["argv"], self.plan["argv"])
            self.assertEqual(observed["source_sha256"], self.plan["source_sha256"])
        self.assertEqual(previous.read_bytes(), b"old live provenance")
        self.assertEqual(json.dumps(self.plan, sort_keys=True), original)
        self.assertFalse((self.root / "main.json").exists())
        self.assertFalse((self.root / "missing-token").exists())

    def test_fresh_proof_run_keeps_exit_status_arguments_and_token_flow(self):
        token = self.root / "token"
        token.write_text("synthetic-private-fixture-token")
        self.plan["github_token_file"] = str(token)
        directory = self.root / "startup-proofs"
        directory.mkdir()
        for _ in range(2):
            result = self.run_entry(proof_directory=directory)
            self.assertEqual(result.returncode, 7, result.stderr)
            self.assertNotIn(token.read_text(), result.stdout + result.stderr)
        self.assertEqual(len(list(directory.glob("startup-*.json"))), 2)
        output = json.loads((self.root / "main.json").read_text())
        self.assertEqual(output["argv"], self.plan["argv"])
        self.assertTrue(output["token_present"])
        self.assertFalse(Path(self.plan["proof"]).exists())

    def test_proof_directory_requires_an_existing_absolute_directory(self):
        file = self.root / "not-a-directory"
        file.write_text("preserved")
        for directory in ("relative", self.root / "absent", file):
            with self.subTest(directory=directory):
                result = self.run_entry(preflight=True, proof_directory=directory)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("existing absolute proof directory", result.stderr)
                self.assertFalse(Path(self.plan["proof"]).exists())
                self.assertFalse((self.root / "main.json").exists())
        self.assertEqual(file.read_text(), "preserved")

    def test_http_preflight_checks_reviewed_transport_without_reading_config(self):
        backend = self.library / "scout_openai_backend.py"
        config = str(self.root / "unreadable-http-config.json")
        self.plan["argv"] += ["--openai-backend-config=" + config]
        backend.write_text("def check_http_backend_dependency():\n    return None\n")
        self.plan["source_sha256"][backend.name] = hashlib.sha256(backend.read_bytes()).hexdigest()
        result = self.run_entry(preflight=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        proof = json.loads(Path(self.plan["proof"]).read_text())
        self.assertTrue(proof["http_backend_dependency_checked"])
        self.assertEqual(Path(proof["interpreter"]).resolve(), Path(sys.executable).resolve())
        self.assertFalse((self.root / "main.json").exists())

    def test_http_preflight_refuses_unpinned_or_unavailable_transport(self):
        self.plan["argv"] += ["--openai-backend-config", str(self.root / "config.json")]
        result = self.run_entry(preflight=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("HTTP backend requires its reviewed source hash", result.stderr)
        backend = self.library / "scout_openai_backend.py"
        backend.write_text("def check_http_backend_dependency():\n"
                           "    raise ValueError('missing_http_backend_dependency')\n")
        self.plan["source_sha256"][backend.name] = hashlib.sha256(backend.read_bytes()).hexdigest()
        result = self.run_entry(preflight=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing_http_backend_dependency", result.stderr)
        self.assertFalse(Path(self.plan["proof"]).exists())
        self.assertFalse((self.root / "main.json").exists())

    def test_changed_code_stops_before_import_side_effects_and_proof(self):
        (self.library / "kimi_scout.py").write_text("raise AssertionError('IMPORTED')\n")
        result = self.run_entry(preflight=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("AssertionError", result.stderr)
        self.assertIn("source identity changed", result.stderr)
        self.assertFalse(Path(self.plan["proof"]).exists())

    def test_run_preserves_argv_exit_status_and_uses_only_explicit_token_file(self):
        token = self.root / "token"
        token.write_text("synthetic-private-fixture-token")
        self.plan["github_token_file"] = str(token)
        result = self.run_entry()
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertNotIn(token.read_text(), result.stdout + result.stderr)
        output = json.loads((self.root / "main.json").read_text())
        self.assertEqual(output["argv"], self.plan["argv"])
        self.assertTrue(output["token_present"])

    def test_bad_manifest_cannot_escape_library_or_start_main(self):
        self.plan["source_sha256"]["../foreign.py"] = "a" * 64
        result = self.run_entry(preflight=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(Path(self.plan["proof"]).exists())


if __name__ == "__main__":
    unittest.main()
