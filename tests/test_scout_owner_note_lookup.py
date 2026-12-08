"""Manual source lookup must remain useful without a note or a queue job."""

import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scout_owner_note as owner


class SourceLookupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = "public/project"
        self.raw = (
            f"https://raw.githubusercontent.com/{self.repo}/{'a' * 40}/src/loader.py"
        )
        self.blob = f"https://github.com/{self.repo}/blob/{'b' * 40}/src/loader.py#L12"
        self.note = {
            "repo": self.repo,
            "source_url": self.raw,
            "prior_hypothesis": "Loader fixture was already checked",
            "reason": "A retained component result does not qualify the complete model.",
            "reopen_when": "A changed supported caller or a concrete author request.",
            "evidence_url": f"https://github.com/{self.repo}/pull/12",
        }

    def snapshot(self):
        return {
            str(path.relative_to(self.root)): (
                path.read_bytes(),
                path.stat().st_mtime_ns,
            )
            for path in self.root.rglob("*")
            if path.is_file()
        }

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            owner.main(["--root", str(self.root), *args])
        return json.loads(output.getvalue())

    def test_lookup_without_any_history_creates_nothing(self):
        result = self.cli("--repo", self.repo, "--lookup-source", self.blob)
        self.assertIsNone(result["owner_publications"])
        self.assertIsNone(result["owner_deferrals"])
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertIn("not exhaustive", result["boundary"])

    def test_explicit_method_names_find_older_advice_without_extra_rows_or_writes(self):
        for symbol in ("du", "ls", "get"):
            with self.subTest(symbol=symbol), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                target = {**self.note, "prior_hypothesis": f"{symbol} contract already checked"}
                owner.write_indexed_note(root, target)
                for i in range(2):
                    owner.write_indexed_note(root, {
                        **self.note, "prior_hypothesis": f"Other boundary {i}",
                        "evidence_url": f"https://github.com/{self.repo}/pull/{100+i}",
                    })
                index = owner.memory.owner_note_index_path(root)
                before = (index.read_bytes(), index.stat().st_mtime_ns)
                for title in (f"{symbol}() result", f"DeviceFS.{symbol}() result",
                              f"`{symbol}` result", f"`DeviceFS.{symbol}` result"):
                    with self.subTest(title=title), patch(
                        "urllib.request.urlopen", side_effect=AssertionError("network")
                    ):
                        result = owner.lookup_source_context(root, self.repo, [self.raw], title=title)
                        items = result["owner_deferrals"]["items"]
                        self.assertEqual(items[0]["prior_hypothesis"], target["prior_hypothesis"])
                        self.assertEqual(len(items), 2)
                        self.assertEqual(items[1]["prior_hypothesis"], "Other boundary 1")
                        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)
                        self.assertFalse((root / "scout.sqlite").exists())

    def test_plain_short_words_and_identifier_substrings_keep_default_order(self):
        for title in ("du result", "due() result", "`duplex` result", "`d` result"):
            with self.subTest(title=title):
                owner.write_indexed_note(self.root, {**self.note, "prior_hypothesis": "du contract"})
                for i in range(2):
                    owner.write_indexed_note(self.root, {
                        **self.note, "prior_hypothesis": f"Other boundary {i}",
                        "evidence_url": f"https://github.com/{self.repo}/pull/{100+i}",
                    })
                expected = owner.lookup_source_context(self.root, self.repo, [self.raw])
                self.assertEqual(owner.lookup_source_context(
                    self.root, self.repo, [self.raw], title=title), expected)

    def test_exact_evidence_recovers_old_same_file_note_without_changing_default(self):
        owner.write_indexed_note(self.root, self.note)
        for i in range(30):
            owner.write_indexed_note(self.root, {
                **self.note, "prior_hypothesis": f"Other boundary {i}",
                "evidence_url": f"https://github.com/{self.repo}/pull/{100+i}",
            })
        default = owner.lookup_source_context(self.root, self.repo, [self.raw])
        self.assertNotIn(self.note["prior_hypothesis"], json.dumps(default))
        before = self.snapshot()
        result = self.cli("--repo", self.repo, "--lookup-evidence", self.note["evidence_url"])
        self.assertEqual(result["notes"], [self.note])
        self.assertFalse(result["exhaustive"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(owner.lookup_source_context(self.root, self.repo, [self.raw]), default)

    def test_evidence_lookup_is_exact_including_comment_fragment(self):
        comment = self.note["evidence_url"] + "#issuecomment-51"
        notes = [self.note, {**self.note, "prior_hypothesis": "Comment-specific observation",
                            "evidence_url": comment}]
        for note in notes:
            owner.write_indexed_note(self.root, note)
        result = self.cli("--repo", self.repo, "--lookup-evidence", comment)
        self.assertEqual(result["notes"], notes[1:])
        self.assertEqual(self.cli("--repo", self.repo, "--lookup-evidence",
                                  self.note["evidence_url"])["notes"], notes[:1])

    def test_evidence_lookup_does_not_resurrect_superseded_or_legacy_notes(self):
        owner.write_note(self.root, self.note)
        first = owner.write_indexed_note(self.root, self.note)
        newer = {**self.note, "evidence_url": f"https://github.com/{self.repo}/pull/13"}
        owner.write_indexed_note(self.root, newer, expected_sha256=first["sha256"])
        before = self.snapshot()
        result = self.cli("--repo", self.repo, "--lookup-evidence", self.note["evidence_url"])
        self.assertEqual(result["notes"], [])
        self.assertIn("legacy", result["boundary"])
        self.assertEqual(self.snapshot(), before)

    def test_evidence_lookup_bounds_shared_pr_notes_and_makes_no_calls(self):
        for i in range(5):
            owner.write_indexed_note(self.root, {**self.note, "prior_hypothesis": f"Boundary {i}"})
        before = self.snapshot()
        with patch("urllib.request.urlopen", side_effect=AssertionError("network")), \
             patch("subprocess.run", side_effect=AssertionError("process")):
            result = self.cli("--repo", self.repo, "--lookup-evidence", self.note["evidence_url"])
        self.assertEqual([x["prior_hypothesis"] for x in result["notes"]],
                         ["Boundary 4", "Boundary 3", "Boundary 2"])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(result["exhaustive"])

    def test_invalid_evidence_rejects_before_index_read(self):
        for url in ("not a URL", "https://github.com/other/project/pull/12",
                    self.note["evidence_url"] + "?token=x", self.note["evidence_url"] + "#unknown",
                    "https://user:secret@github.com/public/project/pull/12", "x" * 3000):
            with self.subTest(url=url), patch.object(owner.memory, "indexed_owner_notes") as read:
                with self.assertRaisesRegex(ValueError, "same-repository"):
                    owner.lookup_indexed_evidence_context(self.root, self.repo, url)
                read.assert_not_called()

    def test_missing_index_remains_unknown_and_cli_modes_do_not_mix(self):
        result = self.cli("--repo", self.repo, "--lookup-evidence", self.note["evidence_url"])
        self.assertEqual(result["notes"], [])
        self.assertEqual(list(self.root.iterdir()), [])
        for args in (("--lookup-source", self.raw), ("--title", "hint"),
                     ("--indexed",), ("--expected-sha256", "a" * 64),
                     ("--readback-source-job", "job")):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), \
                 self.assertRaises(SystemExit):
                self.cli("--repo", self.repo, "--lookup-evidence", self.note["evidence_url"], *args)

    def test_evidence_lookup_skips_corrupt_and_invalid_rows_without_writing(self):
        owner.write_indexed_note(self.root, self.note)
        index = owner.memory.owner_note_index_path(self.root)
        with contextlib.closing(sqlite3.connect(index)) as db, db:
            for revision, raw in enumerate(("not json", json.dumps({
                **self.note, "repo": "other/project",
            }), json.dumps({**self.note, "reason": "/home/private/artifact.log"})), 2):
                db.execute("INSERT INTO owner_notes VALUES (?,?,?,?,?)",
                           (self.repo, "src/other.py", str(revision), revision, raw))
        before = self.snapshot()
        result = self.cli("--repo", self.repo, "--lookup-evidence", self.note["evidence_url"])
        self.assertEqual(result["notes"], [self.note])
        self.assertEqual(self.snapshot(), before)

    def test_blob_callers_and_raw_tests_find_existing_bounded_history_without_writes(
        self,
    ):
        owner.write_indexed_note(self.root, self.note)
        test_url = self.raw.replace("src/loader.py", "tests/test_loader.py")
        other = {
            **self.note,
            "source_url": test_url,
            "prior_hypothesis": "Separate test evidence",
            "reason": "This test exercises a different integration entry point.",
            "evidence_url": f"https://github.com/{self.repo}/pull/13",
        }
        owner.write_note(self.root, other)
        publication = {
            "repo": self.repo,
            "source_url": self.raw,
            "prior_hypothesis": "Existing author fix",
            "pr_url": self.note["evidence_url"],
        }
        (self.root / "owner-publication-notes.json").write_text(
            json.dumps([publication])
        )
        (self.root / "scout.sqlite").write_bytes(b"untouched queue sentinel")
        before = self.snapshot()
        with (
            patch.object(
                owner, "write_note", side_effect=AssertionError("lookup wrote a note")
            ),
            patch.object(
                owner,
                "write_indexed_note",
                side_effect=AssertionError("lookup wrote index"),
            ),
            patch(
                "urllib.request.urlopen",
                side_effect=AssertionError("lookup fetched source"),
            ),
        ):
            result = self.cli(
                "--repo",
                self.repo,
                "--lookup-source",
                self.blob,
                "--lookup-source",
                test_url,
                "--title",
                "Loader fixture",
            )
        canonical = self.raw.replace("a" * 40, "b" * 40)
        self.assertEqual(result["source_urls"], [canonical, test_url])
        self.assertEqual(
            result["owner_publications"]["items"][0]["url"], self.note["evidence_url"]
        )
        self.assertEqual(
            {row["prior_hypothesis"] for row in result["owner_deferrals"]["items"]},
            {self.note["prior_hypothesis"], other["prior_hypothesis"]},
        )
        self.assertEqual(self.snapshot(), before)

    def test_lookup_matches_existing_reader_and_deduplicates_equivalent_links(self):
        owner.write_indexed_note(self.root, self.note)
        blob = self.blob.replace("b" * 40, "a" * 40)
        result = owner.lookup_source_context(self.root, self.repo, [self.raw, blob])
        self.assertEqual(result["source_urls"], [self.raw])
        expected = owner.memory.owner_deferral_context(
            self.root, self.repo, [{"url": self.raw}]
        )
        self.assertEqual(result["owner_deferrals"], expected)

    def test_invalid_urls_and_bounds_reject_before_creating_history(self):
        for urls in (
            [],
            [self.raw] * 9,
            self.raw,
            [self.raw.replace("a" * 40, "main")],
            [self.raw.replace(self.repo, "other/project")],
            [self.raw + "?token=secret"],
        ):
            with self.subTest(urls=urls), self.assertRaises(ValueError):
                owner.lookup_source_context(self.root, self.repo, urls)
        for title in ("", "x" * 201, 5):
            with self.subTest(title=title), self.assertRaises(ValueError):
                owner.lookup_source_context(
                    self.root, self.repo, [self.raw], title=title
                )
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_root_is_not_created(self):
        missing = self.root / "missing"
        with self.assertRaisesRegex(ValueError, "existing"):
            owner.lookup_source_context(missing, self.repo, [self.raw])
        self.assertFalse(missing.exists())

    def test_cli_rejects_write_readback_and_lookup_option_mixtures(self):
        lookup = ["--repo", self.repo, "--lookup-source", self.raw]
        for args in (
            lookup + ["--indexed"],
            lookup + ["--expected-sha256", "0" * 64],
            lookup + ["--readback-source-job", "a" * 24],
            lookup + ["--note", "unused.json"],
            ["--lookup-source", self.raw],
            ["--note", "unused.json", "--repo", self.repo],
        ):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    self.cli(*args)
                self.assertEqual(error.exception.code, 2)
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
