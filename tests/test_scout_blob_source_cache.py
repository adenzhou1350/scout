"""Immutable-body reuse boundaries; real Git hashes, no provider/network/GPU."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout_context as context

REPO = "owner/project"
PATH = "pkg/core.py"
FIRST, SECOND = "a" * 40, "d" * 40
TREE1, TREE2 = "b" * 40, "e" * 40
API = "https://api.github.com/repos/" + REPO


def blob(raw):
    body = raw.encode()
    return hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()


def url(commit):
    return f"https://raw.githubusercontent.com/{REPO}/{commit}/{PATH}"


class BlobSourceCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.context = context.PublicContext(self.root)
        self.bodies = {FIRST: "def useful():\n    return 1\n", SECOND: "def useful():\n    return 1\n"}
        self.raw_calls, self.calls = [], []
        self.public = True
        mocked = patch.object(context.scout, "fetch", side_effect=self.fetch)
        mocked.start()
        self.addCleanup(mocked.stop)

    def fetch(self, target, limit=1_000_000, github_auth=False):
        self.calls.append(target)
        if target == API:
            return json.dumps({"private": not self.public, "visibility": "public" if self.public else "private", "full_name": REPO})
        for commit, tree in [(FIRST, TREE1), (SECOND, TREE2)]:
            if target == API + "/commits/" + commit:
                return json.dumps({"sha": commit, "commit": {"tree": {"sha": tree}}})
            if target == API + "/git/trees/" + tree + "?recursive=1":
                return json.dumps({"tree": [{"type": "blob", "path": PATH, "sha": blob(self.bodies[commit])}], "truncated": False})
            if target == url(commit):
                self.raw_calls.append(target)
                return self.bodies[commit]
        raise AssertionError(target)

    def source(self, commit):
        return self.context.source(REPO, commit, PATH)

    def index(self):
        return self.context._cache_path("raw-blob", [REPO, PATH, blob(self.bodies[FIRST])])

    def test_same_blob_reuses_body_but_keeps_new_commit_url(self):
        before = self.source(FIRST)
        after = self.source(SECOND)
        self.assertEqual(self.raw_calls, [url(FIRST)])
        self.assertEqual(after["url"], url(SECOND))
        self.assertEqual(after["text"], before["text"])
        record = json.loads(self.context._cache_path("raw", [REPO, SECOND, PATH]).read_text())
        self.assertEqual(record["transport"], "verified_git_blob_cache")
        self.assertEqual(record["source_commit"], FIRST)

    def test_changed_blob_fetches_new_body(self):
        self.source(FIRST)
        self.bodies[SECOND] = "def useful():\n    return 2\n"
        after = self.source(SECOND)
        self.assertEqual(self.raw_calls, [url(FIRST), url(SECOND)])
        self.assertIn("return 2", after["text"])

    def test_body_and_excerpt_share_verified_cache_across_revisions(self):
        target, raw = self.context.source_body(REPO, FIRST, PATH)
        self.assertEqual((target, raw), (url(FIRST), self.bodies[FIRST]))
        evidence = self.source(SECOND)
        self.assertEqual(evidence["url"], url(SECOND))
        self.assertIn("return 1", evidence["text"])
        self.assertEqual(self.raw_calls, [url(FIRST)])

    def test_index_survives_controller_restart(self):
        self.source(FIRST)
        self.context = context.PublicContext(self.root)
        self.source(SECOND)
        self.assertEqual(self.raw_calls, [url(FIRST)])

    def test_public_visibility_checked_before_reusing_body(self):
        self.source(FIRST)
        self.public = False
        self.context = context.PublicContext(self.root)
        with self.assertRaisesRegex(ValueError, "non-public"):
            self.source(SECOND)
        self.assertEqual(self.raw_calls, [url(FIRST)])

    def test_corrupt_body_is_not_accepted_as_the_indexed_blob(self):
        self.source(FIRST)
        old = self.context._cache_path("raw", [REPO, FIRST, PATH])
        record = json.loads(old.read_text())
        record["text"] = "UNVERIFIED OTHER CONTENT"
        context.scout.write_json(old, record)
        after = self.source(SECOND)
        self.assertEqual(self.raw_calls, [url(FIRST), url(SECOND)])
        self.assertNotIn("UNVERIFIED", after["text"])

    def test_same_commit_cache_reacquires_wrong_body_under_the_right_url(self):
        self.source(FIRST)
        cache = self.context._cache_path("raw", [REPO, FIRST, PATH])
        context.scout.write_json(cache, {"url": url(FIRST), "text": "return wrong_body\n"})
        self.assertIn("return 1", self.source(FIRST)["text"])
        self.assertEqual(self.raw_calls, [url(FIRST), url(FIRST)])
        self.assertEqual(json.loads(cache.read_text())["text"], self.bodies[FIRST])

    def test_wrong_index_scope_and_missing_origin_fall_back(self):
        self.source(FIRST)
        for field, value in [("repo", "other/project"), ("path", "other.py"), ("blob", "f" * 40), ("commit", "../origin")]:
            with self.subTest(field=field):
                record = {"repo": REPO, "path": PATH, "blob": blob(self.bodies[FIRST]), "commit": FIRST}
                record[field] = value
                context.scout.write_json(self.index(), record)
                self.assertEqual(self.context._cached_blob_source(REPO, PATH, blob(self.bodies[FIRST])), (None, None))
        context.scout.write_json(self.index(), {"repo": REPO, "path": PATH, "blob": blob(self.bodies[FIRST]), "commit": "f" * 40})
        self.source(SECOND)
        self.assertEqual(self.raw_calls, [url(FIRST), url(SECOND)])

    def test_cache_only_reader_reuses_verified_body_without_writes_or_fetches(self):
        self.source(FIRST)
        self.context.snapshot(REPO, SECOND)
        files = {p.name: p.read_bytes() for p in self.context.cache.iterdir()}
        calls = list(self.calls)
        actual = self.context.cached_source_text(REPO, SECOND, PATH)
        self.assertEqual(actual, self.bodies[FIRST])
        self.assertEqual(self.calls, calls)
        self.assertEqual({p.name: p.read_bytes() for p in self.context.cache.iterdir()}, files)

    def test_cache_only_reader_needs_an_existing_current_snapshot(self):
        self.source(FIRST)
        calls = list(self.calls)
        self.assertIsNone(self.context.cached_source_text(REPO, SECOND, PATH))
        self.assertEqual(self.calls, calls)

    def test_cache_only_reader_rejects_wrong_body_at_the_correct_pin(self):
        self.source(FIRST)
        cache = self.context._cache_path("raw", [REPO, FIRST, PATH])
        record = json.loads(cache.read_text())
        record["text"] = "def different():\n    return 2\n"
        context.scout.write_json(cache, record)
        files = {p.name: p.read_bytes() for p in self.context.cache.iterdir()}
        calls = list(self.calls)
        self.assertIsNone(self.context.cached_source_text(REPO, FIRST, PATH))
        self.assertEqual(self.calls, calls)
        self.assertEqual({p.name: p.read_bytes() for p in self.context.cache.iterdir()}, files)

    def test_cache_only_reader_recovers_from_stale_legacy_body_using_pin(self):
        self.source(FIRST)
        self.context.snapshot(REPO, SECOND)
        cache = self.context._cache_path("raw", [REPO, SECOND, PATH])
        context.scout.write_json(cache, {"url": url(SECOND), "text": "unverified\n"})
        calls = list(self.calls)
        self.assertEqual(self.context.cached_source_text(REPO, SECOND, PATH), self.bodies[FIRST])
        self.assertEqual(self.calls, calls)
        self.assertEqual(json.loads(cache.read_text())["text"], "unverified\n")

    def test_normal_read_marks_verified_legacy_body_without_another_raw_request(self):
        self.context.snapshot(REPO, FIRST)
        cache = self.context._cache_path("raw", [REPO, FIRST, PATH])
        context.scout.write_json(cache, {"url": url(FIRST), "text": self.bodies[FIRST]})
        self.assertIn("return 1", self.source(FIRST)["text"])
        self.assertEqual(json.loads(cache.read_text())["blob"], blob(self.bodies[FIRST]))
        self.assertEqual(self.raw_calls, [])

    def test_legacy_raw_without_an_index_is_not_found_by_a_directory_scan(self):
        self.context.snapshot(REPO, FIRST)
        context.scout.write_json(self.context._cache_path("raw", [REPO, FIRST, PATH]), {"url": url(FIRST), "text": self.bodies[FIRST]})
        self.source(SECOND)
        self.assertEqual(self.raw_calls, [url(SECOND)])

    def test_utf8_byte_identity_preserves_original_newlines(self):
        self.bodies = {FIRST: "value = '界🙂'\r\n", SECOND: "value = '界🙂'\r\n"}
        self.source(FIRST)
        self.source(SECOND)
        self.assertEqual(self.raw_calls, [url(FIRST)])
        self.assertEqual(self.context.cached_source_text(REPO, SECOND, PATH), self.bodies[FIRST])


if __name__ == "__main__":
    unittest.main()
