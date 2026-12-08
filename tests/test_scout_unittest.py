"""Real stdlib executions, not fabricated test result strings."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scout_unittest as observer  # noqa: E402 -- explicit sibling tool path


class ObserverTests(unittest.TestCase):
    def run_suite(self, suite, **kwargs):
        runner = observer.ObservedRunner(stream=io.StringIO(), **kwargs)
        result = runner.run(suite)
        return result, runner.observation

    def test_complete_parent_and_subtest_observations(self):
        class Subject(unittest.TestCase):
            def test_subtests(self):
                for n in (0, 1):
                    with self.subTest(n=n):
                        self.assertEqual(n, 0)

            def test_control(self):
                pass

        result, report = self.run_suite(unittest.defaultTestLoader.loadTestsFromTestCase(Subject))
        self.assertFalse(result.wasSuccessful())
        self.assertEqual(report["tests_run"], 2)
        self.assertFalse(report["was_successful"])
        self.assertEqual(len(report["failures"]), 1)
        self.assertEqual([e["outcome"] for e in report["events"] if e["action"] == "subtest"],
                         ["success", "failure"])
        self.assertEqual(sum(e["action"] == "start" for e in report["events"]), 2)
        self.assertEqual(sum(e["action"] == "stop" for e in report["events"]), 2)

    def test_fixture_error_has_no_invented_test_execution(self):
        class Subject(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise RuntimeError("fixture failed")

            def test_unreached(self):
                raise AssertionError("must not execute")

        _, report = self.run_suite(unittest.defaultTestLoader.loadTestsFromTestCase(Subject))
        self.assertEqual(report["tests_run"], 0)
        self.assertFalse(report["was_successful"])
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual([e["action"] for e in report["events"]], ["error"])

    def test_error_event_distinguishes_test_setup_teardown_and_cleanup(self):
        def fail():
            error = OSError(13, "private exception text")
            error.winerror = 145
            raise error

        class Subject(unittest.TestCase):
            def setUp(self):
                if self.phase == "setUp":
                    fail()
                if self.phase == "cleanup":
                    self.addCleanup(fail)

            def test_subject(self):
                self.ran = True
                if self.phase == "test":
                    fail()

            def tearDown(self):
                if self.phase == "tearDown":
                    fail()

        for phase in ("setUp", "test", "tearDown", "cleanup"):
            with self.subTest(phase=phase):
                subject = Subject("test_subject")
                subject.phase, subject.ran = phase, False
                result, report = self.run_suite(unittest.TestSuite([subject]))
                self.assertFalse(result.wasSuccessful())
                self.assertEqual(report["tests_run"], 1)
                self.assertEqual(len(report["errors"]), 1)
                event, = (e for e in report["events"] if e["action"] == "error")
                self.assertEqual(event["unittest_phase"], phase)
                self.assertEqual(event["exception_type"], "PermissionError")
                self.assertEqual(event["errno"], 13)
                self.assertEqual(event["winerror"], 145)
                self.assertNotIn("private exception text", json.dumps(report))
                self.assertEqual(subject.ran, phase != "setUp")

    def test_error_event_does_not_infer_phase_from_user_function_name(self):
        def _callCleanup():
            raise RuntimeError("private exception text")

        class Subject(unittest.TestCase):
            def test_subject(self):
                _callCleanup()

        _, report = self.run_suite(unittest.TestSuite([Subject("test_subject")]))
        event, = (e for e in report["events"] if e["action"] == "error")
        self.assertEqual(event["unittest_phase"], "test")
        self.assertEqual(event["exception_type"], "RuntimeError")
        self.assertNotIn("errno", event)
        self.assertNotIn("winerror", event)

    def test_class_fixture_phase_stays_unknown_without_case_dispatch(self):
        class Subject(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise RuntimeError("fixture failed")

            def test_unreached(self):
                raise AssertionError("must not execute")

        _, report = self.run_suite(unittest.defaultTestLoader.loadTestsFromTestCase(Subject))
        event, = (e for e in report["events"] if e["action"] == "error")
        self.assertEqual(event["unittest_phase"], "unknown")
        self.assertEqual(report["tests_run"], 0)

    def test_error_code_metadata_cannot_replace_the_original_error(self):
        class SubjectError(OSError):
            @property
            def winerror(self):
                raise RuntimeError("metadata accessor failed")

        errors = [SubjectError(13, "private exception text")]
        invalid = OSError("private exception text")
        invalid.errno = "private code"
        invalid.winerror = True
        errors.append(invalid)
        class Subject(unittest.TestCase):
            def test_subject(self):
                raise self.failure

        for error in errors:
            with self.subTest(error_type=type(error).__name__):
                subject = Subject("test_subject")
                subject.failure = error
                result, report = self.run_suite(unittest.TestSuite([subject]))
                self.assertEqual(len(result.errors), 1)
                event, = (e for e in report["events"] if e["action"] == "error")
                self.assertEqual(event["exception_type"], type(error).__name__)
                self.assertEqual(event["unittest_phase"], "test")
                self.assertNotIn("winerror", event)
                if error is invalid:
                    self.assertNotIn("errno", event)
                else:
                    self.assertEqual(event["errno"], 13)
                    self.assertEqual(event["unavailable_code_fields"], ["winerror"])
                self.assertNotIn("private", json.dumps(report))

    def test_skips_expected_failure_and_unexpected_success_are_retained(self):
        class Subject(unittest.TestCase):
            @unittest.skip("optional dependency absent")
            def test_skip(self):
                pass

            @unittest.expectedFailure
            def test_expected(self):
                self.fail("known")

            @unittest.expectedFailure
            def test_unexpected(self):
                pass

        _, report = self.run_suite(unittest.defaultTestLoader.loadTestsFromTestCase(Subject))
        self.assertEqual(report["tests_run"], 3)
        self.assertFalse(report["was_successful"])
        self.assertEqual(len(report["expected_failures"]), 1)
        self.assertEqual(len(report["unexpected_successes"]), 1)
        self.assertEqual(report["skips"][0]["reason"], "optional dependency absent")

    def test_duplicate_executions_are_not_deduplicated(self):
        class Subject(unittest.TestCase):
            def test_control(self):
                pass

        _, report = self.run_suite(unittest.TestSuite([Subject("test_control"), Subject("test_control")]))
        self.assertEqual(report["tests_run"], 2)
        self.assertEqual(sum(e["action"] == "success" for e in report["events"]), 2)

    def test_failfast_preserves_early_stop(self):
        class Subject(unittest.TestCase):
            def test_failed(self):
                self.fail("expected")

            def test_unreached(self):
                pass

        _, report = self.run_suite(unittest.defaultTestLoader.loadTestsFromTestCase(Subject), failfast=True)
        self.assertEqual(report["tests_run"], 1)
        self.assertTrue(report["stopped_early"])

    def test_keyboard_interrupt_does_not_produce_complete_observation(self):
        class Subject(unittest.TestCase):
            def test_interrupt(self):
                raise KeyboardInterrupt()

        runner = observer.ObservedRunner(stream=io.StringIO())
        runner.run(unittest.TestSuite())
        self.assertTrue(hasattr(runner, "observation"))
        with self.assertRaises(KeyboardInterrupt):
            runner.run(unittest.defaultTestLoader.loadTestsFromTestCase(Subject))
        self.assertFalse(hasattr(runner, "observation"))

    def test_cli_discovery_and_existing_report_protection(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "test_contract.py").write_text(
                "import unittest\nclass Contract(unittest.TestCase):\n"
                "    def test_ok(self): self.assertEqual(2 + 2, 4)\n", encoding="utf-8")
            report = root / "observation.json"
            command = [sys.executable, "-B", observer.__file__, "--report", str(report),
                       "discover", "-s", str(root)]
            env = dict(os.environ, CUDA_VISIBLE_DEVICES="", PYTHONDONTWRITEBYTECODE="1")
            first = subprocess.run(command, capture_output=True, text=True, timeout=10, env=env)
            self.assertEqual(first.returncode, 0, first.stderr)
            body = report.read_bytes()
            data = json.loads(body)
            self.assertEqual(data["tests_run"], 1)
            self.assertTrue(data["was_successful"])
            self.assertIn("Ran 1 test", first.stderr)
            second = subprocess.run(command, capture_output=True, text=True, timeout=10, env=env)
            self.assertNotEqual(second.returncode, 0)
            self.assertEqual(report.read_bytes(), body)

    def test_cli_keeps_standard_failfast_and_buffer_flags(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "test_contract.py").write_text(
                "import unittest\nclass Contract(unittest.TestCase):\n"
                "    def test_a(self): print('captured-only'); self.fail('real assertion')\n"
                "    def test_b(self): print('must not execute')\n", encoding="utf-8")
            report = root / "observation.json"
            command = [sys.executable, "-B", observer.__file__, "--report", str(report),
                       "discover", "-s", str(root), "-f", "-b"]
            child = subprocess.run(command, capture_output=True, text=True, timeout=10)
            self.assertEqual(child.returncode, 1, child.stderr)
            data = json.loads(report.read_bytes())
            self.assertEqual(data["tests_run"], 1)
            self.assertTrue(data["stopped_early"])
            self.assertEqual(len(data["failures"]), 1)
            native = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(root), "-f", "-b"],
                capture_output=True, text=True, timeout=10)
            self.assertEqual(native.returncode, 1)
            # Standard unittest mirrors buffered output on failure; it does not
            # discard it. Compare the real entry point, not an invented rule.
            self.assertEqual(child.stdout, native.stdout)
            self.assertIn("Stdout:\ncaptured-only", child.stdout)
            self.assertIn("captured-only", child.stderr)
            self.assertNotIn("must not execute", child.stdout + child.stderr)

    def test_cli_named_case_loads_from_reviewed_working_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "test_contract.py").write_text(
                "import unittest\nclass Contract(unittest.TestCase):\n"
                "    def test_ok(self): self.assertEqual(3 * 3, 9)\n", encoding="utf-8")
            name = "test_contract.Contract.test_ok"
            env = dict(os.environ, PYTHONPATH="", PYTHONDONTWRITEBYTECODE="1")
            native = subprocess.run([sys.executable, "-B", "-m", "unittest", name],
                                    cwd=root, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(native.returncode, 0, native.stderr)
            report = root / "observation.json"
            child = subprocess.run([sys.executable, "-B", observer.__file__, "--report", str(report), name],
                                   cwd=root, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(child.returncode, 0, child.stderr)
            data = json.loads(report.read_bytes())
            self.assertEqual(data["tests_run"], 1)
            self.assertTrue(data["was_successful"])
            self.assertEqual(data["events"], [{"action": action, "test": name}
                                              for action in ("start", "success", "stop")])

    def test_cli_does_not_restore_cwd_import_under_isolated_python(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "test_contract.py").write_text(
                "raise RuntimeError('cwd module must not import')\n", encoding="utf-8")
            native = subprocess.run([sys.executable, "-I", "-B", "-m", "unittest", "test_contract"],
                                    cwd=root, capture_output=True, text=True, timeout=10)
            report = root / "observation.json"
            child = subprocess.run(
                [sys.executable, "-I", "-B", observer.__file__, "--report", str(report), "test_contract"],
                cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(native.returncode, 1)
            self.assertEqual(child.returncode, 1)
            for result in (native, child):
                self.assertIn("No module named 'test_contract'", result.stderr)
                self.assertNotIn("cwd module must not import", result.stderr)
            self.assertFalse(json.loads(report.read_bytes())["was_successful"])

    def test_chunked_cli_retains_the_same_failures_and_subtest_events(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "test_contract.py").write_text(
                "import unittest\nclass Contract(unittest.TestCase):\n"
                "    def test_values(self):\n"
                "        for n in range(4):\n"
                "            with self.subTest(n=n): self.assertEqual(n, 0)\n", encoding="utf8")
            reports = []
            for name, extra in (("ordinary.json", []), ("chunks.json", ["--report-chunk-bytes", "256"])):
                report = root / name
                child = subprocess.run([sys.executable, "-B", observer.__file__, "--report", str(report),
                                        *extra, "discover", "-s", str(root)],
                                       capture_output=True, text=True, timeout=10)
                self.assertEqual(child.returncode, 1, child.stderr)
                reports.append(observer.read_observation(report))
            self.assertEqual(reports[0], reports[1])
            self.assertEqual(len([e for e in reports[1]["events"] if e["action"] == "subtest"]), 4)
            manifest = json.loads((root / "chunks.json").read_bytes())
            self.assertGreater(len(manifest["chunks"]), 1)
            self.assertTrue(all(part["bytes"] <= 256 for part in manifest["chunks"]))

    def test_chunk_collision_is_preserved_and_never_leaves_successful_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            report = root / "report.json"
            part = root / "report.json.part0000"
            part.write_bytes(b"earlier evidence")
            with report.open("x", encoding="utf8") as stream:
                with self.assertRaises(FileExistsError):
                    observer.write_observation(stream, {"format": "scout-unittest-observation-v1"}, chunk_bytes=32)
            self.assertEqual(part.read_bytes(), b"earlier evidence")
            self.assertEqual(report.read_bytes(), b"")

    def test_chunk_reader_rejects_changed_missing_or_reordered_parts(self):
        for alteration in ("changed", "missing", "path", "size", "digest", "order"):
            with self.subTest(alteration=alteration), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                report = root / "report.json"
                data = {"format": "scout-unittest-observation-v1", "events": ["a" * 128]}
                with report.open("x", encoding="utf8") as stream:
                    observer.write_observation(stream, data, chunk_bytes=64)
                manifest = json.loads(report.read_bytes())
                part = root / manifest["chunks"][0]["path"]
                if alteration == "changed":
                    part.write_bytes(b"changed")
                elif alteration == "missing":
                    part.unlink()
                elif alteration == "path":
                    manifest["chunks"][0]["path"] = "../private"
                elif alteration == "size":
                    manifest["bytes"] = 100_000_000
                elif alteration == "digest":
                    manifest["sha256"] = "0" * 64
                else:
                    manifest["chunks"].reverse()
                report.write_text(json.dumps(manifest))
                with self.assertRaises((ValueError, FileNotFoundError)):
                    observer.read_observation(report)

    def test_invalid_chunk_bounds_do_not_create_cli_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for value in ("0", "-1", "1048577"):
                report = root / (value + ".json")
                child = subprocess.run([sys.executable, "-B", observer.__file__, "--report", str(report),
                                        "--report-chunk-bytes", value],
                                       capture_output=True, text=True, timeout=10)
                self.assertEqual(child.returncode, 2)
                self.assertFalse(report.exists())

    def test_chunk_reader_rejects_a_smaller_read_budget(self):
        with tempfile.TemporaryDirectory() as temporary:
            report = Path(temporary) / "report.json"
            with report.open("x", encoding="utf8") as stream:
                observer.write_observation(stream, {"format": "scout-unittest-observation-v1"}, chunk_bytes=32)
            with self.assertRaises(ValueError):
                observer.read_observation(report, max_bytes=32)

    def test_too_many_chunks_fail_before_creating_any_part(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            report = root / "report.json"
            with report.open("x", encoding="utf8") as stream:
                with self.assertRaisesRegex(ValueError, "1024 parts"):
                    observer.write_observation(stream, {"events": ["x" * 2048]}, chunk_bytes=1)
            self.assertEqual(list(root.iterdir()), [report])
            self.assertEqual(report.read_bytes(), b"")


if __name__ == "__main__":
    unittest.main()
