"""Readback must test the retained job, not only a note's own file URL."""

import contextlib
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scout_owner_note as writer


class SourceJobNoteReadbackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.job_id = "a" * 24
        self.note = {
            "repo": "public/project",
            "prior_hypothesis": "Native warmup coverage",
            "source_url": "https://raw.githubusercontent.com/public/project/"
            + "b" * 40
            + "/src/warmup.py",
            "reason": "Native coverage misses two shapes; author will check another device",
            "reopen_when": "Changed author source or an explicitly requested diagnostic",
            "evidence_url": "https://github.com/public/project/issues/12",
        }
        self.packet = {
            "repo": self.note["repo"],
            "sources": [
                {"url": self.note["evidence_url"]},
                {"url": "https://github.com/public/project/pull/99"},
                {"url": self.note["source_url"].replace("warmup.py", "wrapper.py")},
            ],
            "private_owner_detail": "DO_NOT_RETURN_RAW_PACKET",
        }
        self.result = {
            "analysis": {"title": "Native warmup coverage"},
            "usage": {"total_tokens": 123},
        }
        self.database = self.root / "scout.sqlite"
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "CREATE TABLE jobs(id TEXT PRIMARY KEY,state TEXT,packet TEXT,result TEXT)"
            )
            db.execute(
                "INSERT INTO jobs VALUES (?,?,?,?)",
                (
                    self.job_id,
                    "NEEDS_CONTEXT",
                    json.dumps(self.packet),
                    json.dumps(self.result),
                ),
            )

    def change_job(self, *, packet=None, result=None):
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "UPDATE jobs SET packet=?,result=? WHERE id=?",
                (
                    json.dumps(self.packet) if packet is None else packet,
                    json.dumps(self.result) if result is None else result,
                    self.job_id,
                ),
            )

    def readback(self, note=None):
        return writer.source_job_projection(self.root, note or self.note, self.job_id)

    def test_file_self_check_cannot_substitute_for_retained_issue_readback(self):
        first = writer.write_indexed_note(self.root, self.note)
        before = self.database.read_bytes()
        self.assertEqual(self.readback()["status"], "NOTE_SELECTED_FOR_SOURCE_JOB")
        reply = {
            **self.note,
            "evidence_url": "https://github.com/public/project/pull/99#issuecomment-123",
        }
        stored = writer.write_indexed_note(
            self.root, reply, expected_sha256=first["sha256"]
        )
        self.assertEqual(stored["context_status"], "SELECTED_NOW")
        self.assertEqual(
            self.readback(reply)["status"], "NOTE_NOT_SELECTED_FOR_SOURCE_JOB"
        )
        self.assertEqual(self.database.read_bytes(), before)
        writer.write_indexed_note(
            self.root, self.note, expected_sha256=stored["sha256"]
        )
        restored = self.readback()
        self.assertEqual(restored["status"], "NOTE_SELECTED_FOR_SOURCE_JOB")
        self.assertEqual(restored["projection"]["match_basis"], "same_issue")

    def test_readback_keeps_source_and_note_storage_unchanged_and_hides_raw_packet(
        self,
    ):
        writer.write_indexed_note(self.root, self.note)
        paths = [self.database, writer.memory.owner_note_index_path(self.root)]
        before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
        observed = self.readback()
        self.assertEqual(observed["source_job_id"], self.job_id)
        self.assertEqual(observed["source_state"], "NEEDS_CONTEXT")
        self.assertEqual(observed["source_count"], 3)
        self.assertNotIn("DO_NOT_RETURN_RAW_PACKET", json.dumps(observed))
        self.assertEqual(
            {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}, before
        )

    def test_incomplete_or_foreign_source_is_unknown_not_a_negative_projection(self):
        for packet, result in [
            (json.dumps({**self.packet, "repo": "other/project"}), None),
            ("{broken", None),
            (json.dumps({"packet": self.packet}), None),
            (json.dumps({**self.packet, "sources": "not-a-list"}), None),
            (None, "{broken"),
            (None, json.dumps({"title": "unsupported old envelope"})),
            (None, json.dumps({"analysis": {"title": "x" * (256 * 1024)}})),
        ]:
            with self.subTest(
                packet=packet and packet[:50], result=result and result[:50]
            ):
                self.change_job(packet=packet, result=result)
                with self.assertRaises(ValueError):
                    self.readback()
        self.assertFalse(writer.memory.owner_note_index_path(self.root).exists())

    def test_invalid_id_missing_job_or_missing_database_does_not_create_storage(self):
        for job_id in ["../scout", "A" * 24, "c" * 24]:
            with self.subTest(job_id=job_id), self.assertRaises(ValueError):
                writer.source_job_projection(self.root, self.note, job_id)
        self.database.unlink()
        with self.assertRaises(ValueError):
            self.readback()
        self.assertFalse(self.database.exists())
        self.assertFalse(writer.memory.owner_note_index_path(self.root).exists())

    def test_cli_readback_never_calls_either_writer(self):
        writer.write_indexed_note(self.root, self.note)
        note_path = self.root / "note.json"
        note_path.write_text(json.dumps(self.note))
        out = io.StringIO()
        with (
            patch.object(
                writer, "write_note", side_effect=AssertionError("must not write")
            ),
            patch.object(
                writer,
                "write_indexed_note",
                side_effect=AssertionError("must not write"),
            ),
            contextlib.redirect_stdout(out),
        ):
            writer.main(
                [
                    "--root",
                    str(self.root),
                    "--note",
                    str(note_path),
                    "--readback-source-job",
                    self.job_id,
                ]
            )
        self.assertEqual(
            json.loads(out.getvalue())["status"], "NOTE_SELECTED_FOR_SOURCE_JOB"
        )

    def test_cli_readback_rejects_write_only_options(self):
        for option in [["--indexed"], ["--expected-sha256", "0" * 64]]:
            with (
                self.subTest(option=option),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                writer.main(
                    [
                        "--root",
                        str(self.root),
                        "--note",
                        "not-opened.json",
                        "--readback-source-job",
                        self.job_id,
                        *option,
                    ]
                )


if __name__ == "__main__":
    unittest.main()
