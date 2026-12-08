"""Equivalent lookup spellings need pinned AST identity, not receiver guesses."""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from kimi_scout_context import PublicContext
from scout_requested_definition import cached_qualified_definition_path, requested_function_window


class DefinitionAlternativeTests(unittest.TestCase):
    def setUp(self):
        self.repo, self.commit, self.path = "example/project", "a" * 40, "src/worker.py"
        self.raw = ("class Worker:\n"
                    "    def caller(self, value):\n"
                    "        return self.prepare(value)\n\n"
                    "    def prepare(self, value):\n"
                    "        if value is None:\n"
                    "            return None, None, None\n"
                    "        return value, value, value\n")
        self.cache = {self.path: self.raw}
        self.packet = dict(repo=self.repo, sources=[dict(
            url=f"https://raw.githubusercontent.com/{self.repo}/{self.commit}/{self.path}")])
        self.snapshot = dict(commit=self.commit, files=[self.path], blobs={})
        self.bind_blobs()
        self.request = "请求 definition(Worker.prepare)（或 definition(prepare)），检查 None 守卫"
        self.calls = []

    def bind_blobs(self):
        self.snapshot["blobs"] = {}
        for path, raw in self.cache.items():
            body = raw.encode()
            self.snapshot["blobs"][path] = hashlib.sha1(
                b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()

    def read(self, repo, commit, path):
        self.assertEqual((repo, commit), (self.repo, self.commit))
        self.calls.append(path)
        return self.cache.get(path)

    def select(self, request=None):
        return cached_qualified_definition_path(self.packet, self.snapshot,
            dict(next_check=request or self.request), self.read)

    def test_alternative_spellings_select_one_verified_node_in_either_order(self):
        expected = dict(name="prepare", start_line=5, end_line=8)
        for request in (self.request, "definition(prepare) or definition(Worker.prepare)"):
            with self.subTest(request=request):
                self.assertEqual(self.select(request), self.path)
                self.assertEqual(requested_function_window(self.raw.splitlines(), request), expected)
        self.assertEqual(self.calls, [self.path, self.path])

    def test_class_or_its_direct_member_reads_the_smaller_requested_body(self):
        expected = dict(name="prepare", start_line=5, end_line=8)
        for request in (
            "definition(Worker) 或 definition(Worker.prepare)",
            "definition(Worker.prepare) or definition(Worker)",
            "definition(Worker) 或者 definition(Worker.prepare)",
        ):
            with self.subTest(request=request):
                self.assertEqual(self.select(request), self.path)
                self.assertEqual(requested_function_window(self.raw.splitlines(), request), expected)

    def test_class_member_alternative_uses_real_reader_and_retains_line_budget(self):
        self.raw += "    # end of unrelated class body\n" * 180
        self.cache[self.path] = self.raw
        self.bind_blobs()
        request = "definition(Worker) 或 definition(Worker.prepare)"
        with tempfile.TemporaryDirectory() as directory:
            ctx = PublicContext(Path(directory))
            with patch.object(ctx, "snapshot", return_value=self.snapshot), \
                    patch.object(ctx, "_read", return_value=self.raw) as read:
                source = ctx.source(self.repo, self.commit, self.path,
                                    request_hints=request, max_lines=20)
            self.assertEqual(read.call_count, 1)
            self.assertEqual((source["start_line"], source["end_line"]), (5, 8))
            self.assertTrue(source["requested_definition_complete"])
            self.assertNotIn("unrelated class body", source["text"])

    def test_conjunction_unrelated_owner_or_extra_target_cannot_select_a_subset(self):
        for request in (
            "definition(Worker) and definition(Worker.prepare)",
            "definition(Worker) definition(Worker.prepare)",
            "definition(Other) or definition(Worker.prepare)",
            "definition(Worker) or definition(Worker.prepare) definition(caller)",
        ):
            with self.subTest(request=request):
                self.assertIsNone(self.select(request))
                self.assertIsNone(requested_function_window(self.raw.splitlines(), request))
        # The cached locator rejects a mixed operation; the lower-level reader's
        # pre-existing single-definition behavior is outside this alternative.
        self.assertIsNone(self.select("definition(Worker) or references(Worker.prepare)"))

    def test_class_member_alternative_needs_current_bytes_and_a_unique_class(self):
        request = "definition(Worker) or definition(Worker.prepare)"
        self.snapshot["blobs"][self.path] = "b" * 40
        self.assertIsNone(self.select(request))
        self.raw += "\nclass Worker:\n    def prepare(self, value): return value\n"
        self.cache[self.path] = self.raw
        self.bind_blobs()
        self.assertIsNone(self.select(request))
        self.assertIsNone(requested_function_window(self.raw.splitlines(), request))

    def test_inherited_or_missing_method_does_not_resolve_to_the_owner_class(self):
        self.raw = ("class Base:\n    def prepare(self, value): return value\n"
                    "class Worker(Base):\n    pass\n")
        self.cache[self.path] = self.raw
        self.bind_blobs()
        request = "definition(Worker) or definition(Worker.prepare)"
        self.assertIsNone(self.select(request))
        self.assertIsNone(requested_function_window(self.raw.splitlines(), request))

    def test_source_reader_supplies_guard_without_an_extra_read_or_import(self):
        with tempfile.TemporaryDirectory() as directory:
            ctx = PublicContext(Path(directory))
            with patch.object(ctx, "snapshot", return_value=self.snapshot), \
                    patch.object(ctx, "_read", return_value=self.raw) as read:
                source = ctx.source(self.repo, self.commit, self.path,
                                    request_hints=self.request)
            self.assertEqual(read.call_count, 1)
            self.assertEqual((source["start_line"], source["end_line"]), (5, 8))
            self.assertTrue(source["requested_definition_complete"])
            self.assertIn("return None, None, None", source["text"])

    def test_distinct_malformed_or_mixed_requests_remain_unresolved(self):
        requests = (
            "definition(Worker.prepare) definition(caller)",
            "definition(Worker.prepare) definition(Other.prepare)",
            "definition(Worker.prepare) definition(prepare, caller)",
            self.request + " references(prepare)",
            self.request + " definition(caller)",
        )
        for request in requests:
            with self.subTest(request=request):
                self.assertIsNone(self.select(request))

    def test_changed_cache_and_missing_blob_do_not_establish_alias_identity(self):
        for value in (None, {}, {self.path: "b" * 40}):
            with self.subTest(blobs=value):
                self.snapshot["blobs"] = value
                self.assertIsNone(self.select())
        self.bind_blobs()
        self.cache[self.path] = self.raw + "# changed\n"
        self.assertIsNone(self.select())

    def test_same_name_in_another_owner_or_cached_file_is_not_equivalent(self):
        self.cache[self.path] += "\nclass Other:\n    def prepare(self, value):\n        return value\n"
        self.bind_blobs()
        self.assertIsNone(self.select())
        self.assertIsNone(requested_function_window(self.cache[self.path].splitlines(), self.request))
        self.cache[self.path] = self.raw
        other = "src/other.py"
        self.cache[other] = self.raw
        self.snapshot["files"].append(other)
        self.packet["sources"].append(dict(url=f"https://raw.githubusercontent.com/{self.repo}/{self.commit}/{other}"))
        self.bind_blobs()
        self.assertIsNone(self.select())


if __name__ == "__main__":
    unittest.main()
