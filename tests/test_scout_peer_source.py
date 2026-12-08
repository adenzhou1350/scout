"""Immutable peer capture controls; no network, target import or model call."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_peer_source import read_peer_source

REPO = "a/b"
BASE, HEAD, MERGE, NEW = (c * 40 for c in "abcd")
PATH = "src/core.py"
API = "https://api.github.com/repos/a/b"


class Context:
    def __init__(self):
        self.pr = {"number": 42, "html_url": "https://github.com/a/b/pull/42", "state": "open",
                   "user": {"login": "author"}, "body": "pytest tests/test_core.py -v",
                   "base": {"sha": BASE, "repo": {"full_name": REPO}},
                   "head": {"sha": HEAD, "repo": {"full_name": "author/b",
                             "private": False, "visibility": "public"}}}
        self.bodies = {HEAD: "def check():\n    return 1\n", MERGE: "def check():\n    return 0\n"}
        self.metadata_calls = self.reads = 0
        self.snapshots = []
        self.force_push = self.tamper = self.missing_base = self.missing_test = False
        self.roots = ["src", "tests"]
        self.truncated, self.skipped = False, 0
        self.changed_tests = []
        self.test_tree_exclusions = set()

    def _public(self, repo):
        if repo not in (REPO, "author/b"):
            raise ValueError("not observed public")
        return repo

    def _json(self, url, limit):
        if url == API + "/pulls/42":
            self.metadata_calls += 1
            pr = deepcopy(self.pr)
            if self.force_push and self.metadata_calls > 1:
                pr["head"]["sha"] = NEW
            return pr
        head = NEW if self.force_push and self.metadata_calls > 1 else self.pr["head"]["sha"]
        expected = API + f"/compare/{BASE}...{head}"
        if url != expected + "?per_page=1&page=1":
            raise AssertionError("unexpected API route: " + url)
        return {"url": expected, "base_commit": {"sha": BASE},
                "merge_base_commit": {"sha": MERGE},
                "files": [{"filename": PATH, "patch": "@@ -1,2 +1,2 @@\n-old\n+new"},
                          *self.changed_tests]}

    def snapshot(self, repo, revision):
        self.snapshots.append(revision)
        assert revision in self.bodies, "mutable/base revision should not be read"
        body = self.bodies[revision].encode()
        files = [] if self.missing_base and revision == MERGE else [PATH]
        if not self.missing_test:
            files.append("tests/test_core.py")
        if revision == HEAD:
            files.extend(row["filename"] for row in self.changed_tests
                         if row.get("status") != "removed"
                         and row["filename"] not in self.test_tree_exclusions)
        return {"commit": revision, "files": files,
                "blobs": {PATH: hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()},
                "tree_roots": self.roots, "truncated": self.truncated, "skipped_paths": self.skipped}

    def source(self, repo, revision, path, *, request_hints, max_lines):
        self.reads += 1
        return {"url": f"https://raw.githubusercontent.com/{repo}/{revision}/{path}",
                "text": self.bodies[revision], "requested_definition_complete": True}

    def cached_source_text(self, repo, revision, path):
        return self.bodies[revision] + ("# tampered" if self.tamper else "")


class PeerSourceTests(unittest.TestCase):
    def setUp(self):
        self.context = Context()

    def capture(self, **kwargs):
        return read_peer_source(self.context, REPO, 42, PATH, source_prefixes=["src/"], **kwargs)

    def test_uses_merge_base_and_head_not_moving_main_or_pr_base(self):
        result = self.capture(request_hints="definition(check)")
        self.assertEqual(self.context.snapshots, [HEAD, MERGE])
        self.assertEqual(result["head_source"]["commit"], HEAD)
        self.assertEqual(result["merge_base_source"]["commit"], MERGE)
        self.assertNotEqual(result["head_source"]["sha256"], result["merge_base_source"]["sha256"])
        self.assertTrue(result["changed_file_membership_observed"])
        self.assertEqual(result["author_login"], "author")
        self.assertEqual(result["referenced_tests"][0]["observation"], "OBSERVED_REGULAR_FILE")
        self.assertFalse(result["referenced_tests"][0]["test_execution_proved"])
        self.assertEqual(result["head_tree_scope"],
                         {"tree_roots": ["src", "tests"], "truncated": False, "skipped_paths": 0})

    def test_observed_description_reuses_metadata_and_keeps_author_claims_separate(self):
        self.context.pr["title"] = "Add block-weight backend"
        result = self.capture()
        description = result["description_source"]
        self.assertEqual(description["url"], "https://github.com/a/b/pull/42")
        self.assertEqual(description["text"], "Add block-weight backend\npytest tests/test_core.py -v")
        self.assertEqual(description["observed_author_login"], "author")
        self.assertEqual(description["observed_head_commit"], HEAD)
        self.assertEqual(description["observed_report_kind"], "pull_request")
        self.assertIn("not independently verified", description["description_scope"])
        self.assertEqual(description["description_content_sha256"],
                         hashlib.sha256(description["text"].encode()).hexdigest())
        self.assertEqual(self.context.metadata_calls, 2)
        self.assertEqual(self.context.reads, 2)
        self.assertNotIn("claims_verified", description)

    def test_description_is_bounded_and_optional_without_changing_source_admission(self):
        self.context.pr.update(title="WIP backend", body="x" * 6000 + "END")
        result = self.capture()
        description = result["description_source"]
        self.assertLessEqual(len(description["text"]), 1600)
        self.assertTrue(description["truncated"])
        self.assertIn("END", description["text"])
        self.assertEqual(description["description_content_sha256"],
                         hashlib.sha256((self.context.pr["title"] + "\n" + self.context.pr["body"]).encode()).hexdigest())
        self.context.pr["body"] = None
        self.assertEqual(self.capture()["description_source"]["text"], "WIP backend\n")
        for field, value in (("title", None), ("title", " "), ("body", [])):
            with self.subTest(field=field):
                self.context.pr.update(title="Title", body="Body")
                self.context.pr[field] = value
                captured = self.capture()
                self.assertIsNone(captured["description_source"])
                self.assertTrue(captured["changed_file_membership_observed"])

    def test_changed_test_paths_survive_description_omission_without_more_reads(self):
        body = "opening " * 700 + "pytest tests/test_backend.py -v\n" + "closing " * 400
        self.context.pr.update(title="FP8 layer scale preference", body=body)
        self.context.changed_tests = [{"filename": "tests/test_backend.py", "status": "added"}]
        result = self.capture()
        description = result["description_source"]
        self.assertLessEqual(len(description["text"]), 1600)
        self.assertEqual(description["changed_test_paths"], ["tests/test_backend.py"])
        self.assertIn("tests/test_backend.py", description["text"])
        self.assertIn("not contents or execution", description["text"])
        self.assertEqual(description["description_content_sha256"],
                         hashlib.sha256((self.context.pr["title"] + "\n" + body).encode()).hexdigest())
        self.assertEqual(self.context.metadata_calls, 2)
        self.assertEqual(self.context.reads, 2)
        self.assertTrue(result["changed_file_membership_observed"])

    def test_missing_removed_and_unobserved_tests_are_not_head_source_hints(self):
        self.context.pr["title"] = "FP8 change"
        self.context.changed_tests = [{"filename": "tests/removed.py", "status": "removed"},
                                      {"filename": "tests/unobserved.py", "status": "added"}]
        self.context.test_tree_exclusions.add("tests/unobserved.py")
        description = self.capture()["description_source"]
        self.assertNotIn("changed_test_paths", description)
        self.assertNotIn("Observed changed test paths", description["text"])

    def test_test_hint_sample_and_description_keep_the_existing_caps(self):
        self.context.pr.update(title="FP8 change", body="body " * 2000)
        self.context.changed_tests = [{"filename": "tests/" + str(i) + "x" * 180 + ".py", "status": "added"}
                                      for i in range(12)]
        description = self.capture()["description_source"]
        self.assertLessEqual(len(description["text"]), 1600)
        self.assertLessEqual(len(description["changed_test_paths"]), 8)
        self.assertTrue(description["changed_test_paths"])
        self.assertIn("sample only", description["text"])

    def test_standalone_peer_packet_does_not_trigger_current_main_followup(self):
        import kimi_scout as scout
        from kimi_scout_research import ResearchProducer

        captured = self.capture()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scout.initialize(root)
            config = root / "research.json"
            spec = {"repo": REPO, "source_prefixes": ["src/"],
                    "question": "Review only supported source contracts."}
            config.write_text(json.dumps({"objective": "Peer validation", "queue_target": 4,
                                          "repos": [spec]}), encoding="utf-8")
            packet = {"name": "peer-check", "repo": REPO,
                      "question": "One head-pinned source review; preserve author ownership.",
                      "sources": [captured["head_source"]["evidence"]],
                      "peer_validation_intake": {"head_commit": HEAD,
                                                 "automatic_followups": False}}
            job = scout.enqueue(root, packet)
            with scout.connect(root) as db:
                db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',finished=1,result=? WHERE id=?",
                           (json.dumps({"analysis": {"next_check": "definition(other)"}}), job))
            producer = ResearchProducer(root, config, context=self.context)
            with patch.object(self.context, "snapshot", side_effect=AssertionError("must not read main")):
                self.assertFalse(producer.followup(spec, {}))
            with scout.connect(root) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)

    def test_force_push_between_metadata_reads_rejects_mixed_pair(self):
        self.context.force_push = True
        with self.assertRaisesRegex(ValueError, "revisions changed"):
            self.capture()
        self.assertEqual(self.context.snapshots, [HEAD])

    def test_changed_windows_use_separate_head_and_merge_base_offsets(self):
        original = self.context.source
        calls = []

        def window(repo, revision, path, *, start, **kwargs):
            calls.append((revision, start))
            return original(repo, revision, path, **kwargs)

        with patch.object(self.context, "source", side_effect=window):
            self.capture(head_start=84, merge_base_start=80)
        self.assertEqual(calls, [(HEAD, 84), (MERGE, 80)])

    def test_out_of_scope_or_invalid_requests_do_not_read_provider(self):
        for path, prefixes, options in [
            ("other/core.py", ["src/"], {}), ("../private", ["src/"], {}),
            (PATH, ["src/../other"], {}), (PATH, [], {}),
            (PATH, ["src/"], {"max_lines": True}),
            (PATH, ["src/"], {"max_lines": 161}),
            (PATH, ["src/"], {"request_hints": "x" * 2001}),
            (PATH, ["src/"], {"head_start": True}),
            (PATH, ["src/"], {"merge_base_start": 0}),
        ]:
            with self.subTest(path=path, options=options), self.assertRaises(ValueError):
                read_peer_source(self.context, REPO, 42, path, source_prefixes=prefixes, **options)
        self.assertEqual(self.context.metadata_calls, 0)

    def test_private_or_mismatched_repository_is_rejected_before_sources(self):
        for key, value in [("private", True), ("visibility", "private"), ("full_name", "secret/b")]:
            self.context = Context()
            self.context.pr["head"]["repo"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.capture()
            self.assertEqual(self.context.reads, 0)
        self.context = Context()
        self.context.pr["base"]["repo"]["full_name"] = "other/b"
        with self.assertRaises(ValueError):
            self.capture()

    def test_tampered_cache_is_not_relabelled_as_verified_git_source(self):
        self.context.tamper = True
        with self.assertRaisesRegex(ValueError, "Git blob"):
            self.capture()

    def test_missing_source_cache_is_failure_not_an_unchanged_source(self):
        with patch.object(self.context, "cached_source_text", return_value=None):
            with self.assertRaisesRegex(ValueError, "complete source unavailable"):
                self.capture()

    def test_wrong_source_url_or_snapshot_revision_is_rejected(self):
        with patch.object(self.context, "source", return_value={"url": "https://example.com/"}):
            with self.assertRaisesRegex(ValueError, "immutable identity"):
                self.capture()
        with patch.object(self.context, "snapshot", return_value={"commit": BASE, "files": [PATH]}):
            with self.assertRaisesRegex(ValueError, "exact PR head"):
                self.capture()

    def test_added_path_reports_missing_same_path_without_resolving_a_rename(self):
        self.context.missing_base = True
        result = self.capture()
        self.assertEqual(result["merge_base_source"]["status"], "NOT_IN_OBSERVED_REGULAR_FILE_TREE")
        self.assertEqual(self.context.reads, 1)

    def test_literal_test_command_is_not_claimed_executed(self):
        self.context.missing_test = True
        result = self.capture()
        self.assertEqual(result["referenced_tests"], [{"path": "tests/test_core.py",
                         "observation": "NOT_IN_OBSERVED_REGULAR_FILE_TREE", "test_execution_proved": False}])
        for attr, value in [("roots", ["src"]), ("truncated", True), ("skipped", 1)]:
            self.context = Context()
            self.context.missing_test = True
            setattr(self.context, attr, value)
            with self.subTest(attr=attr):
                self.assertEqual(self.capture()["referenced_tests"][0]["observation"], "TREE_COVERAGE_UNKNOWN")

    def test_noncommand_urls_and_traversal_are_not_test_paths(self):
        self.context.pr["body"] = "https://x.test/pytest tests/../private.py\npytest https://x.test/tests/core.py"
        self.assertEqual(self.capture()["referenced_tests"], [])

    def test_api_transport_failure_is_not_a_no_lead_verdict(self):
        with patch.object(self.context, "_json", side_effect=OSError("upstream unavailable")):
            with self.assertRaises(OSError):
                self.capture()
        self.assertEqual(self.context.reads, 0)

    def test_oversized_partial_comparison_does_not_establish_changed_membership(self):
        result = {"base_commit": BASE, "head_commit": HEAD, "merge_base_commit": MERGE,
                  "displayed_files": [PATH], "changed_file_list_available": False}
        with patch("scout_peer_source.pr_revision_sources", return_value=[result]):
            self.assertFalse(self.capture()["changed_file_membership_observed"])

    def test_oversized_same_path_comparison_uses_verified_blob_difference(self):
        result = {"base_commit": BASE, "head_commit": HEAD, "merge_base_commit": MERGE,
                  "displayed_files": [PATH], "changed_file_list_available": False,
                  "comparison_acquisition": "selected_file_after_compare_budget"}
        with patch("scout_peer_source.pr_revision_sources", return_value=[result]):
            captured = self.capture()
            self.assertTrue(captured["changed_file_membership_observed"])
            self.assertEqual(captured["changed_file_membership_basis"],
                             "verified_same_path_git_blob_difference")
            self.assertFalse(captured["comparison"]["changed_file_list_available"])
            self.context.bodies[MERGE] = self.context.bodies[HEAD]
            self.assertFalse(self.capture()["changed_file_membership_observed"])
            self.context.missing_base = True
            self.assertFalse(self.capture()["changed_file_membership_observed"])
            self.context.missing_base = False
            self.context.tamper = True
            with self.assertRaisesRegex(ValueError, "Git blob"):
                self.capture()

    def test_an_unobserved_comparison_path_is_not_substituted(self):
        result = {"base_commit": BASE, "head_commit": HEAD, "merge_base_commit": MERGE,
                  "displayed_files": ["src/other.py"]}
        with patch("scout_peer_source.pr_revision_sources", return_value=[result]):
            with self.assertRaisesRegex(ValueError, "not observed in this comparison"):
                self.capture()


if __name__ == "__main__":
    unittest.main()
