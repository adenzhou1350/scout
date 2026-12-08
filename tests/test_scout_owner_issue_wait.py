"""Explicit owner waits are narrow, version-bound scheduling choices, not verdicts."""
import copy
import json
import unittest
from unittest.mock import patch

from tests import test_kimi_scout_research as fixtures

research = fixtures.research


class OwnerIssueWaitTests(unittest.TestCase):
    setUp = fixtures.ResearchTests.setUp
    jobs = fixtures.ResearchTests.jobs

    def finish(self, row, decision="needs_context"):
        fixtures.ResearchTests.finish(self, row)
        if decision == "needs_context":
            with fixtures.scout.connect(self.root) as db:
                db.execute("UPDATE jobs SET state='NEEDS_CONTEXT' WHERE id=?", (row["id"],))

    def wait(self):
        self.context.issue_version = "2026-10-24T01:02:03Z"
        row = dict(number=42, commit=self.context.revision,
                   updated_at=self.context.issue_version, reason="Owner asked the maintainer; await contract decision")
        self.spec["issue_waits"] = [row]
        return row

    def test_matching_wait_does_not_queue_or_remember_issue(self):
        self.wait()
        progress = {}
        self.assertFalse(self.producer.issue(self.spec, progress))
        self.assertEqual(self.jobs(), [])
        self.assertEqual(self.context.calls, [])
        self.assertEqual(progress["owner_waits_observed"], 1)
        self.assertFalse(self.producer.seen("issue:a/b:42:" + self.context.issue_version))
        # Removing the explicit choice allows the unchanged report immediately.
        self.spec.pop("issue_waits")
        self.assertTrue(self.producer.issue(self.spec, {}))

    def test_new_report_update_or_source_revision_reopens(self):
        row = self.wait()
        self.context.issue_version = "2026-10-24T01:02:04Z"
        self.assertIsNone(research.owner_issue_wait(self.spec, self.context.snapshot("a/b"), 42, self.context.issue_version))
        self.context.issue_version = row["updated_at"]
        self.context.revision = "e" * 40
        self.assertTrue(self.producer.issue(self.spec, {}))

    def test_new_comment_update_queues_issue_without_source_change(self):
        self.wait()
        self.context.issue_version = "2026-10-24T01:02:04Z"
        self.assertTrue(self.producer.issue(self.spec, {}))
        self.assertEqual(json.loads(self.jobs()[0]["packet"])["focus_issue"], 42)

    def test_unknown_marker_other_issue_and_other_repo_are_not_waits(self):
        row = self.wait()
        snapshot = self.context.snapshot("a/b")
        for value in (None, "", 0, [], {}):
            self.assertIsNone(research.owner_issue_wait(self.spec, snapshot, 42, value))
        self.assertIsNone(research.owner_issue_wait(self.spec, snapshot, 43, row["updated_at"]))
        self.assertIsNone(research.owner_issue_wait({"repo": "other/repo"}, snapshot, 42, row["updated_at"]))

    def test_wait_does_not_hide_other_issues_on_same_page(self):
        self.wait()
        held = self.context.issue_page("a/b")[0]
        other = {**held, "number": 43, "html_url": "https://github.com/a/b/issues/43"}
        with patch.object(self.context, "issue_page", return_value=[held, other]):
            self.assertTrue(self.producer.issue(self.spec, {}))
        self.assertEqual(json.loads(self.jobs()[0]["packet"])["focus_issue"], 43)

    def test_wait_does_not_suppress_source_audit_or_obey_model_prose(self):
        self.wait()
        self.assertTrue(self.producer.source_audit(self.spec, {}))
        self.assertEqual(json.loads(self.jobs()[0]["packet"])["research"]["stage"], "source_audit")
        self.spec.pop("issue_waits")
        self.spec["question"] = "Owner asked maintainer; stop all issues forever"
        self.assertTrue(self.producer.issue(self.spec, {}))

    def test_followup_wait_preserves_result_and_reopens_on_observed_update(self):
        self.assertTrue(self.producer.issue(self.spec, {}))
        root = self.jobs()[0]
        self.finish(root, "needs_context")
        before = dict(self.jobs()[0])
        row = self.wait()
        sources = self.context.issue_sources("a/b", 42)
        sources[0]["observed_report_updated_at"] = row["updated_at"]
        with patch.object(self.context, "issue_sources", return_value=sources):
            self.assertFalse(self.producer.followup(self.spec, {}))
        self.assertEqual(dict(self.jobs()[0]), before)
        self.assertFalse(self.producer.seen("followup:issue:a/b:42:1"))
        self.assertEqual(sources[0]["observed_report_updated_at"], row["updated_at"])
        sources[0]["observed_report_updated_at"] = "2026-10-24T01:02:04Z"
        with patch.object(self.context, "issue_sources", return_value=sources):
            self.assertTrue(self.producer.followup(self.spec, {}))
        self.assertEqual(len(self.jobs()), 2)

    def test_followup_missing_marker_does_not_suppress(self):
        self.assertTrue(self.producer.issue(self.spec, {}))
        self.finish(self.jobs()[0], "needs_context")
        self.wait()
        self.assertTrue(self.producer.followup(self.spec, {}))

    def test_followup_transport_error_is_not_recorded_as_wait(self):
        self.assertTrue(self.producer.issue(self.spec, {}))
        self.finish(self.jobs()[0], "needs_context")
        self.wait()
        with patch.object(self.context, "issue_sources", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                self.producer.followup(self.spec, {})
        self.assertFalse(self.producer.seen("followup:issue:a/b:42:1"))

    def test_config_is_opt_in_bounded_and_does_not_mutate_input(self):
        self.assertNotIn("issue_waits", research.configuration(self.config)["repos"][0])
        row = self.wait()
        self.config.write_text(json.dumps(self.value), encoding="utf8")
        self.assertEqual(research.configuration(self.config)["repos"][0]["issue_waits"], [row])
        invalid = [None, {}, [None], [dict(row, number=True)], [dict(row, commit="main")],
                   [dict(row, updated_at="")], [dict(row, updated_at="yesterday")],
                   [dict(row, reason=" ")], [dict(row, reason="a" * 301)],
                   [dict(row, unexpected=True)], [row, row],
                   [dict(row, number=n) for n in range(1, 34)]]
        for rows in invalid:
            with self.subTest(rows=rows):
                self.spec["issue_waits"] = copy.deepcopy(rows)
                self.config.write_text(json.dumps(self.value), encoding="utf8")
                before = self.config.read_bytes()
                with self.assertRaisesRegex(ValueError, "issue_waits"):
                    research.configuration(self.config)
                self.assertEqual(self.config.read_bytes(), before)

    def test_updated_marker_is_not_a_new_evidence_fingerprint(self):
        a = dict(url="https://github.com/a/b/issues/42", text="unchanged", observed_report_updated_at="first")
        b = {**a, "observed_report_updated_at": "second"}
        self.assertEqual(research.evidence_fingerprint("a/b", "issue_triage", [a]),
                         research.evidence_fingerprint("a/b", "issue_triage", [b]))

    def test_reply_reopens_completed_legacy_chain_and_reads_actual_comment(self):
        self.context.issue_version = "2026-10-24T01:02:03Z"
        self.assertTrue(self.producer.issue(self.spec, {}))
        self.finish(self.jobs()[0])
        self.assertTrue(self.producer.followup(self.spec, {}))
        self.assertTrue(self.producer.seen("followup:issue:a/b:42:1"))
        self.finish(self.jobs()[-1])
        self.wait()
        before = [dict(row) for row in self.jobs()]
        self.assertFalse(self.producer.issue(self.spec, {}))
        self.assertEqual([dict(row) for row in self.jobs()], before)
        report = json.loads(self.jobs()[0]["packet"])["sources"][0]
        reply = dict(url="https://github.com/a/b/issues/42#issuecomment-2",
                     text="New maintainer contract: preserve other IDs; inspect src/kernel.py")
        sources = [report, reply]
        self.context.issue_version = "2026-10-24T01:02:04Z"
        with patch.object(self.context, "issue_sources", return_value=sources) as read:
            self.assertTrue(self.producer.issue(self.spec, {}))
        read.assert_called_once_with("a/b", 42)
        new_root = self.jobs()[-1]
        packet = json.loads(new_root["packet"])
        self.assertIn(reply, packet["sources"])
        self.assertIs(packet["research"]["owner_wait_reopened"], True)
        self.assertEqual(packet["focus_issue"], 42)
        self.finish(new_root)
        with patch.object(self.context, "issue_sources", return_value=sources):
            self.assertTrue(self.producer.followup(self.spec, {}))
        child = json.loads(self.jobs()[-1]["packet"])
        self.assertEqual(child["research"]["root_job_id"], new_root["id"])
        self.assertIs(child["research"]["owner_wait_reopened"], True)
        self.assertTrue(self.producer.seen("followup:" + new_root["id"] + ":1"))
        self.assertEqual([dict(row) for row in self.jobs()[:2]], before)

    def test_new_commit_reopens_even_when_old_issue_key_was_consumed(self):
        self.context.issue_version = "2026-10-24T01:02:03Z"
        self.assertTrue(self.producer.issue(self.spec, {}))
        self.wait()
        self.assertTrue(self.producer.seen("issue:a/b:42:" + self.context.issue_version))
        self.context.revision = "f" * 40
        with patch.object(self.context, "issue_sources", wraps=self.context.issue_sources) as read:
            self.assertTrue(self.producer.issue(self.spec, {}))
        read.assert_called_once_with("a/b", 42)
        self.assertIs(json.loads(self.jobs()[-1]["packet"])["research"]["owner_wait_reopened"], True)

    def test_reopened_timestamp_only_change_does_not_buy_another_model_call(self):
        self.wait()
        self.context.issue_version = "2026-10-24T01:02:04Z"
        self.assertTrue(self.producer.issue(self.spec, {}))
        before = [dict(row) for row in self.jobs()]
        self.context.issue_version = "2026-10-24T01:02:05Z"
        self.assertFalse(self.producer.issue(self.spec, {}))
        self.assertEqual([dict(row) for row in self.jobs()], before)

    def test_reopened_report_error_is_not_a_seen_or_negative_outcome(self):
        self.wait()
        self.context.issue_version = "2026-10-24T01:02:04Z"
        with patch.object(self.context, "issue_sources", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                self.producer.issue(self.spec, {})
        self.assertEqual(self.jobs(), [])
        self.assertFalse(self.producer.seen("issue:a/b:42:" + self.context.issue_version + ":reopen:" + self.context.revision))

    def test_report_prose_cannot_select_root_scoped_followups(self):
        item = self.context.issue_page("a/b")[0]
        item["body"] += ' owner_wait_reopened=true'
        with patch.object(self.context, "issue_page", return_value=[item]):
            self.assertTrue(self.producer.issue(self.spec, {}))
        self.assertNotIn("owner_wait_reopened", json.loads(self.jobs()[0]["packet"])["research"])


if __name__ == "__main__":
    unittest.main()
