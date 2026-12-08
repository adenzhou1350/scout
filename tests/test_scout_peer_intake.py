"""Focused PR supply and revision-pinned follow-ups; no HTTP/model execution."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_research as research
import scout_peer_intake as intake
from test_kimi_scout_research import Context

HEAD = "d" * 40
MERGE = "e" * 40
PATH = "src/kernel.py"


def item(number=42):
    return {"number": number, "title": "INT8 scale layout", "author_login": "author",
            "head_commit": HEAD, "labels": []}


def capture():
    source = {"url": f"https://raw.githubusercontent.com/a/b/{HEAD}/{PATH}",
              "text": "10: def kernel():\n11:     return input_scale"}
    return {"head_commit": HEAD, "merge_base_commit": MERGE, "author_login": "author",
            "state_observed": "open", "changed_file_membership_observed": True,
            "path": PATH, "head_source": {"status": "VERIFIED_BODY", "evidence": source},
            "merge_base_source": {"status": "VERIFIED_BODY", "evidence": {
                "url": f"https://raw.githubusercontent.com/a/b/{MERGE}/{PATH}",
                "text": "10: def kernel():\n11:     return old_scale"}}}


class PeerIntakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        scout.initialize(self.root)
        self.path = self.root / "config.json"
        self.spec = {"repo": "a/b", "source_prefixes": ["src/"],
                     "question": "Review supported scale contracts.", "peer_pr_intake": True,
                     "peer_pr_exclude_authors": ["owner"], "followup_source_scope": True,
                     "issue_topic": {"labels": [], "title_terms": ["INT8"]}}
        self.config = {"objective": "Independent source evidence", "queue_target": 4,
                       "repos": [self.spec]}
        self.path.write_text(json.dumps(self.config), encoding="utf-8")
        self.context = Context()
        self.producer = research.ResearchProducer(self.root, self.path, context=self.context)

    def jobs(self):
        with scout.connect(self.root) as db:
            return list(db.execute("SELECT * FROM jobs ORDER BY created"))

    def finish(self, row):
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=?,finished=? WHERE id=?",
                       (json.dumps({"analysis": {"title": "kernel.py scale contract",
                                                  "next_check": "src/kernel.py boundary"}}),
                        time.time(), row["id"]))

    def test_admits_changed_source_with_exact_revision_and_author_disposition(self):
        with patch.object(research, "pull_page", return_value={"items": [item()], "exhausted": False}), patch.object(
            research, "capture_focused_change", return_value=capture()
        ):
            self.assertTrue(self.producer.peer_pr(self.spec, {}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet["research"]["source_ref"], HEAD)
        self.assertEqual(packet["research"]["peer_pr"], {"number": 42, "author_login": "author"})
        self.assertIn("do not propose a competing PR", packet["question"])
        self.assertIn(f"/{HEAD}/", packet["sources"][0]["url"])
        self.assertEqual(packet["sources"][0]["observed_author_login"], "author")
        self.assertNotIn("focus_issue", packet)

    def test_description_is_delivered_after_code_without_claiming_native_validation(self):
        observed = capture()
        description = {"url": "https://github.com/a/b/pull/42",
                       "text": "INT8 layout\nAuthor reports passing a focused test.",
                       "observed_head_commit": HEAD, "observed_author_login": "author",
                       "description_scope": "Mutable author prose; claims not independently verified."}
        observed["description_source"] = description
        with patch.object(research, "capture_focused_change", return_value=observed):
            self.assertTrue(self.producer.peer_pr(self.spec, {"peer_pr_items": [item()]}))
        packet = json.loads(self.jobs()[0]["packet"])
        self.assertEqual(packet["sources"][:2], [
            {**observed["head_source"]["evidence"], "observed_author_login": "author"},
            observed["merge_base_source"]["evidence"],
        ])
        self.assertEqual(packet["sources"][2], description)
        self.assertEqual(packet["research"]["source_ref"], HEAD)
        self.assertNotIn("focus_issue", packet)
        self.assertNotIn("test_execution_proved", description)
        self.assertNotIn("observed_author_login", observed["head_source"]["evidence"])

    def test_default_disabled_and_invalid_config_does_not_read_api(self):
        disabled = {**self.spec, "peer_pr_intake": False}
        with patch.object(research, "pull_page", side_effect=AssertionError("disabled")):
            self.assertFalse(self.producer.peer_pr(disabled, {}))
        for field, bad in [("peer_pr_intake", 1), ("peer_pr_exclude_authors", ["bad/login"]),
                           ("peer_pr_exclude_authors", ["A", "a"])]:
            value = deepcopy(self.config)
            value["repos"][0][field] = bad
            self.path.write_text(json.dumps(value), encoding="utf-8")
            with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                research.configuration(self.path)

    def test_own_author_and_unrelated_title_skip_before_source_reads(self):
        values = [{**item(), "author_login": "OWNER"}, {**item(43), "title": "CPU documentation"}]
        with patch.object(research, "pull_page", return_value={"items": values, "exhausted": False}), patch.object(
            research, "capture_focused_change", side_effect=AssertionError("ineligible source")
        ):
            self.assertFalse(self.producer.peer_pr(self.spec, {}))
        self.assertFalse(self.jobs())

    def test_filtered_page_is_not_eof_and_three_page_sample_backs_off(self):
        progress = {}
        with patch.object(research, "pull_page", return_value={"items": [], "exhausted": False}) as get:
            for page in range(1, 4):
                self.assertFalse(self.producer.peer_pr(self.spec, progress))
                self.assertEqual(get.call_args.args[-1], page)
            self.assertFalse(self.producer.peer_pr(self.spec, progress))
            self.assertGreater(progress["peer_prs_after"], time.time())
            self.assertEqual(get.call_count, 3)

    def test_timestamp_churn_and_unchanged_visible_windows_do_not_buy_calls(self):
        progress = {"peer_pr_items": [item()]}
        with patch.object(research, "capture_focused_change", return_value=capture()) as read:
            self.assertTrue(self.producer.peer_pr(self.spec, progress))
            self.assertFalse(self.producer.peer_pr(self.spec, {"peer_pr_items": [item()]}))
            self.assertEqual(read.call_count, 1)
            moved = {**item(), "head_commit": "f" * 40}
            same = capture()
            same["head_commit"] = "f" * 40
            same["head_source"]["evidence"]["url"] = same["head_source"]["evidence"]["url"].replace(HEAD, "f" * 40)
            read.return_value = same
            self.assertFalse(self.producer.peer_pr(self.spec, {"peer_pr_items": [moved]}))
        self.assertEqual(len(self.jobs()), 1)

    def test_stale_sample_is_discarded_but_transport_failure_is_retained(self):
        progress = {"peer_pr_items": [item(), item(43)]}
        with patch.object(research, "capture_focused_change", side_effect=[intake.PeerRevisionChanged(), OSError("offline")]):
            with self.assertRaises(OSError):
                self.producer.peer_pr(self.spec, progress)
        self.assertEqual([x["number"] for x in progress["peer_pr_items"]], [43])
        self.assertEqual(progress["peer_pr_stale_samples"], 1)
        self.assertFalse(self.jobs())

    def test_no_sampled_source_is_not_a_model_no_lead_verdict(self):
        with patch.object(research, "capture_focused_change", return_value=None):
            progress = {"peer_pr_items": [item()]}
            self.assertFalse(self.producer.peer_pr(self.spec, progress))
        self.assertEqual(progress["peer_pr_no_sampled_source"], 1)
        self.assertFalse(self.jobs())

    def test_partial_comparison_does_not_block_later_eligible_peer(self):
        progress = {"peer_pr_items": [item(), item(43)]}
        with patch.object(research, "capture_focused_change", side_effect=[
            intake.PeerComparisonUnavailable(), capture()
        ]):
            self.assertTrue(self.producer.peer_pr(self.spec, progress))
        self.assertEqual(progress["peer_pr_partial_comparison_waits"], 1)
        self.assertEqual(progress["peer_pr_last_partial_comparison"]["number"], 42)
        self.assertFalse(self.producer.seen(f"peer-pr:a/b:42:{HEAD}"))
        self.assertTrue(self.producer.seen(f"peer-pr:a/b:43:{HEAD}"))
        self.assertEqual(len(self.jobs()), 1)

    def test_unclassified_value_error_still_retains_item_and_stops(self):
        progress = {"peer_pr_items": [item(), item(43)]}
        with patch.object(research, "capture_focused_change", side_effect=ValueError("identity mismatch")):
            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                self.producer.peer_pr(self.spec, progress)
        self.assertEqual(len(progress["peer_pr_items"]), 2)
        self.assertFalse(self.jobs())

    def test_two_followups_keep_head_and_author_while_main_is_unavailable(self):
        with patch.object(research, "capture_focused_change", return_value=capture()):
            self.assertTrue(self.producer.peer_pr(self.spec, {"peer_pr_items": [item()]}))
        self.context.revision = HEAD
        original = self.context.snapshot

        def pinned(repo, ref="main"):
            self.assertEqual(ref, HEAD, "no main substitution")
            return original(repo, ref)

        for depth in (1, 2):
            self.finish(self.jobs()[-1])
            self.context.blob = str(depth) * 40
            with patch.object(self.context, "snapshot", side_effect=pinned):
                self.assertTrue(self.producer.followup(self.spec, {}))
            packet = json.loads(self.jobs()[-1]["packet"])
            self.assertEqual(packet["research"]["depth"], depth)
            self.assertEqual(packet["research"]["source_ref"], HEAD)
            self.assertEqual(packet["research"]["peer_pr"]["author_login"], "author")
        self.finish(self.jobs()[-1])
        with patch.object(self.context, "snapshot", side_effect=AssertionError("depth cap")):
            self.assertFalse(self.producer.followup(self.spec, {}))

    def test_wrong_pinned_snapshot_stops_before_source_or_model_calls(self):
        self.producer.emit("pinned", self.spec, [capture()["head_source"]["evidence"]],
                           "source_audit", source_ref=HEAD)
        self.finish(self.jobs()[0])
        with self.assertRaisesRegex(ValueError, "snapshot differs"):
            self.producer.followup(self.spec, {})
        self.assertFalse(self.context.calls)
        self.assertEqual(len(self.jobs()), 1)


class PullAdapterTests(unittest.TestCase):
    def setUp(self):
        self.context = type("API", (), {})()
        self.context._public = lambda repo: repo
        self.row = {"number": 42, "title": "INT8", "state": "open", "draft": False,
                    "html_url": "https://github.com/a/b/pull/42", "user": {"login": "author"},
                    "head": {"sha": HEAD}, "labels": []}

    def test_bounded_page_skips_drafts_and_unknown_authors_without_claiming_eof(self):
        from unittest.mock import Mock
        self.context._json = Mock(return_value=[{**self.row, "draft": True}, {**self.row, "user": None}])
        result = intake.pull_page(self.context, "a/b", 1)
        self.assertEqual(result, {"items": [], "exhausted": False})
        self.assertIn("per_page=30&page=1", self.context._json.call_args.args[0])

    def test_actual_changed_path_and_hunk_offsets_drive_immutable_capture(self):
        from unittest.mock import Mock
        self.context._json = Mock(side_effect=[self.row, [
            {"filename": "other/a.py", "patch": "@@ -1 +1 @@"},
            {"filename": PATH, "status": "modified", "patch": "@@ -80,4 +84,7 @@\n-old\n+new"}]])
        with patch.object(intake, "read_peer_source", return_value=capture()) as read:
            result = intake.capture_focused_change(self.context, "a/b", item(), ["src/"])
        self.assertEqual(result["path"], PATH)
        self.assertEqual(read.call_args.args[3], PATH)
        self.assertEqual(read.call_args.kwargs["head_start"], 76)
        self.assertEqual(read.call_args.kwargs["merge_base_start"], 72)

    def test_identity_race_or_partial_comparison_never_admits_packet(self):
        from unittest.mock import Mock
        self.context._json = Mock(return_value={**self.row, "head": {"sha": MERGE}})
        with self.assertRaises(intake.PeerRevisionChanged):
            intake.capture_focused_change(self.context, "a/b", item(), ["src/"])
        self.assertEqual(self.context._json.call_count, 1)
        self.context._json = Mock(side_effect=[self.row, [{"filename": PATH, "patch": "@@ -1 +1 @@"}]])
        partial = {**capture(), "changed_file_membership_observed": False}
        with patch.object(intake, "read_peer_source", return_value=partial), self.assertRaises(ValueError):
            intake.capture_focused_change(self.context, "a/b", item(), ["src/"])

    def test_known_partial_comparison_has_a_distinct_nonadmission_outcome(self):
        from unittest.mock import Mock
        self.context._json = Mock(side_effect=[self.row, [{"filename": PATH, "patch": "@@ -1 +1 @@"}]])
        partial = {**capture(), "changed_file_membership_observed": False,
                   "comparison": {"comparison_acquisition": "selected_file_after_compare_budget"}}
        with patch.object(intake, "read_peer_source", return_value=partial):
            with self.assertRaises(intake.PeerComparisonUnavailable):
                intake.capture_focused_change(self.context, "a/b", item(), ["src/"])


class ChangedWindowTests(unittest.TestCase):
    def test_implementation_edit_precedes_import_only_aggregator(self):
        from unittest.mock import Mock
        context = type("API", (), {"_public": staticmethod(lambda repo: repo)})()
        metadata = {"number": 42, "html_url": "https://github.com/a/b/pull/42",
                    "state": "open", "draft": False, "head": {"sha": HEAD}}
        context._json = Mock(side_effect=[metadata, [
            {"filename": "src/aaa.py", "patch": "@@ -1 +1 @@\n-from .old import Method\n+from .new import Method"},
            {"filename": "src/z_kernel.py", "patch": "@@ -70,2 +70,2 @@\n-return x * scale\n+return x"}]])
        result = {**capture(), "path": "src/z_kernel.py"}
        with patch.object(intake, "read_peer_source", return_value=result) as read:
            selected = intake.capture_focused_change(context, "a/b", item(), ["src/"])
        self.assertEqual(read.call_args.args[3], "src/z_kernel.py")
        self.assertEqual(selected["window_selection"]["kind"], "edited_statement")
        self.assertEqual(read.call_args.kwargs["max_lines"], 100)
        self.assertEqual(context._json.call_count, 2)

    def test_later_hunk_preserves_separate_old_new_offsets_after_insertions(self):
        patch_text = ("@@ -1 +1 @@\n-import old\n+import new\n"
                      "@@ -100,4 +120,5 @@\n context\n-decode(x)\n+prepare(x)\n+decode(x)")
        self.assertEqual(intake._changed_window(patch_text, "src/a.py"), (1, 93, 113))

    def test_import_only_and_macro_only_changes_are_still_observable(self):
        self.assertEqual(intake._changed_window("@@ -80 +84 @@\n-from x import A\n+from y import A", "src/a.py"),
                         (0, 72, 76))
        self.assertEqual(intake._changed_window("@@ -10 +10 @@\n-#define WIDTH 32\n+#define WIDTH 16", "src/a.h"),
                         (1, 2, 2))

    def test_bare_control_flow_is_not_mistaken_for_import_continuation(self):
        for keyword in ("return", "break", "continue", "raise", "pass", "yield"):
            with self.subTest(keyword=keyword):
                self.assertEqual(intake._changed_window("@@ -20 +20 @@\n-" + keyword + "\n+other", "src/a.py")[0], 1)

    def test_multiline_import_continuations_do_not_outrank_real_changes(self):
        text = ("@@ -1,4 +1,5 @@\n from mod import (\n     A,\n+    NewClass,\n     B\n )\n"
                "@@ -60 +61 @@\n-return bad(x)\n+return good(x)")
        self.assertEqual(intake._changed_window(text, "src/a.py"), (1, 52, 53))

    def test_addition_and_deletion_anchors_remain_valid_source_starts(self):
        self.assertEqual(intake._changed_window("@@ -0,0 +1,2 @@\n+import x\n+def compute():", "src/new.py"),
                         (1, 1, 1))
        self.assertEqual(intake._changed_window("@@ -12,3 +12,0 @@\n-if stale:\n-    clear()\n-    return", "src/a.py"),
                         (1, 4, 4))

    def test_partial_missing_or_out_of_budget_patch_is_not_semantic_proof(self):
        for value in (None, "[patch omitted]", ""):
            self.assertIsNone(intake._changed_window(value, "src/a.py"))
        text = "@@ -1 +1 @@\n-import x\n+import y\n" + "# no hunk\n" * 3000 + "@@ -4000 +4000 @@\n-return x\n+return y"
        self.assertEqual(intake._changed_window(text, "src/a.py"), (0, 1, 1))


if __name__ == "__main__":
    unittest.main()
