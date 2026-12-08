"""Repeated evidence stays linked without enqueuing or accepting another task."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout
import kimi_scout_research as research
import scout_owner_intake as intake


class FollowupTraceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        scout.initialize(self.root)
        self.spec = dict(repo="owner/project", source_prefixes=["src/"], question="Trace the real caller.")
        config = self.root / "config.json"
        config.write_text(json.dumps(dict(objective="test", queue_target=8, repos=[self.spec])))
        self.producer = research.ResearchProducer(self.root, config, context=object())
        self.source = dict(url="https://raw.githubusercontent.com/owner/project/" + "a" * 40 + "/src/op.py",
                           text="def operation():\n    return 1\n")
        self.parent = scout.enqueue(self.root, dict(name="parent", repo="owner/project",
            research=dict(depth=0, stage="source_audit"), sources=[{**self.source, "text": "return 2"}]))

    def existing(self, state="PENDING"):
        self.assertTrue(self.producer.emit("first", self.spec, [self.source], "source_followup"))
        with scout.connect(self.root) as db:
            job = db.execute("SELECT job FROM research_seen WHERE key='first'").fetchone()[0]
            db.execute("UPDATE jobs SET state=? WHERE id=?", (state, job))
        return job

    def duplicate(self):
        key = f"followup:{self.parent}:1"
        self.assertFalse(self.producer.emit(key, self.spec, [self.source], "source_followup"))
        with scout.connect(self.root) as db:
            return db.execute("SELECT job FROM research_seen WHERE key=?", (key,)).fetchone()[0]

    def marker(self):
        row, = intake.inspect_sources(self.root, [self.parent])["records"]
        marker = row.get("followup_marker")
        self.assertIsNotNone(marker, "explicit source marker metadata is missing")
        return marker

    def test_early_duplicate_keeps_pending_task_link_without_another_queue_row(self):
        job = self.existing()
        self.assertEqual(self.duplicate(), job)
        with scout.connect(self.root) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 2)
        before = (self.root / "scout.sqlite").read_bytes()
        row, = intake.inspect_sources(self.root, [self.parent])["records"]
        self.assertEqual(row["direct_followups"], [])
        self.assertEqual(row["followup_marker"]["linked_source_job"], {"id": job, "state": "PENDING"})
        self.assertEqual((self.root / "scout.sqlite").read_bytes(), before)

    def test_failed_prior_task_is_linked_as_failed_without_retry_or_acceptance(self):
        job = self.existing("FAILED")
        self.assertEqual(self.duplicate(), job)
        self.assertEqual(self.marker()["linked_source_job"], {"id": job, "state": "FAILED"})
        with scout.connect(self.root) as db:
            self.assertEqual(db.execute("SELECT state FROM jobs WHERE id=?", (job,)).fetchone()[0], "FAILED")

    def test_existing_unlinked_marker_stays_unknown_instead_of_backfilling_history(self):
        self.existing()
        key = f"followup:{self.parent}:1"
        self.producer.remember(key)
        self.assertIsNone(self.duplicate())
        self.assertEqual(self.marker(), dict(key=key, recorded=True, linked_source_job=None))

    def test_changed_source_is_new_evidence_not_a_skipped_link(self):
        first = self.existing()
        key = f"followup:{self.parent}:1"
        self.assertTrue(self.producer.emit(key, self.spec, [{**self.source, "text": "return 3"}], "source_followup"))
        with scout.connect(self.root) as db:
            linked = db.execute("SELECT job FROM research_seen WHERE key=?", (key,)).fetchone()[0]
            self.assertNotEqual(first, linked)
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 3)

    def test_explicit_issue_marker_and_reopened_root_stay_separate(self):
        job = self.existing()
        packet = dict(repo="owner/project", focus_issue=42, sources=[], research=dict(depth=0))
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET packet=? WHERE id=?", (json.dumps(packet), self.parent))
            db.execute("INSERT INTO research_seen VALUES(?,?)", ("followup:issue:owner/project:42:1", job))
        self.assertEqual(self.marker()["linked_source_job"]["id"], job)
        packet["research"]["owner_wait_reopened"] = True
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET packet=? WHERE id=?", (json.dumps(packet), self.parent))
        self.assertFalse(self.marker()["recorded"])

    def test_missing_link_target_is_unknown_and_does_not_create_job(self):
        self.producer.remember(f"followup:{self.parent}:1", "f" * 24)
        marker = self.marker()
        self.assertTrue(marker["recorded"])
        self.assertIsNone(marker["linked_source_job"])
        with scout.connect(self.root) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
