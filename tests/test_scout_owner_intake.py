"""Chain inspection is bounded, read-only and does not resurrect old sources."""

import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scout_owner_intake as intake


class OwnerIntakeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        with contextlib.closing(sqlite3.connect(self.root / "scout.sqlite")) as db, db:
            db.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,state TEXT,packet TEXT,finished REAL)")

    def job(self, identity, state, parent=None, finished=1):
        packet = {"research": {"parent_job_id": parent}}
        with contextlib.closing(sqlite3.connect(self.root / "scout.sqlite")) as db, db:
            db.execute("INSERT INTO jobs VALUES(?,?,?,?)", (identity, state, json.dumps(packet), finished))

    def test_completed_child_explains_old_context_without_touching_database(self):
        self.job("parent", "NEEDS_CONTEXT")
        self.job("child", "NO_LEAD", "parent")
        before = (self.root / "scout.sqlite").read_bytes()
        row, = intake.inspect_sources(self.root, ["parent"])["records"]
        self.assertEqual(row["state"], "NEEDS_CONTEXT")
        self.assertEqual(row["direct_followups"], [{"id": "child", "state": "NO_LEAD"}])
        self.assertTrue(row["has_nonfailed_direct_followup"])
        self.assertEqual((self.root / "scout.sqlite").read_bytes(), before)
        self.assertFalse((self.root / "delivery").exists())

    def test_failed_child_is_distinct_from_active_or_completed_followup(self):
        self.job("parent", "REVIEW")
        self.job("failed", "FAILED", "parent")
        self.job("unrelated", "NO_LEAD", "elsewhere")
        row, = intake.inspect_sources(self.root, ["parent"])["records"]
        self.assertFalse(row["has_nonfailed_direct_followup"])
        self.assertEqual(row["direct_followup_count"], 1)
        self.job("active", "RUNNING", "parent", finished=2)
        row, = intake.inspect_sources(self.root, ["parent"])["records"]
        self.assertTrue(row["has_nonfailed_direct_followup"])
        self.assertEqual(row["direct_followups"][0], {"id": "active", "state": "RUNNING"})

    def test_staged_row_is_visible_without_loading_or_altering_payload(self):
        self.job("source", "REVIEW")
        dest = self.root / "delivery"
        dest.mkdir()
        with contextlib.closing(sqlite3.connect(dest / "delivery.sqlite")) as db, db:
            db.execute("CREATE TABLE delivery(id TEXT,source_job_id TEXT,state TEXT,payload TEXT)")
            db.execute("INSERT INTO delivery VALUES('parked','source','OWNER_PARKED','preserve')")
        before = (dest / "delivery.sqlite").read_bytes()
        row, = intake.inspect_sources(self.root, ["source"])["records"]
        self.assertEqual(row["delivery"], [{"id": "parked", "state": "OWNER_PARKED"}])
        self.assertEqual((dest / "delivery.sqlite").read_bytes(), before)

    def test_missing_and_literal_ids_never_expand_into_a_history_scan(self):
        self.job("present", "REVIEW")
        rows = intake.inspect_sources(self.root, ["missing", "' OR 1=1 --", "missing"])["records"]
        self.assertEqual([r["source_id"] for r in rows], ["missing", "' OR 1=1 --"])
        self.assertTrue(all(r["state"] is None and not r["direct_followups"] for r in rows))
        with self.assertRaises(ValueError):
            intake.inspect_sources(self.root / "missing-root", ["present"])
        self.assertFalse((self.root / "missing-root").exists())

    def test_bounded_followups_keep_total_count_and_truncation_explicit(self):
        self.job("parent", "NEEDS_CONTEXT")
        for number in range(35):
            self.job(f"child{number:02}", "NO_LEAD", "parent", finished=number)
        row, = intake.inspect_sources(self.root, ["parent"])["records"]
        self.assertEqual(row["direct_followup_count"], 35)
        self.assertEqual(len(row["direct_followups"]), 32)
        self.assertTrue(row["followups_truncated"])
        self.assertEqual(row["direct_followups"][0]["id"], "child34")

    def test_invalid_input_rejected_before_open_and_cli_is_json(self):
        for values in ([], "source", [""], [None], ["x" * 129], ["x"] * 101):
            with self.subTest(values=values), self.assertRaises(ValueError):
                intake.inspect_sources(self.root / "absent", values)
        self.job("source", "REVIEW")
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            intake.main([str(self.root), "source"])
        self.assertEqual(json.loads(stream.getvalue())["records"][0]["source_id"], "source")


if __name__ == "__main__":
    unittest.main()
