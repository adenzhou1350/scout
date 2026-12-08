"""Real curl/loopback HTTP controls, not a stubbed client or live model download."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_artifact_transfer import (
    fetch_public_cache, file_sha256, public_cache_handler, resume_known_partial,
)

BODY = bytes(range(256)) * 128
SEED = BODY[:8192]


class CaptureTests(unittest.TestCase):
    """Native child output controls, separate from the real curl HTTP tests."""

    def invoke_child(self, stdout, stderr, exit_code, *, finish=False):
        real_run = subprocess.run
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "artifact.partial"
            path.write_bytes(SEED)
            expected = path.parent / "expected.body"
            expected.write_bytes(BODY)

            def native_child(argv, **kwargs):
                header = Path(argv[argv.index("--dump-header") + 1])
                header_bytes = (
                    "HTTP/1.1 206 Partial Content\r\n"
                    f"Content-Range: bytes {len(SEED)}-{len(BODY)-1}/{len(BODY)}\r\n\r\n"
                ).encode()
                script = (
                    "import pathlib,sys;"
                    f"pathlib.Path({str(header)!r}).write_bytes({header_bytes!r});"
                    + (f"pathlib.Path({str(path)!r}).write_bytes("
                       f"pathlib.Path({str(expected)!r}).read_bytes());" if finish else "")
                    + f"sys.stdout.buffer.write({stdout!r});"
                    + f"sys.stderr.buffer.write({stderr!r});sys.exit({exit_code})"
                )
                return real_run([sys.executable, "-c", script], **kwargs)

            with patch("scout_artifact_transfer.subprocess.run", side_effect=native_child):
                result = resume_known_partial(curl=str(Path(sys.executable).resolve()), path=path,
                    url="http://127.0.0.1/synthetic-child-no-request", size=len(BODY),
                    sha256=hashlib.sha256(BODY).hexdigest(),
                    seed_sha256=hashlib.sha256(SEED).hexdigest(), timeout=5)
            self.assertEqual(result["exit_code"], exit_code)
            self.assertEqual(Path(result["stdout_file"]).read_bytes(), stdout)
            self.assertEqual(Path(result["stderr_file"]).read_bytes(), stderr)
            self.assertEqual(result["stderr_sha256"], hashlib.sha256(stderr).hexdigest())
            return result, path.read_bytes()

    def test_non_utf8_warning_keeps_valid_protocol_and_raw_diagnostic(self):
        diagnostic = b"warning: \xd3\xc3\xbb\xa7\n"
        stdout = json.dumps({"http_code": 206, "size_download": len(BODY)-len(SEED)}).encode()
        result, body = self.invoke_child(stdout, diagnostic, 0, finish=True)
        self.assertTrue(result["complete"])
        self.assertFalse(result["stderr_utf8_valid"])
        self.assertEqual(body, BODY)

    def test_failed_child_keeps_non_utf8_diagnostic_and_original_seed(self):
        result, body = self.invoke_child(b"\xff", b"failure: \xd3\xc3\xbb\xa7", 7)
        self.assertFalse(result["complete"])
        self.assertIn("transport_parse_error", result)
        self.assertEqual(body, SEED)

    def test_non_object_writeout_is_a_recorded_failure(self):
        result, body = self.invoke_child(b"null", b"", 7)
        self.assertFalse(result["complete"])
        self.assertIn("transport_parse_error", result)
        self.assertEqual(body, SEED)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        scenario = self.path.removeprefix("/")
        self.server.observations.append((scenario, self.headers.get("Range")))
        if scenario == "ignore":
            self.send_response(200)
            body = BODY
        elif scenario == "error":
            self.send_response(500)
            body = b"<html>unavailable</html>"
        else:
            self.send_response(206)
            offset = 0 if scenario == "wrong_offset" else len(SEED)
            self.send_header("Content-Range", f"bytes {offset}-{len(BODY)-1}/{len(BODY)}")
            body = BODY[len(SEED):]
            if scenario == "corrupt":
                body = bytes([body[0] ^ 1]) + body[1:]
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body[:len(body)//2] if scenario == "partial" else body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True


class TransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.curl = shutil.which("curl.exe" if sys.platform == "win32" else "curl")
        if not cls.curl:
            raise RuntimeError("Native curl is required; do not substitute a client stub or local WSL")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.daemon_threads = True
        cls.server.observations = []
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        if cls.thread.is_alive():
            raise RuntimeError("Owned mock server did not terminate")

    def invoke(self, scenario):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "artifact.partial"
            path.write_bytes(SEED)
            result = resume_known_partial(curl=self.curl, path=path,
                url=f"http://127.0.0.1:{self.server.server_port}/{scenario}",
                size=len(BODY), sha256=hashlib.sha256(BODY).hexdigest(),
                seed_sha256=hashlib.sha256(SEED).hexdigest(), timeout=5)
            self.assertEqual(self.server.observations[-1], (scenario, "bytes=8192-"))
            self.assertEqual(result["automatic_retries"], 0)
            self.assertEqual(result["actual_sha256"], file_sha256(path))
            self.assertTrue(Path(result["header_file"]).is_file())
            self.assertFalse((path.parent / "artifact").exists(), "helper never promotes a partial")
            return result, path.read_bytes()

    def test_valid_range_recovers_exact_bytes(self):
        result, data = self.invoke("valid")
        self.assertTrue(result["complete"], json.dumps(result))
        self.assertEqual(data, BODY)

    def test_ignored_range_does_not_bless_the_result(self):
        result, data = self.invoke("ignore")
        self.assertFalse(result["complete"])
        self.assertEqual(data, SEED)

    def test_wrong_offset_does_not_bless_even_correct_payload(self):
        result, _ = self.invoke("wrong_offset")
        self.assertFalse(result["complete"])
        self.assertFalse(result["resume_contract_verified"])

    def test_corrupt_payload_is_rejected_by_full_hash(self):
        result, _ = self.invoke("corrupt")
        self.assertFalse(result["complete"])
        self.assertFalse(result["file_identity_verified"])

    def test_http_error_retains_the_original_seed(self):
        result, data = self.invoke("error")
        self.assertFalse(result["complete"])
        self.assertEqual(data, SEED)

    def test_interrupted_response_remains_an_unverified_partial(self):
        result, data = self.invoke("partial")
        self.assertFalse(result["complete"])
        self.assertEqual(data[:len(SEED)], SEED)
        self.assertLess(len(data), len(BODY))

    def test_changed_seed_is_rejected_before_http(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "changed.partial"
            path.write_bytes(b"wrong")
            count = len(self.server.observations)
            with self.assertRaisesRegex(ValueError, "partial size/hash changed"):
                resume_known_partial(curl=self.curl, path=path,
                    url=f"http://127.0.0.1:{self.server.server_port}/valid", size=len(BODY),
                    sha256=hashlib.sha256(BODY).hexdigest(), seed_sha256=hashlib.sha256(SEED).hexdigest())
            self.assertEqual(len(self.server.observations), count)


class PublicCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.source, self.output = self.root / "source", self.root / "output"
        self.source.mkdir()
        self.output.mkdir()
        self.spec = dict(name="synthetic.whl", bytes=len(BODY), sha256=hashlib.sha256(BODY).hexdigest())
        (self.source / self.spec["name"]).write_bytes(BODY)
        (self.source / "unlisted.json").write_text("not in owner manifest")
        self.token = "x" * 40
        self.received = []
        self.before_serve = None
        implementation = public_cache_handler(self.source, [self.spec], self.token)

        class Observed(implementation):
            def do_GET(handler):
                self.received.append(handler.path)
                if self.before_serve:
                    self.before_serve()
                super().do_GET()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Observed)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())
        self.tmp.cleanup()

    def fetch(self, **changes):
        return fetch_public_cache(**(dict(base=self.base, token=self.token, spec=self.spec,
                                         output=self.output, read_timeout=2) | changes))

    def request_status(self, path, *, method="GET", headers=None):
        request = urllib.request.Request(self.base + path, method=method,
            headers={"Authorization": "Bearer " + self.token} if headers is None else headers)
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                return response.status
        except urllib.error.HTTPError as error:
            with error:
                return error.code

    def test_exact_cached_bytes_are_verified_then_published_once(self):
        result = self.fetch()
        self.assertEqual(result["state"], "HASH_VERIFIED", result)
        self.assertEqual((self.output / self.spec["name"]).read_bytes(), BODY)
        self.assertFalse((self.output / (self.spec["name"] + ".partial")).exists())
        with self.assertRaises(FileExistsError):
            self.fetch()
        self.assertEqual(self.received, ["/synthetic.whl"])
        self.assertNotIn(self.token, json.dumps(result))

    def test_concurrent_publisher_is_not_overwritten(self):
        target = self.output / self.spec["name"]
        self.before_serve = lambda: target.write_bytes(b"another owned publisher")
        result = self.fetch()
        self.assertEqual(result["state"], "FAILED")
        self.assertEqual(target.read_bytes(), b"another owned publisher")
        self.assertEqual((self.output / (self.spec["name"] + ".partial")).read_bytes(), BODY)

    @unittest.skipUnless(os.name == "posix", "actual POSIX symlink controls")
    def test_source_file_and_output_directory_symlinks_are_rejected(self):
        path = self.source / self.spec["name"]
        path.unlink()
        outside = self.root / "outside"
        outside.write_bytes(BODY)
        path.symlink_to(outside)
        result = self.fetch()
        self.assertEqual(result["state"], "FAILED")
        self.assertFalse(list(self.output.iterdir()))
        alias = self.root / "alias"
        alias.symlink_to(self.output, target_is_directory=True)
        count = len(self.received)
        with self.assertRaises(ValueError):
            self.fetch(output=alias)
        self.assertEqual(len(self.received), count)

    def test_wrong_auth_and_unlisted_paths_never_expose_files(self):
        for headers in ({}, {"Authorization": "Bearer " + "z" * 40}, {"Authorization": "Bearer \u00ff"}):
            self.assertEqual(self.request_status("/synthetic.whl", headers=headers), 403)
        for path in ("/", "/unlisted.json", "/../synthetic.whl", "/%73ynthetic.whl", "/synthetic.whl?x=1"):
            self.assertEqual(self.request_status(path), 404)
        for method in ("POST", "PUT", "DELETE"):
            self.assertEqual(self.request_status("/synthetic.whl", method=method), 405)

    def test_range_is_not_silently_accepted_as_a_full_response(self):
        self.assertEqual(self.request_status("/synthetic.whl", headers={
            "Authorization": "Bearer " + self.token, "Range": "bytes=1-"}), 416)

    def test_same_size_corruption_stays_partial_and_never_retries(self):
        (self.source / self.spec["name"]).write_bytes(b"x" * len(BODY))
        result = self.fetch()
        self.assertEqual(result["state"], "FAILED")
        self.assertEqual(result["automatic_retries"], 0)
        self.assertFalse((self.output / self.spec["name"]).exists())
        self.assertEqual((self.output / (self.spec["name"] + ".partial")).read_bytes(), b"x" * len(BODY))
        with self.assertRaises(FileExistsError):
            self.fetch()

    def test_missing_or_wrong_size_source_is_not_promoted(self):
        (self.source / self.spec["name"]).unlink()
        result = self.fetch()
        self.assertEqual(result["state"], "FAILED")
        self.assertEqual(result["error_type"], "HTTPError")
        self.assertFalse(list(self.output.iterdir()))

    def test_invalid_names_hashes_sizes_and_duplicates_are_rejected(self):
        for changes in ({"name": "../x"}, {"name": "x/y"}, {"name": "x\\y"}, {"name": "CON.json"},
                        {"name": "x."}, {"name": "x?y"}, {"bytes": True}, {"bytes": -1}, {"sha256": "bad"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.fetch(spec=self.spec | changes)
        with self.assertRaises(ValueError):
            public_cache_handler(self.source, [self.spec, self.spec], self.token)
        self.assertFalse(list(self.output.iterdir()))
        self.assertFalse(self.received)

    def test_bad_token_base_or_timeout_is_rejected_before_io(self):
        for changes in ({"token": "short"}, {"base": "https://user:pass@localhost"},
                        {"base": self.base + "?query"}, {"base": self.base + "#fragment"},
                        {"read_timeout": True}, {"read_timeout": float("nan")}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.fetch(**changes)
        self.assertFalse(list(self.output.iterdir()))
        self.assertFalse(self.received)

    def test_redirect_does_not_forward_the_cache_token(self):
        received = []

        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(handler):
                received.append(handler.path)
                handler.send_response(302)
                handler.send_header("Location", self.base + "/synthetic.whl")
                handler.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = self.fetch(base=f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["state"], "FAILED")
        self.assertEqual(result["error_type"], "ValueError")
        self.assertEqual(received, ["/synthetic.whl"])
        self.assertFalse(self.received, "redirect destination must not receive the bearer")
        self.assertFalse(list(self.output.iterdir()))


if __name__ == "__main__":
    unittest.main()
