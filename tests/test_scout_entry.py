"""Run the public Scout entry against private, empty local state only."""

from contextlib import redirect_stderr
import importlib.util
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import URLError
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "scout.py"
LEGACY = ROOT / "scripts/kimi_scout.py"
sys.path.insert(0, str(LEGACY.parent))
SPEC = importlib.util.spec_from_file_location("scout_entry_controller", LEGACY)
controller = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(controller)


class ScoutEntryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="scout entry ")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.inbox = self.directory / "private inbox"

    def command(self, *arguments, legacy=False, expected=0):
        completed = subprocess.run(
            [sys.executable, *([] if legacy else ["-I"]), "-B",
             str(LEGACY if legacy else ENTRY), *arguments],
            cwd=self.directory, capture_output=True, text=True, encoding="utf-8", timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(completed.returncode, expected, completed.stderr or completed.stdout)
        return completed

    def test_public_help_and_legacy_interpreter_alias(self):
        for arguments in (("--help",), ("--root", str(self.inbox), "run", "--help"),
                          ("dashboard", "--help")):
            with self.subTest(arguments=arguments):
                help_text = self.command(*arguments).stdout
                self.assertNotIn("kimi", help_text.lower())
        self.assertFalse(self.inbox.exists())

        options = ["--root", str(self.inbox), "run"]
        backend = ["--openai-backend-config", str(self.directory / "unread private config.json"),
                   "--output-tokens", "8192"]
        current = controller.validate_cli_args([*options, "--python", sys.executable, *backend])
        original = controller.validate_cli_args([*options, "--kimi-python", sys.executable, *backend])
        self.assertEqual(vars(current), vars(original))
        self.assertEqual(current.kimi_python, Path(sys.executable))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failure:
            controller.validate_cli_args([*options, "--python", sys.executable,
                                          "--kimi-python", sys.executable])
        self.assertEqual(failure.exception.code, 2)
        self.assertFalse(self.inbox.exists())

    def test_new_entry_and_old_controller_share_the_same_queue(self):
        prefix = ["--root", str(self.inbox)]
        self.assertEqual(json.loads(self.command(*prefix, "init").stdout)["state"], "INITIALIZED")
        packet = self.directory / "packet.json"
        packet.write_text(json.dumps({
            "name": "entry compatibility", "repo": "example/project", "question": "Review this source",
            "sources": [{"url": "https://github.com/example/project/issues/1", "text": "return value"}],
        }), encoding="utf-8")
        self.command(*prefix, "add", str(packet))
        current = json.loads(self.command(*prefix, "status").stdout)
        original = json.loads(self.command(*prefix, "status", legacy=True).stdout)
        self.assertEqual(current, original)
        observations = json.loads(self.command(*prefix, "observations", "--limit", "2").stdout)
        self.assertEqual(observations["jobs"], [])
        self.command(*prefix, "stop")
        self.assertTrue((self.inbox / "STOP").is_file())

    def test_empty_queue_runs_with_either_interpreter_spelling(self):
        for option in ("--python", "--kimi-python"):
            with self.subTest(option=option):
                inbox = self.directory / option.removeprefix("--")
                self.command("--root", str(inbox), "init")
                self.command("--root", str(inbox), "run", option, sys.executable,
                             "--once", "--max-jobs", "1", "--token-budget", "1024")
                runtime = json.loads((inbox / "runtime.json").read_text())
                self.assertEqual(runtime["state"], "STOPPED")
                self.assertEqual(runtime["attempted_this_run"], 0)

    def test_dashboard_entry_serves_the_existing_read_only_view(self):
        self.command("--root", str(self.inbox), "init")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        process = subprocess.Popen(
            [sys.executable, "-I", "-B", str(ENTRY), "dashboard", "--root", str(self.inbox),
             "--port", str(port)], cwd=self.directory,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    with urlopen(f"http://127.0.0.1:{port}/", timeout=1) as response:
                        page = response.read().decode("utf-8")
                    break
                except URLError:
                    if time.monotonic() >= deadline or process.poll() is not None:
                        self.fail("owned dashboard process did not become ready")
                    time.sleep(0.05)
            self.assertIn("<h1>Scout</h1>", page)
            self.assertNotIn("Kimi Scout", page)
            with urlopen(f"http://127.0.0.1:{port}/api/live", timeout=2) as response:
                self.assertIsInstance(json.load(response), dict)
        finally:
            process.terminate()
            process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
