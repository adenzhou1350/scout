"""Pinned export hints and real loopback HTTP, not runtime call-graph proof."""

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout_context as context
from scout_symbol_references import cached_reference_import_module

REPO = "owner/project"
COMMIT = "a" * 40
PATH = "pkg/version2/ops/cache.py"
PARENT = "pkg/version2/ops/__init__.py"
SYMBOL = "build_sparse_indices"


def blob(text):
    body = text.encode()
    return hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()


class ImportQueryTests(unittest.TestCase):
    def setUp(self):
        self.raw = {
            PATH: f"import pkg.shared\ndef {SYMBOL}(x):\n    return x\n",
            PARENT: f"from .cache import {SYMBOL}\n",
            "pkg/__init__.py": "",
            "pkg/version2/__init__.py": "",
        }
        self.packet = {
            "repo": REPO,
            "sources": [
                dict(
                    url=f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/{PATH}",
                    text=f"1: def {SYMBOL}(x):",
                    start_line=1,
                    end_line=1,
                )
            ],
        }
        self.analysis = {"next_check": f"references({SYMBOL})"}

    def hint(self, raw=None, packet=None, analysis=None, blobs=None):
        raw = self.raw if raw is None else raw
        snap = dict(
            commit=COMMIT, files=list(raw), blobs={p: blob(v) for p, v in raw.items()}
        )
        if blobs is not None:
            snap["blobs"] = blobs
        return cached_reference_import_module(
            packet or self.packet,
            snap,
            self.analysis if analysis is None else analysis,
            lambda repo, commit, path: raw.get(path),
        )

    def test_plain_verified_reexport_uses_current_owning_package(self):
        self.assertEqual(self.hint(), "pkg.version2.ops")

    def test_missing_or_drifted_owner_export_and_package_abstain(self):
        for path in (PATH, PARENT, "pkg/__init__.py", "pkg/version2/__init__.py"):
            with self.subTest(path=path):
                raw = dict(self.raw)
                raw.pop(path)
                self.assertIsNone(self.hint(raw))
        for path in (PATH, PARENT):
            with self.subTest(drift=path):
                hashes = {p: blob(v) for p, v in self.raw.items()}
                hashes[path] = "b" * 40
                self.assertIsNone(self.hint(blobs=hashes))

    def test_parent_export_must_point_to_that_definition_not_a_namesake(self):
        for export in (
            f"from .other import {SYMBOL}\n",
            f"from .cache import {SYMBOL} as other\n",
            f"if condition:\n    from .cache import {SYMBOL}\n",
            f"from pkg.version1.ops.cache import {SYMBOL}\n",
        ):
            with self.subTest(export=export):
                self.assertIsNone(self.hint({**self.raw, PARENT: export}))

    def test_shadow_star_binding_decorator_and_duplicate_declaration_abstain(self):
        extras = (
            f"{SYMBOL}=None\n",
            f"del {SYMBOL}\n",
            f"from other import {SYMBOL}\n",
            "from other import *\n",
            f"def other({SYMBOL}): pass\n",
            f"def {SYMBOL}(): pass\n",
        )
        for path in (PATH, PARENT):
            for extra in extras:
                with self.subTest(path=path, extra=extra):
                    self.assertIsNone(
                        self.hint({**self.raw, path: self.raw[path] + extra})
                    )
        self.assertIsNone(self.hint({**self.raw, PATH: "@decorate\n" + self.raw[PATH]}))

    def test_module_package_collision_abstains(self):
        for path in (
            "pkg.py",
            "pkg/version2.py",
            "pkg/version2/ops.py",
            PATH[:-3] + "/__init__.py",
        ):
            with self.subTest(path=path):
                self.assertIsNone(self.hint({**self.raw, path: ""}))

    def test_layout_alone_does_not_invent_an_absolute_import_root(self):
        self.assertIsNone(
            self.hint({**self.raw, PATH: f"def {SYMBOL}(x):\n    return x\n"})
        )

    def test_src_layout_keeps_regular_package_not_src_in_the_query(self):
        raw = {"src/" + p: v for p, v in self.raw.items()}
        packet = {
            "repo": REPO,
            "sources": [
                dict(
                    self.packet["sources"][0],
                    url=f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/src/{PATH}",
                )
            ],
        }
        self.assertEqual(self.hint(raw, packet), "pkg.version2.ops")

    def test_requests_cannot_invent_or_combine_a_module_target(self):
        for request in (
            "definition(" + SYMBOL + ")",
            "references(pkg." + SYMBOL + ")",
            "references(" + SYMBOL + ") references(other)",
            "references(" + SYMBOL + " repo:foreign/repo)",
            "",
            "x" * 2000 + "references(" + SYMBOL + ")",
        ):
            with self.subTest(request=request):
                self.assertIsNone(self.hint(analysis={"next_check": request}))

    def test_older_packet_requires_current_blob_verified_source(self):
        packet = {
            "repo": REPO,
            "sources": [
                dict(
                    self.packet["sources"][0],
                    url=f"https://raw.githubusercontent.com/{REPO}/"
                    + "b" * 40
                    + "/"
                    + PATH,
                )
            ],
        }
        # A retained URL is not relabeled, but verified identical cached bytes
        # may supply an import hint at the current snapshot's paths.
        original = json.loads(json.dumps(packet))
        self.assertEqual(self.hint(packet=packet), "pkg.version2.ops")
        self.assertEqual(packet, original)
        for path in (PATH, PARENT):
            with self.subTest(drifted=path):
                blobs = {p: blob(value) for p, value in self.raw.items()}
                blobs[path] = "c" * 40
                self.assertIsNone(self.hint(packet=packet, blobs=blobs))


class ImportQueryWireTests(unittest.TestCase):
    def test_scoped_and_generic_queries_do_not_share_a_cache_entry(self):
        caller = "pkg/version2/consumer.py"
        reply = {
            "items": [
                {"path": caller, "repository": {"full_name": REPO, "private": False}}
            ]
        }
        with tempfile.TemporaryDirectory() as directory:
            reader = context.PublicContext(Path(directory))
            with (
                patch.object(reader, "_public"),
                patch.object(reader, "_json", return_value=reply) as api,
            ):
                for module in (
                    None,
                    "pkg.version2.ops",
                    "pkg.version3.ops",
                    "pkg.version2.ops",
                ):
                    reader.code_search_paths(
                        REPO,
                        {"commit": COMMIT, "files": [caller]},
                        SYMBOL,
                        import_module=module,
                    )
            self.assertEqual(api.call_count, 3)
            self.assertEqual(len(list(reader.cache.glob("code-search-*.json"))), 3)

    def wire(self, status):
        calls = []
        caller = "pkg/version2/consumer.py"

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append((self.path, dict(self.headers)))
                path = urlsplit(self.path).path
                code = 200
                if path == f"/repos/{REPO}":
                    body = dict(full_name=REPO, private=False, visibility="public")
                elif path == "/search/code":
                    code = status
                    body = (
                        dict(
                            items=[
                                dict(
                                    path=caller,
                                    repository=dict(full_name=REPO, private=False),
                                )
                            ],
                            total_count=1,
                            incomplete_results=False,
                        )
                        if code == 200
                        else dict(message="Unavailable")
                    )
                else:
                    code = 501
                    body = dict(message="Unmodeled path")
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        build = urllib.request.build_opener

        class Route(urllib.request.HTTPSHandler):
            def https_open(self, request):
                url = urlsplit(request.full_url)
                if url.netloc != "api.github.com":
                    raise AssertionError("No external network allowed")
                target = f"http://127.0.0.1:{server.server_port}{url.path}"
                if url.query:
                    target += "?" + url.query
                try:
                    return self.parent.open(
                        urllib.request.Request(target, headers=dict(request.headers))
                    )
                except urllib.error.HTTPError as error:
                    error.close()
                    raise

        try:
            with (
                tempfile.TemporaryDirectory() as directory,
                patch.object(
                    urllib.request,
                    "build_opener",
                    side_effect=lambda *h: build(
                        urllib.request.ProxyHandler({}), Route(), *h
                    ),
                ),
            ):
                reader = context.PublicContext(Path(directory))
                snapshot = dict(commit=COMMIT, files=[caller])
                if status == 200:
                    self.assertEqual(
                        reader.code_search_paths(
                            REPO, snapshot, SYMBOL, import_module="pkg.version2.ops"
                        ),
                        [caller],
                    )
                    self.assertEqual(
                        reader.code_search_paths(
                            REPO, snapshot, SYMBOL, import_module="pkg.version2.ops"
                        ),
                        [caller],
                    )
                else:
                    with self.assertRaises(urllib.error.HTTPError):
                        reader.code_search_paths(
                            REPO, snapshot, SYMBOL, import_module="pkg.version2.ops"
                        )
                searched = [c for c in calls if urlsplit(c[0]).path == "/search/code"]
                self.assertEqual(len(searched), 1)
                query = parse_qs(urlsplit(searched[0][0]).query)
                self.assertEqual(
                    query["q"], [f'repo:{REPO} in:file "{SYMBOL}" "pkg.version2.ops"']
                )
                self.assertEqual(query["per_page"], ["5"])
                self.assertTrue(
                    all("Authorization" not in headers for _, headers in calls)
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_actual_http_scoped_query_and_cache_without_credentials(self):
        self.wire(200)

    def test_forbidden_does_not_fallback_to_another_query(self):
        self.wire(403)

    def test_service_failure_does_not_fallback_or_retry(self):
        self.wire(503)

    def test_malformed_module_rejected_before_any_http(self):
        with tempfile.TemporaryDirectory() as directory:
            reader = context.PublicContext(Path(directory))
            with patch.object(reader, "_json", side_effect=AssertionError("No HTTP")):
                for value in (
                    'pkg.mod" repo:foreign/repo',
                    "pkg/mod",
                    "pkg..mod",
                    "single",
                    None,
                ):
                    if value is None:
                        continue
                    with self.subTest(value=value), self.assertRaises(ValueError):
                        reader.code_search_paths(
                            REPO,
                            dict(commit=COMMIT, files=[]),
                            SYMBOL,
                            import_module=value,
                        )


if __name__ == "__main__":
    unittest.main()
