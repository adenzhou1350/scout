"""Exercise the exported skill outside its checkout, including evidence drift."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = ROOT / "skill/oss-contributor"
SPEC = importlib.util.spec_from_file_location(
    "export_contributor_skill", ROOT / "scripts/export_contributor_skill.py"
)
exporter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exporter)


class ContributorSkillExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.destination = self.directory / "exported skill"
        self.cwd = self.directory / "unrelated project"
        self.cwd.mkdir()

    def fixture(self):
        source = self.directory / "source checkout"
        paths = ["LICENSE", *(f"skill/oss-contributor/{name}" for name in exporter.SKILL_FILES)]
        paths += [path.relative_to(ROOT).as_posix()
                  for path in (SKILL_ROOT / "knowledge/lessons").glob("*.json")]
        for relative in paths:
            target = source / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / relative).read_bytes())
        return source

    def cli(self, *arguments, expected=0):
        environment = dict(os.environ)
        environment.pop("PYTHONPATH", None)
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(self.destination / "scripts/contributor.py"), *arguments],
            cwd=self.cwd, env=environment, text=True, encoding="utf-8",
            capture_output=True, timeout=20,
        )
        self.assertEqual(result.returncode, expected, result.stderr or result.stdout)
        return json.loads(result.stdout) if expected == 0 else result

    def tree_bytes(self, directory):
        return {path.relative_to(directory).as_posix(): path.read_bytes()
                for path in directory.rglob("*") if path.is_file()}

    def test_exported_tools_work_from_unrelated_cwd_and_report_evidence_drift(self):
        # Only declared source files exist in this clean fixture. Commands run
        # outside both it and the export, so sibling checkout imports cannot help.
        result = exporter.export_skill(self.fixture(), self.destination)
        before = self.tree_bytes(self.destination)
        self.assertEqual(result["lessons"], len(list((SKILL_ROOT / "knowledge/lessons").glob("*.json"))))
        initialized = self.cli(
            "worklog", "init", "--run", "local task", "--objective", "Fix a binary write contract",
            "--source", "example/repo@abc123", "--workload", "typed buffer write", "--hardware", "CPU",
        )
        self.assertEqual(initialized["status"], "OPEN")
        evidence = self.cwd / "native output.txt"
        evidence.write_text("original test output\n", encoding="utf-8")
        command = "This is a recorded command, not a program to execute"
        recorded = self.cli(
            "worklog", "record", "--run", "local task", "--kind", "correctness",
            "--summary", "Focused contract regression", "--evidence", evidence.name,
            "--command", command,
        )
        entry = recorded["records"][0]
        self.assertEqual(entry["command"], command)
        self.assertEqual(entry["context"], {
            "source": "example/repo@abc123", "workload": "typed buffer write", "hardware": "CPU",
        })
        self.assertEqual(entry["evidence"], {
            "path": str(evidence.resolve()), "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
        })
        self.assertEqual(self.cli("worklog", "status", "--run", "local task")["evidence_checks"][0]["status"], "MATCH")
        self.cli("worklog", "record", "--run", "local task", "--kind", "decision",
                 "--status", "ACCEPT", "--summary", "Explicit owner judgment for this scoped bugfix")
        evidence.write_text("changed output\n", encoding="utf-8")
        changed = self.cli("worklog", "status", "--run", "local task")
        self.assertEqual(changed["evidence_checks"][0]["status"], "CHANGED")
        self.assertEqual(changed["status"], "ACCEPT")  # identity checks never replace the recorded judgment
        evidence.unlink()
        self.assertEqual(self.cli("worklog", "status", "--run", "local task")["evidence_checks"][0]["status"], "MISSING")
        matches = self.cli("knowledge", "search", "raw write bytearray memoryview traceback release")
        self.assertTrue(matches["matches"])
        first = matches["matches"][0]
        self.assertEqual(first["card"]["id"], "buffer-exporter-normalization-and-view-lifetime")
        self.assertTrue(Path(first["source"]).resolve().is_relative_to(self.destination.resolve()))
        self.assertEqual(first["card"], json.loads((SKILL_ROOT / "knowledge/lessons" / (first["card"]["id"] + ".json")).read_text(encoding="utf-8")))
        self.assertEqual(self.tree_bytes(self.destination), before)
        self.assertTrue((self.cwd / "local task/run.json").is_file())

    def test_allowlist_preserves_all_local_bytes_and_omits_runtime_and_extras(self):
        source = self.fixture()
        for relative in ("runs/private.json", "cache/private.bin", "scripts/extra.py",
                         "skill/oss-contributor/references/extra.md", "knowledge/community/private.json",
                         "knowledge/lessons/scout-only.json", "skill/oss-contributor/scout.json",
                         "skill/oss-contributor/secrets/backend.json"):
            path = source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("not for export", encoding="utf-8")
        script = source / "skill/oss-contributor/scripts/worklog.py"
        script.write_bytes(script.read_bytes() + b"\n# local uncommitted fixture change\n")
        with patch.object(exporter, "source_revision", return_value="a" * 40):
            exporter.export_skill(source, self.destination)
        expected = {name: (source / "skill/oss-contributor" / name).read_bytes() for name in exporter.SKILL_FILES}
        expected["LICENSE"] = (source / "LICENSE").read_bytes()
        expected.update({path.relative_to(source / "skill/oss-contributor").as_posix(): path.read_bytes()
                         for path in (source / "skill/oss-contributor/knowledge/lessons").glob("*.json")})
        actual = self.tree_bytes(self.destination)
        note = actual.pop("SOURCE.md").decode("utf-8")
        self.assertEqual(actual, expected)
        self.assertIn("a" * 40, note)
        self.assertIn("not an export of HEAD", note)
        self.assertNotIn(str(source), note)
        self.assertNotIn(str(source).replace("\\", "/"), note)
        for relative, content in expected.items():
            self.assertIn(f"`{relative}`", note)
            self.assertIn(hashlib.sha256(content).hexdigest(), note)

    def test_existing_destination_is_refused_without_any_change(self):
        self.destination.mkdir()
        marker = self.destination / "keep.txt"
        marker.write_bytes(b"existing data")
        with self.assertRaisesRegex(ValueError, "already exists"):
            exporter.export_skill(ROOT, self.destination)
        self.assertEqual(self.tree_bytes(self.destination), {"keep.txt": b"existing data"})

    def test_missing_required_reference_does_not_create_destination(self):
        source = self.fixture()
        for relative in ("LICENSE", "skill/oss-contributor/references/tools.md"):
            with self.subTest(missing=relative):
                path = source / relative
                original = path.read_bytes()
                path.unlink()
                try:
                    with self.assertRaisesRegex(ValueError, "required source file is missing"):
                        exporter.export_skill(source, self.destination)
                    self.assertFalse(self.destination.exists())
                finally:
                    path.write_bytes(original)

    def test_copy_failure_leaves_no_discoverable_skill_entry(self):
        original_open = Path.open
        failure_path = self.destination / "scripts/worklog.py"

        def fail_one_write(path, *args, **kwargs):
            if path == failure_path:
                raise OSError("simulated copy failure")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", fail_one_write):
            with self.assertRaisesRegex(OSError, "simulated copy failure"):
                exporter.export_skill(ROOT, self.destination)
        self.assertFalse((self.destination / "SKILL.md").exists())

    def test_revision_rejects_ancestor_and_ambient_repo_but_preserves_dirty_source(self):
        git = shutil.which("git")
        if git is None:
            self.skipTest("Git unavailable; export itself does not require it")
        source = self.fixture()
        hooks = self.directory / "empty hooks"
        hooks.mkdir()
        environment = {key: value for key, value in os.environ.items()
                       if not key.upper().startswith("GIT_")}

        def run_git(repo, *arguments):
            result = subprocess.run(
                [git, "-C", str(repo), "-c", "user.name=Skill export test",
                 "-c", "user.email=skill-export-test@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", f"core.hooksPath={hooks}", *arguments],
                env=environment, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        run_git(self.directory, "init", "--quiet")
        (self.directory / "marker.txt").write_text("parent repository", encoding="utf-8")
        run_git(self.directory, "add", "--", "marker.txt")
        run_git(self.directory, "commit", "--quiet", "-m", "Parent test source")
        parent_revision = run_git(self.directory, "rev-parse", "HEAD")
        self.assertIsNone(exporter.source_revision(source))
        self.assertEqual(exporter.source_revision(self.directory), parent_revision)

        redirected = {
            "GIT_DIR": str(self.directory / ".git"), "GIT_WORK_TREE": str(source),
            "GIT_COMMON_DIR": str(self.directory / ".git"),
            "GIT_INDEX_FILE": str(self.directory / ".git/index"),
        }
        with patch.dict(os.environ, redirected):
            self.assertIsNone(exporter.source_revision(source))

        run_git(source, "init", "--quiet")
        run_git(source, "add", "--", "skill/oss-contributor/scripts/worklog.py")
        run_git(source, "commit", "--quiet", "-m", "Selected test source")
        revision = run_git(source, "rev-parse", "HEAD")
        self.assertNotEqual(revision, parent_revision)
        script = source / "skill/oss-contributor/scripts/worklog.py"
        script.write_bytes(script.read_bytes() + b"\n# tracked local change after HEAD\n")
        with patch.dict(os.environ, redirected):
            result = exporter.export_skill(source, self.destination)
        self.assertEqual(result["source_revision"], revision)
        self.assertEqual((self.destination / "scripts/worklog.py").read_bytes(), script.read_bytes())
        note = (self.destination / "SOURCE.md").read_text(encoding="utf-8")
        self.assertIn(revision, note)
        self.assertNotIn(parent_revision, note)
        self.assertIn(hashlib.sha256(script.read_bytes()).hexdigest(), note)

    def test_linked_lesson_is_not_copied(self):
        source = self.fixture()
        external = self.directory / "private.json"
        external.write_text("private", encoding="utf-8")
        link = source / "skill/oss-contributor/knowledge/lessons/linked.json"
        try:
            link.symlink_to(external)
        except OSError as error:
            self.skipTest(f"file symlinks unavailable: {error}")
        with self.assertRaisesRegex(ValueError, "source escapes|linked source"):
            exporter.export_skill(source, self.destination)
        self.assertFalse(self.destination.exists())

    def test_exporter_cli_is_standalone_and_git_is_optional(self):
        source = self.fixture()
        with patch.object(exporter.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(exporter.source_revision(source))
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "scripts/export_contributor_skill.py"),
             "--source-root", str(source), "--dest", str(self.destination)],
            cwd=self.cwd, text=True, encoding="utf-8", capture_output=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertIsNone(output["source_revision"])
        self.assertEqual(output["files"], len(self.tree_bytes(self.destination)))


if __name__ == "__main__":
    unittest.main()
