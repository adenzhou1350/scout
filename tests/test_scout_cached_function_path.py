"""Explicit top-level function requests use verified caches, not variant guesses."""

import hashlib
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_requested_definition import (
    cached_qualified_definition_path,
    requested_function_window,
)


class CachedFunctionPathTests(unittest.TestCase):
    def query(
        self,
        files,
        *,
        request="definition(encode_messages)",
        blob_change=None,
        reverse=False,
    ):
        commit = "a" * 40
        repo = "owner/project"
        names = list(files)
        if reverse:
            names.reverse()
        packet = {
            "repo": repo,
            "sources": [
                {"url": "https://github.com/owner/project/issues/1", "text": "Report"},
                *[
                    {"url": f"https://raw.githubusercontent.com/{repo}/{commit}/{p}"}
                    for p in names
                ],
            ],
        }
        snapshot = {
            "commit": commit,
            "files": names,
            "blobs": {
                p: hashlib.sha1(
                    b"blob " + str(len(b.encode())).encode() + b"\0" + b.encode()
                ).hexdigest()
                for p, b in files.items()
            },
        }
        if blob_change:
            snapshot["blobs"][blob_change] = "b" * 40
        calls = []

        def cached(r, c, p):
            self.assertEqual((r, c), (repo, commit))
            calls.append(p)
            return files.get(p)

        result = cached_qualified_definition_path(
            packet, snapshot, {"next_check": request}, cached, include_absent_owner=True
        )
        self.assertLessEqual(len(calls), 8)
        return result

    def test_cached_module_function_precedes_search_for_other_variants(self):
        raw = "from other_variant import helper\n\ndef encode_messages(messages):\n    return helper(messages)\n"
        self.assertEqual(self.query({"src/v4_encoding.py": raw}), "src/v4_encoding.py")

    def test_import_assignment_and_class_method_are_not_module_declarations(self):
        for raw in [
            "from other import encode_messages\n",
            "encode_messages = other\n",
            "class Renderer:\n    def encode_messages(self): pass\n",
            "def outer():\n    def encode_messages(): pass\n",
        ]:
            with self.subTest(raw=raw):
                self.assertIsNone(self.query({"src/encoding.py": raw}))

    def test_capitalized_factory_uses_its_actual_module_declaration(self):
        self.assertEqual(
            self.query(
                {"src/encoding.py": "def HostPool(): pass\n"},
                request="definition(HostPool)",
            ),
            "src/encoding.py",
        )

    def test_ambiguous_literal_basename_needs_a_full_observed_path(self):
        files = {
            "src/context.py": "def encode_messages(x): return x\n",
            "other/context.py": "unrelated = 1\n",
        }
        self.assertIsNone(
            self.query(files, request="definition(encode_messages) in context.py")
        )
        self.assertEqual(
            self.query(files, request="definition(encode_messages) in src/context.py"),
            "src/context.py",
        )

    def test_ambiguous_variant_files_do_not_choose_by_packet_order(self):
        files = {
            "src/v4.py": "def encode_messages(x): return x\n",
            "src/v41.py": "def encode_messages(x): return x+1\n",
        }
        for reverse in [False, True]:
            with self.subTest(reverse=reverse):
                self.assertIsNone(self.query(files, reverse=reverse))

    def test_duplicate_definitions_and_stale_raw_cache_abstain(self):
        raw = "def encode_messages(x): return x\n"
        self.assertIsNone(self.query({"src/encoding.py": raw + raw}))
        self.assertIsNone(
            self.query({"src/encoding.py": raw}, blob_change="src/encoding.py")
        )

    def test_async_decorated_definition_retains_its_actual_bounds(self):
        raw = "@decorate\nasync def encode_messages(x):\n    return x\n"
        self.assertEqual(self.query({"src/encoding.py": raw}), "src/encoding.py")
        self.assertEqual(
            requested_function_window(raw.splitlines(), "definition(encode_messages)"),
            {"name": "encode_messages", "start_line": 1, "end_line": 3},
        )

    def test_other_literal_file_or_multiple_requests_preserve_existing_fallback(self):
        raw = "def encode_messages(x): return x\n"
        for request in [
            "definition(encode_messages) in other.py",
            "definition(encode_messages); definition(helper)",
            "references(encode_messages)",
            "Inspect encode_messages",
        ]:
            with self.subTest(request=request):
                self.assertIsNone(self.query({"src/encoding.py": raw}, request=request))


if __name__ == "__main__":
    unittest.main()
