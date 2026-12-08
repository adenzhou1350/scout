"""Owner snapshots retain uncertainty and never mutate or auto-review the queue."""
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kimi_scout as scout


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        scout.initialize(self.root)

    def add(self, key, finished, *, created=1, state="NO_LEAD", packet=None, result=None):
        with contextlib.closing(sqlite3.connect(self.root / "scout.sqlite")) as db, db:
            db.execute(
                "INSERT INTO jobs(id,name,packet,state,created,finished,charge,result) VALUES(?,?,?,?,?,?,?,?)",
                (key, key, json.dumps({"repo": "owner/project", "sources": [{"text": "PRIVATE_RAW_BODY"}]} if packet is None else packet),
                 state, created, finished, 42, json.dumps({"analysis": {"decision": "no_lead", "title": "需要核对", "hypothesis": "Read the caller", "next_check": "Do not execute this text"}, "reasoning": "PRIVATE_REASONING"} if result is None else result)),
            )

    def rows(self):
        with contextlib.closing(sqlite3.connect(self.root / "scout.sqlite")) as db:
            return db.execute("SELECT * FROM jobs ORDER BY id").fetchall()

    def test_orders_by_completion_not_creation_and_includes_no_lead(self):
        self.add("old", 30, created=1)
        self.add("new", 20, created=100, state="REVIEW")
        self.assertEqual([r["id"] for r in scout.observations(self.root)["jobs"]], ["old", "new"])

    def test_inclusive_time_ties_and_visible_limit(self):
        for key in ("a", "b", "c"):
            self.add(key, 10)
        view = scout.observations(self.root, since=10, limit=2)
        self.assertEqual([r["id"] for r in view["jobs"]], ["c", "b"])
        self.assertTrue(view["more_in_snapshot"])
        self.assertEqual(scout.observations(self.root, since=11)["jobs"], [])

    def test_read_only_without_initialization_or_model_execution(self):
        self.add("one", 10)
        before = self.rows()
        original = scout.sqlite3.connect
        seen = []

        def connect(path, **kwargs):
            seen.append((path, kwargs))
            return original(path, **kwargs)

        with patch.object(scout, "initialize", side_effect=AssertionError("no init")), \
                patch.object(scout, "connect", side_effect=AssertionError("no write connection")), \
                patch.object(scout.sqlite3, "connect", side_effect=connect):
            view = scout.observations(self.root)
        self.assertIn("?mode=ro", seen[0][0])
        self.assertTrue(seen[0][1]["uri"])
        self.assertEqual(before, self.rows())
        self.assertEqual(view["jobs"][0]["state"], "NO_LEAD")
        self.assertEqual(view["jobs"][0]["charged_tokens_or_reservation"], 42)

    def test_omits_raw_sources_reasoning_and_unknown_analysis_fields(self):
        self.add("one", 10)
        view = scout.observations(self.root)
        text = json.dumps(view)
        self.assertNotIn("PRIVATE_RAW_BODY", text)
        self.assertNotIn("PRIVATE_REASONING", text)
        self.assertEqual(view["jobs"][0]["analysis"]["title"], "需要核对")
        self.assertIn("unverified", view["notice"])

    def test_malformed_and_oversized_records_are_not_negative_conclusions(self):
        self.add("malformed", 10, result=[])
        self.add("oversized", 20, result={"analysis": {"hypothesis": "x" * 70000}})
        self.add("packet", 30, packet={"sources": [{"text": "x" * 140000}]})
        rows = {row["id"]: row for row in scout.observations(self.root)["jobs"]}
        self.assertEqual(rows["malformed"]["result_state"], "malformed")
        self.assertEqual(rows["oversized"]["result_state"], "oversized")
        self.assertEqual(rows["oversized"]["analysis"], {})
        self.assertEqual(rows["packet"]["packet_state"], "oversized")
        self.assertIsNone(rows["packet"]["repo"])

    def test_invalid_json_retains_explicit_decode_state(self):
        self.add("one", 10)
        with contextlib.closing(sqlite3.connect(self.root / "scout.sqlite")) as db, db:
            db.execute("UPDATE jobs SET result=? WHERE id='one'", ("{invalid",))
        self.assertEqual(scout.observations(self.root)["jobs"][0]["result_state"], "malformed")

    def test_long_summaries_are_explicitly_truncated(self):
        self.add("one", 10, result={"analysis": {"title": "x" * 300, "hypothesis": "y" * 900, "next_check": [], "decision": "lead"}})
        row = scout.observations(self.root)["jobs"][0]
        self.assertEqual(len(row["analysis"]["title"]), 200)
        self.assertEqual(len(row["analysis"]["hypothesis"]), 800)
        self.assertEqual(row["truncated_analysis_fields"], ["title", "hypothesis"])
        self.assertNotIn("next_check", row["analysis"])

    def test_unfinished_rows_are_not_presented_as_completed(self):
        self.add("pending", None, state="PENDING")
        self.assertEqual(scout.observations(self.root)["jobs"], [])

    def test_declared_links_expose_followup_without_hiding_or_relabeling_review(self):
        root, child = "a" * 24, "b" * 24
        self.add(root, 10, state="REVIEW", packet={"repo": "owner/project", "research": {
            "stage": "source_audit", "depth": 0}})
        self.add(child, 11, state="NO_LEAD", packet={"repo": "owner/project", "research": {
            "parent_job_id": root, "root_job_id": root, "depth": 1, "stage": "source_followup",
            "objective": "PRIVATE_OBJECTIVE", "frontier": "PRIVATE_FRONTIER"}})
        before = self.rows()
        view = scout.observations(self.root)
        self.assertEqual([row["state"] for row in view["jobs"]], ["NO_LEAD", "REVIEW"])
        self.assertEqual(view["jobs"][0]["research"], {
            "parent_job_id": root, "root_job_id": root, "depth": 1, "stage": "source_followup"})
        self.assertEqual(before, self.rows())
        self.assertNotIn("PRIVATE_OBJECTIVE", json.dumps(view))
        self.assertNotIn("PRIVATE_FRONTIER", json.dumps(view))
        self.assertEqual(len(scout.observations(self.root, limit=1)["jobs"]), 1)
        self.assertIn("not verified ancestry", view["notice"])

    def test_invalid_links_and_depth_are_not_guessed_or_executed(self):
        self.add("one", 10, packet={"repo": "owner/project", "research": {
            "parent_job_id": ["a" * 24], "root_job_id": "../../private",
            "depth": True, "stage": "x" * 65}})
        self.assertEqual(scout.observations(self.root)["jobs"][0]["research"], {})

    def test_displayed_declared_root_is_not_a_claim_of_same_repository_or_ancestry(self):
        root = "a" * 24
        self.add(root, 10, packet={"repo": "different/project"})
        self.add("b" * 24, 11, packet={"repo": "owner/project", "research": {
            "root_job_id": root, "parent_job_id": "c" * 24, "depth": 1}})
        view = scout.observations(self.root, limit=1)
        self.assertEqual(view["jobs"][0]["research"]["root_job_id"], root)
        self.assertIn("not verified ancestry", view["notice"])

    def test_links_do_not_add_parent_or_root_queries(self):
        for number in range(2):
            self.add(str(number), number + 1, packet={"repo": "owner/project", "research": {
                "parent_job_id": "a" * 24, "root_job_id": "b" * 24, "depth": 1}})
        original = scout.sqlite3.connect
        statements = []

        def connect(path, **kwargs):
            connection = original(path, **kwargs)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(scout.sqlite3, "connect", side_effect=connect):
            scout.observations(self.root)
        self.assertEqual(sum(sql.lstrip().upper().startswith("SELECT") for sql in statements), 3)

    def test_malformed_completion_times_do_not_hide_valid_rows(self):
        self.add("text", "invalid")
        self.add("infinite", float("inf"))
        self.add("valid", 10)
        self.assertEqual([row["id"] for row in scout.observations(self.root, limit=1)["jobs"]], ["valid"])

    def test_missing_root_does_not_create_database_or_directories(self):
        missing = self.root / "not-created"
        with self.assertRaises(FileNotFoundError):
            scout.observations(missing)
        self.assertFalse(missing.exists())

    def test_invalid_limits_and_times_do_not_query(self):
        for limit in (0, 51, True, 1.5, "2"):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                scout.observations(self.root, limit=limit)
        for since in (-1, True, float("nan"), float("inf"), 10**400, "10"):
            with self.subTest(since=since), self.assertRaises(ValueError):
                scout.observations(self.root, since=since)

    def test_cli_exposes_only_explicit_read_only_action(self):
        self.add("one", 10)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = scout.main(["--root", str(self.root), "observations", "--since", "10", "--limit", "1"])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(output.getvalue())["jobs"]), 1)


if __name__ == "__main__":
    unittest.main()
